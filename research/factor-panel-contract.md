# 因子研究面板的数据契约与当前各 Universe 数据依赖（Issue #20 调研报告）

- 所属地图：[Map：在 Vibe-Trading 因子研究中使用 qstock 数据](https://github.com/daanZao/Vibe-Trading/issues/19)
- 调研票据：[Issue #20](https://github.com/daanZao/Vibe-Trading/issues/20)（`wayfinder:research`）
- 调研性质：纯只读代码与测试追踪，未修改任何代码或数据库。
- 代码基线：阅读时工作树位于 `7d8138a2`（PR #24 合入 `qmain` 的 merge commit）。已核对 `git diff origin/main(8bda1b7c)..7d8138a2 -- agent/src/factors` 为空，因此本文 `agent/src/factors/**` 的行号在 `main` 与 `qmain` 上一致；`qstock` 在 `auto` 链的差异单独注明。

---

## 1. 面板总体结构与入口链

- **面板结构**：`dict[str, pd.DataFrame]`，每个字段一张宽表（`DatetimeIndex` 交易日 × 证券代码列，列排序、值为 float），外加非 DataFrame 的元数据键 `panel["_meta"]: dict`（`_panel.py:12-48` `wide_from_fetched`）。
- **字段叠合规则**（`agent/src/factors/universes/_panel.py:12-48`）：
  - 固定叠 `open/high/low/close/volume`；`include_amount=True` 时额外叠 `amount`。
  - 索引取所有股票 frame 索引的**并集**，未出现的 `(date, code)` 位置填 `NaN`；不做前向填充。
- **调用链**：
  - `bench_runner.run_bench` / `compare_runner` / HTTP `POST /alpha/bench`（`agent/src/api/alpha_routes.py`）
  - → `bench_core.prepare_panel`（`agent/src/factors/bench_core.py:16-50`），先 `split_supported_alphas` 剔除依赖缺失字段组的 alpha，再 `_load_universe_panel(universe, period)`。
  - → `_load_universe_panel`（`agent/src/tools/alpha_bench_tool.py:98-145`）：解析周期、读缓存或调 `spec.load(start, end)`（`:134`）。
  - → `enrich_panel`（`agent/src/factors/universes/registry.py:210-261`）：**在缓存读取之后**挂载 `val:*` / `fund:*` / `sector`。
  - → `_compute_forward_returns`（`alpha_bench_tool.py:292-327`）→ `evaluate_alpha`（`factor_analysis_core.py`）。
- **周期解析**（`alpha_bench_tool.py:77-95`）：`YYYY-YYYY` 展开为 `YYYY-01-01`～`YYYY-12-31`；或 `YYYY-MM-DD/YYYY-MM-DD`；`start > end` 拒绝。

## 2. 三个 Universe 的字段、单位、复权、PIT 与对齐契约

### 2.1 `csi300`（唯一与 qstock 相关的 A 股 Universe）

代码：`agent/src/factors/universes/csi300.py`，增强：`agent/src/factors/universes/sources.py`。

| 数据域 | 来源与代码位置 | 字段与单位 | 复权 / PIT / 对齐规则 | 失败与降级 |
|---|---|---|---|---|
| 成分 PIT | Tushare Pro `pro.index_weight(index_code="399300.SZ")`，`csi300.py:106-131` | 月末权重快照中的 `con_code`、`trade_date` | 回看窗口 `start - 60天` 至 `end`；取窗口内曾出现的全部 `con_code`，pivot 成 `trade_date × con_code` 布尔表，经 `.ffill().bfill().fillna(False)` 后对所有面板字段 `.where(mask)`（`csi300.py:212-224`），截断窗口内每日非成员 | 拉取失败退到 **30 只硬编码 `_FALLBACK_CODES`**，`_meta` 标 `pit_membership=False, survivorship_bias=True, degraded=True`，`constituent_source="hand-picked fallback"`（`csi300.py:140-144, 226-244`） |
| 行情 OHLCV + amount | Tushare Pro `pro.daily`（`csi300.py:150`），`ThreadPoolExecutor` 逐票拉取 | `vol` 改名 `volume`：**手**（100 股）；`amount`：**千元**；OHLC：元（不复权原始价） | `apply_qfq`（`agent/backtest/loaders/cn_adjust.py:27-77`）：`ratio = adj_factor / adj_factor.iloc[-1]`（**窗口复权锚 = 窗口最后一根 bar**）；OHLC 乘 `ratio`，**`volume` 除以 `ratio`**，`amount` 现金不动（`amount` 与 `vwap` 保持原始比值） | 逐票重试后仍失败、或 `adj_factor` 缺失/非正数 → 该票直接丢弃并计入 `_meta['dropped_unadjustable']`（仅 warning，不中断）；**全丢（0 存活）才 `RuntimeError`**（`csi300.py:163-193`，错误信息明确指出用未复权价回测会在除权日注入虚假截面收益） |
| `vwap` | 面板层派生（`csi300.py:201-206`） | 元（复权尺度均价） | `vwap = safe_div(amount * 1000, volume * 100 + 1)`；与 `src.factors.base.vwap(EQUITY_CN)` 一致 | `agent/tests/test_alpha_bench_qfq.py` `test_vwap_keeps_its_relationship_to_close` 钉死 `(amount/volume)/close` 在复权前后相等 |
| 估值 `val:*`（可选） | `sources.attach_cn_valuation`（`sources.py:53-92`）→ `agent/backtest/loaders/valuation_loader.py:219-321` | `pe, pe_ttm, pb, ps_ttm, dv_ttm`（`VALUATION_FIELDS`）；`dv_ttm` 单位 `%` | 逐票 Tushare `daily_basic`（`ts_code/start_date/end_date/fields`）；`reindex(close.index, close.columns).where(close.notna())`（`sources.py:90`），**不 ffill** | 无 token 或缺字段时退 **BaoStock**（`pe_ttm→peTTM, pb→pbMRQ, ps_ttm→psTTM`，`valuation_loader.py:44`）；非 `.SH/.SZ/.BJ` 跳过；写 `_meta['valuation_source']='tushare_daily_basic'` 等 |
| 申万行业 `sector`（可选） | `sources.attach_cn_sector`（`sources.py:102-158`）→ `agent/backtest/loaders/industry_loader.py` | L1 行业名称字符串矩阵（默认 `level="L1", src="SW2021"`，名称列 `l1_name`） | Tushare `index_member_all` **显式分别拉 `is_new="Y"` 和 `"N"` 合并**；`in_date <= d < out_date`；同股同日多条时 `in_date` 晚者胜、`in_date` 同则 `out_date` 晚（或 NULL）者胜；若返回恰好 2000 行疑似截断则按 L1 逐码补拉；对齐 `.where(close.notna())` | 拉取异常或**覆盖率 < 0.9**（`_CN_MIN_SECTOR_COVERAGE`）时不挂 `sector`（不抛错），记 `_meta['sector_coverage']` 与 `sector_source=None`；正常时 `_meta['sector_source']='tushare index_member_all SW2021 L1'` |

**`_meta` 基础键**（`csi300.py:226-244`）：`universe, survivorship_bias, pit_membership, degraded, constituent_source, constituent_source_date, constituent_count, price_adjustment("qfq"), dropped_unadjustable, sector_source(None 初值), sector_coverage(0.0)`。

**关键网络事实**：`csi300` **不经过** `fetch_market_data` / `auto` 行情链，直接实例化 Tushare Pro 客户端调 `index_weight` / `daily` / `adj_factor`（估值与行业由各自 loader 调 `daily_basic` / `index_member_all`）。因此 `qstock` 是否位于 `FALLBACK_CHAINS['a_share']` 不影响现有 `csi300` 面板。

### 2.2 `sp500`（对比参考）

代码：`agent/src/factors/universes/sp500.py`。

- **成分**：Wikipedia 当前成分快照，`CONSTITUENT_SOURCE_DATE="2026-05-17"`，**非 PIT**，`survivorship_bias=True`；失败退 50 只 `_FALLBACK_CODES`（`:23, 30-37, 121-135`）。
- **行情**：`fetch_market_data(source="auto", include_provenance=True, as_frames=True)`（`:78-81`），代码加 `.US`；`include_amount=False`（`:85`）；`vwap=(O+H+L+C)/4` 合成值（`:87-88`）；`_meta['price_sources']` 记录实际命中的行情源集合。
- **行业**：Wikipedia `GICS Sector` 列，**全历史常数标签（非 PIT）**，覆盖率 ≥0.9 才挂 `sector`（`:94-117`）；因在 `load_panel` 内生成，**会写进 pickle 缓存**（与 csi300 的 `sector` 不进缓存不同）。
- **财务 `fund:*`**：唯一声明 `SEC_FUNDAMENTALS` 的 universe（`:197`），`attach_sec_fundamentals`（`sources.py:19-50`）调 `load_fundamental_panel(pit=True)` 后**整体 `shift(1)` 一根 bar**（`sources.py:48`），`_meta` 记 `fundamental_source="sec", fundamental_pit=True, fundamental_pit_lag_bars=1`。

### 2.3 `nifty100`（对比参考）

代码：`agent/src/factors/universes/nifty100.py`。

- **成分**：NSE 官方 CSV，必须恰好 100 只 `.NS`（`:62-71`），**当前成分非 PIT**（`constituent_date_basis="retrieval date, not membership effective date"`，`:95`）；失败**直接 `RuntimeError`，不降级**（`:122-126`）。
- **行情**：`include_amount=False`（`:262`）；`vwap` 优先 loader 自带 `vwap`，缺失时用 OHLC4 兜底并**显式记 `_meta` `vwap_approximation` 与 `vwap_source`**（`:169-218, 267-278`）。
- **行业**：CSV `Industry` 列，常数非 PIT（`sector_point_in_time: False`），90% 覆盖门槛；在 `load_panel` 内生成、进缓存（`:26, 149-167`）。

### 2.4 字段声明与 `SkipAlpha` 规则

- Alpha 通过 `__alpha_meta__` 声明 `columns_required`（`open/high/low/close/volume/vwap/amount`、`fund:*`、`val:*`）与 `requires_sector`（`registry.py:100-140`）。
- Zoo 实际使用：`val:*` 只出现 `val:pb / val:ps_ttm / val:dv_ttm`；`fund:*` 18 个字段；`requires_sector=True` 23 个 alpha（多为 alpha101）。
- `split_supported_alphas`（`registry.py:155-183`）按 universe 支持表静态剔除不支持该字段组的 alpha（`fund:*` 仅 sp500）；`val:*` 不在静态剔除之列，运行时缺列则由 `Registry.compute` 抛 `SkipAlpha`（连同 `requires_sector` 无 `sector` 的情况，按依赖做 NaN 掩码与 `min_warmup_bars` 截断）。

## 3. 缓存、provenance、readiness 与结果元数据

### 3.1 面板缓存（`agent/src/tools/alpha_bench_tool.py:126-259`）

- **路径**：`get_runtime_root()/cache`（默认 `~/.vibe-trading/cache`，`VIBE_TRADING_HOME` 可改根目录，`agent/src/config/paths.py:13-34`）。
- **文件名（缓存键）**：`f"{spec.key}_{start}_{end}.pkl"`（`alpha_bench_tool.py:126-127`）——**只含 universe key 与起止日期**，不含行情来源、复权锚、数据水位或代码版本。
- **完整性校验**：同名 `.sha256` sidecar 实际存 **HMAC-SHA256**（key = `API_AUTH_KEY` 或 `cache/.hmac_key`，权限 0600）；校验失败或 sidecar 缺失按缓存未命中处理、重新拉取（`:148-259`）。
- **失效机制**：**没有 TTL、没有数据版本或锚点检查**。只有显式 `use_cache=False`、手工删除文件或改 universe/周期键才会绕开旧缓存。
- **缓存粒度**：缓存的是 `spec.load()` 的返回（含 `load_panel` 内部挂的 `_meta` 与 sp500/nifty 的 `sector`）；`csi300` 的 `val:*` 与 `sector` 在 `enrich_panel` 里、缓存读取后才挂载，不进 pickle。

### 3.2 Provenance 与结果元数据

- `bench_core.evidence_metadata`（`bench_core.py:111-153`）把 `panel["_meta"]` 透传进结果 `meta`，并追加：
  - `data_availability = build_availability_contract(...)`（`agent/src/factors/data_availability.py:261-303`），schema `"alpha-bench.data-availability/v1"`。
  - `research = build_bench_research_contract(...)`（`agent/src/factors/research_contract.py`），schema `"factor-research.run/v1"`，顶层键 `schema, mode, stage, universe, period, factor_ids, factor_count, lineage, transformations, evaluation, locked_test`。
- **`data_availability` 的来源识别规则**（`data_availability.py`）：
  - adapter 表 `_ADAPTERS` 按 universe key 硬编码（`:57-74`）：`csi300` 映射 `cn_equity, XSHG+XSHE, CNY, Asia/Shanghai`；新 universe key 会落入 generic（venue/currency 等 unknown），除非在 `_ADAPTERS` 注册。
  - 字段来源 `_source_for`（`:146-165`）查找顺序：`_meta['field_sources'][field]` → 特键（`constituent_source` / `sector_source` / `valuation_source` / `fundamental_source`）→ `price_sources`（list/tuple/set 逗号连接）→ **硬编码 `if universe == "csi300": return "tushare"`**。
  - 字段 `status` / `pit_safe`（`:174-208`）：`universe:membership` 仅当 `pit_membership=True` 时 verified；`fund:*` 为 unknown；**`val:*` 与 `sector` 若无显式 `field_metadata` 默认 `status="assumed", pit_safe=False`**；`survivorship_bias=True` 会在顶层 `warnings` 追加提示。
- **前向收益对停牌/缺失的假设**（`alpha_bench_tool.py:292-327`）：`horizon=1` 用 `close.pct_change(fill_method=None).shift(-1)`；`horizon>1` 用 `(close.shift(-h)/close)-1`（非重叠尾锚采样），代码注释明确写明：*“a NaN close at t or t+h must yield a NaN return, so halted names never bridge a return across a missing bar”*。即**面板契约假定停牌标的 `close` 为 NaN**。

### 3.3 Readiness 与 API/UI 暴露

- `GET /alpha/readiness`（`agent/src/api/alpha_routes.py:445-458`）返回 `{universes: readiness_map(), zoo_counts}`。
- `readiness_map()`（`registry.py:69-78`）来自各 `BenchUniverse`：
  - `csi300` 只查**配置存在性**：有 `TUSHARE_TOKEN` 且装了 `tushare` 包 → ready；否则 `tushare_token_missing` / `tushare_dependency_missing`（`csi300.py:42-63`），**不探测网络或数据新鲜度**。
  - `sp500` / `nifty100` 恒 `ready=True, reason="public_data"`；`btc-usdt` `ready=False, reason="single_asset"`。
- 前端 `frontend/src/pages/AlphaZoo.tsx` 消费 readiness 渲染 universe 下拉、按市场预填（`benchUniverseForMarkets`，`:491`）与阻断提交；新 universe 需 `metadata_tag`（如 `"equity_cn"`）才能正确映射 `/alpha/list` 与前端预填（`alpha_routes.py:486-488`）。
- Bench 结果 envelope（`alpha_bench_tool.py:774-785`）：`status, report_path, n_alphas_tested, n_skipped, horizon, forward_return_sampling, top, meta, universe_excluded?`；HTML 报告写在 `~/.vibe-trading/reports/alpha_bench_<ts>_<hex>.html`；HTTP API 只返回剥离 `rows/skipped` 后的精简版（`alpha_routes.py` `_run_bench_blocking`）。

## 4. 接入 qstock 的接缝与硬约束（事实归纳）

1. **可复用现有 qstock loader**：`agent/backtest/loaders/qstock_loader.py` `DataLoader`（`name="qstock"`, `markets={"a_share"}`, `volume_units={"a_share":"lots"}`），仅需 `QSTOCK_PG_DSN`（无需 token），走只读 PG 连接池。
   - 日线输出 OHLCV；`fields` 仅支持投影 `amount`（万元 ×10 → 千元，`amount_unit='k_cny'`）、`pre_close`、`turnover_rate`（`qstock_loader.py:388-397`）。
   - attrs 带 `adjustment="split_dividend"`, `price_basis="qfq"`, `volume_basis="unadjusted_shares_in_lots"`（`:535-543`），**不含 `qfq_anchor_date`**（SQL 查了但没写进 frame/attrs）。
   - 只收 `.SH/.SZ` 股票（`.BJ` 报 `outside_qfq_universe`，对沪深300无影响）；拒绝任何非 `None` 的 `adjustment` 入参（`:410-416`）。
   - 窗口门禁（`:286-310`）：窗口内 `adjustflag != 2` → `mixed_adjustflag_in_window` 拒票；与 45 天 lookback 衔接算 `|preclose/prev_close - 1| > 0.0002` → `preclose_continuity_break` 拒票；`tradestatus==0` 强制 `volume=0.0` 但**保留非空 OHLC**（`:512-519`）。
2. **三个直接冲突点（接入面板前必须处理）**：
   - **`volume` 未复权 vs `apply_qfq` 的复权量约定**：Tushare 路径把 `volume` 除以 `ratio` 以保证 `amount/volume` 与 qfq `close` 同尺度；qstock 的 `volume` 是未复权股数/100，若直接复用 `csi300.py:204` 公式，得到的 `vwap` 是**未复权原始均价**，与 qfq `close` 尺度脱钩（违反 `test_alpha_bench_qfq` 不变量）。且 `stock_daily_qfq.preclose` 已是 qfq 尺度，无法从该表精确还原逐日 qfq 比例去修正 `volume`。
   - **停牌行非空 `close` vs bench 前向收益契约**：qstock 日线保留 `tradestatus=0` 平价 bar 的非空 `close`，而 Tushare `pro.daily` 停牌日无行（面板中为 `NaN`），`_compute_forward_returns` 明确依赖 `NaN close` 阻止停牌股跨缺失 bar 桥接收益。因子面板若直接采用 qstock 原始输出，需要决定是否把停牌行各字段置为 `NaN` 以对齐 Tushare 面板契约（不应改回测共享 loader 的行为，回测引擎依赖 `volume<=0` 拦成交）。
   - **缓存键与来源/锚点缺失**：`BenchUniverse.load(start, end)` 无 source 入参（`spec.py:12`），缓存文件名只有 `{key}_{start}_{end}`，且 qstock qfq 重锚会原地改写历史价格——若不隔离 key 或不把来源/锚信息纳入缓存键，qstock 面板会串用 `csi300` 的 Tushare 缓存，且源库重锚后旧缓存永不失效。同时 `_meta` 若不填 `price_sources`/`field_sources`，`data_availability` 对 `csi300` 会把行情来源误报为 `"tushare"`。

## 5. 相关测试清单

- 注册表与缓存文件名：`agent/tests/factors/test_universe_registry.py`（验证新增 universe 无需改其他 surface 的一致性约束）
- 入口与 API schema：`agent/tests/test_alpha_universe_contract.py`
- 字段组支持矩阵：`agent/tests/test_bench_universe_selection.py`
- HMAC 缓存：`agent/tests/test_alpha_bench_cache.py`
- qfq / amount / vwap 关系：`agent/tests/test_alpha_bench_qfq.py`
- csi300 `_meta` 精确断言：`agent/tests/test_alpha_bench_universe_metadata.py`
- 行业覆盖与降级：`agent/tests/test_alpha_bench_csi300_sector.py`
- PIT lag 与幸存者偏差元数据：`agent/tests/test_alpha_bench_pit_lag.py`、`test_alpha_bench_meta_survivorship.py`
- availability 契约：`agent/tests/test_data_availability.py`
- qstock loader 契约与单位：`agent/tests/test_qstock_loader.py`
