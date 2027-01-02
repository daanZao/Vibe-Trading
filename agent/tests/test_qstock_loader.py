"""Contract and dynamic-switch tests for the native qstock loader."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from backtest.loaders import qstock_loader
from backtest.loaders.qstock_loader import DataLoader, filter_qstock_universe, to_vibe_code
from tests.loader_contract import assert_loader_contract


def _daily_row(code: str, date: str, close: float, **overrides):
    return {
        "stock_code": code,
        "trade_date": date,
        "open": close - 1.0,
        "high": close + 2.0,
        "low": close - 2.0,
        "close": close,
        "preclose": close - 0.5,
        "volume": 1_000_000,
        "amount": 1234.5,
        "adjustflag": 2,
        "tradestatus": 1,
        "turnover_rate": 0.8,
        "qfq_anchor_date": "20261218",
        **overrides,
    }


def _minute_row(code: str, date: str, suffix: str, close: float, **overrides):
    return {
        "stock_code": code,
        "trade_date": date,
        "bar_time": f"{date}{suffix}000",
        "open": close,
        "high": close + 1.0,
        "low": close - 1.0,
        "close": close,
        "volume": 250_000,
        "amount": 100.0,
        "daily_close": 10.0,
        "last_close": 20.0,
        **overrides,
    }


@pytest.fixture
def fake_db(monkeypatch):
    calls = []

    def install(handler):
        def query(sql, params):
            calls.append((sql, params))
            return handler(sql, params)

        monkeypatch.setattr(qstock_loader, "_query_all", query)
        monkeypatch.setenv("QSTOCK_PG_DSN", "postgresql://readonly@localhost/qstock_prod")
        return calls

    return install


@pytest.fixture
def no_fallback(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected official minute60 fallback call")

    monkeypatch.setattr(qstock_loader, "_fetch_minute60_fallback", forbidden)


def test_daily_loader_satisfies_contract_and_maps_codes(fake_db):
    rows = [
        _daily_row("600519", "20260105", 10.0, preclose=10.0),
        _daily_row("600519", "20260106", 11.0, preclose=10.0),
        _daily_row("000001", "20260105", 9.0, preclose=9.0, volume=500_000),
    ]

    def handler(sql, params):
        assert "stock_code = ANY(%s)" in sql, "must filter on native stock_code"
        assert params[1] == "20251121", "lookback must be YYYYMMDD text"
        return rows

    fake_db(handler)
    loader = DataLoader()
    result = loader.fetch(
        ["600519.SH", "000001.SZ"],
        "2026-01-05",
        "2026-01-06",
        interval="1D",
        fields=["pre_close", "turnover_rate", "amount"],
    )
    frame = result["600519.SH"]
    assert_loader_contract(frame, context="qstock daily")
    assert list(frame.index) == [pd.Timestamp("2026-01-05"), pd.Timestamp("2026-01-06")]
    assert frame.index.name == "trade_date"
    assert frame.index.tz is None
    assert frame["volume"].iloc[0] == 10_000.0  # shares ÷ 100
    assert frame.attrs["adjustment"] == "split_dividend"
    assert {"pre_close", "turnover_rate", "amount"} <= set(frame.columns)
    assert frame.attrs["amount_unit"] == "k_cny"
    assert frame["amount"].iloc[0] == 12345.0  # 万元 → 千元
    assert "000001.SZ" in result
    assert set(result) == {"600519.SH", "000001.SZ"}


def test_daily_rejects_raw_and_invalid_mapping(fake_db):
    fake_db(lambda sql, params: [])
    loader = DataLoader()
    with pytest.raises(ValueError):
        loader.fetch(["600519.SH"], "2026-01-05", "2026-01-06", adjustment="raw")
    result = loader.fetch(
        ["830799.BJ", "000001.SH", "BAD"], "2026-01-05", "2026-01-06"
    )
    assert result == {}
    assert loader.fetch_errors["830799.BJ"] == "outside_qfq_universe"
    assert to_vibe_code("920001") == "920001.BJ"
    assert to_vibe_code("000300") == "000300.SZ"


def test_daily_quality_gate_flags_continuity_and_adjustflag(fake_db):
    rows = [
        _daily_row("600519", "20260105", 10.0, preclose=10.0),
        _daily_row("600519", "20260106", 10.0, preclose=12.0),
    ]
    fake_db(lambda sql, params: rows)
    loader = DataLoader()
    assert loader.fetch(["600519.SH"], "2026-01-05", "2026-01-06") == {}
    assert loader.fetch_errors["600519.SH"] == "preclose_continuity_break"

    rows = [_daily_row("600519", "20260105", 10.0, preclose=10.0, adjustflag=3)]
    fake_db(lambda sql, params: rows)
    loader = DataLoader()
    assert loader.fetch(["600519.SH"], "2026-01-05", "2026-01-06") == {}
    assert loader.fetch_errors["600519.SH"] == "mixed_adjustflag_in_window"

    rows = [_daily_row("600519", "20260105", 10.0, preclose=10.0, adjustflag=0)]
    fake_db(lambda sql, params: rows)
    assert DataLoader().fetch(["600519.SH"], "2026-01-05", "2026-01-06") == {}


def test_daily_preclose_tolerance_passes_at_2bp_and_rejects_above(fake_db):
    rows = [
        _daily_row("600519", "20260105", 10.0, preclose=10.0),
        _daily_row("600519", "20260106", 10.0, preclose=10.0019),  # < 2bp
    ]
    fake_db(lambda sql, params: rows)
    assert DataLoader().fetch(["600519.SH"], "2026-01-05", "2026-01-06")

    rows = [
        _daily_row("600519", "20260105", 10.0, preclose=10.0),
        _daily_row("600519", "20260106", 10.0, preclose=10.0021),  # > 2bp
    ]
    fake_db(lambda sql, params: rows)
    loader = DataLoader()
    assert loader.fetch(["600519.SH"], "2026-01-05", "2026-01-06") == {}
    assert loader.fetch_errors["600519.SH"] == "preclose_continuity_break"


def test_daily_suspended_bar_gets_zero_volume(fake_db):
    rows = [
        _daily_row(
            "600519", "20260105", 10.0, preclose=10.0, volume=None, tradestatus=0
        )
    ]
    fake_db(lambda sql, params: rows)
    frame = DataLoader().fetch(["600519.SH"], "2026-01-05", "2026-01-06")["600519.SH"]
    assert frame["volume"].iloc[0] == 0.0


def test_index_fetch_uses_index_daily(fake_db):
    calls = fake_db(
        lambda sql, params: [
            {
                "index_code": "000300",
                "trade_date": "20260105",
                "open": 4000.0,
                "high": 4050.0,
                "low": 3980.0,
                "close": 4020.0,
                "volume": 1000,
            }
        ]
    )
    frame = DataLoader().fetch(["000300.SH"], "2026-01-05", "2026-01-06")["000300.SH"]
    assert "FROM public.index_daily" in calls[0][0]
    assert calls[0][1][0] == ["000300"]
    assert_loader_contract(frame, context="qstock index")
    assert frame.attrs["adjustment"] == "raw"
    assert frame["volume"].iloc[0] == 10.0  # index shares → declared lots


def test_filter_universe_reports_rejections(fake_db):
    fake_db(
        lambda sql, params: [
            _daily_row("600519", "20260105", 10.0, preclose=10.0)
        ]
    )
    accepted, rejected = filter_qstock_universe(
        ["600519.SH", "000001.SZ"], "2026-01-05", "2026-01-06"
    )
    assert accepted == ["600519.SH"]
    assert rejected["000001.SZ"] == "no_valid_rows"


def test_label_intraday_bars_accepts_microsecond_index():
    from backtest.loaders.base import label_intraday_bars

    index = pd.DatetimeIndex(
        pd.to_datetime(
            [
                "2026-01-05 10:30",
                "2026-01-05 11:30",
                "2026-01-05 14:00",
                "2026-01-05 15:00",
            ]
        )
    ).as_unit("us")
    frame = pd.DataFrame(
        {
            "open": [1.0] * 4,
            "high": [1.0] * 4,
            "low": [1.0] * 4,
            "close": [1.0] * 4,
            "volume": [1.0] * 4,
        },
        index=index,
    )
    frame.index.name = "trade_date"
    labelled = label_intraday_bars(
        frame, source="qstock", code="600519.SH", interval="1H"
    )
    assert [stamp.strftime("%H:%M") for stamp in labelled.index] == [
        "09:30",
        "10:30",
        "13:00",
        "14:00",
    ]
    assert str(labelled.index.tz) == "Asia/Shanghai"


def test_one_hour_db_complete_and_suspended_days_do_not_call_fallback(
    fake_db, no_fallback
):
    daily = [
        {"stock_code": "600519", "trade_date": "20260105", "close": 10.0, "preclose": 10.0, "volume": 1_000_000, "tradestatus": 1, "adjustflag": 2},
        {"stock_code": "600519", "trade_date": "20260106", "close": 10.0, "preclose": 10.0, "volume": 0, "tradestatus": 0, "adjustflag": 2},
    ]
    minute = [
        _minute_row("600519", "20260105", suffix, 20.0 + i, last_close=23.0)
        for i, suffix in enumerate(("103000", "113000", "140000", "150000"))
    ]
    fake_db(
        lambda sql, params: minute
        if "FROM public.stock_minute60_raw m" in sql
        else daily
    )
    frame = DataLoader().fetch(
        ["600519.SH"], "2026-01-05", "2026-01-06", interval="1H"
    )["600519.SH"]
    assert_loader_contract(frame, context="qstock 60m")
    assert str(frame.index.tz) == "Asia/Shanghai"
    assert [stamp.strftime("%H:%M") for stamp in frame.index] == [
        "09:30",
        "10:30",
        "13:00",
        "14:00",
    ]
    assert frame.attrs["timestamp_basis"] == "bar_open"
    assert frame.attrs["db_day_count"] == 1
    assert frame.attrs["fallback_day_count"] == 0
    assert frame.attrs["missing_1h_days"] == []
    assert frame["close"].iloc[0] == pytest.approx(20.0 * 10.0 / 23.0)


def test_one_hour_gap_fallback_uses_same_scale_and_bar_open_grid(
    fake_db, monkeypatch
):
    daily = [
        {"stock_code": "600519", "trade_date": "20260105", "close": 10.0, "preclose": 10.0, "volume": 1_000_000, "tradestatus": 1, "adjustflag": 2},
        {"stock_code": "600519", "trade_date": "20260106", "close": 10.0, "preclose": 10.0, "volume": 1_000_000, "tradestatus": 1, "adjustflag": 2},
    ]
    # Day 1 complete in DB; day 2 missing one bar -> fallback day 2 only.
    minute_day1 = []
    for i, suffix in enumerate(("103000", "113000", "140000", "150000")):
        row = _minute_row("600519", "20260105", suffix, 20.0 + i)
        row["open"] = row["high"] = row["low"] = row["close"] = 20.0 + i
        row["last_close"] = 23.0
        minute_day1.append(row)
    minute_day2 = []
    for i, suffix in enumerate(("103000", "113000", "140000")):
        minute_day2.append(_minute_row("600519", "20260106", suffix, 20.0 + i))

    def handler(sql, params):
        if "FROM public.stock_minute60_raw m" in sql:
            return minute_day1 + minute_day2
        return daily

    fake_db(handler)
    fallback_calls = []

    def fallback(code, start_date, end_date):
        fallback_calls.append((code, start_date, end_date))
        rows = [
            {"open": 20.0 + i, "high": 21.0 + i, "low": 19.0 + i, "close": 20.0 + i, "volume": 250_000}
            for i in range(4)
        ]
        index = pd.DatetimeIndex(
            pd.to_datetime(
                ["2026-01-06 10:30", "2026-01-06 11:30", "2026-01-06 14:00", "2026-01-06 15:00"]
            ),
            name="trade_date",
        )
        return pd.DataFrame(rows, index=index)

    monkeypatch.setattr(qstock_loader, "_fetch_minute60_fallback", fallback)
    frame = DataLoader().fetch(
        ["600519.SH"], "2026-01-05", "2026-01-06", interval="1H"
    )["600519.SH"]
    assert fallback_calls == [("600519.SH", "2026-01-06", "2026-01-06")]
    assert frame.attrs["db_day_count"] == 1
    assert frame.attrs["fallback_day_count"] == 1
    assert frame.attrs["missing_1h_days"] == []
    assert len(frame.index) == 8
    assert frame.index.is_monotonic_increasing and frame.index.is_unique
    assert [stamp.strftime("%H:%M") for stamp in frame.index[:4]] == [
        "09:30",
        "10:30",
        "13:00",
        "14:00",
    ]
    # Both DB and fallback use daily_close / raw_1500_close = 10 / 23.
    assert frame["close"].iloc[0] == pytest.approx(20.0 * 10.0 / 23.0)
    assert frame["close"].iloc[4] == pytest.approx(20.0 * 10.0 / 23.0)


def test_one_hour_volume_mismatch_is_treated_as_gap(fake_db, monkeypatch):
    daily = [
        {"stock_code": "600519", "trade_date": "20260105", "close": 10.0, "preclose": 10.0, "volume": 1_000_000, "tradestatus": 1, "adjustflag": 2},
    ]
    minute = [
        _minute_row("600519", "20260105", suffix, 20.0 + i, last_close=23.0, volume=250_000)
        for i, suffix in enumerate(("103000", "113000", "140000", "150000"))
    ]
    minute[0]["volume"] = 500_000  # sum 1.25M vs daily 1M, >0.1%
    fake_db(
        lambda sql, params: minute
        if "FROM public.stock_minute60_raw m" in sql
        else daily
    )
    calls = []

    def fallback(code, start_date, end_date):
        calls.append((code, start_date, end_date))
        return None

    monkeypatch.setattr(qstock_loader, "_fetch_minute60_fallback", fallback)
    loader = DataLoader()
    assert loader.fetch(["600519.SH"], "2026-01-05", "2026-01-05", interval="1H") == {}
    assert calls == [("600519.SH", "2026-01-05", "2026-01-05")]
    assert loader.fetch_errors["600519.SH"] == "minute60_missing"


def test_one_hour_strict_db_never_calls_fallback(fake_db, monkeypatch):
    daily = [
        {"stock_code": "600519", "trade_date": "20260105", "close": 10.0, "preclose": 10.0, "volume": 1_000_000, "tradestatus": 1, "adjustflag": 2},
    ]
    fake_db(lambda sql, params: daily if "m.bar_time" not in sql else [])
    monkeypatch.setenv("QSTOCK_MINUTE60_STRICT_DB", "true")

    def forbidden(*args, **kwargs):
        raise AssertionError("strict DB mode must not call fallback")

    monkeypatch.setattr(qstock_loader, "_fetch_minute60_fallback", forbidden)
    loader = DataLoader()
    assert loader.fetch(["600519.SH"], "2026-01-05", "2026-01-05", interval="1H") == {}
    assert loader.fetch_errors["600519.SH"] == "minute60_missing"


def test_one_hour_clips_window_and_records_attrs(fake_db, no_fallback):
    daily = [
        {"stock_code": "600519", "trade_date": "20260105", "close": 10.0, "preclose": 10.0, "volume": 1_000_000, "tradestatus": 1, "adjustflag": 2},
    ]
    minute = []
    for i, suffix in enumerate(("103000", "113000", "140000", "150000")):
        minute.append(_minute_row("600519", "20260105", suffix, 20.0 + i))
    fake_db(lambda sql, params: daily if "m.bar_time" not in sql else minute)
    frame = DataLoader().fetch(
        ["600519.SH"], "2025-12-01", "2026-01-05", interval="1H"
    )["600519.SH"]
    assert frame.attrs["clipped_start_date"] == "2025-12-01"
    assert frame.index[0] == pd.Timestamp("2026-01-05 09:30", tz="Asia/Shanghai")


def test_one_hour_rejects_bj_without_querying(fake_db, no_fallback):
    calls = fake_db(lambda sql, params: [])
    loader = DataLoader()
    assert loader.fetch(["920001.BJ"], "2026-01-05", "2026-01-06", interval="1H") == {}
    assert calls == []
    assert loader.fetch_errors["920001.BJ"] == "minute60_unsupported_symbol"


def test_registry_routing_and_calendars_declarations():
    from backtest.loader_health import EXCLUDED_PUBLIC_SOURCES
    from backtest.loaders import registry
    from src.data_gateway.calendars import intraday_source_clock, schedule

    registry._ensure_registered()
    assert "qstock" in registry.VALID_SOURCES
    assert registry.LOADER_REGISTRY["qstock"] is DataLoader
    assert registry.is_no_network_fallback_source("qstock")
    assert registry.FALLBACK_CHAINS["a_share"].index("qstock") < registry.FALLBACK_CHAINS["a_share"].index("local")
    assert registry.PRICE_CALIBER_BY_SOURCE["qstock"] == "split_dividend"
    assert "qstock" in EXCLUDED_PUBLIC_SOURCES
    assert intraday_source_clock("qstock")["timestamp_basis"] == "bar_end"
    assert schedule("a_share", "2026-01-05", "2026-01-05")[0] == "XSHG"


def test_history_router_inventory_exposes_only_declared_qstock_intervals():
    from src.data_gateway.history_router import inventory

    rows = {row["source"]: row for row in inventory()}
    assert rows["qstock"]["intervals"] == ["1D", "1H"]


def test_calendar_schedule_handles_2026_end_without_truncating():
    from src.data_gateway.calendars import schedule

    assert schedule("a_share", "2026-12-01", "2026-12-30")[0] == "XSHG"
    with pytest.raises(ValueError):
        schedule("a_share", "2026-12-28", "2027-01-05")


def test_one_hour_gate_uses_lookback_previous_close(monkeypatch, no_fallback):
    calls = []
    daily = [
        {
            "stock_code": "600519",
            "trade_date": "20251231",
            "close": 10.0,
            "preclose": 10.0,
            "volume": 1_000_000,
            "tradestatus": 1,
            "adjustflag": 2,
        },
        {
            "stock_code": "600519",
            "trade_date": "20260105",
            "close": 10.0,
            "preclose": 12.0,
            "volume": 1_000_000,
            "tradestatus": 1,
            "adjustflag": 2,
        },
    ]

    def query(sql, params):
        calls.append((sql, params))
        return daily if "m.bar_time" not in sql else []

    monkeypatch.setattr(qstock_loader, "_query_all", query)
    monkeypatch.setenv("QSTOCK_PG_DSN", "postgresql://readonly@localhost/qstock_prod")
    loader = DataLoader()
    assert loader.fetch(["600519.SH"], "2026-01-01", "2026-01-06", interval="1H") == {}
    assert loader.fetch_errors["600519.SH"] == "preclose_continuity_break"
    daily_calls = [params for sql, params in calls if "m.bar_time" not in sql]
    assert daily_calls and daily_calls[0][1] == "20251117"


def test_history_router_allows_a_share_suspended_session_as_unverified():
    from src.data_gateway.history_router import _normalize

    rows = [
        {
            "trade_date": "2026-01-05",
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0,
            "volume": 100.0,
        }
    ]
    out, meta = _normalize(
        rows,
        "600519.SH",
        "2026-01-05",
        "2026-01-06",
        "1D",
        {"source": "qstock"},
        "a_share",
    )
    assert len(out) == 1
    assert meta["coverage_verified"] is False
    assert meta["coverage"] == "exchange_calendar_partial"


def test_history_router_weekly_bar_stamped_before_suspended_final_session():
    from src.data_gateway.history_router import _normalize

    rows = [
        {
            "trade_date": "2026-01-08",
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0,
            "volume": 100.0,
        }
    ]
    out, meta = _normalize(
        rows,
        "600519.SH",
        "2026-01-05",
        "2026-01-09",
        "1W",
        {"source": "qstock"},
        "a_share",
    )
    assert len(out) == 1
    assert meta["coverage"] == "exchange_calendar_partial"
    assert meta["coverage_verified"] is False


def test_one_hour_clipped_start_reaches_provenance_and_normalize(
    fake_db, no_fallback
):
    from src.data_gateway.history_router import _normalize, plan
    from src.market_data import fetch_market_data

    daily = [
        {
            "stock_code": "600519",
            "trade_date": "20260105",
            "close": 10.0,
            "preclose": 10.0,
            "volume": 1_000_000,
            "tradestatus": 1,
            "adjustflag": 2,
        }
    ]
    minute = [
        _minute_row("600519", "20260105", suffix, 20.0 + i, last_close=23.0)
        for i, suffix in enumerate(("103000", "113000", "140000", "150000"))
    ]
    fake_db(
        lambda sql, params: minute
        if "FROM public.stock_minute60_raw m" in sql
        else daily
    )
    payload = fetch_market_data(
        codes=["600519.SH"],
        start_date="2025-12-01",
        end_date="2026-01-06",
        source="qstock",
        interval="1H",
        loader_resolver=lambda _name: DataLoader,
        fallback_chain_provider=lambda _name: ["qstock"],
        include_provenance=True,
    )
    provenance = payload["_provenance"]["600519.SH"]
    assert provenance["clipped_start_date"] == "2025-12-01"
    assert provenance["effective_start_date"] == "2026-01-01"
    out, meta = _normalize(
        payload["600519.SH"],
        "600519.SH",
        "2025-12-01",
        "2026-01-06",
        "1H",
        provenance,
        "a_share",
    )
    assert len(out) == 4
    assert meta["coverage"] == "exchange_calendar_partial"
    with pytest.raises(ValueError, match="2026-01-01"):
        plan(["600519.SH"], "2025-12-01", "2026-01-06", "1H", "qstock")


def test_history_router_allows_a_share_1h_closure_at_window_edge():
    from src.data_gateway.history_router import _normalize

    rows = [
        {
            "trade_date": "2026-10-08T09:30:00+08:00",
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0,
            "volume": 100.0,
        }
    ]
    out, meta = _normalize(
        rows,
        "600519.SH",
        "2026-10-01",
        "2026-10-09",
        "1H",
        {
            "source": "qstock",
            "timezone": "Asia/Shanghai",
            "timestamp_basis": "bar_open",
        },
        "a_share",
    )
    assert len(out) == 1
    assert meta["coverage"] == "exchange_calendar_partial"


def test_one_hour_strict_gap_reaches_provenance(fake_db, monkeypatch):
    from src.market_data import fetch_market_data

    daily = [
        {"stock_code": "600519", "trade_date": "20260105", "close": 10.0, "preclose": 10.0, "volume": 1_000_000, "tradestatus": 1, "adjustflag": 2},
        {"stock_code": "600519", "trade_date": "20260106", "close": 10.0, "preclose": 10.0, "volume": 1_000_000, "tradestatus": 1, "adjustflag": 2},
    ]
    minute = [
        _minute_row("600519", "20260105", suffix, 20.0 + i, last_close=23.0)
        for i, suffix in enumerate(("103000", "113000", "140000", "150000"))
    ]
    fake_db(
        lambda sql, params: minute
        if "FROM public.stock_minute60_raw m" in sql
        else daily
    )
    monkeypatch.setenv("QSTOCK_MINUTE60_STRICT_DB", "true")

    def forbidden(*args, **kwargs):
        raise AssertionError("strict DB mode must not call fallback")

    monkeypatch.setattr(qstock_loader, "_fetch_minute60_fallback", forbidden)
    payload = fetch_market_data(
        codes=["600519.SH"],
        start_date="2026-01-05",
        end_date="2026-01-06",
        source="qstock",
        interval="1H",
        loader_resolver=lambda _name: DataLoader,
        fallback_chain_provider=lambda _name: ["qstock"],
        include_provenance=True,
    )
    provenance = payload["_provenance"]["600519.SH"]
    assert provenance["missing_1h_days"] == ["20260106"]
    assert provenance["db_day_count"] == 1
    assert provenance["fallback_day_count"] == 0
    assert provenance["non_traded_exempt_day_count"] == 0


def test_history_router_non_qstock_truncated_tail_still_raises():
    from src.data_gateway.history_router import _normalize

    rows = [
        {
            "trade_date": "2026-01-05",
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.0,
            "volume": 100.0,
        }
    ]
    with pytest.raises(ValueError, match="truncated boundary"):
        _normalize(
            rows,
            "600519.SH",
            "2020-01-01",
            "2026-01-05",
            "1D",
            {"source": "tencent"},
            "a_share",
        )


def test_baostock_segments_share_one_login_and_record_budget(monkeypatch, tmp_path):
    import sys
    import types

    class Result:
        error_code = "0"

        def __init__(self, date: str):
            self._rows = [
                [date, f"{date.replace('-', '')}{suffix}00000", "sh.600519", "20", "21", "19", "20", "500000", "1000"]
                for suffix in ("103000", "113000", "140000", "150000")
            ]
            self._index = -1

        def next(self):
            self._index += 1
            return self._index < len(self._rows)

        def get_row_data(self):
            return self._rows[self._index]

    calls = {"login": 0, "logout": 0, "query": 0}

    class Login:
        error_code = "0"

    fake = types.ModuleType("baostock")
    fake.login = lambda: calls.__setitem__("login", calls["login"] + 1) or Login()
    fake.logout = lambda: calls.__setitem__("logout", calls["logout"] + 1) or Login()

    def query(bs_code, fields, *, start_date, end_date, frequency, adjustflag):
        calls["query"] += 1
        assert frequency == "60" and adjustflag == "3"
        return Result(start_date)

    fake.query_history_k_data_plus = query
    monkeypatch.setitem(sys.modules, "baostock", fake)
    monkeypatch.setenv("QSTOCK_BAOSTOCK_LOCK_DIR", str(tmp_path))
    result = qstock_loader._fetch_minute60_fallback_segments(
        "600519.SH",
        [("2026-01-05", "2026-01-05"), ("2026-01-07", "2026-01-07")],
    )
    assert len(result) == 2
    assert all(frame is not None and len(frame) == 4 for frame in result.values())
    assert calls == {"login": 1, "logout": 1, "query": 2}
    budget = json.loads((tmp_path / "baostock-budget.json").read_text())
    assert budget["login"] == 1
    assert budget["query"] == 2
    assert budget["logout"] == 1
    assert budget["total"] == 4


def test_baostock_fallback_skips_exhausted_shared_budget(monkeypatch, tmp_path):
    import sys
    import types

    class Login:
        error_code = "0"

    fake = types.ModuleType("baostock")
    fake.login = lambda: _raise_assert()
    fake.logout = lambda: Login()
    monkeypatch.setitem(sys.modules, "baostock", fake)
    monkeypatch.setenv("QSTOCK_BAOSTOCK_LOCK_DIR", str(tmp_path))
    budget = {
        "date": qstock_loader._baostock_budget_today(),
        "login": 0,
        "logout": 0,
        "query": 49_999,
        "page": 0,
        "total": 49_999,
    }
    (tmp_path / "baostock-budget.json").write_text(json.dumps(budget))
    result = qstock_loader._fetch_minute60_fallback_segments(
        "600519.SH", [("2026-01-05", "2026-01-05")]
    )
    assert result == {("2026-01-05", "2026-01-05"): None}


def test_baostock_fallback_reserves_full_multi_segment_budget(
    monkeypatch, tmp_path
):
    import sys
    import types

    class Login:
        error_code = "0"

    def fail_login():
        raise AssertionError("near-cap multi-segment session must skip login")

    fake = types.ModuleType("baostock")
    fake.login = fail_login
    fake.logout = lambda: Login()
    monkeypatch.setitem(sys.modules, "baostock", fake)
    monkeypatch.setenv("QSTOCK_BAOSTOCK_LOCK_DIR", str(tmp_path))
    budget = {
        "date": qstock_loader._baostock_budget_today(),
        "login": 0,
        "logout": 0,
        "query": 49_996,
        "page": 0,
        "total": 49_996,
    }
    (tmp_path / "baostock-budget.json").write_text(json.dumps(budget))
    segments = [
        ("2026-01-05", "2026-01-05"),
        ("2026-01-07", "2026-01-07"),
        ("2026-01-09", "2026-01-09"),
    ]
    result = qstock_loader._fetch_minute60_fallback_segments("600519.SH", segments)
    assert result == {segment: None for segment in segments}


def _raise_assert():
    raise AssertionError("budget exhausted must skip login")


def test_baostock_60m_parser_keeps_standard_suffixes_and_drops_bad_rows():
    rows = [
        ["2026-01-06", "20260106103000000", "sh.600519", "20", "21", "19", "20", "500000", "1000"],
        ["2026-01-06", "20260106113000000", "sh.600519", "20", "21", "19", "20", "500000", "1000"],
        ["2026-01-06", "20260106140000000", "sh.600519", "20", "21", "19", "20", "500000", "1000"],
        ["2026-01-06", "20260106150000000", "sh.600519", "20", "21", "19", "20", "500000", "1000"],
        ["2026-01-06", "20260106120000000", "sh.600519", "20", "21", "19", "20", "500000", "1000"],
        ["2026-01-06", "broken"],
    ]
    frame = qstock_loader._parse_baostock_60m_rows(rows)
    assert [stamp.strftime("%H:%M") for stamp in frame.index] == [
        "10:30",
        "11:30",
        "14:00",
        "15:00",
    ]
    assert len(frame) == 4


def test_official_fallback_skips_when_baostock_lease_is_held(monkeypatch, tmp_path):
    monkeypatch.setenv("QSTOCK_BAOSTOCK_LOCK_DIR", str(tmp_path))
    (tmp_path / "baostock.lock").write_text("busy")
    assert (
        qstock_loader._official_minute60_raw(
            "600519.SH", "2026-01-06", "2026-01-06"
        )
        is None
    )


def test_default_gateway_request_does_not_sample_long_qstock_history(fake_db):
    from src.market_data import fetch_market_data

    dates = pd.bdate_range("2024-01-02", periods=500)
    rows = [
        _daily_row(
            "600519",
            stamp.strftime("%Y%m%d"),
            10.0 + index * 0.01,
            preclose=10.0 + max(index - 1, 0) * 0.01,
        )
        for index, stamp in enumerate(dates)
    ]
    fake_db(lambda sql, params: rows)
    payload = fetch_market_data(
        codes=["600519.SH"],
        start_date=str(dates[0].date()),
        end_date=str(dates[-1].date()),
        source="qstock",
        loader_resolver=lambda _name: DataLoader,
        fallback_chain_provider=lambda _name: ["qstock"],
    )
    assert not isinstance(payload["600519.SH"], dict)
    assert len(payload["600519.SH"]) == 500
