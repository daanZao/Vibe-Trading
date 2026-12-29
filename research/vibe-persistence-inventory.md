# Vibe-Trading 正式持久化层盘点：股票行情与基本信息的结构与维度

- 调研日期: 2026-12-29
- 基线 commit: `qmain` @ `5e3d68f7`
- 关联 issue: [#2](https://github.com/daanZao/Vibe-Trading/issues/2)（map [#1](https://github.com/daanZao/Vibe-Trading/issues/1)）
- 范围: 正式持久化层 `agent/src/data_gateway`、`agent/src/data_gateway/history_store.py` 及其读写入口；`agent/backtest/loaders` 仅作为相邻缓存/装载器边界记录；`agent/src/br_data` 作为仓库内另一个正式 SQLite 存储单独标注（不在本图接入范围）。
- 方法: 以源码、SQLite DDL、JSON 配置和 README 为一手来源；仅调研，未修改生产代码。

## 1. 结论摘要

1. **正式持久化层只有一个面向行情的持久化存储**：`HistoryStore`，落盘为 `<history_dir>/catalog.sqlite` 元数据目录 + `<history_dir>/<job_id>/<chunk_idx>.jsonl.gz` gzip JSONL 分块（`agent/src/data_gateway/history_store.py:27-45`, `:211-216`）。它只保存**行情 bar 行**，不保存证券主数据、交易日历表、公司行为、财务/估值/行业分类（`agent/src/data_gateway/catalog.py:4-54` 的 capabilities 仅暴露 `historical_bars` 与 `history_datasets`）。
2. **历史数据目录不能位于任何 git  checkout 内**，默认 `~/.vibe-trading/datasets/history`，可用 `VIBE_GATEWAY_HISTORY_DIR` 覆盖（`agent/src/data_gateway/history_store.py:34-40`, `:816-828`）。
3. **行级 schema 是松散的 JSON 对象**：行情行包含 `symbol`、`time` 及源返回的 OHLCV/amount 等列；规范化只强制/校验 `trade_date`、OHLC 合理性和时间有序性，**不定义统一列集合**（`agent/src/data_gateway/history_router.py:227-307`）。
4. **存在明确的维度元数据**（provenance/meta）：source、interval、coverage/coverage_verified、calendar/calendar_version、timezone、timestamp_basis、adjustment、quote_currency、volume_unit、observed_start/observed_end、excluded_source_points、route_attempts 等（`agent/src/data_gateway/history_router.py:200-225`, `:227-307`, `:310-406`; `agent/src/data_gateway/history_store.py:715-790`）。
5. **五类数据域中，正式持久化层仅覆盖“行情”**；交易日历是以本地静态规则 JSON + `exchange_calendars` 包实现的“按需计算/校验”，不是可查询的持久化日历表（`agent/src/data_gateway/calendars.py:1-109`; `agent/src/data_gateway/calendars.json:1-129`）。证券主数据、公司行为、财务/估值/行业分类**无正式持久化**，仅以 loader 在线拉取/内存或可选 parquet 装载器缓存的形式存在。
6. **独立于 gateway 的仓库内另一个正式行情存储**是巴西数据 SQLite `~/.vibe-trading/br-data/br_data.db`（`agent/src/br_data/store.py:12-120`），含 B3 日行情、CVM 公司/基金/报表等表；它不属于 `data_gateway` 契约，但说明仓库中已有“源专属 SQLite 持久化”先例。

## 2. 正式持久化层的存储介质、目录与 schema

### 2.1 HistoryStore（唯一正式的通用行情持久化）

文件: `agent/src/data_gateway/history_store.py`

- 构造参数: `HistoryStore(directory: Path, *, quota_bytes=256 * 1024**2, retention_days=30, fetcher=None)`（`:34`）。
- 目录约束: 若目录位于任何 git checkout 内则报错 `History data must be outside all git checkouts`；创建目录权限 0o700（`:34-40`）。
- 目录布局:
  - 元数据 DB: `directory / "catalog.sqlite"`（`:41`）。
  - 分块: `directory / <job_id> / <idx>.jsonl.gz`（写入时先写 `.tmp` 后 `os.replace` 原子替换；`_path` `:211-216`）。
  - 跨进程锁: `.lock` 与 `lease-<slot>.lock`（`:138-205`）。
- SQLite 表（`:52-76`）:
  - `settings(id INTEGER PRIMARY KEY CHECK(id=1), quota INTEGER, retention INTEGER)` — 单行，默认 256MiB / 30 天；校验范围 quota 4MiB–10GiB (`:323`)、retention 1–365 天 (`:325`)，见 `settings()` `:306-339`。
  - `jobs(id TEXT PRIMARY KEY, spec TEXT, state TEXT, created REAL, accessed REAL, pinned INTEGER DEFAULT 0, cancel INTEGER DEFAULT 0, reserved INTEGER DEFAULT 0, error TEXT)`，并 `ALTER TABLE` 追加 `owner INTEGER`、`lease_slot INTEGER`、`auto_resume INTEGER DEFAULT 0`、`retry_at REAL DEFAULT 0`、`retry_count INTEGER DEFAULT 0`；唯一索引 `jobs_lease_slot ON jobs(lease_slot)`，slot 0..63 按 job id 前 8 位十六进制 hash 分配（`:56-75`）。
  - `chunks(job TEXT, idx INTEGER, symbol TEXT, start TEXT, end TEXT, state TEXT DEFAULT 'pending', rows INTEGER DEFAULT 0, bytes INTEGER DEFAULT 0, digest TEXT, meta TEXT, error TEXT, PRIMARY KEY(job,idx))`（`:55`）。`meta` 是 JSON（含 provenance/coverage/coverage_verified 等，由 `run` 写入）。
- `spec` 结构: `HistoryStore.plan` 委托 `history_router.plan`，其 `spec = {codes, start_date, end_date, interval, source}`（`agent/src/data_gateway/history_store.py:341-345`; `agent/src/data_gateway/history_router.py:114-198`）。`jobs.spec` 存 JSON 文本。
- 分块文件格式: 每行一个 JSON 对象，`json.dumps(row, allow_nan=False, separators=(",", ":"))`；gzip JSONL；读取时校验 SHA256 digest 并流式解压（`run`/`read`，`:521-710`, `:715-785`；分块/行限制见 §2.2）。
- SQLite 运行特性: 事务 `BEGIN IMMEDIATE`（`:109-124`）；`snapshot()` 以只读 `file:catalog.sqlite?mode=ro` 打开（`:126-136`）；新库设置 `PRAGMA auto_vacuum=FULL`；清理线程每 30 秒运行（`:274-285`）。
- 状态机: `jobs.state` 可见 `paused`/`queued`/`running`/`waiting`/`failed`/`complete`/`downloaded`（`:367-433`, `:474-514`）；中断恢复由 `_recover_interrupted`（`:81-107`）处理，`auto_resume=1` 且未取消时置 `failed` + `retry_at`，否则 `paused` 并记录 `Interrupted; resume verified chunks`。
- 生命周期/保留:
  - `_prune` 按 retention（`accessed` 截止时间 `:240-267`）与 quota 驱逐未 pin 且非运行中的 job；quota 不足抛 `HistoryCapacityError("History storage quota exhausted; increase quota or unpin/delete datasets")`（`:23-25`, `:240-267`）。
  - `pin`/`delete`/`prune`/`cancel` API（`:269-273`, `:492-514`）。
  - 后台重试退避基数 30s、上限 300s（`HISTORY_RETRY_BASE` / `HISTORY_RETRY_MAX`，`:49-51`；README 说明 `:289-291`）。
- 写入/读取入口:
  - Python: `HistoryStore.plan/create/start/status/run/read/cancel/pin/delete/prune/settings`（`:306-785`）；单例 `get_history_store()` 与启动恢复 `start_history_recovery()`（`:830-847`）。
  - CLI: `python -m src.data_gateway` 的 `history` 子命令（`plan/create/run/status/rows/cancel/delete/pin/unpin/storage/prune`，`agent/src/data_gateway/__main__.py:8-175`）。
  - HTTP: `/data/history/{storage,prune,plan,jobs}`，以及 job 详情、`resume`/`cancel`/`pin`/`rows`（`agent/src/data_gateway/history_api.py:23-80`）；host lifespan 启动恢复/关闭（`agent/src/data_gateway/api.py:41-60`）。
  - Agent tool: `history_data`（`agent/src/tools/history_data_tool.py:52-189`；`read(job, offset, 25)` 上限 25 行/页，`:152`）。
  - 数据读取上限: `read(job, offset=0, limit=1000)`，HTTP rows 1..1000（`agent/src/data_gateway/history_store.py:715`; `agent/src/data_gateway/history_api.py:73-80`）。

### 2.2 写入配额、分块与校验限制

- 每 chunk 压缩上限 2 MiB（`chunk_limit = 2*1024**2`, `history_store.py:45`；`_LimitedWriter` `:797-813`）；单行 JSON 上限 4096 字节、`meta` 上限 16384 字节、每 chunk 最多 10000 行（`history_router.py:227-307` 与 `history_store.py:521-710` 的常量/校验；README `agent/src/data_gateway/README.md:371-375`）。
- 单 job 最多 4096 个 chunk、最多 100 个 symbol（`history_router.py:114-198`；README `:363-365`）；store 同时最多 32 个 job、内存中最多 4 个 future（`history_store.py` 与 README `:363-365`）。
- 每 chunk 预留空间 2 MiB，写入前检查磁盘剩余需大于所需 + 16 MiB（`_prune`/`run`，`history_store.py:240-267`, `:521-710`；README `:377-385`）。
- chunk 成功后计算 `digest = file_sha256(path)`（SHA256）并写 `chunks.digest`；`read` 每次校验（`history_store.py:521-710`, `:715-785`）。
- 归一化行校验（`history_router.py:227-307`）:
  - 行必须非空且 ≤10000；每行必须有 `trade_date`；解析为 ISO datetime；
  - OHLC 必须为有限非布尔数值且满足 `low <= min(open,close)`、`high >= max(open,close)`、`low <= high`；
  - 输出行去掉 `trade_date`，加入 `symbol` 与 `time`（保留源原始日期/时间字符串）；
  - 拒绝重复/乱序时间戳；subdaily 检查最小间隔 `[step, 1.5*step]` 分钟；
  - crypto 要求连续完整网格；非 crypto 边界截断容忍 7 天（周/月 35 天），否则 `Source returned a truncated boundary; requested history is missing`。

### 2.3 Gateway 读取缓存（非正式历史持久化）

- 文件: `agent/src/data_gateway/cache.py`；目录默认 `~/.vibe-trading/cache/gateway`（`agent/src/data_gateway/config.py:21`），可由配置覆盖，必须在 repo 外。
- 结构: 内存 OrderedDict + 磁盘 `<cache_dir>/**/*.json`；条目 `{stored_at, payload}`；跨进程 `flock` 锁 `.lock`；按 `memory_bytes`(8MiB)/`disk_bytes`(64MiB)/`entry_bytes`(2MiB)/`entries`(256) 裁剪，过期 `stale_ttl` 900s、空闲 `memory_idle` 120s（`cache.py:14-155`; `config.py:21-36`）。
- 缓存对象: `reads.read()` 只缓存“完整、可用”的公共 JSON 快照；cache key 包含操作、参数、路由策略和 env 配置 hash；不完整/错误/`complete is False`/`_unresolved` 不写入（`agent/src/data_gateway/reads.py:25-173`）。
- 这不是行情历史库：它是 TTL 快照缓存，不保存历史分块、无 symbol/date 维度主键、无保留策略。

### 2.4 Loader parquet 缓存（可选、非正式）

- 文件: `agent/backtest/loaders/base.py:750-1228`；由 `VIBE_TRADING_DATA_CACHE=True` 显式开启（默认关闭），根目录默认 `~/.vibe-trading/cache/loaders`（`:755-756`, `:786-800`）。
- 结构: `<root>/<source>/<sha256>.parquet` + 同名 `.parquet.json` sidecar；key 为 `{version,source,symbol,timeframe,start_date,end_date,fields}` 的 sha256（`_LOADER_CACHE_VERSION = 13`, `:779`; `make_loader_cache_key` `:819`; `loader_cache_path` `:841`）；只缓存结束日期早于今天的最终区间（`loader_cache_range_is_final` `:863`）；读取/写入经 duckdb `read_parquet`/`COPY (FORMAT PARQUET)`（`:1035-1197`）。
- 承载的数据集: bars（含 raw 独立字段）、SEC fundamentals（`source="sec_fundamentals"`）、valuation、industry 等 loader 结果只要经过 `cached_loader_fetch` 均可缓存（`fundamentals_loader.py:645-654`；`base.py:938-980`）。但它是**键值 parquet 装载器缓存**，不是按 symbol/date 可查询的 catalog 持久层；默认关闭、可随时失效、无保留/配额契约。

## 3. 字段级清单：行情行与 provenance/meta

### 3.1 bar 行的规范化字段

由 `history_router._normalize`（`history_router.py:227-307`）与 BaoStock 适配器（`history_source.py:1-151`）确认：

| 字段 | 类型/说明 | 来源/位置 |
|---|---|---|
| `symbol` | 规范化代码字符串（如 `600000.SH`） | 规范化时加入，`history_router.py:227-307` |
| `time` | 源原始 `trade_date` 字符串（日线为日期；分钟线含时间） | 规范化时加入，`history_router.py:227-307` |
| `open`, `high`, `low`, `close` | 有限数值，经 OHLC 一致性校验 | 规范化校验，`history_router.py:227-307` |
| `volume` | 源单位成交数量 | 源行字段；单位见包级 provenance `volume_unit` |
| `amount` | 仅部分源/周期提供（如 BaoStock 分钟行包含 `amount`；日线未存 amount） | `history_source.py:1-151` |
| 其他源列 | 原样保留（规范化只移除 `trade_date`；如 status/flag 等由源返回的列会保留） | `history_router.py:227-307` |

注意：行级没有统一的列集合声明；`bar_artifact._BAR_FIELDS` 的导出列是 `trade_date, open, high, low, close, volume`（见 §3.3）。

### 3.2 provenance / meta 字段（按 chunk 归档，读取时按 symbol/chunk 聚合）

`history_router.fetch_chunk` 产生的 `meta`（存入 `chunks.meta`，`history_store.py:521-710`；读取时组装 provenance，`:715-790`）：

| 字段 | 含义/取值 | 来源 |
|---|---|---|
| `source` | 实际提供数据的源（如 baostock/yahoo/tushare/...）；空区间为 `None` | `history_router.py:310-406` |
| `requested_source` | 用户请求的源（`auto` 或显式源） | 同上 |
| `interval` | `1m/5m/15m/30m/1H/4H/1D/1W/1M` | `history_router.py:13-16` |
| `adjustment` | 源声明的复权口径；兼容性按 chunk 强制一致（不混合） | `history_router.py:200-225`; `catalog.py:32` |
| `quote_currency` | 计价币种（如 CNY、BRL 等；由 loader/市场契约声明） | `market_data.py`; `base.py` 货币契约 |
| `volume_unit` | `shares` / `lots` 等；跨 chunk 不一致则拒绝 | `base.py:1251-1288`; `history_router.py:200-225` |
| `timezone` | 源/交易所时区，如 `Asia/Shanghai`、`UTC`；未知为 `source_timezone_unverified` | `history_router.py:227-307`; `calendars.py:24-63` |
| `timestamp_basis` | `bar_open` / `bar_end` / `session_date` / `source_timestamp`；分钟线必须已知时区且为 `bar_open` 才可验证 | `history_router.py:227-307`; `calendars.py:112-202`; `calendars.json:57-128` |
| `bar_offset_seconds` | crypto 网格相位偏移 | `history_router.py:200-225`, `:227-307` |
| `coverage` | `source_rows_only_calendar_unverified`、`continuous_market_grid`、`exchange_calendar_grid`、`exchange_closed_interval`、`source_timestamp_semantics_unverified` 等 | `history_router.py:227-307`, `:310-406` |
| `coverage_verified` | bool；仅日历/状态/完整网格验证通过时为 true（BaoStock A 股特殊口径见下） | `history_router.py:310-406`; `history_store.py:712-714` |
| `calendar`, `calendar_version` | exchange_calendars 日历名与包版本 | `calendars.py:87-145` |
| `exchange_timezone` | 日历交换时区 | 同上 |
| `sessions` | 预期交易日/会话数；闭市区间为空区间时 `0` | `calendars.py:112-202`; `history_router.py:319-337` |
| `expected_rows` | 日历网格预期行数 | `calendars.py:195-200` |
| `excluded_source_points` | 被排除的源点（Yahoo 收盘零量平 OHLC 点，附 `time, reason`） | `calendars.py:112-202`; `calendars.json:22` |
| `observed_start`, `observed_end` | 实际观测到的起止 | `history_router.py:227-307` |
| `suspended_sessions` | BaoStock 日线状态验证时记录停牌会话 | `history_source.py:1-151` |
| `route_attempts` | 按源记录失败 `{source,status,reason}`（最多保留部分） | `history_router.py:310-406`, `:23-31` |

BaoStock A 股分钟专用 meta（`agent/src/data_gateway/history_source.py:1-151`）:
`source="baostock"`, `adjustment="raw"`, `quote_currency="CNY"`, `volume_unit="shares"`, `timezone="Asia/Shanghai"`, `timestamp_basis="bar_open"`, `coverage="calendar_daily_status_and_exact_intraday_grid"`, `coverage_verified=true`（条件见 `_coverage_verified` 回退匹配 `calendar_daily_status_and_exact_intraday_grid`, `history_store.py:712-714`），并提供 `sessions`/`suspended_sessions`。其日线校验在用 `query_history_k_data_plus` 读取 `date,code,open,high,low,close,volume,tradestatus`（不存 amount），分钟线字段含 `amount`；输出行 `{symbol,time,open,high,low,close,volume,amount}`。

### 3.3 读接口返回形状与导出

- `HistoryStore.read` 返回: `{job, interval, provenance, coverage_verified, coverage_warning, offset, rows, total_rows, next_offset, sampled: False}`（`history_store.py:715-790`）。`provenance` 为 per-symbol/per-chunk 对象，聚合上述 meta 键。`coverage_verified` 仅当 job state == `complete` 时为 true；否则 `coverage_warning="Acquired source rows; exchange-calendar completeness is unverified"`。
- `capabilities()` 报告的 `history_datasets`（`agent/src/data_gateway/catalog.py:27-40`）:
  - `source: "auto"`，`markets` 来自 `FALLBACK_CHAINS`，
  - `sources` 来自 `history_router.inventory()`，
  - `intervals` 为 `INTERVALS`，
  - `adjustment: "source-declared; incompatible chunks are never mixed"`，
  - `coverage: "complete only with coverage verification; otherwise downloaded with explicit warning"`，
  - `storage_settings: "/data/history/storage"`，`job_api: "/data/history/jobs"`，`resumable: true`，`sampled: false`。
- `bar_artifact.export_bars_csv`（`agent/src/data_gateway/bar_artifact.py:13-98`）: 导出不可变任务 CSV `<folder>/bars.csv`，列为 `symbol, trade_date, open, high, low, close, volume, quote_currency, source, adjustment, volume_unit, timezone, timestamp_basis, sampled`；basis `returned_rows_only; no_rounding_or_currency_conversion; null_fields_are_empty`。仅导出“返回行”，不是持久行情库。

## 4. 维度矩阵（跨五类域的通用数据结构视角）

| 维度 | 正式持久化层（history_store）中的表示 | 证据 |
|---|---|---|
| market / exchange | 不在行内字段；由 `symbol` 后缀解析（`market_for`），并在 `routes` / `provenance` 中有 `market`/候选源；交易所时区由市场映射 | `history_router.py:70-112`; `calendars.py:24-63` |
| symbol / code | `chunks.symbol` + 行内 `symbol`；job spec `codes`（1..100） | `history_store.py:55`; `history_router.py:114-198` |
| date / time | chunk `start`/`end`；行内 `time`（源原始日期/时间字符串）；无独立 `date`/`timestamp` 规范化列 | `history_store.py:55`; `history_router.py:227-307` |
| interval | job spec `interval` + `provenance.interval`；chunk 按 interval 不做混合 | `history_router.py:13-16`, `:114-198` |
| adjustment (raw/qfq) | 只有源声明口径 `provenance.adjustment`；chunk 间强制兼容；正式层无 qfq 计算/因子表 | `history_router.py:200-225`; `catalog.py:32`; `cn_adjust.py:1-77`（仅 loader 侧） |
| OHLCV | 行内 `open/high/low/close/volume`（校验 OHLC 一致性） | `history_router.py:227-307` |
| amount / turnover | 仅源返回时保留（如 BaoStock 分钟 `amount`）；无统一 `turnover` 列；`amount` 不在 `bar_artifact` 导出列 | `history_source.py:1-151`; `bar_artifact.py:13-18` |
| source / provenance | chunk `meta` 中的 `source, requested_source, route_attempts, ...`；读取时按 symbol/chunk 聚合 | `history_router.py:310-406`; `history_store.py:715-790` |
| coverage | job state（`complete` vs `downloaded`）+ `coverage`/`coverage_verified`/`coverage_warning` | `history_store.py:712-790`; `catalog.py:33` |
| units / currency | `quote_currency`, `volume_unit`, `bar_offset_seconds`(crypto) 在 provenance；`volume_unit` 由 loader 市场契约提供，未知为 null | `history_router.py:200-225`; `base.py:1251-1288` |
| PIT（时点语义） | 行情层无 PIT/修订版本字段（bar 为最终 OHLCV）；仅有 `timestamp_basis`/timezone/coverage 表示时间语义；PIT 概念只出现在 `vintages.py` 的宏观 replay payload（不持久化）和 loader 的 fundamentals/valuation/industry | `history_router.py:227-307`; `vintages.py:1-74`; `fundamentals_loader.py:1-16`; `tushare_fundamentals.py:153-187`; `industry_loader.py:1-38` |
| 保留/配额 | `settings.quota`(4MiB–10GiB) / `settings.retention`(1–365d)、`jobs.pinned/accessed`、每 chunk 2MiB 预留 | `history_store.py:52-76`, `:240-267`, `:306-339` |
| 生命周期 | 创建→排队/运行→等待重试→complete/downloaded；恢复/暂停/取消/pin/delete/prune；host 启动恢复 | `history_store.py:81-107`, `:341-514`; `api.py:50-60`; README `:295-304` |

## 5. 五类数据域在正式持久化层中的现状

### 5.1 证券主数据（代码/交易所/板块/上市退市/ST/停牌）

- **正式持久化层：不存在**。`catalog.py:4-54` 的 capabilities 无主数据段；gateway 路由（`api.py:63-130`）与 history API（`history_api.py:23-80`）无主数据端点或表。
- 只在内存/装载层:
  - `symbol`→market/source 解析在 `market_data.py` 的 `data_market`/`detect_source`（`agent/src/market_data.py`）；
  - 搜索/画像工具在线拉取，无落盘：`symbol_search_tool.py:230-1056`（`@public_data_read(cacheable=False)` `:283-284`）、`stock_profile_tool.py:287-391`（`time_basis` 注释 `:391`）；
  - ST/停牌信息仅体现在源返回行/校验中（如 BaoStock 的 `tradestatus` 用于校验、不保存独立主数据表，`history_source.py:1-151`）。
- 唯一仓库内源专属结构化主数据先例是 `br_data/store.py` 的 `cvm_companies`、`cvm_company_tickers`（`:14-120`），面向巴西且不在 gateway。

### 5.2 交易日历 / calendars

- **不是持久化日历表**：`agent/src/data_gateway/calendars.py:1` 明确 “Bounded exchange-session validation; no retained calendar/minute cache”。
- 以 `agent/src/data_gateway/calendars.json`（本地版本化静态规则）+ `exchange_calendars` 包按请求构造：
  - 市场→日历名映射仅含 `us_equity:XNYS`, `hk_equity:XHKG`, `ca_equity:XTSE`, `uk_equity:XLON`, `jp_equity:XTKS`（`calendars.json:12-18`）；**没有 `a_share` 的 exchange_calendars 条目**；A 股/BaoStock 走 `history_source.py` 的 `query_trade_dates` + 每日 `tradestatus` 校验。
  - `schedule(market, start, end)` 每次按请求区间 ±7 天构造，不缓存（`calendars.py:87-110`）。
  - 年化常数（交易日/分钟数）在 `calendars.json:2-11`；交易所时区在 `:23-56`；各源时区与 `timestamp_basis` 规则 `intraday_sources` 在 `:57-128`；`close_point_sources: ["yahoo"]` 在 `:22`。
  - `validate` 结果（`coverage_verified`, `expected_rows`, `excluded_source_points`, `calendar`, `calendar_version` 等）写入 chunk meta，而**不是**独立日历表（`calendars.py:112-202`; `history_router.py:227-307`）。
- 读者: `history_router` 的 `plan`/`_normalize`/`fetch_chunk`、`calendars.schedule/validate`；写入方：无（只读配置）。生命周期：随代码版本更新（`calendar_version` 记录 exchange_calendars 版本）。

### 5.3 行情（daily/intraday bars, raw vs qfq, OHLCV/amount/turnover）

- **正式持久化层：存在，且是唯一完整支持的域**（§2–§4）。
- 写入方:
  - `HistoryStore.run` 调用 `history_router.fetch_chunk`（经 contextvar `history_context` 提供 source/expected/stop，`history_router.py:310-406`），后者优先走 loader/gateway 路由；BaoStock 分钟走 `history_source.fetch_chunk`（`history_source.py`）。
  - 触发入口: `history_data` tool、`/data/history/jobs`、CLI `python -m src.data_gateway`（§2.1）。
  - 实时/内存行情**不落盘**: `StreamHub` 仅 SSE 内存发布（`streams.py:19-451`），`websocket.py:19-27`；scans 仅进程内队列（`scans.py:11-194`；README `:448-453`）。
- 读取方:
  - `HistoryStore.read` / `/data/history/jobs/{job}/rows` / CLI rows / `history_data` tool；
  - 一次性在线 bars 走 `/data/bars`（`api.py:103-109`）或 `market_data.fetch_market_data*`，经 gateway 的 TTL JSON 缓存（`/data/bars` 本身不写 history_store；history_store 只存显式计划下载的 chunks）。
  - `api.py` 的 `BarsRequest` 限 `codes 1..8`、日期范围 ≤3660 天、`source != local`（`api.py:14-43`）。
- raw vs qfq:
  - 历史下载**只支持源声明口径**；`_compatible` 强制同 symbol 跨 chunk 的 `adjustment/quote_currency/volume_unit/timezone/timestamp_basis` 一致，否则拒绝回退/混合（`history_router.py:200-225`）。
  - `market_data._check_adjustment` 只允许 `None` 或 `"raw"`（`agent/src/market_data.py`）；loader 的 `wants_raw` 同样只接受 None/raw（`base.py:205-242`）。
  - qfq 计算仅存在于 loader 层 `cn_adjust.apply_qfq`（`agent/backtest/loaders/cn_adjust.py:1-77`，按 Tushare `adj_factor`/`fund_adj` 对 OHLC 做后复权比例缩放、volume 反向缩放、amount 不变），未接入 history_store，也不持久化复权因子。
  - 精度口径定义于 `registry.PRICE_CALIBER_BY_SOURCE` / `PRICE_CALIBER_BY_SOURCE_MARKET`（`agent/backtest/loaders/registry.py:264-360`）：如 yahoo/eastmoney/akshare/tushare 等 `split_dividend`/`split_dividend_additive`，sina/alphavantage `raw` 等。
- 保留/生命周期: 默认 256MiB、30 天未被访问驱逐；可 pin；`complete` 需覆盖验证，否则 `downloaded` 并带显式 warning（`history_store.py:240-267`, `:306-339`, `:712-790`; `catalog.py:33`；README `:336-341`）。
- 平台维度:
  - intervals `1m/5m/15m/30m/1H/4H/1D/1W/1M`（`history_router.py:13-16`）；
  - 已验证分钟源仅 `5m/15m/30m/1H`（`_VERIFIED_MINUTES`, `:15`），仅 daily 源 `tencent/pykrx/b3_cotahist`（`_DAILY_ONLY`, `:16`）；
  - 分块粒度: A 股已验证分钟按月；未验证 subdaily 最长约 7 天（crypto）到 31 天；日线按自然年；月线 5 年；周线 52 周（`history_router.py:114-198`；README `:329-333`）。

### 5.4 公司行为（corporate actions / adjustment data）

- **正式持久化层：不存在**。没有公司行为表、没有复权因子表、没有分红送转/拆股持久化；`history_store` 只存最终 bar 行与 `adjustment` 标签。
- 相邻能力（非持久化）:
  - `cn_adjust.apply_qfq` 从 Tushare 在线拉取 `adj_factor`/`fund_adj` 现算（`cn_adjust.py:27-77`）；
  - `bar_summary`/`bar_artifact` 不含公司行为数据；
  - 若干 tools（`lockup_expiry_tool.py` 等）为在线查询，无落盘。
- 缺口: 无事件级 corporate action（ex-date、分红、拆股、配股）结构与 PIT；qstock_prod 若提供公司行为需新建域/表或仅做 loader 转换。

### 5.5 财务 / 估值 / 行业分类（含 PIT）

- **正式持久化层：不存在**。`catalog.py` 无相关能力；无 SQLite 表；`data_gateway` 无路由。
- 仅在 loader 层按需拉取，带严格 PIT 语义且无正式库（可选 parquet 缓存除外）:
  - **财务（SEC）**: `agent/backtest/loaders/fundamentals_loader.py:1-16` 明确按 SEC `filed` 日可见（不按 `period_end`），ttm 用 4 季度滚动、资产负债表取最新季；`load_fundamental_panel` `:257-384`；可选缓存经 `cached_loader_fetch(source="sec_fundamentals", timeframe=f"{freq}:pit={int(pit)}", ...)` `:645-654`。统一字段元数据 `_fundamental_schema.py`（RAW_FIELDS 11 项、DERIVED_FIELDS 8 项、LOOKBACK_DAYS=365，`:1-286`）。SEC 客户端 `sec_edgar_client.py:1-336` 的 CIK 映射仅进程内 memo（`:71`, `:246-262`），无落盘。
  - **财务（Tushare CN）**: `agent/backtest/loaders/tushare_fundamentals.py:34-261` 定义 `_SCHEMAS`（balancesheet/cashflow/fina_indicator/income，PIT 列为 `f_ann_date`/`ann_date`），`query_fundamentals(table, codes, *, as_of, periods=None, fields=None)` `:144-187` 按 `as_of` 过滤可见行并取 `(ts_code,end_date)` 最新有效 PIT 日期；`enrich_price_frames_with_fundamentals` `:313-362` 对日频附加、拒绝 subdaily（`SubdailyPitError`）。
  - **估值**: `agent/backtest/loaders/valuation_loader.py:1-17,38` 仅 CN 股票，字段 `pe, pe_ttm, pb, ps_ttm, dv_ttm`，来源 Tushare `daily_basic`（`:272`）或 BaoStock 回退（`:120-217`）；按 `trade_date` 日频，“PIT-safe by construction, with no filing lag”。
  - **行业分类**: `agent/backtest/loaders/industry_loader.py:1-38,58-68` 来源 Tushare `index_member_all`（SW2021 L1/L2/L3）；PIT 通过 `in_date`/`out_date` 快照按日展开（`in_date <= d` 且 `out_date is null or d < out_date`，区间左闭右开；`:145-254`）；提醒 SW2021 分类被追溯应用。
- 这些 loader 的 `cached_loader_fetch` parquet 缓存（§2.4）是唯一可能的磁盘形态，但默认关闭、按查询参数分片、不是按 symbol/date/as_of 查询的持久化域，也不受 history_store quota/lifecycle 管理。
- 相邻的 `vintages.replay` 仅处理宏观串（period/published/retrieved/vintage/value）的 PIT replay payload，且该模块不负责持久化（`agent/src/data_gateway/vintages.py:1-74`）。

## 6. 正式持久化层之外的缺口清单（明确“只在 loader/cache/内存”）

| 缺口 | 现状位置 | 有没有正式落盘 |
|---|---|---|
| 证券主数据（交易所/板块/上市退市/ST/名称） | `market_data.py` 的 `data_market`/`detect_source`；`symbol_search_tool.py`、`stock_profile_tool.py` 在线查询 | 无；仅 gateway TTL JSON 缓存（`reads.py`/`cache.py`） |
| 交易日历可查询表 | `calendars.py` + `calendars.json` + `exchange_calendars`；BaoStock `query_trade_dates` | 无表；仅按需计算并写入 chunk meta 的 `calendar/calendar_version/sessions` |
| 公司行为/复权因子 | `cn_adjust.py` 在线取 `adj_factor`/`fund_adj` 现算 | 无；无事件表、无因子表 |
| 财务/估值/行业分类（PIT） | `fundamentals_loader.py`、`tushare_fundamentals.py`、`valuation_loader.py`、`industry_loader.py`、`sec_edgar_client.py`；可选 parquet cache（`base.py:750-1228`） | 无正式库；parquet 缓存默认关闭且是查询缓存 |
| 实时行情/tick | `streams.py`、`websocket.py`（SSE 内存） | 无；README `:142` 明确不保留无界 tick 历史 |
| 扫描结果 | `scans.py` 进程内 dict（`:11-194`） | 无；README `:448-453` 明确不持久化 |
| 复权口径统一与 qfq 因子 | `registry.PRICE_CALIBER_BY_SOURCE` 仅口径标签；`cn_adjust.py` 仅相邻 loader | history_store 只存源口径标签，不存 qfq 序列/因子 |
| 行业/财务的 PIT 版本化历史 | loader 内部按 `as_of` 过滤在线数据 | 只有可选的 sec_fundamentals parquet cache（key 含 `pit={0|1}`），无版本化快照库 |

注意：`br_data/store.py` 是正式 SQLite 存储（`~/.vibe-trading/br-data/br_data.db`，`store.py:12`），含 `b3_quotes`（日线，含 open/high/low/avg/close/best_bid/best_ask/trades/volume/turnover 等，主键 `(ticker,trade_date,market_type)`，`:14-120`）、`cvm_*` 财务/公司/基金表、`bcb_series`、`tesouro_prices`、`sync_log`；但它是巴西专属旁路存储，不由 `data_gateway` 管理，也不提供通用股票行情/主数据接口。仅供后续映射参考，不应当作 Vibe-Trading 通用持久化层。

## 7. 对 qstock_prod 映射的启示与注意点

1. **接入面先对齐 `HistoryStore` 的松散 JSON 行 + provenance meta**：qstock_prod 的行情若作为正式持久化接入，最自然契约是复用 `catalog.sqlite`（jobs/chunks/settings）或在其旁新增正式表；关键不能丢的是 `chunks.meta` 中的维度集合（§3.2）。现有 `HistoryStore.read` 返回的 `provenance` 已固定聚合这些键，映射时应保持字段名/语义一致，否则读取方（`history_data` tool、`/jobs/{job}/rows`）与 `coverage_verified` 判定会失配。
2. **行 schema 没有统一列约束，映射前需定义并验证列集合**：现有 `_normalize` 只强制 `trade_date` + OHLC 合理性与时间排序，`amount`/`turnover` 等可选列会原样透传。qstock_prod 若含 `amount`、`turnover`、`pct_chg`、`adj_factor` 或额外字段，需明确：是保留在行内（会随 `HistoryStore.read` 原样返回，但 `bar_artifact` 导出列会丢弃非固定列）、还是只放 provenance/另建表。尤其 `turnover` 目前没有统一列；BaoStock 日线连 `amount` 都不存。
3. **单位与币种必须有显式契约**：history_store 的兼容性检查依赖 `quote_currency`、`volume_unit`、`adjustment`、`timezone`、`timestamp_basis` 在 chunk 间一致（`history_router.py:200-225`）。qstock_prod 的 A 股 volume 若以“股/手”或 turnover 单位与现有 BaoStock (`shares`) 不同，需在映射到 loader/gateway 前统一，否则跨源 fallback 会被拒绝。
4. **raw/qfq 策略**：现有正式层只接受源声明口径且不混合，`market_data`/loader 仅接受 `raw` 作为显式 adjustment 请求；qfq 只在 `cn_adjust.apply_qfq` 以 loader 后处理存在。若 qstock_prod 存/提供 qfq，要么以独立 `adjustment` 标签的独立 chunk 序列接入（需保证同 symbol 不混口径），要么沿用“只持久化 raw/源口径 + 在线/loader 后复权”的现状。
5. **PIT 不能直接套用行情表**：财务/估值/行业在 loader 已有明确 PIT 语义（SEC `filed`、Tushare `as_of` 可见性、行业 `in_date/out_date` 左闭右开；见 `fundamentals_loader.py:1-16`、`tushare_fundamentals.py:144-187`、`industry_loader.py:1-38`），但**没有持久化层**。若 qstock_prod 要承载这些域，必须新增正式存储或决策同步入库表结构；现有 `HistoryStore` 只有 bar 行，无法表达 `period_end`/`ann_date`/`filed`/`as_of` 或分类有效期。`vintages.replay` 仅覆盖宏观 PIT payload 且不持久化，不足以复用。
6. **交易日历不是现成表**：`calendars.json` 无 `a_share` 的 exchange_calendars 映射，A 股日历验证依赖 BaoStock `query_trade_dates` + `tradestatus`；且日历规则是代码内的版本化参考，不是交易所实时状态（README `:358-359`）。若 qstock_prod 自带交易日历，需明确是以 chunk meta 证明（`calendar/calendar_version/sessions`）还是新建可查询日历域；不要假设现有层能查询历史日历表。
7. **生命周期/配额默认很小**：256MiB / 30 天未访问即驱逐，单 job ≤100 symbols、≤4096 chunks、每 chunk 2MiB gzip、≤10000 行（§2.2）。qstock_prod 全市场日线/分钟全量映射前必须评估 quota、chunk 切分和 pin 策略；不满足会触发 `HistoryCapacityError` 或把数据裁掉。正式层也拒绝位于 git checkout 内的目录（`:34-40`）。
8. **主数据域完全空缺**：代码/交易所/板块/上市退市/ST/停牌/名称没有正式表；若 qstock_prod 有这些域，需新建 catalog 表/能力或明确只读视图方案，当前 `catalog.capabilities` 和 HTTP API 均没有对应端点供映射挂接。
9. **公司行为域空缺**：没有事件级 or 复权因子表；若 qstock_prod 提供除权除息/拆股/复权因子，需要新表结构并考虑与 qfq 序列的 PIT/重算关系。
10. **参考先例是 `br_data`**：仓库已有“每源专属 SQLite + schema + sync_log”模式（`agent/src/br_data/store.py:12-180`），可作为 qstock_prod 同步入库或只读视图方案的形态对比；但其不在 `data_gateway` 路由/能力契约内，不能直接当作 gateway 兼容层。

## 8. 关键源码索引

| 主题 | 文件 | 关键符号/行 |
|---|---|---|
| 正式行情持久化 schema/分块 | `agent/src/data_gateway/history_store.py` | `HistoryStore` `:27`; schema `:52-76`; `_path` `:211-216`; `_prune` `:240-267`; `settings` `:306-339`; `plan` `:341`; `run` `:521`; `read` `:715`; `history_directory` `:816` |
| 路由/归一化/兼容性 | `agent/src/data_gateway/history_router.py` | `INTERVALS` `:13-16`; `inventory` `:33`; `plan` `:114`; `_compatible` `:200`; `_normalize` `:227`; `fetch_chunk` `:310` |
| 交易日历规则与验证 | `agent/src/data_gateway/calendars.py` | `exchange_timezone` `:24`; `intraday_source_clock` `:65`; `schedule` `:87`; `validate` `:112` |
| 日历/时间规则数据 | `agent/src/data_gateway/calendars.json` | annualisation `:2-11`; markets `:12-18`; exchange_timezones `:23-56`; intraday_sources `:57-128` |
| BaoStock A 股分钟适配器 | `agent/src/data_gateway/history_source.py` | `fetch_chunk` 全文件 `:1-151` |
| Gateway 快照缓存 | `agent/src/data_gateway/cache.py` | `Cache` `:14-155` |
| 读缓存准入与公共读装饰器 | `agent/src/data_gateway/reads.py` | `_usable` `:25`; `read` `:61`; `public_data_read` `:175`; `loader_read` `:216` |
| HTTP/CLI/tool 入口 | `agent/src/data_gateway/history_api.py:23-80`; `agent/src/data_gateway/api.py:41-130`; `agent/src/data_gateway/__main__.py:8-175`; `agent/src/tools/history_data_tool.py:52-189` | — |
| 能力清单 | `agent/src/data_gateway/catalog.py` | `capabilities` `:4-54` |
| 配置默认值 | `agent/src/data_gateway/config.py` | `Config` `:21-45`, env `:54-91` |
| 项目说明 | `agent/src/data_gateway/README.md` | 缓存 `:137-142`; 历史数据集 `:280-385`; CLI/tool `:388-398`; scans `:445-460` |
| bar 导出 | `agent/src/data_gateway/bar_artifact.py` | `_COLUMNS` `:18`; `export_bars_csv` `:21-98` |
| 市场→源/fallback/口径 | `agent/backtest/loaders/registry.py` | `FALLBACK_CHAINS` `:175`; `PRICE_CALIBER_BY_SOURCE` `:264`; `PRICE_CALIBER_BY_SOURCE_MARKET` `:291`; `resolve_loader` `:593` |
| Loader 接口/重采样/缓存 | `agent/backtest/loaders/base.py` | `wants_raw` `:205`; `label_intraday_bars` `:473`; `resample_bars` `:572`; cache env `:755-756`; `cached_loader_fetch` `:938`; parquet read/write `:1035-1197`; `DataLoaderProtocol` `:1251` |
| 统一财务字段元数据 | `agent/backtest/loaders/_fundamental_schema.py` | RAW/DERIVED fields `:1-286`; `resolve_field` `:255` |
| SEC 财务 loader | `agent/backtest/loaders/fundamentals_loader.py` | docstring `:1-16`; `_extract_concept_series` `:55`; `load_fundamental_panel` `:257`; `_load_symbol_raw_frame` `:606` |
| Tushare 财务 PIT | `agent/backtest/loaders/tushare_fundamentals.py` | `_SCHEMAS` `:56-114`; `TushareFundamentalProvider` `:118`; `query_fundamentals` `:144`; `enrich_price_frames_with_fundamentals` `:313` |
| 估值面板 | `agent/backtest/loaders/valuation_loader.py` | `VALUATION_FIELDS` `:38`; `load_valuation_panel` `:219` |
| 行业分类 PIT | `agent/backtest/loaders/industry_loader.py` | `INDUSTRY_LEVELS` `:58`; `load_industry_frame_with_coverage` `:145` |
| 复权因子 qfq（loader 侧） | `agent/backtest/loaders/cn_adjust.py` | `apply_qfq` `:27-77` |
| SEC 客户端（无落盘） | `agent/backtest/loaders/sec_edgar_client.py` | `_TICKER_CACHE` `:71`; `_ticker_map` `:246`; `get_company_facts` `:313` |
| 本地用户文件 loader | `agent/backtest/loaders/local_loader.py` | 配置 `:50-51`; `DataLoader` `:296-381` |
| 巴西专属 SQLite 存储（旁路先例） | `agent/src/br_data/store.py` | `DEFAULT_DB_PATH` `:12`; `_SCHEMA` `:14-120`; `connect` `:139` |
| 宏观 PIT replay（不持久化） | `agent/src/data_gateway/vintages.py` | `replay` `:1-74` |
| 实时/扫描（内存） | `agent/src/data_gateway/streams.py:19-451`; `agent/src/data_gateway/scans.py:11-194`; `agent/src/data_gateway/websocket.py:19-27` | — |
