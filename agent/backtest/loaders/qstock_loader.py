"""Native qstock_prod PostgreSQL loader (``source='qstock'``).

Daily bars come from ``public.stock_daily_qfq`` (native multiplicative qfq,
volume converted from shares to A-share board lots). 60-minute bars are
DB-first from ``public.stock_minute60_raw`` scaled to the same daily qfq level,
with a controlled official BaoStock fallback only for true gaps.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import os
import re
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from backtest.loaders.base import label_intraday_bars, validate_date_range
from backtest.loaders.registry import _A_SHARE_INDEX_CODE, register

logger = logging.getLogger(__name__)

_INTERVAL_MAP = {"1D": "day", "1H": "hour"}

_STOCK_CODE_RE = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$", re.IGNORECASE)
_MINUTE60_WINDOW_START = "2026-01-01"
_STANDARD_60M_SUFFIXES = ("103000", "113000", "140000", "150000")
_LOOKBACK_DAYS = 45
_PRECLOSE_TOLERANCE = 0.0002

_DAILY_SQL = """
SELECT stock_code, trade_date, open, high, low, close, preclose, volume,
       amount, adjustflag, tradestatus, turnover_rate, qfq_anchor_date
FROM public.stock_daily_qfq
WHERE stock_code = ANY(%s)
  AND trade_date >= %s
  AND trade_date <= %s
ORDER BY stock_code, trade_date
"""

_INDEX_SQL = """
SELECT index_code, trade_date, open, high, low, close, volume
FROM public.index_daily
WHERE index_code = ANY(%s)
  AND trade_date >= %s
  AND trade_date <= %s
ORDER BY index_code, trade_date
"""

_MINUTE60_DAILY_SQL = """
SELECT stock_code, trade_date, close, preclose, volume, tradestatus, adjustflag
FROM public.stock_daily_qfq
WHERE stock_code = ANY(%s)
  AND trade_date >= %s
  AND trade_date <= %s
ORDER BY stock_code, trade_date
"""

_MINUTE60_RAW_SQL = """
SELECT m.stock_code, m.trade_date, m.bar_time,
       m.open, m.high, m.low, m.close, m.volume,
       l.close AS last_close
FROM public.stock_minute60_raw m
JOIN public.stock_minute60_raw l
  ON l.stock_code = m.stock_code
 AND l.trade_date = m.trade_date
 AND l.bar_time = m.trade_date || '150000000'
WHERE m.stock_code = ANY(%s)
  AND m.trade_date >= %s
  AND m.trade_date <= %s
  AND m.close > 0 AND l.close > 0
ORDER BY m.stock_code, m.trade_date, m.bar_time
"""


# ---------------------------------------------------------------------------
# Code mapping
# ---------------------------------------------------------------------------


def to_vibe_code(bare: str) -> Optional[str]:
    """Map a 6-digit qstock bare code to a Vibe A-share symbol."""
    code = str(bare).strip()
    if not (len(code) == 6 and code.isdigit()):
        return None
    if code.startswith("6"):
        return f"{code}.SH"
    if code.startswith(("0", "3")):
        return f"{code}.SZ"
    if code.startswith(("4", "8")) or code.startswith("92"):
        return f"{code}.BJ"
    return None


def _stock_bare(code: str) -> Optional[str]:
    """Return the bare qstock code for a stock symbol whose suffix matches the exchange."""
    upper = str(code).strip().upper()
    match = _STOCK_CODE_RE.match(upper)
    if not match:
        return None
    bare = match.group(1)
    return bare if to_vibe_code(bare) == upper else None


def _is_index(code: str) -> bool:
    return bool(_A_SHARE_INDEX_CODE.match(str(code).strip()))


def _index_bare(code: str) -> str:
    return str(code).strip().split(".", 1)[0]


# ---------------------------------------------------------------------------
# Config / PostgreSQL pool
# ---------------------------------------------------------------------------


def _env_value(name: str, default: str = "") -> str:
    from src.config.accessor import get_env_value

    value = get_env_value(name, None)
    return default if value is None else str(value)


def _dsn() -> str:
    from src.config.accessor import get_env_config

    dsn = str(getattr(get_env_config().data, "qstock_pg_dsn", "") or "").strip()
    return dsn or _env_value("QSTOCK_PG_DSN").strip()


def _strict_db() -> bool:
    raw = get_env_value_raw("QSTOCK_MINUTE60_STRICT_DB")
    if raw is not None:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    from src.config.accessor import get_env_config

    return bool(getattr(get_env_config().data, "qstock_minute60_strict_db", False))


def get_env_value_raw(name: str) -> Optional[str]:
    from src.config.accessor import get_env_value

    return get_env_value(name, None)


_pool: Any = None
_pool_key: Any = None
_pool_lock = threading.Lock()


def _numeric_setting(name: str, default: int, *, low: int, high: int) -> int:
    from src.config.accessor import get_env_config

    config = get_env_config().data
    field = {
        "QSTOCK_STATEMENT_TIMEOUT_MS": "qstock_statement_timeout_ms",
        "QSTOCK_CONNECT_TIMEOUT_S": "qstock_connect_timeout_s",
        "QSTOCK_POOL_MAX": "qstock_pool_max",
    }[name]
    value = int(getattr(config, field, default))
    return max(low, min(high, value))


def _get_pool() -> Any:
    global _pool, _pool_key
    dsn = _dsn()
    if not dsn:
        raise RuntimeError("QSTOCK_PG_DSN is not configured")
    timeout = _numeric_setting("QSTOCK_STATEMENT_TIMEOUT_MS", 5000, low=100, high=30000)
    connect_timeout = _numeric_setting("QSTOCK_CONNECT_TIMEOUT_S", 3, low=1, high=15)
    maxconn = _numeric_setting("QSTOCK_POOL_MAX", 4, low=1, high=16)
    key = (dsn, timeout, connect_timeout, maxconn)
    with _pool_lock:
        if _pool is not None and _pool_key == key:
            return _pool
        old, _pool = _pool, None
        if old is not None:
            try:
                old.closeall()
            except Exception:  # noqa: BLE001 - best-effort old pool cleanup
                pass
        from psycopg2.pool import ThreadedConnectionPool

        _pool = ThreadedConnectionPool(
            minconn=1,
            maxconn=maxconn,
            dsn=dsn,
            connect_timeout=connect_timeout,
            options=(
                f"-c default_transaction_read_only=on "
                f"-c statement_timeout={timeout}"
            ),
            application_name="vibe_qstock",
        )
        _pool_key = key
        return _pool


@contextmanager
def _borrow_connection():
    pool = _get_pool()
    conn = pool.getconn()
    broken = False
    try:
        conn.set_session(readonly=True, autocommit=True)
        yield conn
    except Exception:
        broken = True
        raise
    finally:
        try:
            pool.putconn(conn, close=bool(broken or getattr(conn, "closed", 0)))
        except Exception:  # noqa: BLE001 - never mask the query error
            pass


def _query_all(sql: str, params: tuple) -> List[Dict[str, Any]]:
    """Run one read-only SQL statement; tests replace this seam with fakes."""
    with _borrow_connection() as conn:
        from psycopg2.extras import RealDictCursor

        cursor = conn.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(sql, params)
            return [dict(row) for row in cursor.fetchall()]
        finally:
            cursor.close()


# ---------------------------------------------------------------------------
# Row conversion helpers
# ---------------------------------------------------------------------------


def _as_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _compact(date_text: str) -> str:
    return pd.Timestamp(date_text).strftime("%Y%m%d")


def _bar_suffix(value: Any) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) >= 14:
        return digits[8:14]
    return digits[-6:]


def _bar_end_label(trade_date: str, suffix: str) -> pd.Timestamp:
    return pd.Timestamp(
        f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:8]} "
        f"{suffix[:2]}:{suffix[2:4]}:{suffix[4:6]}"
    )


def _trading_day_rows(rows: List[Dict[str, Any]]) -> List[str]:
    traded: List[str] = []
    for row in rows:
        volume = _as_float(row.get("volume"))
        status = row.get("tradestatus")
        close = _as_float(row.get("close"))
        if volume is None or volume <= 0:
            continue
        if status is not None and int(status) == 0:
            continue
        if close is None or close <= 0:
            continue
        traded.append(str(row.get("trade_date")))
    return traded


def _quality_gate(
    rows: List[Dict[str, Any]], start_compact: str
) -> Optional[str]:
    """Check adjustflag and preclose continuity over the requested window."""
    previous_close: Optional[float] = None
    for row in rows:
        trade_date = str(row.get("trade_date") or "")
        close = _as_float(row.get("close"))
        if trade_date >= start_compact:
            flag = row.get("adjustflag")
            if flag is not None and int(flag) != 2:
                return "mixed_adjustflag_in_window"
            preclose = _as_float(row.get("preclose"))
            if (
                previous_close is not None
                and previous_close > 0
                and preclose is not None
                and preclose > 0
                and abs(preclose / previous_close - 1.0) > _PRECLOSE_TOLERANCE
            ):
                return "preclose_continuity_break"
        if close is not None and close > 0:
            previous_close = close
    return None


def _scaled_minute60_day_frame(
    trade_date: str,
    daily_row: Optional[Dict[str, Any]],
    by_suffix: Dict[str, Dict[str, Any]],
) -> Optional[pd.DataFrame]:
    if daily_row is None or set(by_suffix) != set(_STANDARD_60M_SUFFIXES):
        return None
    daily_close = _as_float(daily_row.get("close"))
    if daily_close is None or daily_close <= 0:
        return None
    daily_volume = _as_float(daily_row.get("volume"))
    total_volume = sum(
        _as_float(by_suffix[suffix].get("volume")) or 0.0
        for suffix in _STANDARD_60M_SUFFIXES
    )
    if daily_volume is not None and abs(total_volume - daily_volume) > max(
        100.0, daily_volume * 0.001
    ):
        return None
    last_row = by_suffix["150000"]
    last_close = _as_float(last_row.get("last_close"))
    if last_close is None:
        last_close = _as_float(last_row.get("close"))
    if last_close is None or last_close <= 0:
        return None
    scale = daily_close / last_close
    records = []
    for suffix in _STANDARD_60M_SUFFIXES:
        row = by_suffix[suffix]
        prices = [_as_float(row.get(key)) for key in ("open", "high", "low", "close")]
        if any(value is None or value <= 0 for value in prices):
            return None
        open_p, high_p, low_p, close_p = prices
        if high_p < max(open_p, close_p) or low_p > min(open_p, close_p):
            return None
        volume = _as_float(row.get("volume"))
        records.append(
            {
                "trade_date": _bar_end_label(trade_date, suffix),
                "open": open_p * scale,
                "high": high_p * scale,
                "low": low_p * scale,
                "close": close_p * scale,
                "volume": max(0.0, volume or 0.0) / 100.0,
            }
        )
    frame = pd.DataFrame(records).set_index("trade_date").sort_index()
    frame.index.name = "trade_date"
    return frame


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


@register
class DataLoader:
    """Native qstock_prod PostgreSQL OHLCV loader."""

    name = "qstock"
    markets = {"a_share"}
    volume_units = {"a_share": "lots"}
    requires_auth = False

    def __init__(self) -> None:
        self.fetch_errors: Dict[str, str] = {}

    def is_available(self) -> bool:
        return bool(_dsn())

    def _project_daily(
        self, frame: pd.DataFrame, fields: Optional[List[str]]
    ) -> pd.DataFrame:
        columns = ["open", "high", "low", "close", "volume"]
        extra = [str(field).strip() for field in (fields or []) if str(field).strip()]
        if "pre_close" in extra and "pre_close" in frame.columns:
            columns.append("pre_close")
        if "turnover_rate" in extra and "turnover_rate" in frame.columns:
            columns.append("turnover_rate")
        out = frame[columns].copy()
        attrs = dict(frame.attrs)
        if "amount" in extra and "amount" in frame.columns:
            out["amount"] = frame["amount"] * 10.0
            attrs["amount_unit"] = "k_cny"
        out.attrs = attrs
        return out

    def fetch(
        self,
        codes: List[str],
        start_date: str,
        end_date: str,
        *,
        interval: str = "1D",
        fields: Optional[List[str]] = None,
        adjustment: Optional[str] = None,
    ) -> Dict[str, pd.DataFrame]:
        validate_date_range(start_date, end_date)
        if adjustment is not None:
            raise ValueError(
                "qstock daily bars are only served as native multiplicative qfq; "
                "adjustment='raw' is unsupported"
            )
        self.fetch_errors = {}
        normalized = str(interval).strip().upper()
        if normalized == "1D":
            return self._fetch_daily(codes, start_date, end_date, fields)
        if normalized == "1H":
            return self._fetch_minute60(codes, start_date, end_date, fields)
        logger.warning(
            "qstock supports 1D and 1H only; rejecting interval=%r", interval
        )
        return {}

    # -- daily ---------------------------------------------------------------

    def _fetch_daily(
        self,
        codes: List[str],
        start_date: str,
        end_date: str,
        fields: Optional[List[str]],
    ) -> Dict[str, pd.DataFrame]:
        unique_codes = list(dict.fromkeys(str(code) for code in codes))
        start_compact = _compact(start_date)
        end_compact = _compact(end_date)
        lookback = _compact(
            (pd.Timestamp(start_date) - pd.Timedelta(days=_LOOKBACK_DAYS)).strftime(
                "%Y-%m-%d"
            )
        )
        index_codes: Dict[str, str] = {}
        stock_codes: Dict[str, str] = {}
        for code in unique_codes:
            upper = code.strip().upper()
            if _is_index(upper):
                index_codes[code] = _index_bare(upper)
                continue
            bare = _stock_bare(upper)
            suffix = upper.rsplit(".", 1)[-1] if "." in upper else ""
            if bare is None or suffix not in {"SH", "SZ"}:
                self.fetch_errors[code] = "outside_qfq_universe"
                continue
            stock_codes[code] = bare

        result: Dict[str, pd.DataFrame] = {}
        if stock_codes:
            bares = sorted(set(stock_codes.values()))
            rows = _query_all(_DAILY_SQL, (bares, lookback, end_compact))
            grouped: Dict[str, List[Dict[str, Any]]] = {}
            for row in rows:
                grouped.setdefault(str(row.get("stock_code")), []).append(row)
            for code, bare in stock_codes.items():
                code_rows = sorted(
                    grouped.get(bare, []), key=lambda row: str(row.get("trade_date"))
                )
                reason = _quality_gate(code_rows, start_compact)
                if reason:
                    self.fetch_errors[code] = reason
                    continue
                window_rows = [
                    row
                    for row in code_rows
                    if str(row.get("trade_date") or "") >= start_compact
                ]
                frame, reason = self._daily_frame(window_rows)
                if frame is None:
                    self.fetch_errors[code] = reason or "no_qfq_rows"
                    continue
                result[code] = self._project_daily(frame, fields)

        if index_codes:
            bares = sorted(set(index_codes.values()))
            rows = _query_all(_INDEX_SQL, (bares, start_compact, end_compact))
            grouped_index: Dict[str, List[Dict[str, Any]]] = {}
            for row in rows:
                grouped_index.setdefault(str(row.get("index_code")), []).append(row)
            for code, bare in index_codes.items():
                frame, reason = self._index_frame(grouped_index.get(bare, []))
                if frame is None:
                    self.fetch_errors[code] = reason or "index_not_available"
                    continue
                result[code] = frame
        return result

    def _daily_frame(
        self, rows: List[Dict[str, Any]]
    ) -> tuple[Optional[pd.DataFrame], Optional[str]]:
        records: List[Dict[str, Any]] = []
        for row in rows:
            prices = [
                _as_float(row.get(key))
                for key in ("open", "high", "low", "close")
            ]
            if any(value is None or value <= 0 for value in prices):
                continue
            open_p, high_p, low_p, close_p = prices
            if high_p < max(open_p, close_p) or low_p > min(open_p, close_p):
                continue
            volume = _as_float(row.get("volume"))
            status = row.get("tradestatus")
            if status is not None and int(status) == 0:
                volume = 0.0
            elif volume is None or volume < 0:
                volume = 0.0
            records.append(
                {
                    "trade_date": str(row.get("trade_date")),
                    "open": open_p,
                    "high": high_p,
                    "low": low_p,
                    "close": close_p,
                    "volume": volume / 100.0,
                    "pre_close": _as_float(row.get("preclose")),
                    "amount": _as_float(row.get("amount")),
                    "turnover_rate": _as_float(row.get("turnover_rate")),
                }
            )
        if not records:
            return None, "no_valid_rows"
        frame = pd.DataFrame(records)
        frame["trade_date"] = pd.to_datetime(frame["trade_date"], format="%Y%m%d")
        frame = frame.set_index("trade_date").sort_index()
        frame = frame[~frame.index.duplicated(keep="last")]
        frame.index.name = "trade_date"
        frame.attrs.update(
            {
                "adjustment": "split_dividend",
                "price_basis": "qfq",
                "volume_basis": "unadjusted_shares_in_lots",
            }
        )
        return frame, None

    def _index_frame(
        self, rows: List[Dict[str, Any]]
    ) -> tuple[Optional[pd.DataFrame], Optional[str]]:
        records: List[Dict[str, Any]] = []
        for row in rows:
            prices = [
                _as_float(row.get(key))
                for key in ("open", "high", "low", "close")
            ]
            if any(value is None or value <= 0 for value in prices):
                continue
            open_p, high_p, low_p, close_p = prices
            if high_p < max(open_p, close_p) or low_p > min(open_p, close_p):
                continue
            volume = _as_float(row.get("volume"))
            if volume is None or volume < 0:
                volume = 0.0
            records.append(
                {
                    "trade_date": str(row.get("trade_date")),
                    "open": open_p,
                    "high": high_p,
                    "low": low_p,
                    "close": close_p,
                    "volume": volume / 100.0,
                }
            )
        if not records:
            return None, "index_not_available"
        frame = pd.DataFrame(records)
        frame["trade_date"] = pd.to_datetime(frame["trade_date"], format="%Y%m%d")
        frame = frame.set_index("trade_date").sort_index()
        frame = frame[~frame.index.duplicated(keep="last")]
        frame.index.name = "trade_date"
        frame.attrs.update({"adjustment": "raw"})
        return frame, None

    # -- 60 minute -----------------------------------------------------------

    def _fetch_minute60(
        self,
        codes: List[str],
        start_date: str,
        end_date: str,
        fields: Optional[List[str]],
    ) -> Dict[str, pd.DataFrame]:
        del fields  # 60m exposes the canonical OHLCV columns
        original_start = start_date
        clipped = start_date < _MINUTE60_WINDOW_START
        effective_start = _MINUTE60_WINDOW_START if clipped else start_date
        unique_codes = list(dict.fromkeys(str(code) for code in codes))
        if effective_start > end_date:
            for code in unique_codes:
                self.fetch_errors[code] = "outside_minute60_window"
            return {}

        start_compact = _compact(effective_start)
        end_compact = _compact(end_date)
        stock_codes: Dict[str, str] = {}
        for code in unique_codes:
            upper = code.strip().upper()
            bare = _stock_bare(upper)
            suffix = upper.rsplit(".", 1)[-1] if "." in upper else ""
            if bare is None or suffix not in {"SH", "SZ"}:
                self.fetch_errors[code] = "minute60_unsupported_symbol"
                continue
            stock_codes[code] = bare

        if not stock_codes:
            return {}

        bares = sorted(set(stock_codes.values()))
        lookback = _compact(
            (pd.Timestamp(effective_start) - pd.Timedelta(days=_LOOKBACK_DAYS)).strftime(
                "%Y-%m-%d"
            )
        )
        daily_rows = _query_all(
            _MINUTE60_DAILY_SQL, (bares, lookback, end_compact)
        )
        minute_rows = _query_all(
            _MINUTE60_RAW_SQL, (bares, start_compact, end_compact)
        )
        daily_grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row in daily_rows:
            daily_grouped.setdefault(str(row.get("stock_code")), []).append(row)
        minute_grouped: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
        for row in minute_rows:
            by_day = minute_grouped.setdefault(str(row.get("stock_code")), {})
            by_day.setdefault(str(row.get("trade_date")), []).append(row)

        strict_db = _strict_db()
        result: Dict[str, pd.DataFrame] = {}
        for code, bare in stock_codes.items():
            code_daily = sorted(
                daily_grouped.get(bare, []),
                key=lambda row: str(row.get("trade_date")),
            )
            gate_reason = _quality_gate(code_daily, start_compact)
            if gate_reason:
                self.fetch_errors[code] = gate_reason
                continue
            window_daily = [
                row
                for row in code_daily
                if str(row.get("trade_date") or "") >= start_compact
            ]
            daily_by_day = {
                str(row.get("trade_date")): row for row in window_daily
            }
            traded_days = sorted(set(_trading_day_rows(window_daily)))
            exempt_count = len(
                {str(row.get("trade_date")) for row in window_daily}
                - set(traded_days)
            )
            days = minute_grouped.get(bare, {})
            db_frames: List[pd.DataFrame] = []
            db_days = 0
            gap_days: List[str] = []
            for day in traded_days:
                by_suffix = {
                    _bar_suffix(row.get("bar_time")): row
                    for row in days.get(day, [])
                }
                frame = _scaled_minute60_day_frame(
                    day, daily_by_day.get(day), by_suffix
                )
                if frame is None:
                    gap_days.append(day)
                else:
                    db_frames.append(frame)
                    db_days += 1

            fallback_frames: List[pd.DataFrame] = []
            fallback_days = 0
            missing_days: List[str] = []
            if gap_days:
                if strict_db:
                    missing_days = list(gap_days)
                else:
                    fallback_frames, fallback_days, missing_days = (
                        self._fallback_frames(
                            code, gap_days, daily_by_day, traded_days
                        )
                    )

            all_frames = db_frames + fallback_frames
            if not all_frames:
                self.fetch_errors[code] = "minute60_missing"
                continue
            frame = pd.concat(all_frames).sort_index()
            frame = frame[~frame.index.duplicated(keep="last")]
            frame.index.name = "trade_date"
            try:
                frame.index = frame.index.as_unit("ns")
            except AttributeError:
                frame.index = frame.index.astype("datetime64[ns]")
            frame.attrs.update(
                {
                    "interval": "1H",
                    "volume_unit": "lots",
                    "volume_basis": "unadjusted_shares_in_lots",
                    "price_basis": "qfq",
                    "adjustment": "split_dividend",
                    "db_day_count": db_days,
                    "fallback_day_count": fallback_days,
                    "non_traded_exempt_day_count": exempt_count,
                    "missing_1h_days": sorted(missing_days),
                }
            )
            if clipped:
                frame.attrs["clipped_start_date"] = original_start
                frame.attrs["effective_start_date"] = effective_start
            labelled = label_intraday_bars(
                frame,
                source="qstock",
                code=code,
                interval="1H",
                start_date=effective_start,
                end_date=end_date,
            )
            if labelled is not None and clipped:
                labelled.attrs["clipped_start_date"] = original_start
                labelled.attrs["effective_start_date"] = effective_start
            if labelled is not None and not labelled.empty:
                result[code] = labelled
            else:
                self.fetch_errors[code] = "minute60_missing"
        return result

    def _fallback_frames(
        self,
        code: str,
        gap_days: List[str],
        daily_by_day: Dict[str, Dict[str, Any]],
        traded_days: List[str],
    ) -> tuple[List[pd.DataFrame], int, List[str]]:
        frames: List[pd.DataFrame] = []
        done = 0
        missing: List[str] = []
        positions = {day: index for index, day in enumerate(traded_days)}
        segments: List[List[str]] = []
        for day in sorted(gap_days):
            if (
                segments
                and positions.get(day, -99)
                == positions.get(segments[-1][-1], -100) + 1
            ):
                segments[-1].append(day)
            else:
                segments.append([day])

        ranges: List[Tuple[str, str]] = []
        for segment in segments:
            ranges.append(
                (
                    f"{segment[0][:4]}-{segment[0][4:6]}-{segment[0][6:8]}",
                    f"{segment[-1][:4]}-{segment[-1][4:6]}-{segment[-1][6:8]}",
                )
            )
        if len(ranges) == 1:
            raw_results = {
                ranges[0]: _fetch_minute60_fallback(code, ranges[0][0], ranges[0][1])
            }
        else:
            raw_results = _fetch_minute60_fallback_segments(code, ranges)
        for segment, (seg_start, seg_end) in zip(segments, ranges):
            raw = raw_results.get((seg_start, seg_end))
            if raw is None or not isinstance(raw, pd.DataFrame) or raw.empty:
                missing.extend(segment)
                continue
            by_day: Dict[str, List[pd.Timestamp]] = {}
            for stamp in raw.index:
                ts = pd.Timestamp(stamp)
                key = ts.strftime("%Y%m%d")
                by_day.setdefault(key, []).append(ts)
            for day in segment:
                if day not in by_day:
                    missing.append(day)
                    continue
                day_rows = raw.loc[sorted(by_day[day])]
                by_suffix = {
                    pd.Timestamp(stamp).strftime("%H%M%S"): row
                    for stamp, row in day_rows.iterrows()
                }
                frame = _scaled_minute60_day_frame(
                    day, daily_by_day.get(day), by_suffix
                )
                if frame is None:
                    missing.append(day)
                else:
                    frames.append(frame)
                    done += 1
        return frames, done, missing



# ---------------------------------------------------------------------------
# Official BaoStock 60m fallback (raw adjustflag='3', shared lease)
# ---------------------------------------------------------------------------


def _to_baostock_code(code: str) -> Optional[str]:
    upper = str(code).strip().upper()
    match = _STOCK_CODE_RE.match(upper)
    if not match:
        return None
    bare, exchange = match.groups()
    exchange = exchange.upper()
    if exchange not in {"SH", "SZ"}:
        return None
    return f"{exchange.lower()}.{bare}"


_BAOSTOCK_BUDGET_FILENAME = "baostock-budget.json"
_BAOSTOCK_ACTIONS = ("login", "logout", "query", "page")
_BAOSTOCK_STOP_AT = 50_000
_CHINA_TZ = dt.timezone(dt.timedelta(hours=8))


def _baostock_budget_today() -> str:
    return dt.datetime.now(_CHINA_TZ).date().isoformat()


def _read_baostock_budget(path: Path) -> Dict[str, int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        data = {}
    if not isinstance(data, dict) or data.get("date") != _baostock_budget_today():
        return {action: 0 for action in _BAOSTOCK_ACTIONS}
    counts = {}
    for action in _BAOSTOCK_ACTIONS:
        value = data.get(action)
        try:
            number = int(value) if not isinstance(value, bool) else 0
        except (TypeError, ValueError):
            number = 0
        counts[action] = max(0, number)
    return counts


def _record_baostock_budget(path: Path, updates: Dict[str, int]) -> None:
    counts = _read_baostock_budget(path)
    for action, amount in updates.items():
        if action in counts:
            counts[action] += max(0, int(amount))
    payload = {
        "date": _baostock_budget_today(),
        **counts,
        "total": sum(counts.values()),
        "updated_at": dt.datetime.now(_CHINA_TZ).isoformat(timespec="seconds"),
    }
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.write("\n")
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError as exc:
        logger.warning("qstock baostock budget write failed: %s", type(exc).__name__)


def _fetch_minute60_fallback(
    code: str, start_date: str, end_date: str
) -> Optional[pd.DataFrame]:
    """Fetch raw 60m bars for a true gap from the official BaoStock API."""
    return _fetch_minute60_fallback_segments(
        code, [(start_date, end_date)]
    ).get((start_date, end_date))


def _fetch_minute60_fallback_segments(
    code: str, segments: List[Tuple[str, str]]
) -> Dict[Tuple[str, str], Optional[pd.DataFrame]]:
    """Query several gap segments under one BaoStock login/lease/budget check."""
    empty = {segment: None for segment in segments}
    try:
        import fcntl
    except ImportError:
        return empty

    from src.config.accessor import get_env_value

    lock_dir = Path(
        get_env_value(
            "QSTOCK_BAOSTOCK_LOCK_DIR",
            str(Path.home() / ".qstock-mcp"),
        )
    ).expanduser()
    operation_path = lock_dir / "baostock-operation.lock"
    lease_path = lock_dir / "baostock.lock"
    budget_path = lock_dir / _BAOSTOCK_BUDGET_FILENAME
    handle = None
    locked = False
    logged_in = False
    bs = None
    results: Dict[Tuple[str, str], Optional[pd.DataFrame]] = {}
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        handle = open(operation_path, "a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return empty
        locked = True
        if lease_path.exists():
            return empty
        bs_code = _to_baostock_code(code)
        if bs_code is None:
            return empty
        budget = _read_baostock_budget(budget_path)
        # 1 login + 1 query per segment + 1 logout.
        if sum(budget.values()) + 2 + len(segments) > _BAOSTOCK_STOP_AT:
            return empty
        try:
            import baostock as bs  # type: ignore[no-redef]
        except ImportError:
            return empty
        login = bs.login()
        _record_baostock_budget(budget_path, {"login": 1})
        if getattr(login, "error_code", "1") != "0":
            return empty
        logged_in = True
        for segment in segments:
            start_date, end_date = segment
            _record_baostock_budget(budget_path, {"query": 1})
            try:
                result = bs.query_history_k_data_plus(
                    bs_code,
                    "date,time,code,open,high,low,close,volume,amount",
                    start_date=start_date,
                    end_date=end_date,
                    frequency="60",
                    adjustflag="3",
                )
                if getattr(result, "error_code", "1") != "0":
                    results[segment] = None
                    continue
                rows: List[List[str]] = []
                while result.next():
                    rows.append(result.get_row_data())
                results[segment] = _parse_baostock_60m_rows(rows)
            except Exception as exc:  # noqa: BLE001 - one segment fails independently
                logger.warning(
                    "qstock minute60 fallback segment failed for %s: %s",
                    code,
                    type(exc).__name__,
                )
                results[segment] = None
        return results
    except Exception as exc:  # noqa: BLE001 - fallback failure leaves reported gaps
        logger.warning(
            "qstock minute60 fallback unavailable for %s: %s",
            code,
            type(exc).__name__,
        )
        return empty
    finally:
        if logged_in and bs is not None:
            try:
                bs.logout()
            except Exception:  # noqa: BLE001 - best effort after a failed query
                pass
            _record_baostock_budget(budget_path, {"logout": 1})
        if handle is not None:
            if locked:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            handle.close()


def _official_minute60_raw(
    code: str, start_date: str, end_date: str
) -> Optional[pd.DataFrame]:
    return _fetch_minute60_fallback(code, start_date, end_date)


def _parse_baostock_60m_rows(rows: List[List[str]]) -> Optional[pd.DataFrame]:
    records = []
    for row in rows:
        try:
            date_text, time_text = str(row[0]), str(row[1])
            open_p, high_p, low_p, close_p = (
                float(row[3]),
                float(row[4]),
                float(row[5]),
                float(row[6]),
            )
            volume = float(row[7] or 0.0)
            amount = float(row[8] or 0.0)
        except (IndexError, TypeError, ValueError):
            continue
        digits = re.sub(r"\D", "", time_text)
        if len(digits) >= 14:
            suffix = digits[8:14]
            date_digits = digits[:8]
        else:
            date_digits = re.sub(r"\D", "", date_text)
            suffix = digits[-6:]
        if suffix not in _STANDARD_60M_SUFFIXES or len(date_digits) != 8:
            continue
        if not all(
            math.isfinite(value) and value > 0
            for value in (open_p, high_p, low_p, close_p)
        ):
            continue
        if high_p < max(open_p, close_p) or low_p > min(open_p, close_p):
            continue
        records.append(
            {
                "trade_date": _bar_end_label(date_digits, suffix),
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "volume": volume,
                "amount": amount,
            }
        )
    if not records:
        return None
    frame = pd.DataFrame(records).set_index("trade_date").sort_index()
    frame = frame[~frame.index.duplicated(keep="last")]
    frame.index.name = "trade_date"
    return frame


# ---------------------------------------------------------------------------
# Universe helper
# ---------------------------------------------------------------------------


def filter_qstock_universe(
    codes: List[str], start_date: str, end_date: str
) -> tuple[List[str], Dict[str, str]]:
    """Return requested codes the qstock 1D loader can serve, and rejection reasons."""
    loader = DataLoader()
    frames = loader.fetch(codes, start_date, end_date, interval="1D")
    errors = dict(loader.fetch_errors)
    accepted = [code for code in codes if code in frames]
    rejected = {code: errors.get(code, "no_data") for code in codes if code not in frames}
    return accepted, rejected
