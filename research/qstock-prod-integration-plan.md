# qstock_prod 行情与基本信息接入 Vibe-Trading 决策级方案（Issue #1）

- 关联 issue: [#1](https://github.com/daanZao/Vibe-Trading/issues/1)（wayfinder map，Plan-don't-do）；前置盘点: [#2](research/vibe-persistence-inventory.md)（Vibe 侧持久化盘点）
- 仓库与基线: VT = `/Users/noasasme/Documents/workspace/github/Vibe-Trading`（分支 `research/vibe-persistence-inventory`）；QS = `/Users/noasasme/Documents/workspace/project_q_stock/q_stock_skills`（分支 `spec/459-factor-system`，HEAD `a95587a`）
- 数据实测时点: 2026-12-30（库内最新行情交易日 `20261223`）。全部 PG 查询均以 `PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=20000"` 或会话 `readonly=True` 只读执行；QS 仓库与 `qstock_prod` 零写入、零 DDL、零抓取；VT 除本文件外零改动、未 commit。
- 本文档性质: 决策就绪实施方案（不写生产实现代码）。所有关键结论均经本轮交叉复核（含对 3 份候选方案、对抗验证、法官评分与完整性批判的纠错）。

---

## 1. 执行摘要：明确推荐的一条主方向

**一句话推荐**: 以「**Vibe 原生 `DataLoader`（`source='qstock'`）直连 `qstock_prod` 只读 PostgreSQL**」为唯一主链路（显式指定源、禁止在线源静默回退、默认读 `stock_daily_qfq` 原生前复权价并由 `index_daily` 服务 A 股基准指数），配套本地 `exchange_calendars` XSHG + `index_daily('000001')` 双层日历与严格新鲜度/窗口质量门禁；**证券主数据**用只读 `stock_list` 增强 `search_symbol`；**财务三表**只接 LLM `get_financial_statements` 的当前快照展示（非 PIT、标注重述覆盖），**不进**回测 `enrich` 管道；**申万行业**以可选 `provider='qstock'` 区间映射接 `industry_loader`（默认仍 Tushare）；**公司行为、历史日频个股估值、严格 `f_ann_date` 财务 PIT、历史未复权价**在 `qstock_prod` 不具备，明确保留现有源/需上游补齐。**不**做全市场 HistoryStore 镜像、**不**建自建 4GB 双时态 SQLite 镜像、**不**把 qstock MCP 或子进程桥作为主数据面。

### 五个核心域归属一览

| 核心域 | qstock_prod 能否满足 | 主方案归属 | 目标入口/接缝 | 默认是否启用 |
|---|---|---|---|---|
| 1. 证券主数据 | 部分满足（仅代码/名称/静态 ST 名/来源时间，5,583 行；无交易所列、无上市/退市日、无退市股、有幸存者偏差） | 只读 `stock_list`（需新角色授权） | `search_symbol` A 股本地候选插前 + loader 内部 universe 预检 helper | 搜索补充启用；PIT 股票池**不接** |
| 2. 交易日历 | 历史已发生交易日可推导（`index_daily` 000001，8,781 行 0 周末行），无未来日历表（`ipo_calendar` 0 行） | **Vibe 运行时**仍用本地 `exchange_calendars` XSHG 保 `calendar_version` 稳定；**PG 侧已按用户拍板自建物理表 `vibe.trade_calendar`（A/HK/US 三列、每年 365/366 行、含 2027 未来日历）**供 SQL 查询与跨市场对齐（详见 §12.3 K5，覆盖早期不建物理表的建议） | `calendars.json` 加 `a_share: XSHG`（注意本机 `exchange_calendars` 4.13.2 节假日只到 2026 年，见 K5 陷阱说明）+ `vibe.trade_calendar` | 启用 |
| 3. 行情（日线 qfq + 60 分钟线） | 可满足（13,152,637 行、5,227 只沪深股，20120104–20261223；乘性前复权；有窗口质量门禁条件） | 直连只读 PG 原生 loader（`qstock_loader.py`），不缓存镜像 | `backtest`、`get_market_data`、HTTP `/data/bars`（可选小缓存走 `history_data`） | 显式 `source='qstock'` 启用；不进 `auto` 链 | **60 分钟线（`1H`）追加决策（用户第 3 条）**：接入 QS `stock_minute60_qfq`（窗口 `20260101` 起）并做「DB 完整日优先 + 缺口按天动态回退 + 同日日线复权比缩放对齐 qfq」，见 §12.3 K6。
| 4. 公司行为 | **不具备**（`stock_qfq_event` 仅 81 个重锚乘子、无分红金额/送转比/pay_date，且仅覆盖 20261207 后；raw 仅 13 个交易日） | **不接 qstock_prod**，保留 Vibe 现有 Yahoo/config/Tushare 公司行为与复权链 | 不改 `paper/corporate.py`；`backtest` 用 qfq 序列隐式吸收除权跳空且禁止重复计股息 | 保持现状 |
| 5a. 财务三表（含 PIT） | **严格 PIT 不具备**（`report_date_ms` 中位滞后 365 天、原地 UPSERT 销毁重述前值、2019Q1 起、科目少）；QS 分支上的 PIT 代码逻辑可参考，但它本身吃的是 Tushare Parquet 而非这三张表 | **已拍板只选路 A：回测严格 PIT 唯一主源自建 `vibe.fin_*` 四表（K2，Tushare 源）**，不接 QS fuyao 三表桥 | 新建 `PgFundamentalProvider`（实现 `_query_pit_cut` + `describe_table`，吸收 QS `FinancialStatementIndex` 规则）替换 `engines/base.py:565` 硬编码 provider；保留 `fin_report_disclosure` 小表（`disclosure_date` 31 次请求）供 K2 自身每日增量预筛与 `f_ann_date` 对拍 | 回测严格 PIT 只走 K2；QS fuyao 三表不进回测，仅按 §6.5 作 LLM 非 PIT 展示 |
| 5b. 估值 | ① 个股：QS 无历史日频估值（`market_snapshot` 本质是**看盘实时快照**，非日频估值表，禁止回补）；② 申万板块：QS `market_boards` 是申万 L1/L2 指数**行情**（无 PE/PB），`sw_board_valuation` 是申万官网每日分析估值（含 PE/PB/股息率，但当前仅 5 天） | **个股日频估值**自建 `vibe.stock_valuation_daily`（K3，Tushare `daily_basic`）；**宽基指数估值**用 Tushare `index_dailybasic`（doc 327，自建小表 `vibe.index_valuation_daily`，37 个宽基）+ **申万板块估值**只读视图 `vibe.sw_board_valuation` 零复制映射 QS 表（历史由 QS 季度窗口回补） | 个股 `load_valuation_panel` 本地优先（K3）；指数/板块估值不进个股 `val:*` 面板，单独查询接口（K7） | 保持现状 |
| 5c. 申万行业分类（含 PIT） | QS 的 `sw_industry_class` 取自申万官网 Excel，更新滞后（实测快照停在 `2026-12-11 16:40:48`，`effective_date` 最大 `2026-10-14`），且无 `out_date` | **改用 Tushare `index_member_all`（doc 335）自建 PIT 成分与行业目录物理表**（`vibe.sw_industry_member` / `sw_industry_dict`，保留同名视图 `vibe.sw_industry_class`/`sw_industry_meta`），**不再读 QS `sw_industry_class`** | `industry_loader` 加可选预取 `membership` 注入参数（PIT 打标签计算零分叉）+ 薄 PG 读取函数 | **默认 Tushare（本地 PG 优先）**，消除在线超时静默返回全 NaN 的降级陷阱（K8） |

### 为什么不选另外两条路线（用数据说话）

- **不选方案 B（自建版本化 SQLite 全量镜像，`br_data` 式）**：
  - 成本与体量：初装 DB 外推约 **4.0–4.5 GiB**、规划磁盘 ≥8 GiB、一期+二期估算 **15–18 人日**；源行情表 PG 整表 `pg_total_relation_size` 约 3.02 GiB（1,315 万行）。
  - 独有的两个收益（离线可读、按 `run_id` pin 逐字节复现）当前并不迫切：本机 `qstock_prod` 本身就是一台**采集停滞的本地库**（无 launchd 任务、`collection_log` 停在 2026-12-24 10:53、行情停在 `20261223`），镜像它只会复制停滞快照。
  - 合规与状态机风险：用 upsert-only 永久累积 `stock_daily_raw`（源刻意冻结在 20261207 起、ADR 0021 规定为内部事实）和 `market_snapshot`（盘中实时快照表，`realtime_section_no_backfill`）突破了 QS 源侧保留策略，需上游许可确认；3 份评审发现双时态分批提交、`sync_stock_state` 未版本化、`14 日 overlap` 漏检 >14 天前 `replace_daily_qfq_rows` 改写等工程缺陷。仅当未来业务明确提出「离线/跨日固定快照审计回测」刚需时另立 research 票评估。
- **不选方案 C（纯 MCP 工具桥 或 `qstock_core.read_model` 子进程桥）作为主数据面**：
  - 纯 MCP 不可用于批量/回测：QS MCP 现役是 **21 个工具**（非旧 ADR 0022 的 13 个，见 `QS docs/adr/0040-factor-domain-fourth-package-and-boundary.md:15`），`readOnlyHint=True` 数量为 **0**；Vibe stdio `keep_alive=False`（`agent/src/tools/mcp.py:703`）每次调用新起子进程（实测单股 5 年每次 **0.41–0.49s**，500 股串行 ~210s）；`query_daily_qfq` 只收单股且 OHLC 转字符串（600519 5 年 text **601,732 B**）；Vibe 下游 `TOOL_RESULT_LIMIT = 10_000` 字符（`agent/src/config/limits.py:21`）硬截断或转文件 receipt；`query_board_data('sw_industry_class')` 50KB 截断后只剩约 **269** 只股票（覆盖率 ~5%，远低于 0.9 门禁）；未声明 `readonlyTools` 会同 turn 重调触发 `order_retry_blocked`。
  - 子进程 `read_model` 桥比直连 SQL 多一层跨仓私有 Python API 耦合（QS 无 schema 版本表、`qstock_core` 内部函数与 `_disclosure_cutoff` 私有函数随分支漂移）和每批进程 spawn 开销，且并没有消除源数据本身的问题（实测 `query_daily_qfq` 对混合股 20261202–20261223 的 928 行 `raw_identity`、`qfq_anchor_date=NULL` 段会返回 `status='ok'`，对 9 只 pending 股也返回单锚 `'20261201'` 但收益失真最高达 **227.5 bp**）。直连 PG 300 票×5 年单条索引 SQL 实测 **~0.55s + 0.16–0.20s 转换**，配合我们自己的窗口级门禁更快、更可控、依赖更少。
  - 若用户确有「让 LLM 查 QS 契约细节/采集台账」的诊断需求，可作为**可选运维配置**挂载白名单 stdio MCP（7 个只读工具 + `readonlyTools`，见 §7.5），不纳入 v1 代码交付。

---

## 2. 范围与领域铁律

- **5 个核心域（in scope）**：证券主数据、交易日历、行情、公司行为、财务/估值/行业分类（含 PIT 语义边界）。
- **明确 Out of scope**：资金流、龙虎榜/涨停池、新闻公告、宏观、实时流式、AlphaPurify 因子/回测/持仓对接。
- **铁律遵守**：
  - `qstock` CLI 是 `qstock_prod` 唯一写方；MCP/Vibe 只读（`QS docs/adr/0022-cli-writes-mcp-reads.md`）。Vibe 对 PG 零写、零 DDL、零迁移、零采集调度注册；本方案落地阶段也不改 QS 业务代码（仅需要 QS 维护者/DBA 在其 `scripts/` 下提供并手动执行一个独立只读角色 SQL，见 §5.1）。
  - 单位：`amount` 在库内 = 万元（源原始成交额），`volume` = 原始股（未随 qfq 调整）；Vibe 因子层硬编码「千元/手」（`amount*1000/(volume*100)`），回测引擎本身用「元/股、股数 size」，详见 §6.3。
  - 只用 `foreAdjustFactor` 分段乘子口径理解 QS qfq（乘性 `split_dividend`）；`stock_qfq_event.fore_latest` 实存 ex 日当期 `fore_cur`（81/81 = 1.0），不能当「最新因子」解读。
  - Vibe `get_fundamentals` 工具（`fundamentals_loader.py`）是美股 SEC EDGAR XBRL；QS MCP 的 `get_fundamentals` 是在线透传且不落库——两者均**不是** PG 财务三表的入口，切勿混淆。

---

## 3. 交叉核验结论与对前序结论的纠错（已亲自跑 SQL / 读代码核实）

以下纠错均已在当前工作树或数据库上直接验证，实施时必须以本表为准：

| # | 前序方案/验证中的错误或矛盾说法 | 交叉核实后的事实与证据 |
|---|---|---|
| 1 | 方案 A 将 `operating_income` 映射为 Tushare `total_revenue`（营业总收入），依据是 `029_financial_statements.sql:43` 注释「营业总收入」 | **注释与真实数值/上游字段映射不符**。`operating_income` 实为**营业收入**（fuyao `MBRevenue`）：600519 20241231 `operating_income=17,089,915.227634` 万元 = **1708.99 亿元**（茅台 2024 营业收入；含集团财务公司利息的营业总收入约 1741.44 亿元，差 ~32.45 亿）；QS `docs/research/2026-12-20-fuyao-field-parity-302.md:183` 明确 `operating_income↔profit.MBRevenue`，`docs/financial-statements-cli.md:151` 实证 `operating_income=168,838,102,514.79` 元。若映射应为 `revenue`（营业收入），`total_revenue` 应声明不支持。 |
| 2 | 方案 B 把 `n_income` 映射为 `parent_holder_net_profit`（归母净利） | **Tushare `n_income` = 净利润（含少数股东损益）**，归母净利叫 `n_income_attr_p`（VT 自带 `agent/src/skills/tushare/references/股票数据/财务数据/利润表.md:84-85` 白纸黑字）。因此 `n_income ← net_profit`（茅台 2025 为 853.10 亿，`parent_holder_net_profit` 为 823.20 亿，差 30 亿少数股东损益）。且 Vibe `_SCHEMAS` 只开放 `n_income` 未开放 `n_income_attr_p`（`tushare_fundamentals.py:105-114`）。 |
| 3 | 方案 A 验证者建议用 `step_t = preclose_t / close_{t-1}` 累乘恢复 qfq 复权比例，进而算 `volume/ratio` | **数学上不成立，已用 SQL 证伪**。在 `stock_daily_qfq` 中 `q.preclose` 已经是前复权尺度（600519 & 002594 近 690 行 `abs(q.preclose - prev.qfq.close)` 最大仅 **0.000669 元**，0 行 >0.001 元）。BYD 002594 在 20250729 约 3:1 拆股日，`preclose=110.59460058` 与前一日 qfq `close=110.594638` 几乎相等（比值≈1），但真实价格比例因子变动约 **0.3297**（当日 `amount*10000/volume` 原始 VWAP 从前日 337.19 元跌到当日 111.60 元）。由于 `stock_daily_raw` 只有 20261207 起 13 个交易日、因子表 `stock_adjust_factor` 为 0 行，**无法仅从 `stock_daily_qfq` 精确推导 `volume/ratio`**。v1 决策见 §6.3（保留未复权股数手并显式披露，流动性指标引导用 `turnover_rate`/`amount`）。 |
| 4 | 方案 A/C 认为 loader 写 `fetch_errors` 跳过坏票后，`backtest` 只 warning 保留可用票继续跑 | **错误，runner 是 fail-fast**。`runner.py:2459-2465` 必传 `fields=config.get('extra_fields') or None`（`fetch` 签名缺 `fields` 必抛 `TypeError`）；`runner.py:2501` 对 `_NO_NETWORK_FALLBACK_SOURCES` 跳过在线回退后，`:2554-2558` **无条件** `if missing: raise NoAvailableSourceError`。随机 300 票命中 ≥1 只「58 混合+9 pending」排除票的超几何概率达 **98.15%**。故必须提供 universe 预过滤/预检与显式缺票策略。 |
| 5 | 方案 A 验证者建议「复刻 QS `select_qfq_mixed_window`（含 commit join）即可放行 `001914` 的 2020–2025 干净窗口」 | **自相矛盾，已用 SQL 证伪**。实测 `001872/001914/302132/301568/603230` 的 commit 窗口全是 `20120101–20261201`（`window_end=20261201`）。QS 官方 SQL（`read_model/repository.py:128-156`）条件是 `c.window_start <= end AND c.window_end >= start` 且 commit 大窗口内存在 flag=3 行——因此只要查 2026-12-01 之前的任何子区间都会与 commit 窗重叠而整窗报 `mixed_adjustflag`，**官方接口在 2024–2025 窗口同样拒绝这 58 只票**。另一方面，实测 `001914` 在 2020–2025 有 1,455 行全部 `adjustflag=2` 且 `abs(preclose/prev_close-1)<=2bp`（最大 4.9e-7），序列本身连续干净。因此直连 PG 应采用**请求窗口自身数据质量门禁**（§6.3），既不抄 commit 窗放大拒绝，也不做全历史终身封禁。 |
| 6 | 方案 C 认为「`len(set(qfq_anchor_date))==1` + `adjustment_pending` 写 `df.attrs` 披露」能防 pending 与混合股污染 | **两处均被证伪**。(a) 9 只 pending 股所有行锚都是同一个 `'20261201'`（单锚检查 100% 通过），但 20261223 行已是新价未重锚旧史：实测 `300641` 12/23 真实收益（对 `preclose` 12.43）为 -345.9bp，按相邻 qfq close（12.73→12.00）算为 **-573.4bp**（误差 227.5bp）。(b) 58 只混合股全部历史行的 `qfq_anchor_date` **全为 NULL**（全表 NULL 锚 62,800 行恰好=这 58 只全部行），`{None}` 集合长度也是 1；且 `runner.py` 不消费 `df.attrs` 写 provenance。所以必须在 loader 返回 DataFrame 前做**硬拒票门禁**。 |
| 7 | 「停牌行 `tradestatus=0` 都是 `O=H=L=C=preclose` 且 `volume/amount=NULL`」 | **只在近期（如 20261223 的 9 行）成立，全历史不成立**。SQL 实测全表 `tradestatus=0` 共 **309,519** 行：其中 `volume IS NULL` 仅 **8,875** 行、`volume=0` 为 **300,642** 行，27 行不满足 `O=H=L=C=preclose`，还有 `002500` 20200617 `volume=38,945,309, amount=0` 等极端行。故 loader 对 `tradestatus=0` 行**一律强制 `volume=0.0` lots**（而非仅 `COALESCE` 原值），这样既能过 `loader_contract`（`volume>=0`），又能让 ChinaAEngine `_inactive_equity_bar`（`volume<=0` 拦成交，`engines/base.py:139-147`）正确拦截停牌交易。 |
| 8 | 把角色 `CREATE ROLE`/`GRANT` 写成 QS `src/qstock_cli/sql/039_*.sql` 迁移文件（方案 A 提议） | **危险架构错误**。QS `src/qstock_cli/ddl.py:10-20` `ensure_schema` 无版本记账，每次运行都把全部 36+ 个 `.sql` 重放一遍；`scheduler.py` 的 `_ensure_schema_for_write` 在 **14+ 处** CLI 写命令（行情/财报/行业采集）启动前调用。若采集账号非 superuser/无 CREATEROLE 权限，重放角色 DDL 会直接报「数据库建表失败」并中断生产采集。角色脚本必须独立放在 **`scripts/` 下由 DBA 手动 psql 执行**，绝不进 `ensure_schema` 链。 |
| 9 | 认为 `ALTER ROLE ... SET default_transaction_read_only=on` 或「超户 + 会话只读 options」就是防写安全边界 | **不充分**。实测 `pg_settings` 中 `default_transaction_read_only` 的 `context='user'`（USERSET），普通用户连接后可自行 `SET ...=off`。真正的安全边界只能是 **非超户角色 + 仅 GRANT SELECT 的表级 ACL + 无 schema CREATE 权限 + 强密码**；会话 readonly 和 DSN options 只是应用层防误写双保险。另实测当前 `pg_default_acl` count=0、表 `relacl` 为 NULL（PUBLIC 无默认表级 SELECT），显式 GRANT 后 ACL 真实生效。 |
| 10 | 只改 `market_data.py:_emit` 白名单和 `calendars.json` 加 `a_share:XSHG` 就能让 `get_market_data` 与 `backtest` 自动披露 `data_as_of` / `partial` | **不成立**。`get_market_data`（`market_data_tool.py:317-335`）走 `fetch_market_data_json` → `_fetch_market_data_direct`，**不经过** `service.bars`/`describe_coverage`；`backtest` 直接消费 `loader.fetch` 的 DataFrame，既不跑 `describe_coverage` 也不跑 `_emit`/`calendars.validate`，`runner.py` 也不读 `df.attrs` 写 run card。且 `service.py:230-232` 的 `entry_bytes`（2MiB）检查**即使 `cacheable=False` 也执行**，超限后被 `:247-268` 吞成泛化 `"No usable data from available sources..."`。因此新鲜度披露与严格尾段门禁必须做在 **loader 内部 + runner/market_data 显式返回字段**里。 |
| 11 | 新 source 只需更新 `data-routing/SKILL.md`；`DataConfig` 加字段即可读 env；`_DAILY_ONLY` 限制仅 1D | 三处小错：(a) 根 `agent/SKILL.md:4,75,208` 写有 `25 market-data sources` / `across 25 sources`，被 `agent/tests/test_distribution_skill_manifest.py:104-109` 用 AST `literal_eval` 校验等于 `len(VALID_SOURCES-{'auto'})`，不改必挂 CI；(b) `env_schema.py:124-133` `_load_from_env` **只读 `Field(alias=...)`**，不写 `alias` 环境变量静默失效；(c) `history_router.py:50-55` `_DAILY_ONLY` 给的是 `['1D','1W','1M']`，只需模块级非空 `_INTERVAL_MAP={'1D':'day'}` 即可让 `inventory()` 正确报告 `1D/1W/1M` 而不误报全 9 种周期。 |
| 12 | 申万行业区间转换传 ISO `'YYYY-MM-DD'` 给 `out_date='2262-01-01'` 或把参数命名为 `source` | `industry_loader.py:213-214` 用 `pd.to_datetime(..., format='%Y%m%d', errors='coerce')`——ISO 日期会静默变 **NaT**，导致 `in_date` 全丢（coverage=0）或 `out_date` 变永久开放区间；`in_date/out_date` 必须转 **`YYYYMMDD`**（末期 `out_date=None` 由 `:220` `.fillna(_OPEN_ENDED)` 处理）。且两函数已有参数 `src='SW2021'`（`src` 指分类版本），新参数须命名 `provider`；两函数均 keyword-only，且 `load_industry_frame` 返回单 frame 而非 tuple。 |

---

## 4. 目标架构图与数据流

```mermaid
flowchart TD
    subgraph QS_SIDE["q_stock 侧（唯一写方与运维边界，Vibe 不改代码）"]
        CLI["qstock CLI（行情采集/重锚/迁移唯一写方）"]
        DB[("PostgreSQL qstock_prod（41 张 public 表）<br/>行情停在 20261223 / 本机无 launchd")]
        ROLE["DBA 手动执行 scripts/vibe_qstock_ro_role.sql<br/>角色 vibe_qstock_ro（非超户、仅 8 表 SELECT）"]
        ROLE --> DB
        CLI --> DB
    end

    subgraph VT_PG["Vibe 侧（只读消费者）"]
        POOL["psycopg2 连接池（懒加载 lazy import）<br/>session readonly + autocommit + statement_timeout=5s"]
        POOL -->|"SELECT（pkey 批量）"| DB

        subgraph L1["行情主链路 source='qstock'"]
            QL["backtest/loaders/qstock_loader.py<br/>1) 代码/指数白名单分流、裸码与 YYYYMMDD 转换<br/>2) 窗口级门禁：flag=2 + 非 pending + preclose 连续性≤2bp<br/>3) tradestatus=0 强制 volume=0 lots；Decimal→float<br/>4) strict freshness 尾段检查、attrs 打标"]
        end

        IDX["index_daily（000300 等 9 指数）<br/>服务基准 000300.SH，stamp raw"]
        POOL --> QL
        POOL --> IDX
        IDX --> QL

        subgraph OTHER["局部扩展域（全部只读直连 PG）"]
            SM["stock_list → search_symbol A股本地候选插前<br/>+ universe 预检 helper"]
            FS["_fetch_qstock_statement → get_financial_statements<br/>当前快照展示（非 PIT），回退 Eastmoney"]
            IND["sw_industry_class/meta → industry_loader<br/>provider='qstock'（默认 tushare）"]
        end
        POOL --> SM
        POOL --> FS
        POOL --> IND

        XSHG["本地 exchange_calendars XSHG<br/>法定/未来日历 + 最近已收盘 session 计算"]
        CALJ["calendars.json: a_share → XSHG"] --> XSHG
        XSHG --> QL
    end

    QL -->|"@register → loader_read（4~8票/批，cacheable=False）"| GW["Vibe 消费入口"]
    GW --> BT["backtest runner<br/>（直调 loader.fetch 拿 DataFrame，不经 HistoryStore）"]
    GW --> GMD["get_market_data<br/>（max_rows=0 防抽稀，顶层输出 data_as_of/freshness）"]
    GW --> HTTP["HTTP POST /data/bars<br/>（codes≤8, max_rows 1..1000）"]
    GW -. 可选小范围缓存 .-> HS["HistoryStore（非主路径；仅连续在市小 universe）"]
```

**主数据流原则**：PG 只读 SELECT → loader 内完成类型/代码/单位/质量门禁转换 → DataFrame 直接进 backtest / gateway，不经过 LLM JSON 上下文、不经过 MCP 子进程、不写入新的 Vibe 持久镜像库。

---

## 5. 跨域前置：PG 只读角色、连接池与依赖（Vibe 不做 DDL）

### 5.1 受限角色方案（前置阻塞项，需 QS 维护者/DBA 配合）

现有 `QS scripts/mcp_pg_role.sql` **不可直接使用**（已逐行+SQL 核实）：
- 本机 `pg_roles` 无 `qstock%` 角色；超级用户 `noasasme` 绕过 ACL。
- 脚本 `required_tables`（`:13-53`）含 4 张 `qstock_prod` 中不存在的表（`overseas_daily, index_minute60, consensus_forecast, stock_fund_flow`，实测 `to_regclass` 全为 NULL），会在 `:83` `RAISE EXCEPTION` 中止回滚；GRANT 列表（`:255-291`）也引用这 4 张不存在的表。
- 脚本要求会话先设 `qstock.expected_database`（`:63-69`）；白名单不含 `stock_list`、`stock_daily_raw`、`stock_qfq_event`（这三张只在存在性检查 `:44-46` 出现），反而给 `news_items`/`conclusions` 授了 `INSERT/UPDATE`（`:293`）。

**推荐落地方式**：
- **位置**：由 QS 维护者在其仓库 **`scripts/vibe_qstock_ro_role.sql`** 新增独立运维脚本（仿 `mcp_pg_role.sql` 风格，但**不依赖** `mcp_pg_role.sql` 的 `qstock.expected_database` 设置，不引用不存在的 4 张表），由 DBA 用 psql **手动执行一次**。
  - **严禁**放进 `QS src/qstock_cli/sql/`（会被 `ddl.py:10-20` `ensure_schema` 与 `scheduler.py` 的 `_ensure_schema_for_write` 在每次采集时全量重放，非超户采集账号将报错中断采集）。
  - 若 QS 不愿入仓，备选是运维仓库/部署文档中的独立 SQL 脚本——原则同样是由 DBA 手动执行，Vibe 同步/加载进程绝不自动建角色或 GRANT。
- **角色权限规格**：
  - `CREATE ROLE vibe_qstock_ro LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 8;`（密码在库外通过 `psql -v` 或 `ALTER ROLE ... PASSWORD` 注入，**绝不写入 git**）。
  - `GRANT CONNECT ON DATABASE qstock_prod TO vibe_qstock_ro;` + `GRANT USAGE ON SCHEMA public TO vibe_qstock_ro;`。
  - **精确 GRANT SELECT 仅 8 张表**（覆盖 v1 行情、指数、主数据、财务展示、行业全部查询）：
    `stock_daily_qfq, index_daily, stock_list, income_statement, balance_sheet, cash_flow_statement, sw_industry_class, sw_industry_meta`。
  - **明确不授**：`stock_daily_raw`（v1 不支持历史 raw，无需读）、`stock_qfq_event`（仅审计参考、代码不依赖）、`stock_minute60_*`（0 行）、`market_snapshot`（v1 主数据用 `stock_list` 即可，减少权限面；若后续主数据交叉校验需要再单独追加）、`qfq_backfill_commit`、`collection_log`（若 freshness 只用 `max(trade_date)` 则不需要；如运维要查台账可只读追加 `collection_log`）、`news_items`/`conclusions` 等全部其余表；**不设置 `ALTER DEFAULT PRIVILEGES`**。
  - `ALTER ROLE vibe_qstock_ro SET statement_timeout = '5s';` 与 `SET default_transaction_read_only = 'on';`（作为默认值便利，**不当作安全边界**——安全边界是 SELECT-only ACL）。
- **验收必须用非超户实测**（不能用超户 `SHOW transaction_read_only` 代替）：
  - 正向：8 张表 `SELECT ... LIMIT 1` 全部成功。
  - 负向：`SELECT count(*) FROM stock_daily_raw` / `stock_qfq_event` / `news_items` 均报 `permission denied for table`；对任一白名单表执行 `INSERT/UPDATE/DELETE`（含 `WHERE false`）报 `permission denied`；`CREATE TABLE public.acl_probe(x int)` 报权限/只读错误且不残留表。
  - 执行前后确认 QS `git status` 无改动、CLI `_ensure_schema_for_write` 路径不含角色脚本。

### 5.2 Vibe 连接层配置与依赖

- **新增依赖**：VT 当前 `pyproject.toml` / `agent/requirements.txt` / `requirements-lock.txt` **均无任何 PG 驱动**（已 grep 核实 `psycopg` 无匹配）。新增 `psycopg2-binary>=2.9,<3` 到 `pyproject.toml` 与 `agent/requirements.txt` 并更新 `requirements-lock.txt`。
  - **懒加载防静默未注册**：`psycopg2` 在连接工厂函数内 lazy import，**不在 loader 模块顶层 import**（`registry.py:126-127` `_ensure_registered` 会静默吞 import 异常，导致 `VALID_SOURCES` 有 `qstock` 而 `LOADER_REGISTRY` 没有，触发 `loader_health.coverage_errors()` 报 `unregistered:qstock`）。
- **环境配置**（`agent/src/config/env_schema.py:222` `DataConfig`，全部显式写 `alias`，因 `_load_from_env` 只认 alias）：
  - `qstock_pg_dsn: str = Field(default="", alias="QSTOCK_PG_DSN")`（空串=未配置，`is_available()` 直接 False；**DSN 含密码，绝不写日志、诊断消息或 gateway cache key**）。
  - `qstock_statement_timeout_ms: int = Field(default=5000, ge=100, le=30000, alias="QSTOCK_STATEMENT_TIMEOUT_MS")`（小于 gateway 默认 `source_timeout=6s`，保证慢 SQL 由 PG 先取消，避免 gateway 超时后后台线程仍挂着查询）。
  - `qstock_connect_timeout_s: int = Field(default=3, ge=1, le=15, alias="QSTOCK_CONNECT_TIMEOUT_S")`。
  - `qstock_pool_max: int = Field(default=4, ge=1, le=16, alias="QSTOCK_POOL_MAX")`。
  - `qstock_strict_freshness: bool = Field(default=True, alias="QSTOCK_STRICT_FRESHNESS")` 与 `qstock_max_tail_lag_sessions: int = Field(default=2, ge=0, le=10, alias="QSTOCK_MAX_TAIL_LAG_SESSIONS")`（理由见 §7.4）。
  - `qstock_allow_pending: bool = Field(default=False, alias="QSTOCK_ALLOW_PENDING")`（默认 False 硬拒 pending；仅供研究显式 opt-in，开启时仍须过连续性检查）。
- **连接参数与池化**：模块级惰性 `ThreadedConnectionPool(minconn=1, maxconn=qstock_pool_max, dsn=..., connect_timeout=3, options="-c default_transaction_read_only=on -c statement_timeout=5000", application_name="vibe_qstock")`；借出后 `conn.set_session(readonly=True, autocommit=True)`（`autocommit=True` 避免纯 SELECT 残留长事务/快照阻碍 QS VACUUM），归还前检查 `conn.closed`、异常连接丢弃。`is_available()` 捕获一切异常，执行轻量探活（如 `SELECT to_regclass('public.stock_daily_qfq'), to_regclass('public.index_daily')` 加一次 `WHERE stock_code='600519' LIMIT 1` 走 pkey），不抛异常。

---

## 6. 五个核心域精确映射与改造点

### 6.1 域 1：证券主数据（Security Master）

**源表**：`stock_list`（5,583 行，PK `stock_code`；仅 `stock_code text, stock_name text, source text, updated_at timestamp` 4 列）。旁证：`sw_industry_class` 代码集合不用于主数据名称。

**字段映射表**：

| qstock_prod 列 | 类型 | 单位/格式 | 样例值 | Vibe 目标字段/约定 |
|---|---|---|---|---|
| `stock_code` | text PK | 6 位裸码 `^[0-9]{6}$`（0 行不符） | `'600519'` / `'000001'` / `'920000'` | `symbol`：`6*→.SH`（2,320 只）、`0*/3*→.SZ`（2,906 只）、`920*/4*/8*→.BJ`（357 只，实测均为 `920*`）；反向 `code.split('.')[0]` |
| `stock_name` | text NN | 中文名称 | `'贵州茅台'` / `'平安银行'` / `'*ST美丽'` | `name`（`search_symbol` 候选键 `name`） |
| `source` | text | `'baostock'`（5,224）/ `'akshare'`（359） | `'baostock'` | 内部来源记录；候选 `source` 标 `'qstock_pg'` |
| `updated_at` | timestamp | 批次更新时间（baostock 全为 `2026-12-12 10:55:45`） | `2026-12-12 10:55:45` | 诊断字段 `src_updated_at`（证明主数据新鲜度滞后） |
| —（无列） | — | 前缀派生 | — | `exchange`：`'SH'`/`'SZ'`/`'BJ'`（与 `_eastmoney_candidate` 字段对齐核实后再决定是否放入候选 dict，见下） |

**Vibe 落点与改造点**：
1. `search_symbol`（`agent/src/tools/symbol_search_tool.py`）：
   - 现状：`execute` 在 `:351-365` 先 `candidates.extend(_search_eastmoney(...))` 再 Yahoo 等；`_merge_candidates`（`:1019-1053`）按 `symbol` 去重保留 **first-seen**，后续同名来源放 `also_from`；顶层 envelope `source` 固定为 `'symbol_search'`。
   - 改造：新增内部只读 helper `_search_qstock_local(query, limit)`：纯数字 query 走 `stock_list_pkey` 精确/前缀查询（`WHERE stock_code = %s` 或 `stock_code LIKE %s` + `LIMIT`），文本 query 走 `stock_name ILIKE %s`（5,583 行小表 Seq Scan 毫秒级，`LIMIT 25`）。返回结构对齐 `_eastmoney_candidate`（`:824-869`，`{symbol, name, market:'a_share', type, source:'qstock_pg'}`）。
   - 接线：在 `:351` 组装候选列表时，**仅当查询目标是 A 股代码/中文名且本地库可用**（或未指定 market 时附加）把本地候选插到 `candidates` **最前面**（保证 `source='qstock_pg'` 成为 first-seen），PG 异常时静默回退原 Eastmoney 链，外层 envelope `source` 保持 `'symbol_search'`，在 `sources` 统计中加 `'qstock_pg'` 状态。
2. **Universe 预检 helper**（供回测调用方先清洗 `codes`，避免撞 `runner.py:2554` 整单失败）：在 `qstock_loader.py` 模块暴露 `filter_qstock_universe(codes, start_date, end_date) -> tuple[list[str], dict[str, str]]`，一次批量 SQL（走 pkey）返回可服务代码清单与被拒代码原因（混合 flag、pending、非 `[036]`、窗口内 0 行）。
3. **不接 `get_stock_profile`**：Vibe `stock_profile_tool.py:289-327` 仅支持海外 Yahoo；`stock_list` 无 `list_date/delist_date/status/简介`，强塞会产生大量空字段。`ipo_calendar` 实测 0 行无法补上市日期。

**陷阱与披露**：
- **幸存者偏差**：QS `baostock_adapter.py:48-67` 只保留 `status=='1'` 在上市沪深股，剔除全部退市股（名称含「退」0 行）。`stock_list` **不能**用于构建历史时点无幸存者偏差股票池（PIT 回测 universe 仍走 Tushare/现有源）。
- **股票池不一致**：`stock_list` 有 357 只 BJ 无 qfq 行情；`301639` 在 qfq 有 1 行（`20261223`，close=82.82, preclose=28.08, open=84.0，`value_origin='upstream_qfq'`）却不在 `stock_list`；`stock_list` 内 `002717/688121/688496` 因长期停牌最新行分别止于 `20261211/20261203/20261210`。
- **ST 标签非 PIT**：`stock_name` 含 ST 197 个是 2026-12-12 静态名称；日线 `is_st` 在 20261223 的 5,224 行中仅 1 行非 0/NULL（NULL 5,223 行），**不可用于筛 ST**。

---

### 6.2 域 2：交易日历（Trading Calendar）

> **2026-12-30 更新注记**：用户已拍板在 PG 自建全市场交易日历**物理表** `vibe.trade_calendar`（A/HK/US 三列 `is_open_*`、每年完整 365/366 行、半日市算开市 `is_open=1`，覆盖 1990–2027 含未来日期），详见 §12.2 与 §12.3 **K5**。本节「Vibe 运行时本地 `exchange_calendars` 日历 + `index_daily` 历史对账」继续适用于 Vibe 内存日历与 `HistoryStore` `calendar_version` 稳定性，PG 物理表则供统一 SQL 查询、跨市场交易日对齐及 A 股新鲜度基准。

**数据源决策（双层）**：
- **法定与前瞻日历 = 本地 `exchange_calendars` 的 `XSHG`**（Vibe `pyproject.toml` 已声明 `exchange-calendars>=4.13.2,<5`，本机实测 4.13.2 可构造 `XSHGExchangeCalendar(start, end, side='left')`）。覆盖库内最后日期之后的未来日期，不受 QS 代码硬编码 `_MARKET_CLOSURES` 只到 2026 年（`QS src/qstock_core/utils/dates.py:20-90`）的限制。已实测 XSHG 认为 `2026-12-24/25/28/29` 均为 A 股交易日（圣诞节非 A 股休市），证明库停在 `20261223` 是采集停摆而非休市。
- **历史已发生交易日佐证 = `index_daily WHERE index_code='000001'`**（上证指数，`source='tencent'`，共 **8,781** 行，`19901219–20261223`，周末 0 行；2012 全年 243 天与 qfq 实际 distinct `trade_date` 双向差集=0；索引 `index_daily_code_date_key(index_code, trade_date)` / `idx_index_daily_code`）。
  - **绝不用 `399001`**：8,745 行里含 **45 个周末异常行**（40 周六+5 周日）。
  - **绝不用 `ipo_calendar`**：实测 0 行，且它是 IPO 日历而非交易日历。

**字段映射表**：

| qstock_prod 列 | 类型 | 单位/格式 | 样例值 | Vibe 目标/用法 |
|---|---|---|---|---|
| `index_daily.trade_date` | text | `'YYYYMMDD'` | `'20261223'` | 转 ISO `'2026-12-23'`，历史已入库开市日基准与新鲜度对账 |
| `index_daily.index_code` | text | 6 位指数裸码（9 个白名单指数） | `'000001'` | 固定 `'000001'`（注意与个股平安银行 `'000001.SZ'` 区分，代码映射分 `index_code_to_symbol` 显式表） |

**改造点**：
- `agent/src/data_gateway/calendars.json:12-18` `markets` 增加 `"a_share": "XSHG"`。
  - 效果：在线 `gateway.bars` → `describe_coverage`（`agent/src/data_gateway/historical.py:380-435`）对网格匹配的票给 `coverage_verified=True`；对长停牌后段缺行（如 `002717` 止于 `20261211`）、区间内 IPO、或尾段超过 `20261223` 的票，`calendars.validate`（`calendars.py:194-200`）抛 `CalendarCoverageError` 并被 `describe_coverage` 捕获降级为 `status='partial', coverage_verified=False`（安全，不阻断 HTTP 200 数据返回）。
  - 代价：HistoryStore `_normalize`（`history_router.py:275-281` 7 天容差 + 严格 validate）遇到这些票会 chunk failed。因此**只在小范围连续在市票缓存场景使用 HistoryStore**（见 §7.1/§7.5）。
  - 同步检查既有 `test_gateway_calendars.py` 是否断言了 `a_share` 无映射返回 `calendar_unavailable`，按新映射更新测试预期。
- 沪深北节假日一致，共用 `XSHG` 足够（不引入 XSHE 复杂度）。

---

### 6.3 域 3：行情（Market Bars，日线 qfq 为主）

#### 源表现状与字段映射表（`stock_daily_qfq`，13,152,637 行，5,227 只裸码，20120104–20261223）

索引仅 `stock_daily_qfq_pkey(stock_code, trade_date)` 与 `idx_stock_daily_qfq_date(trade_date)`。所有查询必须带 `stock_code = ANY(%s)` 走 pkey（EXPLAIN 实测 `Index Scan using stock_daily_qfq_pkey`）。

| PG 列 | PG 类型 / psycopg2 Python 类型 | 单位/口径（已实测） | 样例值（600519, 20261217） | Vibe loader 输出映射 |
|---|---|---|---|---|
| `stock_code` | text | 6 位裸码（非 `sh.600519`、非 `600519.SH`） | `'600519'` | 入参 `'600519.SH'`→`'600519'`；dict key 保持请求原始 code |
| `trade_date` | text | `'YYYYMMDD'`（不是 date，禁与 `'YYYY-MM-DD'` 字典序混比） | `'20261217'` | `pd.to_datetime(..., format='%Y%m%d')` 成 naive `DatetimeIndex(name='trade_date')` |
| `open/high/low/close` | `numeric(30,10)` → **`Decimal`** | 元/股，**前复权乘法价**（BaoStock `foreAdjustFactor` 分段乘子） | close=`1486.400328`（12/18 为 `1516.44`） | **必须显式 `float()`**（`Decimal` 会被 `_normalize` isinstance 拒）；列名不变；OHLC 包络校验 |
| `preclose` | `numeric(30,10)` → `Decimal` | 元/股，**已在 qfq 尺度**（非除权日≈昨日 qfq close；除权日为除权参考价，尾差≤0.00067 元） | `1488.38612738`（12/18 为 `1486.40`） | 额外输出 `pre_close`（下划线！ChinaAEngine `base_price_fields=('pre_close',)`，`engines/base.py:704` 靠它算除权日涨跌停基准） |
| `volume` | bigint → `int`（停牌可 NULL） | **原始股数，不随 qfq 复权调整**（12/17 与 raw 同为 2,390,963） | `2390963` | **股 → 手：`/100.0`**（float，不取整，如 `23909.63` 手）；`tradestatus=0` 行**一律强制 `0.0`**；`volume_units={'a_share':'lots'}` |
| `amount` | float8 | **万元，原始未复权成交额**（`amount*10000/volume` = 未复权 VWAP 元/股） | `361659.625484`（万元） | **默认不进 OHLCV 输出**（与 `tushare.py:353-357` 一致）；`fields` 显式请求时 `amount_k = amount * 10.0`（万元→**千元**，对齐 `factors/base.py:485` VWAP 与 `cost_replay.py:71` 硬编码千元/手），并设 `df.attrs['amount_unit']='k_cny'` |
| `adjustflag` | smallint | `2`=前复权（主体），`3`=不复权混入（全表 6,759 行 / 58 只票） | `2` | 窗口门禁：请求窗口内出现 `adjustflag<>2` 整票拒读（不静默滤 3） |
| `tradestatus` | smallint | `1` 交易 / `0` 停牌（全表 0 共 309,519 行） | `1` | 内部判断 volume 置零用；`pre_close` 或停牌行 OHLC 保持平价供网格 |
| `turnover_rate` | float8 | `%`（0.791 即 0.791%，未复权真实换手率） | — | 可选 `fields` 包含时原样输出为 `turnover_rate`（注意 `fields` 透传限制，见下） |
| `is_st` | smallint | 增量行几乎全 NULL（12/23 NULL 占 5,223/5,224） | `None` | 不输出、不用于筛 ST |
| `value_origin` | text | `'upstream_qfq'`/`'local_reanchor'`/`'raw_identity'` | `'local_reanchor'` | 辅助诊断，不单独作为拒票条件（混合票尾部 16 行 `raw_identity` 已由窗口连续性/`adjustflag`/锚检查覆盖） |
| `qfq_anchor_date` | text | 批次/除权锚日期（可 NULL：全表 62,800 行 NULL 恰好全在 58 只混合股上） | `'20261218'` | `df.attrs['qfq_anchor_date']`（若窗口内非空 distinct 锚 >1 则拒票 `'mixed_qfq_anchor'`）；**不**把 NULL 锚本身当拒票理由（混合股清洗后的窗口可能有 NULL 锚） |
| `adjustment_status` | text | 非空=`'reanchor_pending'`（当前 9 行/9 股，均在 `20261223`） | `None` | 窗口内非空且 `qstock_allow_pending=False` → 整票拒读 `'reanchor_pending'` |

#### 单位与复权口径关键决策
- **不二次复权**：VT 全仓 `apply_qfq` 生产调用仅 `tushare.py:368`（Tushare loader 内部）与 `factors/universes/csi300.py:163`；`runner.py` 调 `loader.fetch` 不传 `adjustment` 也不外部调 `apply_qfq`。loader 直接返回 `stock_daily_qfq` 原值，设 `df.attrs['adjustment']='split_dividend'` 与 `PRICE_CALIBER_BY_SOURCE['qstock']='split_dividend'`（乘性口径，区别于 tencent/eastmoney A 股 `split_dividend_additive`）。
- **`_check_adjustment`（`market_data.py:274`）与 `wants_raw`（`base.py:205`）保持只放行 `None/'raw'` 不改**。`adjustment=None` 即 qstock 原生 qfq；显式 `'raw'` 时 loader 写 `fetch_errors='adjustment_unsupported'` 且不返回该票（因 `stock_daily_raw` 仅 20261207–20261223 共 **13 个交易日**、67,908 行，无法服务历史 raw；故 `raw_markets=frozenset()`，经 `market_data._raw_route` 也会自动跳过而不调 loader）。
- **成交量未复权（已证实的口径取舍，不再用错误的 `preclose/close` 公式硬算）**：
  - 由于 QS 的 `q.preclose` 已是 qfq 尺度（见 §3 纠错 #3），无法从库内现有列精确恢复逐日 `volume/ratio`（BYD 002594 20250729 拆股日原始 volume 环比恰为 **3.000** 而 qfq close 仅 **+0.37%**）。
  - 决策：v1 **直接输出原始股数 ÷100 的 lots 并显式声明 `volume_basis='unadjusted_shares_in_lots'`**，同时做到三点防误用：
    1. `PRICE_CALIBER_BY_SOURCE` 与文档声明 `volume` 为未复权口径，**量价因子若用 `volume/adv20` 或跨拆股 `delta(volume)` 会有拆股脉冲风险**，此类因子策略应继续用 Tushare 源或仅用 `turnover_rate`（真实换手 %）与成交额容量指标；
    2. 回测引擎本身 `volume` 只用于 `>0` 可成交判断（`engines/base.py:139-147`），`size` 用股数按 `target_notional/price` 计算，引擎收益不被 volume 缩放影响；
    3. 默认 frame 不带 `amount`，避免把未复权尺度 VWAP 与 qfq close 混比；`fields` 开启 `amount` 时明确它是千元真实成交额，配未复权 volume 算出的 VWAP 是**当日真实均价**（落在当日真实价区间而非 qfq [low,high] 区间），文档写明。
- **回测引擎尺度非完全不变提醒**：`ChinaAEngine` 按 `target_notional/price` 算股数再按手取整（主板 100 股、科创 688 起 200 股后 1 股步进）+ `commission_min=5.0` 元（`engines/china_a.py:34-36,166-176`）。qfq 历史价整体乘 `f` 缩小会改变手数舍入残差与最低佣金占比，且「股价<10 元」绝对价策略会失真——这是 Vibe 所有前复权源（含 Tushare `apply_qfq`）共有的特性，非 qstock 独有，但写入文档风险节。
- **涨跌停与 ST 近似边界**：`ChinaAEngine.limit_band` 不按 0.01 元 tick round（`engines/base.py:907-923`），主板 ST 按 10% 模拟（真实 5%）。loader 默认带上 `pre_close` 列能让除权日基准价更准（81 个事件中 58 个除权日 `preclose` 与昨收有尾差，最大 0.000328 元），但引擎 tick/ST 近似属 Vibe 既有引擎行为，不在本接入票内改引擎。

#### 窗口级质量门禁（替代「全历史终身封禁」和「QS commit 放大拒绝」）

1. **Universe 门禁**：非 `^\d{6}\.(SH|SZ)$` 或裸码非 `[036]` 开头（含全部 `.BJ`）→ `fetch_errors[code]='outside_qfq_universe'`，不发 SQL。
2. **批量主查询（pkey 索引）**：一次带 `lookback_start = start_compact - 45 天` 扫 `stock_daily_qfq` 算 `lag(close)`，外层过滤 `trade_date >= start_compact`（保证窗口首根也能做 `preclose` 连续性比对；限制 `ANY(%s)` 小批 codes 防大查询超时——实测跨 800 股×10 年 LATERAL 查询曾超 20s `statement_timeout`，而 300 码×5 年单条查询仅 ~0.55s）。
3. **按票门禁规则（仅针对请求窗口 `[start, end]`）**：
   - 窗口内存在 `adjustflag <> 2` → 拒读 `'mixed_adjustflag_in_window'`。例：`302132` 2024–2025（窗口内 268 行 flag=3）被拒；`001914` 2020–2025（窗口内 0 行 flag=3、1,455 行全 flag=2 且 `preclose` 连续）**放行**。
   - 窗口内存在 `adjustment_status IS NOT NULL` 且 `qstock_allow_pending=False` → 拒读 `'reanchor_pending'`（覆盖当前 9 只 pending）。
   - **价格连续性校验**：窗口内相邻行（含窗口首根对 45 日 lookback 前收）`abs(preclose / prev_close - 1) > 0.0002`（2bp 容差，覆盖 2 位小数参考价尾差）→ 拒读 `'preclose_continuity_break'`（当 `qstock_allow_pending=True` 时降级为警告）。
     - 实测有效性：约 2,000 只票 2024–2025 共 **469,149 行** `preclose/prev_close` 偏差 >2bp 的数量为 **0**（零误伤）；而 9 只 pending 股 12/23 的偏差最高达 **2.36%**，全部被拦。此规则还能兜住「窗口内混入未重锚新行」等任何 DB 层未预见的锚跳变。
   - 窗口内 `qfq_anchor_date` 非空 distinct >1 → 拒读 `'mixed_qfq_anchor'`；窗口内 `tradestatus=1` 且 OHLC 非正/包络违规行剔除计数，剩余不足边界要求则按缺失处理。
4. **`self.fetch_errors = {}` 每次内层 `fetch` 开头重置**（`@register` 包装的 `loader_read` 在 `reads.py:252,260` 跨批累积 `fetch_errors`，不清会串批次污染）。
5. **DB/超时/查询异常必须 raise（不塞 `fetch_errors`）**：连接失败、SQL 超时、权限错误等直接抛异常，让 `loader_read`/`gateway.read` 记 source 故障或 transient，避免 PG 宕机被伪装成「全体缺票」。

#### 指数代码分流（解决默认基准 000300.SH 缺失问题）

- 默认 A 股基准 `'000300.SH'`（`agent/backtest/benchmark.py:31`）。因 `qstock` 加入 `_NO_NETWORK_FALLBACK_SOURCES`，`benchmark.py:134-146` 设 `source_bound=True, allow_fallback=False`，直接用同一 loader `fetch(['000300.SH'])`。若只查 `stock_daily_qfq`（`'000300'` 在个股表 **0 行**），基准返回 None，`engines/base.py:1252` **静默退化为策略自身等权基准 `benchmark_kind='equal_weight'`**（而非 `:1282` `'external'`）。
- 因此在 `qstock_loader.fetch` 开头用 `registry._A_SHARE_INDEX_CODE`（`registry.py:330`：`^(?:000\d{3}\.SH|399\d{3}\.SZ|899\d{3}\.BJ)$`）分流指数代码：查 `index_daily WHERE index_code = ANY(%s) AND trade_date BETWEEN %s AND %s`（走 `index_daily_code_date_key`），映射回显式指数 symbol（`000xxx→.SH`、`399xxx→.SZ`；`index_daily` 只有 9 个白名单指数，非白名单指数写 `fetch_errors='index_not_available'`）。指数列 `open/high/low/close` 为 `real`（float 直转）、`volume` 为 `bigint`（保留原值并注明指数成交量口径以源为准），`df.attrs['adjustment'] = 'raw'`（`registry.py:375-379` 对 A 股指数 `price_caliber` 也返回 `'raw'`，保持一致，避免混口径警告）。

#### Backtest 缺票语义与显式部分宇宙选项

- 默认保持 fail-closed：`source='qstock'` 且 `codes` 含被拒/缺行票时 `runner.py:2554-2558` 抛 `NoAvailableSourceError`（错误消息会列出 missing symbols；loader 的 `fetch_errors` 原因供预检与日志）。
- 提供两个配套改造：
  1. 模块函数 `filter_qstock_universe(codes, start_date, end_date)` 供用户在调用回测前清洗 codes；
  2. `BacktestConfigSchema` 增加显式 `allow_missing_codes: bool = False`（默认 False），在 `runner.py` 计算 `missing` 后的 `:2554` 之前分支：当 `allow_missing_codes=True` 且 `len(data_map) > 0` 时记录 warning，并把 `skipped_codes` 及 `loader.fetch_errors` 对应原因写入 run card / 结果 provenance，继续回测；存活为 0 仍抛错。**绝不**靠移出 `_NO_NETWORK_FALLBACK_SOURCES` 去触发 Tushare 在线补票（会混窗口锚 qfq 与 qstock 锚 qfq）。

---

### 6.4 域 4：公司行为（Corporate Actions）——**明确不接 qstock_prod**

> **后续决策更新（2026-12-30，用户拍板后）**：本节结论仅指「不把 QS 库内残缺公司行为数据接入」。经用户确认，公司行为属于**关键业务域**，改由**我方在自己的 PG 内补建独立表并自建同步写入方**（不动 QS `public` 表），详细设计见 **§12.3 K1**；未建表前的过渡期仍遵循本节规则（qfq 回测不重复计现金股息）。

- **库内事实（SQL 实测）**：
  - `stock_qfq_event` 仅 **81 行 / 81 只股**，`ex_date` 仅 `20261207–20261222`，`fore_latest` 全为 `1.0`，`event_factor = fore_prev/fore_cur` 范围 `0.952514–1.0`（全是小现金分红级别乘子，`event_factor<0.85` 为 **0** 行）。2012–20261206 历史分红在此表 count=0。
  - 字段只有 `(stock_code, ex_date, fore_latest, event_factor, source, created_at)`：**无现金分红每股金额、无送转股数比、无配股比例/配股价、无 record_date、无 pay_date**。
  - 4 张旧影子表 `stock_adjust_factor / stock_daily_hfq / stock_factor_state / stock_daily` 均 **0 行**；`stock_adjustment_switch_state` 唯一行 `mode='legacy'` 是退役开关；`stock_daily_raw` 仅 20261207 起 13 个交易日（无法用 qfq/raw 比值反推早期公司行为）。
  - QS 在线 fuyao 有 `dividend_per_share / per_share_bonus`（`fuyao_adapter.py:1303-1335`）但明确「只读，不落库」且无 `pay_date`/`record_date`。
- **Vibe 需求对照**：`agent/src/paper/corporate.py:50-55,116-127` 与 `paper/matching/corporate_actions.py:41-43` 需要 `splits numerator/denominator`、每股现金分红、currency、`payDate`，且明言 `'Cash dividends are NEVER detected heuristically'`；`run_card.py:267` 缺 pay_date 时 entitlement 只挂应收不计购买力。
- **决策**：
  - **不建** qstock 公司行为表，**不读** `stock_qfq_event` 当公司行为源（角色也不授权），**不改** `paper/corporate.py`（继续 Yahoo events / config.corporate_actions）。
  - 回测域通过 qstock 前复权价格序列隐式吸收分红送转跳空（price return 连续）；明确告知用户：**用 qfq 价回测时不得在策略层再重复计现金股息**；同时 qfq 是缩放后历史价，不能直接当真实成交价回算历史持仓份额。
  - 若未来需要完整历史公司行为事件流（分红送转配股 + record/pay_date + 2012 前未复权价），作为 issue #1 下独立的**外部补源 research/decision 票**（候选：Tushare `dividend` 等），或推动 QS 将 fuyao corporate-actions 带完整字段落库后再单独立票。

---

### 6.5 域 5a：财务三表（含 PIT）——**回测 enrich 不接；仅接 LLM 工具非 PIT 快照展示**

> **后续决策更新（2026-12-30，用户拍板后）**：本节全部阻塞只针对 QS 现有三表（原地 UPSERT、伪 PIT 日期、字段缺口），结论仍然成立——**不把 QS 三表喂给回测 `fundamental_fields`**。但用户已确认「财务 PIT」属于可在 PG 内补表建设的关键域：由我方自建 append-only 版本化 PIT 财务表（对齐 Tushare `_SCHEMAS` 与 `f_ann_date`），实现独立 `PgFundamentalProvider` 接入回测 enrich，详见 **§12.3 K2**。LLM 展示部分维持本节不变。

#### 为什么不接回测 `enrich_price_frames_with_fundamentals`（法官与实测共同证实的硬阻塞）

1. **法定截止日把 FY 与次年 Q1 钉在同一 `_pit_date` 导致年报 100% 被吞 + YTD 断崖**：QS 规则（`QS src/qstock_core/read_model/financials.py:102-113`）`0331→0430, 0630→0831, 0930→1031, 1231→次年0430`，因此 `20241231 FY` 与 `20250331 Q1` 同为 `20250430`。Vibe `tushare_fundamentals.py:398-457` 按 `['_pit_date','_end_date_parsed']` 排序后单次 `pd.merge_asof` 整行覆盖：验证者实跑原版函数（600519 真实行）发现 `2025-04-29` 面板为 `income_end_date=20240930, total_revenue=1.2078e11`（Q3 累计），`2025-04-30` 直接跳到 `income_end_date=20250331, total_revenue=5.0601e10`（Q1 累计）——**全年没有任何一天可见 FY 1,709 亿元营收**，且流量值从 Q3 YTD 断崖跳到 Q1 YTD（机械 -58%）。
2. **字段级 Hybrid 在单 timeline 接口下数学无解**：`enrich` 每表只调一次 `provider._query_pit_cut`、用单一 `point_in_time_column`（`tushare_fundamentals.py:385-386`）生成一条 timeline 做一次 `merge_asof`。两源分行 concat 会在新行生效后把另一源字段冲成 **NaN**（实测 2025-04-03~04-29 `total_revenue` 变 NaN，04-30 后 `revenue` 变 NaN）；coalesce 成一行共用较早日期会把 PG 字段提前到 Tushare `f_ann_date` 可见，**造成前视**。
3. **伪 PIT 标签 + 残余重述前视**：三表 `ON CONFLICT (thscode, report_period, report_type) DO UPDATE` 原地销毁重述前旧值（`QS src/qstock_cli/repository.py:1635-1637`），现存全部行是 **2026-12-22 一次性回填**，无 `ann_date/f_ann_date/update_flag`；`report_date_ms` 被跨年重填（p50 滞后 413 天，39,217 组共享时间戳；非年报标准后缀行中 report_date_ms 晚于法定截止日的达 **77,197/77,389 = 99.75%**）。即便把可见日改为法定截止日**次一交易日**消除「截止日晚间披露当天可见」的 1 天前视，也仍无法消除「用 2026 年重述后的库值回答 2025 年历史 as_of」的前视。把它填进 `f_ann_date` 列是误导性伪 PIT 凭证。
4. **财务历史短与字段缺口**：仅覆盖 `20190331–20260930`（约 7.5 年，min 前 0 行）；缺 `fina_indicator` 整表（`029` SQL 注释 O3 不落库）、缺扣非净利 `profit_dedt`（A 股 ST 筛选 `min(n_income, profit_dedt)` 做不了）、缺归母权益（`holder_equity_total` 含少数股东且 24 行会计恒等式异常、4,676 行 `total_current_assets` 银行正常 NULL）、缺期末现金余额 `c_cash_equ_end_period`；`quarterly` 为 **YTD 累计**而非单季。合并报表 vs 母公司口径未在上游元数据显式证明（QS 请求只传 `thscodes, period, limit`，`report_type` 存的是入参 `'annual'/'quarterly'` 而非 Tushare 报表类型代码——**严禁写 `AND report_type='1'`**）。

→ **结论**：`engines/base.py:562` 的 `TushareFundamentalProvider()` 与 `runner.py` 回测 `fundamental_fields` 路径**完全不改**（不设 `fundamental_source` 开关，不建 `QstockFundamentalProvider`）。回测财务 PIT 默认保留 Tushare 真实 `f_ann_date` 链路。若未来确要 PG 财务进回测，须单独立 research 票解决 TTM/单季转换、双独立 timeline 按列合并和严格重述版本表。

#### 可接部分：LLM `get_financial_statements` 工具当前快照展示（明确标 `point_in_time=False`）

**字段映射表（单位万元 → 元，全部 `×10000.0`；`basic_eps` 本身元/股不乘）**：

| Vibe 输出/展示字段 | PG 表.列 | PG 类型/单位 | 换算后单位 | 样例（600519.SH） | 备注 |
|---|---|---|---|---|---|
| `ts_code` | `thscode` | text（`600519.SH`） | — | `'600519.SH'` | 与 Vibe ts_code 格式天然一致 |
| `end_date` | `report_period` | text（`YYYYMMDD`） | — | `'20251231'` | 仅保留标准季末后缀 `0331/0630/0930/1231` |
| `revenue`（营业收入） | `income_statement.operating_income` | float8 / **万元** | 元（×1e4） | `16883810.251479万 → 1.688381e11` | 实为 fuyao `MBRevenue` 营业收入（**不**映射为 `total_revenue`） |
| `operate_profit` | `income_statement.operating_profit` | float8 / 万元 | 元（×1e4） | — | — |
| `n_income`（含少数净利） | `income_statement.net_profit` | float8 / 万元 | 元（×1e4） | `8531032.48万 → 8.531032e10` | 对应 Tushare `n_income`（含少数股东损益） |
| `parent_net_profit`（扩展列名） | `income_statement.parent_holder_net_profit` | float8 / 万元 | 元（×1e4） | `8232006.71万` | 无歧义命名，供展示归母净利 |
| `basic_eps` | `income_statement.basic_eps` | float8 / 元每股 | 元/股（**不乘**） | `51.53` | — |
| `total_assets` | `balance_sheet.assets_total` | float8 / 万元 | 元（×1e4） | — | — |
| `total_liab` | `balance_sheet.total_debt` | float8 / 万元 | 元（×1e4） | — | `total_debt` 实测为负债合计 |
| `holder_equity_total`（原名展示，勿当归母） | `balance_sheet.holder_equity_total` | float8 / 万元 | 元（×1e4） | — | 含少数股东权益；标注可能含 24 行源异常 |
| `n_cashflow_act` | `cash_flow_statement.act_cash_flow_net` | float8 / 万元 | 元（×1e4） | `6152204.50万` | — |

**工具接缝与精确行为**：
- 新建 `_fetch_qstock_statement(code, statement, period)`（放 `agent/src/tools/financial_statements_tool.py`，仿 `_fetch_cvm_statement :388-445`）：
  - 键映射显式字典：工具层 `statement ∈ ('balance','income','cashflow')` → PG 表/QS statement；`statement='indicators'`（**工具默认值**，`:842-857`）直接返回 `None` 回退 Eastmoney。
  - `period` 合法值为 `'annual'/'quarter'`（`_VALID_PERIODS`），映射为 SQL `report_type`：`period='annual'` → 对 `1231` 优先 `annual`，无 `annual` 时回退 `quarterly` 且 `fiscal_period='Q4'`（**已实测全库有 70 组 12/31 仅有 `quarterly Q4` 无 annual 的资产负债表**，涉及 `688560.SH` 等 10 只科创票，QS 官方 `_annual_rows` 也做此回退）；`period='quarter'` → `report_type='quarterly'`，明确标注 `value_basis='YTD_cumulative'`（YTD 累计，与 Eastmoney 口径差异在 envelope 声明，或自行按同年度差分 Q2=H1-Q1、Q3=Q3cum-H1 并标 `single_quarter_diff`——推荐与 QS `query_financials` 对齐做单季差分并在返回中注明口径）。
  - SQL `WHERE thscode = ANY(%s) AND right(report_period,4) IN ('0331','0630','0930','1231')`（走 `idx_*_code(thscode)` 索引；排除实测三表各 **26 行** `920*.BJ` 非标准报告期脏行），按 `report_period DESC` 排序，附 `cutoff_date`（QS 法定截止日，仅作参考字段）与 `report_date_ms` 原始值（可选审计列，注明不可信）。
  - 返回 `result` dict 内含 `{'periods': [...], 'point_in_time': False, 'value_version': 'latest_restated_snapshot', 'amount_unit': 'CNY元', 'pit_basis': 'not_point_in_time_upsert_overwrite', 'report_type_note': ...}`。返回 `None` 表示本地无该票/该期数据，**绝不返回 None 后被 `if "error" in result` 炸掉**（先判 `result is not None`）。
- 修改 `execute`（`financial_statements_tool.py:842-891`）把 A 股从共用的 `else:` 拆出：
  ```text
  elif market == 'a_share':
      result = _fetch_qstock_statement(...)  # 内部 try/except 返回 None 或 dict，不向外抛
      if result is not None:
          source = 'qstock_prod_pg'   # 顶层 source 由 execute 局部变量决定（:892 附近）
      else:
          result = _fetch_eastmoney_statement(...)
          source = 'eastmoney'
  ```
  `hk` 继续走原 `else:` 不变；后续 `fit_records` 分页与 `TOOL_RESULT_LIMIT` 控制完全复用现有机制（单页 <10K 字符）。

---

### 6.6 域 5b：估值（Valuation）——**不接 qstock_prod 历史面板**

> **后续决策更新（2026-12-30，用户拍板后）**：本节「不读 QS `market_snapshot`、严禁把 4 天截面 ffill 成历史」继续有效。但「历史日频个股估值」已被用户归为可在 PG 补表的关键业务域：自建 `vibe.stock_valuation_daily` 并作为 `load_valuation_panel` 的本地优先数据源，详见 **§12.3 K3**。

- **实测事实**：`market_snapshot` 本质是看盘实时信息快照表（22 列含 `latest_price`、`volume_ratio` 量比、`pe_ratio`/`pb_ratio`），当前库内 22,331 行，仅覆盖 **4 个交易日**（`20261211/20261217/20261218/20261221`，12/11 后跳过 12/14–16），每日约 5,583 行；`pe_ratio` 在 tencent 源下是 **pe_ttm** 口径（`tencent_adapter.py:19,655`），约 **30.9%** 行 `pe_ratio<0`（亏损股负市盈率），`pb_ratio` 出现口径异常跳变（600519 在 20261217→18 价格仅 +0.29% 而 PB 从 6.97 跳到 7.92，+13.6%）；`market_cap/float_cap` 单位万元；无 `ps_ttm`、`dv_ttm`、静态 `pe`。字典规定 `realtime_section_no_backfill` 拒绝历史回补（`dictionary.md:203`）。`sw_board_valuation` 是 **板块级**（L1/L2 共 162 个板块 × 4 天），不是个股估值。
- **Vibe 接口**：`valuation_loader.py:38` `VALUATION_FIELDS=('pe','pe_ttm','pb','ps_ttm','dv_ttm')`，`load_valuation_panel`（`:219-321`）在线调 Tushare `daily_basic` + BaoStock 回退，对齐 index **不 ffill**。
- **决策**：
  - **不改 `valuation_loader.py` 默认路径**，不接 `val:*` 回测面板；保留 Tushare/BaoStock。
  - **严禁**把 4 天截面 ffill/bfill 成历史日频估值（严重未来函数）。也不在本票里额外发明截面展示接口（避免范围蔓延）；未来若用户要「最新截面 PE/PB 旁证」，另开小工具需求。

---

### 6.7 域 5c：申万行业分类（Industry Classification，含 PIT）——**可选 `provider='qstock'` 区间映射，默认 Tushare**

> **后续决策更新（2026-12-30，用户拍板 5c）**：QS 的申万 Excel 成分更新滞后且缺 `out_date`，用户指定**直接从 Tushare doc 335（`index_member_all`）取申万行业分类（含 PIT）**。定稿改为**自建物理表 `vibe.sw_industry_member` + `vibe.sw_industry_dict`**（Tushare 源，含真 `in_date/out_date` 与北交所），同名视图改指向这两张表、**不再读 QS `public.sw_industry_class`**；详见 **§12.3 K8**。

- **源表实测**：`sw_industry_class` 12,929 行，`source_system` 全 `'sw'`，PK `(source_system, stock_code, board_code, effective_date)`，覆盖 **5,934** 只股、**553** 个 `board_code`（**全部是 L3 三级码**，12,929/12,929 join meta 均为 level=3），`effective_date` 为 `date` 类型（ISO `'1990-01-01'.. '2026-10-14'`），**无 `out_date`**。3,914 只股票有多行历史（如 `000001`：`440101` 自 1991-04-03 → `480101` 自 2014-02-21 → `480301` 自 2021-07-30）。`sw_industry_meta` 796 行（`industry_code char(6), name text, level smallint`：level 1=38 码、2=197、3=561），全部 `board_code` join `meta.industry_code` 失配为 0，同一 `(stock_code, effective_date)` 多 board_code 组数为 0。`stock_list` 中 5,583 股有 **5,575** 只在 sw 表中（8 只完全无行业行）。
- **映射算法（复刻 QS 官方 as-of 语义）**：
  - 按 `stock_code` 分区、`ORDER BY effective_date, board_code` 排序，用窗口函数 `lead(effective_date)` 取下一行生效日：`in_date = effective_date`，`out_date = next_effective_date`（最后一行 `out_date = None` 表示开放区间）。这与 QS `_SW_CLASS_AS_OF_SQL`（`WHERE effective_date <= d ... ORDER BY effective_date DESC, board_code DESC` 取首行，`QS read_model/repository.py:742-763`）在半开区间 `in_date <= d < out_date` 下等价。
  - `board_code` 是 **L3** 码：L1 code = `left(board_code,2)||'0000'`、L2 code = `left(board_code,4)||'00'`，按 level join `sw_industry_meta.industry_code`（`trim` 处理 bpchar 定长）取 `name`。Vibe `industry_loader` 返回**行业名称字符串**矩阵（不是代码矩阵），与现有 `attach_cn_sector` 下游接口一致。
  - **格式转换硬要求**：传给 `industry_loader` 区间投影逻辑的 `in_date/out_date` 必须是 **`YYYYMMDD` 字符串**（`effective_date.strftime('%Y%m%d')`），`out_date` 末期为 `None`——因为 `industry_loader.py:213-220` 用 `format='%Y%m%d', errors='coerce'`，传 ISO 会全变 NaT。
  - 入参 SQL 传 **6 位裸码**（`symbol.split('.')[0]`）`stock_code = ANY(%s)`；生成结果时把 `stock_code` 映射回 `.SH/.SZ/.BJ`（注意 `sw` 表含 4 个 `83/87` 开头旧 BSE 码 `832317/833874/833994/874090` 不在 QS `bse_code_map.csv` 里、不在 `stock_list`，转换 `.BJ` 后不会在 A 股请求 universe 中命中，无害；不要用指数映射函数混用）。
  - 投影复用 `industry_loader.py:213-233` 现有 `np.lexsort` 与 `in_ns <= d < out_ns` 循环，保证与现有 Tushare 分支输出结构、tie-break 和 `coverage = .notna().any(axis=0).mean()`（`:244`）完全一致。

**改造点（修正前案接口错误）**：
- `agent/backtest/loaders/industry_loader.py`：给 `load_industry_frame_with_coverage` 和 `load_industry_frame` 增加 **`provider: str = 'tushare'`** 参数（不叫 `source`，避免与已有 `src='SW2021'` 混淆），两个函数均保持 keyword-only 签名；`provider='qstock'` 时忽略 `src` 的 SW2021 语义或记录说明，`load_industry_frame` 返回单 DataFrame、`load_industry_frame_with_coverage` 返回 `(DataFrame, coverage)`。默认 `'tushare'` 行为 100% 不变。
- `agent/src/factors/universes/sources.py:129-155` `attach_cn_sector`：
  - 现状：无 `source` 参数；覆盖率 `< 0.9`（`_CN_MIN_SECTOR_COVERAGE`）时**仅不挂 `sector` tag，并不回退 Tushare**；`:148` `_meta['sector_source']` 硬编码 `'tushare index_member_all SW2021 L1'`。
  - 改造：增加 `provider: str = 'tushare'` 参数；当 `provider='qstock'` 时显式 `try` 调 qstock 分支，若抛异常或 `coverage < 0.9` **真实执行回退**调用原 Tushare 分支，并把 `_meta['sector_source']` 设为实际来源（`'qstock sw_industry_class (effective_date intervals, mixed SW vintages)'` 或 `'tushare index_member_all SW2021 L1'`），绝不谎报来源。
  - 调用方 `sources.py` 上游注入配置（如 env/config 开关，默认 `'tushare'`）。

**已知数据质量局限（必须披露，不夸大 PIT 纯净度）**：
- **多版本 L1 混杂与残留旧码**：`sw_industry_meta` 混合 SW2008/2014/2021 名称（38 个 L1 码含 7 个旧版一级码；且有同名不同码 `260000` 与 `640000` 均叫「机械设备」）。实测按官方 SQL as-of：在 `2015-06-01` 截面 2,864 股分布 **34 个 L1 code**（其中 21 股挂在 6 个更旧一级码上）；`2021-12-31` 截面 4,862 股中仍有 **25 股**留在旧一级码（`210000` 采掘与 `740000` 煤炭并存）。原因：`effective_date` 是 L3 `board_code` 的计入日而非该股 L1 快照切换日，L3 码不变就不产生新行。因此 `industry` qstock 分支本质是「**个股 L3 归属史 + 当时版本前缀近似的行业标签**」，不保证单一 SW 版本纯净截面；用于 `attach_cn_sector` 时以名称分组可能产生极小旧版桶，opt-in 前需知晓，默认保持 Tushare。
- 覆盖率参考：实测 `2021-01-04` 对当日有 qfq 的 3,932 股命中 3,930（99.95%），`2026-12-21` 对 5,224 股命中 5,219（99.90%）——注意该 coverage 是「全窗口至少 1 个非空标签」而非逐日覆盖。
- 名称现代合并（如 `220000` 统一显示「基础化工」套用于早年）、写端 `replace_board_classification`（`QS qstock_cli/repository.py:1372`）按 `source_system` **整体 DELETE+INSERT**（上游 xls 若裁剪历史行会丢历史）、`max(effective_date)` 停在 `2026-10-14`（更新于 2026-12-11）。

---

## 7. Issue #1 五个悬而未决问题的明确决策建议

### 7.1 同步入库 vs 只读直连/视图 → **只读直连 PG 为主，不做全市场同步镜像**
- **决策**：主链路在请求时直连 `qstock_prod` 只读 SELECT（`qstock_loader`），不往 Vibe 持久化复制全市场行情，也不建跨库 SQL 视图抽象。
- **理由**：
  - QS CLI 已经把预算好的 qfq 写好，复制 1,315 万行没有新增信息量，反而引入双写一致性维护负担。
  - HistoryStore 结构性装不下全市场：`jobs >= 32` 硬上限（`history_store.py:352-353`）× 100 codes/job（`history_router.py:114-115`）= **最多同时容纳 3,200 票**（全市场 5,227 票需 53 个 job）；默认配额 256MiB（实测全量 gzip OHLCV-only ≈286MiB、含 amount ≈390MiB）与 30 天未访问删除（`history_store.py:34,240-267`）；`_normalize` 7 天首尾边界容差（`history_router.py:275-281`）让年中 IPO/退市股年份 chunk 确定性失败且不自动恢复。
  - **回测根本不读 HistoryStore**：`runner.py` 直接调 `loader.fetch` 取 DataFrame；`history_data` 工具 `rows` 固定 **25 行/页**且无 CSV 导出（600 万行约 24 万次工具调用）；`panel_feed.py` 只支持 USD/.US/raw。
  - 自建 4GiB 双时态 SQLite 镜像估算 15–18 人日且当前源处于停滞状态，离线镜像非当前刚需。
  - **唯一例外**：小范围（几十个连续在市标的）可用 HistoryStore 当可选加速缓存（条件见 §7.3），不进 MVP 默认配置。

### 7.2 单写者边界 → **PG 写权 100% 归 QS CLI；Vibe 全链路只读，不回填、不建 DDL**
- `qstock_prod` 唯一写方是 QS `qstock` CLI（`QS docs/adr/0022-cli-writes-mcp-reads.md`）。Vibe 只持有非超户 `vibe_qstock_ro`（SELECT-only ACL、NOINHERIT、NOBYPASSRLS、CONNECTION LIMIT 8）+ 会话 `readonly=True, autocommit=True` + `statement_timeout=5000`。
- Vibe 不执行任何 DDL/迁移（包括不在 `ensure_schema` 链塞角色 SQL、不在 loader 运行时自动 `CREATE ROLE`），不注册行情采集调度，不在读失败/缺数据时触发 QS 抓取或回填。
- 会话 `default_transaction_read_only=on` 仅为防误写双保险（实测该 GUC `context='user'` 可被用户 SET 关闭），真正安全边界靠表级 ACL。上线验收必须用非超户跑负向 `INSERT/CREATE` 用例。

### 7.3 qfq 重算下的缓存一致性 → **主路径零跨请求缓存；`_compatible` 按锚 fail-closed；可选小缓存整组失效**
- **源特性**：QS qfq 锚定最新除权事实，新除权日 T 把该股所有 `trade_date<T` 的 OHLC/preclose 乘 `f_T`（round 10 位）原地改写，`volume/amount` 不变（`QS src/qstock_cli/repository.py:328-362`，ADR 0021:20）。600519 实测 20261218 事件 `event_factor=0.983069`，此前 3,632 行全变 `local_reanchor` 且锚推进为 `'20261218'`，之后 4 行为 `raw_identity`。因此**不同锚的数据绝不能只 append 尾段拼接**。
- **主路径（直连 loader）**：
  - 单次 `fetch` 在单条 SQL 的 READ COMMITTED 语句快照内读完该股整个请求区间，单帧内部价格水平一致；loader 内做 `qfq_anchor_date` 单值断言 + 2bp `preclose` 连续性检查兜底。
  - **禁用一切跨请求行情缓存**：qstock loader 不走 `cached_loader_fetch` parquet 缓存；`service.py:381` 把 `'qstock'` 并入 `local` 判定（`cacheable=False`），不进 60s gateway 结果缓存；`_NO_NETWORK_FALLBACK_SOURCES` 杜绝跨源 chunk/标的混拼。
- **HistoryStore 兼容层防御（即便只作可选小缓存也要改）**：
  - `market_data.py:623-625` `_emit` attrs 白名单扩入 `'qfq_anchor_date'`、`'data_as_of'`（`history_router._normalize` 的 `meta={**provenance,...}` 会自动带入 chunk meta），`history_store.py` `read` provenance 白名单同步加这两键。
  - `history_router.py:200-225` `_compatible` 增加：只要任一侧 `source=='qstock'` 或存在非空 `qfq_anchor_date`，要求两侧 `source` 相等**且** `qfq_anchor_date` 相等（`None` 与 `'20261201'` 不相等，防止 NULL 锚绕过；qstock 与非 qstock 永不兼容）。
  - 可选小缓存使用纪律：显式 `source='qstock', interval='1D'`（绝不默认 `'5m'`），仅放连续在市票；建议一小组票一 job 便于失效；刷新前用 `DISTINCT ON (stock_code) stock_code, qfq_anchor_date ... ORDER BY stock_code, trade_date DESC`（pkey 尾部定位）做锚探针，锚变化即 `store.delete(job)` 后整组重建（HistoryStore 无按 symbol 局部删 chunk 接口），**绝不**在旧 job 上续跑 append；需保留的数据集 `pin` 并调高 `quota_bytes`（合法 4MiB–10GiB）。

### 7.4 freshness / 回填与校验 → **表实际水位 + XSHG 已收盘 session；默认严格尾段拦截 + 非 gateway 出口显式披露**
- **水位指标**（全部索引级）：
  - 主水位：`SELECT max(trade_date) FROM stock_daily_qfq`（`idx_stock_daily_qfq_date` 反向 Index Only Scan，实测 ~0.008ms）。单票最新日：`WHERE stock_code=%s ORDER BY trade_date DESC LIMIT 1`（pkey 反向定位）。
  - **严禁**用 `qfq_backfill_commit.max(committed_at)` 当日常水位：该表 5,300 行只记 backfill 提交（`frequency` 全 `'d'`，日常 append 不写 commit，`QS repository.py:369-393`），实测 `max(committed_at)=2026-12-17 21:46`，比实际 `max(trade_date)=20261223` 落后 4 个交易日。
  - `collection_log`（有 `(section, trade_date)` 索引，若角色后续追加授权才用）只作运行佐证：实测 20261223 `section='stock_daily_qfq'` `sum(rows)=5,215` 而当日 qfq 实际 **5,224 行**（差 9 恰为当日 `tradestatus=0` 停牌行），且聚合段 `section='stock_daily'` 状态为 `error` 而子段为 `ok`——**不能拿 `collection_log.rows` 对账行数**。角色未授 `collection_log` 时 freshness 不依赖它。
- **滞后计算与拦截**：以 `exchange_calendars` XSHG 最近一个**已收盘** session（`Asia/Shanghai` 当前时间 <15:30 时不计当日）为基准 `expected_last_closed`，`lag_sessions` = `(db_max_date, expected_last_closed]` 内 XSHG session 数。当前库 `db_max_date='20261223'` vs `expected_last_closed='2026-12-29'`（在 2026-12-30 午间时点）→ `lag_sessions=4`（缺 12/24、12/25、12/28、12/29）。
  - 请求 `end_date <= db_max_date`（纯历史回测）：正常服务，附 `data_as_of` 与 `source_lag_sessions`（库停采不影响 2012–2025 历史区间内部的完整度判断，长停牌/边界缺口由连续性/边界如实反映）。
  - 请求 `end_date > db_max_date`：默认 `qstock_strict_freshness=True` 且超出部分的已收盘 XSHG session 数 > `qstock_max_tail_lag_sessions`（默认 2）→ 相关 codes 拒读 `'stale_tail'` 并进 `fetch_errors`/`_diagnostics`（不回退在线源）。尾段超出 ≤2 个 session 时返回现有行并带 stale 警告。`qstock_strict_freshness=False` 仅作显式宽松模式。
- **披露必须落在非 gateway 出口也能看到的通道**（纠错 #10）：
  - `get_market_data`（走 `market_data.py` 直连 JSON，不走 `describe_coverage`）：在 `market_data.py` 直连返回 payload 顶层注入 `_freshness = {source, data_as_of, expected_last_closed_session, lag_sessions, stale}`（数据源为 loader frame attrs 汇总），并在 `_emit` provenance 中带 `data_as_of`。
  - `backtest`：在 `runner.py` 数据加载完成后显式从 `data_map` 各 frame 读取 `df.attrs['data_as_of']` / `'qfq_anchor_date'` / `'volume_basis'` 汇总写入 `DataFetchResult` / `run_card` provenance（`runner.py:2468-2475, 2574-2585` 附近），并当 `data_as_of < end_date` 时写显式 warning 字段。
  - 在线 `gateway.bars`/`/data/bars`：经由 `calendars.json` 的 XSHG `describe_coverage` 对尾段缺 session 自然输出 `partial`。
- **回填与校验责任**：历史回填由 QS 侧工具承担（`morning` T+1 兜底、`qfq-refresh`/`qfq-catchup`），Vibe 不实现回填器。对账校验采用：新鲜度 SQL 水位比对 + 单票 `preclose` 连续性检查 + 财报/行业域不做行数盲对账（用业务键唯一约束与抽样 SQL 对拍）。因 QS 无 schema 版本表（`ensure_schema` 每次全量重放 DDL），`is_available()` 每次轻量探活 `to_regclass` 与必需列，缺表/缺列返回 False 而不抛未捕获异常。

### 7.5 接入入口与路由优先级 → **原生 loader + 显式 `source='qstock'` 第一优先；不进 auto 链；MCP 仅可选诊断**

| 入口 | 是否支持 `qstock` | 路由与优先级规则 | 必须注意的参数/限制 |
|---|---|---|---|
| `backtest`（`backtest_tool` / Python `runner`） | **是（主入口）** | `config['source']='qstock'` → `get_loader_cls_with_fallback('qstock')` 直调 `loader.fetch`（不经 gateway JSON 序列化、不经 HistoryStore） | `fetch` 必须带 `fields=None`；缺票默认 `NoAvailableSourceError`（可用 `allow_missing_codes=True` 显式跳过并记 run card）；默认基准 000300.SH 由 `index_daily` 提供 |
| `get_market_data` 工具 | **是** | `source='qstock'`（`_SOURCE_ENUM = sorted(VALID_SOURCES)` 自动进 enum，`market_data_tool.py:57`）；`adjustment` 省略（=qfq） | 默认 `max_rows=250` 会等步长抽稀（`cap_rows`），取全量必须传 `max_rows=0` 或 `export_csv=True`；CSV 只含 OHLCV（`bar_artifact.py:13` `_BAR_FIELDS`）；顶层看 `_freshness` |
| HTTP `POST /data/bars` / Python `gateway.bars` | **是** | `source='qstock'` 且 `cacheable=False`；`exact_source=False` 也因 `_NO_NETWORK_FALLBACK_SOURCES` 使 `strict=True`/`candidates=['qstock']` 不回退 | `BarsRequest` `codes` ≤8、`max_rows` 范围 **1..1000 默认 100**（传 0 会 422）、跨度 ≤3660 天；默认不带 `pre_close` 以外大字段以控制 2MiB 内 |
| `history_data` / HistoryStore | **可选（非主路径）** | 显式 `source='qstock'`；仅小范围连续在市子集缓存 | 工具 `plan/create` 默认 `interval='5m'`（必须显式传 `'1D'`）；`rows` 固定 25 行/页；Python/HTTP `read(limit≤1000)` 批量读 |
| `auto` 自动链（`FALLBACK_CHAINS['a_share']` 与 `detect_source`） | **v1 不进入** | 保持 `a_share` 默认链 `[tencent,eastmoney,baostock,yahoo,akshare,tushare,local]` 不变；`600519.SH` 的 `detect_source` 仍为 `'tencent'` | 避免本地 PG 故障拖累默认用户；避免 `MARKET_DATA_ORDER_A_SHARE` 已存 7 项排列因多重集不等而全部失效（`registry.py:495-502`） |
| qstock MCP（外部 stdio，`mcp_qstock_*`） | **仅可选诊断，不作数据主链** | 仅在操作员 `~/.vibe-trading/agent.json` 显式配置后注册；不替代 `source='qstock'` | 见下方可选 MCP 配置规范 |

- **可选 stdio MCP 挂载规范（诊断用途，零 VT 代码）**：
  - 配置写在 `~/.vibe-trading/agent.json`（不能走 session API overrides，`sanitize_session_overrides` 会剥离 `mcpServers`；改后需 `invalidate_mcp_specs_cache()` 或新 session）：
    - `command = "/Users/noasasme/Documents/workspace/project_q_stock/q_stock_skills/.venv/bin/qstock-mcp"`, `args=[]`, `type="stdio"`, `toolTimeout=20`；
    - `env`: `{"MCP_PG_DSN": "host=localhost dbname=qstock_prod user=vibe_qstock_ro password=... options='-c default_transaction_read_only=on -c statement_timeout=10000'"}`（注意 QS 21 工具中含 `query_consensus_forecast`/`query_index_minute60` 等读不存在表的坏工具，所以**必须白名单**，且 `get_fundamentals`/`mx_search`/`save_conclusion`/`baostock_lock` 有联网/写库/写锁副作用必须排除）；`agent.json` 文件权限设 `600`。
    - `enabledTools` 与 `readonlyTools` **同时**精确填写这 7 个远端工具名：`["query_daily_qfq", "query_financials", "query_index_daily", "query_weekly_qfq", "query_snapshot", "query_board_data", "query_collection_log"]`。
  - 为什么要写 `readonlyTools`：QS 21 个工具实测 `readOnlyHint` 全为 0；不配 `readonlyTools` 会被 Vibe `is_undeclared_remote_tool` 判为未声明只读，同 turn 同参重调报 `order_retry_blocked` 且子 agent 排除。配了之后 wrapper `MCPRemoteTool.is_readonly` 仍为 False（`mcp.py:871`），LLM 侧串行执行，适合低频诊断。
  - **治理张力（`guidance.py:35-41`）化解**：`DATA_ACCESS_POLICY` 要求外部 MCP 优先走等价 gateway 工具，仅在「explicitly requested provider 或真正未覆盖能力」时可直用 MCP。我们的主数据面 `source='qstock'` 本身就是 gateway-backed 原生 loader，完全符合优先 gateway 原则；MCP 在 `data-routing/SKILL.md` 中明确标注为「用户显式点名 qstock MCP 查契约/台账时的诊断工具」，禁止在 gateway 超时/冷却时拿 `mcp_qstock_*` 当绕行通道。

---

## 8. 分阶段落地路线（PoC 验证 → 最小可用切片 → 扩展域）

### 阶段 0：权限前置与只读 PoC 验证脚本（约 1–1.5 人日 Vibe 侧 + QS/DBA 协调）

> 说明：PoC 验证脚本在实施阶段作为一次性脚本/集成测试运行；本研究阶段未做任何写库或建角色。若在角色未创建前做临时开发联调，允许使用**仅本次会话**的 `options='-c default_transaction_read_only=on -c statement_timeout=5000'` 只读 DSN，但**上线验收必须用非超户角色通过负向 ACL 测试**。

| PoC | 验证脚本思路 | 明确验收指标（量化断言） |
|---|---|---|
| **PoC-0 ACL 与只读** | DBA 手动执行独立 `vibe_qstock_ro_role.sql` 后，用 `vibe_qstock_ro` DSN 连接执行正负向 SQL | ① `rolsuper=false, rolbypassrls=false`；② 8 张白名单表 `SELECT count(*)` 全成功；③ `stock_daily_raw`、`stock_qfq_event`、`news_items` SELECT 均报 `permission denied`；④ 对白名单表 `DELETE ... WHERE false` 与 `CREATE TABLE public.acl_probe` 均报权限/只读错误且对象不存在；⑤ 跑完后 QS 仓库 `git status` 无新增改动 |
| **PoC-1 数值/单位/无二次复权** | 用最小查询原型拉 `['600519.SH','000001.SZ']` `2026-12-16..2026-12-23`（纯 PG 查询原型，patch 掉 `cn_adjust.apply_qfq` 为抛错桩） | ① 600519 12/17 `close==1486.400328`（`type is float`）、`pre_close==1488.38612738`、`volume==23909.63`（手）；12/18 `close==1516.44`、`volume==33470.04`；② `000001` 12/23 未复权均价 SQL `round((amount*10000/volume)::numeric,4)` = **`12.0406`**（注意 float8 必须 `::numeric`，否则 PG 报 `round(double precision, integer) does not exist`）落在 `[low=11.87, high=12.13]` 内；③ `apply_qfq` 调用次数为 **0**；④ `DataFrame` index `name=='trade_date'`、升序唯一 |
| **PoC-2 窗口级门禁正反例** | 对 `001914`（2020–2025）、`302132`（2024–2025）、`002475`（2026-12-01..23）、`920001.BJ` 分别跑门禁函数；另做连续性 SQL 批量扫 | ① `001914` 2020–2025 **放行**（1,455 行全 flag=2）；② `302132` 2024–2025 拒读且原因含 `mixed_adjustflag`（窗内 268 行 flag=3）；③ `002475` 拒读 `reanchor_pending`；④ `920001.BJ` 拒读 `outside_qfq_universe`；⑤ 2,000 只干净票 2024–2025 连续性误伤率 = **0**（基准 469,149 行 0 违例）；⑥ `EXPLAIN (COSTS OFF)` 全部主查询走 `stock_daily_qfq_pkey` Index Scan，无 Seq Scan |
| **PoC-3 指数基准与新鲜度** | 原型查 `index_daily` 拉 `000300.SH`（2024–2025）并计算 freshness | ① `000300.SH` 返回非空日线（对照 `stock_daily_qfq` 中 `000300` 为 0 行），`attrs['adjustment']=='raw'`；② `db_max_trade_date=='20261223'`、`expected_last_closed_session`（在 2026-12-30 未收盘时点）=`'2026-12-29'`、`lag_sessions==4`；③ 对 `end_date='2026-12-29'` 默认 strict freshness 拒读 `stale_tail`，对 `end_date='2026-12-23'` 放行 |
| **PoC-4 批量性能** | 取 300 只 `[036]` 非混合裸码拉 2021-01-01..2025-12-31 | ① 返回约 **363,600** 行级（以 SQL 同期精确 count 为准）；② 单条 `ANY` SQL + fetchall < **1.2s**、Python 转换 < **0.5s**；③ 经 `loader_read`（默认 4 票/批）调用时单批 < **0.5s**，全部批次不触发 5s `statement_timeout` 与 6s `source_timeout` |

### 阶段 1：最小可用切片（MVP = 行情 qfq 直连 + 指数基准 + 日历 + 路由护栏，约 3.5–4.5 人日）

**要改/新建的文件（精确到点）**：
1. **新建 `agent/backtest/loaders/qstock_loader.py`**：
   - 模块级 `_INTERVAL_MAP = {'1D': 'day'}`（非空，防 `inventory().intervals=None` 被当全周期）；模块顶层**不 import psycopg2**（连接工厂内 lazy import）。
   - `@register class DataLoader`：`name='qstock'`、`markets={'a_share'}`、`requires_auth=False`、`volume_units={'a_share':'lots'}`、`raw_markets=frozenset()`。
   - `is_available()`（不抛异常，轻量 `to_regclass` + `SELECT 1 ... LIMIT 1` 探活）；`fetch(self, codes, start_date, end_date, *, interval='1D', fields=None, adjustment=None)`（**必须含 `fields=None`**）；每次开头 `self.fetch_errors = {}`。
   - 指数分流（`_A_SHARE_INDEX_CODE` → `index_daily` 9 白名单，`attrs['adjustment']='raw'`）与个股 qfq（pkey `ANY(%s)` + 45 日 lookback `lag(close)`、窗口级 mixed/pending/2bp 连续性/多锚门禁、`tradestatus=0` volume=0、Decimal→float、`pre_close`、volume/100 lots、strict freshness 尾段门禁、`attrs` 盖章 `adjustment='split_dividend'`, `quote_currency='CNY'`, `volume_basis='unadjusted_shares_in_lots'`, `qfq_anchor_date`, `data_as_of`, `source_max_trade_date`）。
   - 模块函数 `filter_qstock_universe(codes, start_date, end_date)`；`fields` 非空时支持 `amount`（×10 千元并设 `amount_unit='k_cny'`）和 `turnover_rate`（注：经 `market_data` 路径 `fetch` 不传 `fields`，见 `market_data.py:491-500`，额外列主要经 backtest `extra_fields` 或直调 loader 使用，文档写明）。
2. **`agent/backtest/loaders/registry.py`**：`:36` `VALID_SOURCES` 字面量 set 加 `'qstock'`（保持纯字面量 set 供 AST literal_eval）；`:99-125` `_loader_modules` 加 `'backtest.loaders.qstock_loader'`；`:152-154` `_NO_NETWORK_FALLBACK_SOURCES` 加 `'qstock'`；`:264` `PRICE_CALIBER_BY_SOURCE` 加 `'qstock': 'split_dividend'`。**不改** `FALLBACK_CHAINS['a_share']`、不改 `normalize_saved_source_order`。
3. **`agent/backtest/loader_health.py:50-55`**：`EXCLUDED_PUBLIC_SOURCES` 加 `'qstock': 'local qstock_prod PostgreSQL, populated by qstock CLI'`。
4. **`agent/src/config/env_schema.py`** `DataConfig`：加 §5.2 的 7 个字段（全部带显式 `alias`，含 `QSTOCK_PG_DSN` 等）。
5. **`pyproject.toml`、`agent/requirements.txt`、`requirements-lock.txt`**：新增 `psycopg2-binary>=2.9,<3` 并更新 lock。
6. **`agent/src/market_data.py`**：
   - `:623-625` `_emit` attrs 白名单加 `'qfq_anchor_date'`, `'data_as_of'`（`_check_adjustment`/`_raw_route` 不改）；
   - 在 `fetch_market_data` / `_fetch_market_data_direct` 返回 payload 顶层注入 `_freshness` 汇总（从返回 frames 的 attrs 汇总 `data_as_of`、`source_max_trade_date`、`lag_sessions`、`stale`，无 qstock frame 时不加该键，保持其他源 payload 不变）。
7. **`agent/src/data_gateway/service.py`**：
   - `:381` `local` 判定扩为包含 `params.get('source') == 'qstock'`（`cacheable=False`）；
   - `:230-232` `entry_bytes` 检查对 `not cacheable`（或 `source in ('local','qstock')`）豁免/单独放宽（本地源允许更大响应），并在 `:247-268` 异常转换中把 `str(exc)`（如 `Response exceeds gateway entry limit`）保留进返回 `attempts`/`detail`，不再一律吞成泛化的 `'No usable data from available sources...'`。
8. **`agent/src/data_gateway/history_router.py`**：`:200-225` `_compatible` 增加 qstock 同源且 `qfq_anchor_date` 相等规则（任一侧 `source=='qstock'` 时要求两侧 `source` 相等且 `qfq_anchor_date` 完全相等，None 与日期字符串不等）。
9. **`agent/src/data_gateway/history_store.py`**：`read`（`:715-784`）聚合 provenance 的白名单字段加 `'qfq_anchor_date'`, `'data_as_of'`。
10. **`agent/src/data_gateway/calendars.json:12-18`**：`markets` 加 `"a_share": "XSHG"`。
11. **`agent/backtest/runner.py`**：
    - `BacktestConfigSchema`（`:91` 附近）显式加 `allow_missing_codes: bool = False`；
    - 显式源分支 `:2554` `if missing:` 之前处理 `allow_missing_codes=True` 且 `data_map` 非空的分支（记录 `skipped_codes` 与原因到结果/run card）；
    - 数据加载段（`:2468-2475, 2574-2585`）从 frame attrs 收集 `data_as_of`/`qfq_anchor_date`/`volume_basis` 写入 run card / result provenance（仅在这些键存在时写，不影响其他源）。
12. **`agent/src/tools/market_data_tool.py`**（`:118-132, 150-166` 手写 description）与 **`agent/src/skills/data-routing/SKILL.md`**（`:107-135` Source Overview 表）：加 `qstock` 行与说明（本地只读 PG 原生 qfq、volume=lots 未复权股数手、`max_rows=0` 取全量、非 auto 默认源、非 PIT 锚）；SKILL.md 表格第一列只放精确标识 `qstock`（过 `test_data_routing_sources_subset.py`）。
13. **`agent/SKILL.md`（根目录，极易漏！）**：`:4,75,208` 的 `25 market-data sources` / `across 25 sources` 改为 `26` 并在 `:4` 源列表中加入 `qstock`（否则 `test_distribution_skill_manifest.py:104-109` AST 计数断言必挂）。

**必改与新增测试文件**：
- **新增 `agent/tests/test_qstock_loader.py`**：monkeypatch loader 模块的连接工厂为 fake connection/cursor（按 params 过滤预制行，断言 SQL 含 `stock_code = ANY`、日期紧凑格式、readonly options），调用 `assert_loader_contract(df)`；断言 Decimal→float（`type(x) is float`）、停牌 `volume=0.0`、`pre_close`、volume/100、`adjustment='split_dividend'`、`apply_qfq` 零调用、窗口级 mixed 正反对例（`001914` 2020–2025 放行 / `302132` 2024–2025 拒）、pending 拒、`outside_qfq_universe`、指数代码走 `index_daily` 且 `adjustment='raw'`、strict freshness 尾段拒、DB 异常 raise 不塞 `fetch_errors`。
- **`agent/tests/test_loader_contract.py:17-44`**：`CONTRACT_SUITES` 加 `'qstock': 'test_qstock_loader.py'`（必须含 AST 可识别的 `assert_loader_contract(...)` 顶层调用，见 `:46-59`）。
- **补充/更新现有测试**：
  - `agent/tests/test_loader_health.py` / `test_registry.py` / `test_loader_volume_units.py`（确认覆盖，多数靠上面 registry/health 改动自动通过，补显式断言）。
  - `agent/tests/test_market_data_raw_adjustment.py`：测 `source='qstock'` 请求 `adjustment='raw'` 得 `adjustment_unsupported` 且 `_diagnostics` 无在线源替换。
  - `agent/tests/test_data_gateway_api.py`：`POST /data/bars` `source='qstock'` 200/503/未注册源拒绝、长窗口不触发 2MiB 泛化错误。
  - `agent/tests/test_history_router.py`：`_compatible` 对 qstock 同锚 True、跨锚 False、None 锚 vs 非 None 锚 False、qstock 与 tushare False；`_emit` 白名单透传测试。
  - `agent/tests/test_gateway_calendars.py`：`a_share` 映射 XSHG 后的 1D 验证与缺行 partial 行为（更新任何原先断言 `calendar_unavailable` 的用例）。
  - `agent/tests/test_distribution_skill_manifest.py` 与 `test_data_routing_sources_subset.py`：直接运行验证通过。
  - 回测级测试（新建或加进 `test_qstock_loader.py`）：mock loader 验证 `source='qstock'` 回测 `benchmark_kind == 'external'`（非 `equal_weight`）、`benchmark_ticker == '000300.SH'`、`allow_missing_codes=True` 时记录 `skipped_codes` 而不抛错、默认 False 抛 `NoAvailableSourceError`。

### 阶段 2：局部扩展域（主数据搜索、LLM 财务快照、申万行业；约 4–5.5 人日，可三个小票并行）

| 子包 | 要改的具体文件 | 测试文件与验收点 |
|---|---|---|
| **2a 证券主数据搜索 + 预检 helper**（1–1.5 人日） | `agent/src/tools/symbol_search_tool.py`（新增 `_search_qstock_local`，在 `:351-365` 候选组装处插前；`stock_list` 查询走 pkey 或 5,583 行 ILIKE LIMIT 25；异常静默回退原在线链）；预检 helper 复用阶段 1 的 `filter_qstock_universe` | 更新 `agent/tests/test_symbol_search_tool.py`（或对应 search 测试文件）：断言精确码 `'600519'` 本地候选排前、`also_from` 含 Eastmoney、顶层 `source=='symbol_search'`、PG 抛错时原 Eastmoney 候选不受影响；BJ 候选带后缀 `.BJ` |
| **2b LLM 财务快照展示**（1.5–2 人日） | `agent/src/tools/financial_statements_tool.py`：新增 `_fetch_qstock_statement`（内部捕获所有异常返回 `None`；statement 键映射与默认 `indicators`→None 回退；`period='quarter'`→PG `'quarterly'`；1231 annual 优先、缺 annual 回退 quarterly Q4；过滤非标准季末后缀；万元×10000，`basic_eps` 不乘；附 `point_in_time=False, value_version='latest_restated_snapshot', amount_unit='CNY元'`），改 `execute` 的 `elif market == 'a_share':` 分支并同步设置局部变量 `source='qstock_prod_pg'` | 更新 `agent/tests/test_financial_statements_tool.py`：mock PG 行验证 ×10000 与 EPS 不乘、688560 类 Q4-only 年度 BS 不丢、26 行非标准后缀排除、`statement='indicators'` 回退 Eastmoney、qstock 命中时顶层 `source=='qstock_prod_pg'` 且含 `point_in_time: False`、None 返回不触发 `"error" in result` TypeError、`hk` 分支不变 |
| **2c 申万行业 opt-in**（1.5–2 人日） | `agent/backtest/loaders/industry_loader.py`（两函数加 `provider: str = 'tushare'`，qstock 分支 SQL 传裸码、`in_date/out_date` 转 `YYYYMMDD` 且末期 `None`、L1/L2 派生 join meta 名称、复用现有投影循环）；`agent/src/factors/universes/sources.py:129-155`（`attach_cn_sector` 加 `provider` 参数，实写 `<0.9`/异常回退 Tushare 逻辑，按实际来源写 `_meta['sector_source']`） | 更新 `agent/tests/test_industry_loader.py` 与对应 universe sources 测试：keyword 调用、默认 `provider='tushare'` 行为不变、`000001.SZ` 在 `2014-02-20` vs `2014-02-21` 标签切换（金融服务→银行）、`in/out_date` 不因 ISO NaT 丢行、coverage `<0.9` 确实调用了 Tushare 回退且 `sector_source` 如实记录 |

### 阶段 3：后续独立票（不在本轮承诺内，需单独立项/上游配合）

> **2026-12-30 更新**：以下第 1–3 项（公司行为/未复权价、严格 PIT 财务、历史日频估值）连同无幸存者偏差证券主数据，已被用户确认为**我方在 PG 补表自建**的关键域，具体建表、同步、消费挂接与 W8 拆分票见 **§12.3 与 §12.7**，无需等待 QS 上游改表。第 4 项（离线固定快照镜像）仍为可选独立研究票。

1. **公司行为事件流与历史未复权价补源**：外部源（如 Tushare `dividend`/复权因子）或推动 QS fuyao corporate-actions 完整字段落库。
2. **严格 `f_ann_date` 财务 PIT**：需 QS 三表建立版本观测表（append-only vintage + 可信公告日），或 Vibe 外接 Tushare `f_ann_date` 映射；若要做回测字段混合，需先改造 `tushare_fundamentals.py` 支持分组独立 `merge_asof` 后按列合并与流量 TTM 化。
3. **历史日频个股估值**：需上游引入可回补的 `daily_basic` 等价源（现有 `market_snapshot` 契约禁止回补，只能靠 QS 恢复采集后向后累积，且仍缺 ps/dv）。
4. **离线固定快照镜像（方案 B 缩减版）**：仅当「跨日逐字节复现」成为硬需求且 QS owner 批准本地留存许可后另立 research 票。

---

## 9. 建议拆成的 Wayfinder 子票清单（挂在 Issue #1 map 下）

> Issue #1 本身是 Plan-don't-do 的 map。以下子票按决策/调研/实施拆分，标明类型与阻塞关系；`task` 类票在落地阶段执行，当前 map 阶段只负责把它们发布到 issue tracker。

| 编号建议 | 标题 | 类型 | 阻塞依赖（Blocked by） | 要回答/交付的具体问题 | 阻塞谁（Blocks） |
|---|---|---|---|---|---|
| W1 | 建立 `qstock_prod` 只读受限角色 `vibe_qstock_ro` 与独立 role SQL 运维脚本 | task | 无 | 角色 SQL 放 QS `scripts/` 独立 psql 执行还是运维仓？8 张 GRANT SELECT 表清单是否批准？密码库外交付与轮换流程？DBA 执行人是谁？交付非超户 ACL 正负向验收记录 | W3, W6, W7 |
| W2 | 确认 `qstock` 行情源的路由定位与新鲜度严格度默认值 | decision | 无 | 是否确认 v1 只显式 `source='qstock'`（不进 `FALLBACK_CHAINS` 与 `detect_source`）？`QSTOCK_STRICT_FRESHNESS` 默认 True + 尾段容差 2 session 是否符合产品预期？ | W3 |
| W3 | 实现 qstock 原生 PG DataLoader（qfq 日线 + `index_daily` 指数基准 + 窗口门禁）及全部强制护栏 | task | W1, W2 | 落地 `qstock_loader.py` 及 registry/health/env/依赖/service/`_compatible`/`runner.py`/双 SKILL.md 改动；PoC-1~4 与全量 pytest 护栏全绿；回测 `benchmark_kind=='external'` | W5 |
| W4 | 核实 `qstock_prod` 采集停滞根因、主库身份与持续运行责任 | research | 无 | 本机 `qstock_prod` 是唯一生产主库还是某处快照副本？为何 launchd 无 qstock 任务且 `collection_log` 停在 `2026-12-24 10:53`？QS close(20:30)/morning(08:30) 与手动 `financials-store` 由谁在哪个环境持续运行？恢复后日线新鲜度能否稳定 ≤1 session？ | 生产上线 go/no-go（不阻塞离线开发） |
| W5 | qfq 可变锚下是否引入本地持久缓存（HistoryStore 小缓存 vs 离线快照） | decision | W3 | 直连性能实测是否已满足回测时延？若需 HistoryStore 小缓存，验证 `_compatible` 锚门禁与按锚整组删除重建流程是否够用？若需离线逐字节复现，是否批准镜像方案及 raw 留存的数据许可边界？ | （可选二期镜像任务） |
| W6 | 证券主数据本地增强 `search_symbol` 与历史股票池缺口边界说明 | task | W1 | 本地 `stock_list` 候选插前策略是否覆盖纯代码/中文名查询？357 只无行情 BJ 票在候选中如何标识（或过滤）？文档如何声明幸存者偏差（不做 PIT 历史股票池）？ | — |
| W7 | LLM `get_financial_statements` 接 PG 三表非 PIT 快照展示并确认上游口径 | decision + task | W1 | 与 QS 确认 fuyao 三表是否为合并报表口径、`operating_income` 按营业收入（MBRevenue）展示；`period='quarter'` 展示 YTD 还是差分单季（建议差分单季并标 basis）？确认非 PIT/restatement 标签文案后落地代码与测试 | — |
| W8 | 缺口域补源决策：公司行为（分红/送转/pay_date）、历史日频估值、严格 `f_ann_date` 财务 PIT、无幸存者偏差主数据 | decision（附 research 子项） | 无 | 哪些缺口在 issue #1 验收中允许继续用 Vibe 现有 Tushare/Yahoo/BaoStock 源兜底（推荐默认）？哪些必须外接新源或要求 QS 上游新增落库表（公司行为明细表、估值日表、带版本观测的财报公告表）？各自优先级与投入估算 | 后续独立 epic/票 |
| W9 | 评估申万行业 `provider='qstock'` 历史多版本 L1 混杂对行业中性化的影响并决定是否合入 | research → task | W1（SQL 评估只读） | 2015/2021 截面旧版一级码桶规模与同名不同码（260000/640000）问题有多严重？按 `level1_code` 分组还是仅开放 L3？若可接受再实现 `provider='qstock'`（默认 tushare）+ 真实回退与 `sector_source` 修正 | （可选行业合入任务） |

---

## 10. 风险清单与开放问题

### 10.1 残余风险（按严重度排序）

1. **上游采集停滞与部署责任悬空（高）**：本机 `qstock_prod` 行情与 `index_daily` 停在 `20261223`，相对 2026-12-30 午间最近已收盘日 `2026-12-29` 落后 **4 个已收盘交易日**；`collection_log` 最新 `finished_at='2026-12-24 10:53:38'`，本机 `~/Library/LaunchAgents` 与 `launchctl list` 均无 qstock 任务。若它是某远端生产库的恢复副本，远端 ACL 与采集状态需另行核实。缓解：W4 专票跟进 + 默认 strict freshness 拦截近期尾段 + `_freshness` 显式披露。
2. **受限角色未建（阻塞上线）**：`vibe_qstock_ro` 需 DBA 手动执行独立 role SQL；在角色建成前开发测试不得把超级用户 `noasasme` DSN 当成上线配置，也不得用 `mcp_pg_role.sql` 替代（必在 `:83` 报错且缺 `stock_list` 权限）。
3. **前复权可变锚与非 PIT 价格水平（中高）**：新除权改写全史 OHLC（round 10 位有微尾差），跨天重跑同区间绝对价会变；用 qfq 价不能回算历史真实成交份额；回测手数取整与 ¥5 最低佣金对价格缩放非完全不变；不能在策略层重复计现金股息。
4. **成交量未复权与 VWAP 尺度（中）**：BYD 拆股日原始股数环比 3 倍跳变；`close_qfq * volume` 不是真实成交额；真实成交额用源 `amount`（万元，opt-in 转千元）。量价类因子（`volume/adv20` 等）跨拆股会有脉冲，须在文档和 `volume_basis` 元数据中明确。
5. **涨跌停与 ST 模拟精度（中）**：ChinaAEngine `limit_band` 不按 0.01 元 round（76/81 事件 `preclose*1.1` 非分整数），主板 ST 硬编码 ±10%（真实 5%），且 qstock 无 PIT ST 标签可补。对涨跌停敏感的策略需知悉该引擎近似。
6. **回测全有或全无与用户预期差（中）**：默认 `allow_missing_codes=False` 下任一缺票整单失败；`filter_qstock_universe` 和文档说明必须到位。`get_market_data` 默认 250 抽稀、HTTP `max_rows` 默认 100 上限 1000 也需靠工具描述提示。
7. **财务快照非 PIT 展示误导（中）**：`get_financial_statements` 本地分支显示的是后来 upsert 重述后的最新值，合并报表口径尚未从上游文档确证（W7），且财报最近只到 `20260930`（`financials-store` 不在 close/morning 定时内且手动运行）。已通过 `point_in_time=False`、回退 Eastmoney 与 W7 控制。
8. **申万行业多版本与整体替换（低-中，默认关闭）**：历史截面混旧版 L1 code、meta 名称现代合并、上游 DELETE+INSERT 若裁历史则丢变更；默认 `provider='tushare'` 不受影响。

### 10.2 开放问题（需上游/用户确认）

- `qstock_prod` 是生产主库还是本地快照？远端真实生产库的连接方式与已有角色部署状态？（W4）
- fuyao 三大报表请求未传合并/母公司参数，上游默认返回是否严格为合并报表？（W7）
- QS 维护者是否同意在 `scripts/` 接收独立 `vibe_qstock_ro_role.sql`，以及是否同意恢复定时采集（close/morning）？（W1/W4）
- 若未来必须做「跨日逐字节复现回测」，是否批准本地持久化 raw/估值的合规留存许可？（W5）

---

## 11. 证据索引（精确 file:line 与实测 SQL 结果）

### 11.1 PostgreSQL `qstock_prod` 实测结果（全部只读）

| 主题 | SQL（关键部分） | 实测返回值/样例 |
|---|---|---|
| 会话只读 | `SHOW transaction_read_only`（PGOPTIONS 设置） | `on`（注意同一 `-c` 先 SET default_transaction_read_only 再 SHOW 在同一隐式事务内显示 off，需用 PGOPTIONS） |
| qfq 规模/范围/索引 | `SELECT min(trade_date),max(trade_date),count(*) FROM stock_daily_qfq`；`pg_indexes` | `20120104 \| 20261223 \| 13,152,637`；仅 `stock_daily_qfq_pkey(stock_code,trade_date)`、`idx_stock_daily_qfq_date(trade_date)` |
| distinct 股票数 | PK 递归跳扫 CTE | `5,227` 只（sh6=2,320、sz0=1,494、sz3=1,413，北交所 0） |
| 混合 adjustflag | `count(DISTINCT stock_code) ... adjustflag<>2` | **58** 只、**6,759** 行 `adjustflag=3`；与 9 只 pending 交集 = **0** |
| pending 状态 | `WHERE adjustment_status IS NOT NULL`（全表 9 行非空） | 9 行全为 `'reanchor_pending'` 且 `trade_date='20261223'`：`002475,002673,300475,300641,300643,301556,603194,603589,688045` |
| NULL 锚归属 | `GROUP BY (qfq_anchor_date IS NULL)` 与代码分布 | `qfq_anchor_date IS NULL` 共 **62,800** 行，**100% 属于 58 只混合股**（含各 16 行 `20261202–20261223` `raw_identity`） |
| commit 窗口放大 | `SELECT stock_code,window_start,window_end FROM qfq_backfill_commit WHERE stock_code IN (...)` | `001872/001914/302132/301568/603230` 窗口均为 `20120101–20261201`；`qfq_backfill_commit` 共 5,300 行，`frequency` 全 `'d'`，`max(committed_at)='2026-12-17 21:46'` |
| 600519 重锚对拍 | `stock_daily_qfq q JOIN stock_daily_raw r USING(stock_code,trade_date)` | 12/17 qfq close=`1486.400328`、raw close=`1512`（比 0.983069）、qfq vol=`2,390,963`=raw vol、amount=`361659.625484` 万元、`local_reanchor`、anchor=`20261218`；12/18 close=`1516.44`、preclose=`1486.40`、vol=`3,347,004`、`raw_identity` |
| BYD 拆股与 preclose 尺度 | `002594` 20250728–20250729 | 07/28 qfq close=`110.594638`、原始 VWAP=`337.1871`、vol=`11,705,670`；07/29 close=`111.00306636`、preclose=`110.59460058`（≈昨 qfq close）、原始 VWAP=`111.5950`、vol=`38,735,984`（量比 **3.000**，close 仅 +0.37%）。600519&002594 共 690 行 `abs(q.preclose-prev_qfq.close)` max=**0.000669 元** |
| 停牌全表分布 | `SELECT tradestatus, count(*), count(*) FILTER (WHERE volume IS NULL) ...` | `tradestatus=0` 共 **309,519** 行（`volume IS NULL` 8,875、`volume=0` 300,642，`O=H=L=C=preclose` 不成立 **27** 行；样例 `002500` 20200617 vol=38,945,309 amount=0）；20261223 当日 9 行停牌全 NULL 平价、全市场 `volume=0` 计数 0 |
| 窗口连续性验证 | 约 2,000 只（`600000–601999`）2024–2025 检查 `abs(preclose/prev_close-1)>0.0002` | **469,149 行中 0 行违例**；`001914` 2020–2025 1,455 行全 flag=2、最大偏差 `4.9e-7`；`300641` 12/23 `preclose=12.43` vs 昨 close `12.73`（偏差 -2.36%），close=`12.00`（相对 preclose -345.9bp vs 相邻 qfq close -573.4bp） |
| `stock_daily_raw` 边界 | `SELECT min(trade_date),max(trade_date),count(*) FROM stock_daily_raw` | `'20261207' \| '20261223' \| 67,908`（13 个交易日，5,226 票；较 qfq 仅少停牌无 raw 的 `688121`） |
| 周线与分钟 | `stock_weekly_qfq` min/max/value_origin；分钟表 count | 周线 `'20120106'–'20261218'` 全 `local_derived`（preclose/tradestatus/is_st=NULL，排除 58 混合与 pending 票）；`stock_minute60_qfq` 与 `raw` count 均 **0**；`index_minute60` 表不存在 |
| `stock_list` | `source` 分组与列核查 | 5,583 行 = baostock 5,224（2026-12-12）+ akshare 359（2026-12-11，含 357 只 920* BJ 与 688121/688496）；仅 4 列；ST 名 197、含「退」0；qfq 多 1 只 `301639`（仅 20261223 1 行，O=84.0 C=82.82 preclose=28.08 `upstream_qfq`） |
| 交易日历 | `index_daily` 按 code 统计与周末计数 | `000001` 8,781 行 `19901219–20261223` 周末 **0**（2012 起 3,636 交易日与 qfq 双向差集=0）；`399001` 周末异常 **45** 行；`ipo_calendar` **0** 行；XSHG 实测 `2026-12-24/25/28/29` 均开市 |
| 指数表列型 | `information_schema.columns`（`index_daily`） | 16 列，OHLC 为 `real`、volume `bigint`、amount `float8`；`000300` 在 `20261223` close=3929.45、volume=14,492,767,400；在 `stock_daily_qfq` 中 `'000300'` count=**0** |
| 旧影子表/开关 | count 与 `SELECT * FROM stock_adjustment_switch_state` | `stock_adjust_factor`/`stock_daily_hfq`/`stock_factor_state`/`stock_daily` 全 **0**；开关表 1 行 `mode='legacy', fact_watermark=NULL` |
| `stock_qfq_event` | 聚合与 `600519` 历史查询 | 81 行/81 股，`ex_date` `20261207–20261222`，`fore_latest` 全 1，`event_factor` `0.952514–1.0`（<0.85 为 0）；600519 在 `ex_date<'20261207'` 事件 **0** 行 |
| 财务三表行数/期数 | `count(*), min/max(report_period), report_type` 分布 | income 202,089 / balance 197,425 / cash_flow 201,659；`report_period` 全在 `20190331–20260930`（<20190331 为 **0** 行）；`report_type` 仅 `annual`（全在 1231，38,664 行/表）与 `quarterly`（YTD） |
| 12/31 双行与 Q4-only | annual join quarterly；`1231` 仅 quarterly | 38,664 对 12/31 双行 `operating_income/parent_holder_net_profit` 差异 **0**；仅有 `quarterly Q4` 无 `annual` 的 1231 资产负债表 **70** 组（`688560.SH` 等 10 只科创票），income/cashflow 为 0 |
| 非标准季末后缀 | `right(report_period,4) NOT IN ('0331','0630','0930','1231')` | 三表各 **26** 行，全部属 26 个 `920xxx.BJ`（如 `20240831` 配 `fiscal_period='Q3'`），QS `_disclosure_cutoff` 对其返回 `None` |
| `operating_income` 口径 | `600519.SH` 20231231/20241231/20251231 | `14,769,360.50 / 17,089,915.23 / 16,883,810.25` 万元 = 1476.94 / 1708.99 / 1688.38 亿元（=茅台年报**营业收入**；2024 营业总收入约 1741.44 亿）；2025 `net_profit=8,531,032.48` 万 vs `parent_holder_net_profit=8,232,006.71` 万 |
| `report_date_ms` 失真 | 滞后分位与跨年共享组统计 | income 滞后 p50=**413 天**（min 8，max 2534），上海时区 100% 落在 00:00；39,217 组多报告期共享同一 `report_date_ms`（600519 `20241231` 与 `20251231` 同为 `2026-04-17`）；非年报中 rdate 晚于法定截止日达 **77,197/77,389** |
| 重述覆盖与回填时间 | `created_at` 分布与代码核对 | 三表 `created_at` 全部在 `2026-12-22 09:54–15:18`；`upsert_financial_statement_rows` `ON CONFLICT ... DO UPDATE` 覆盖非键列且 `created_at` 不变 |
| balance 质量 | `assets_total - total_debt - holder_equity_total` | 中位差 `1.455e-11`（197,401 行吻合，说明含少数股东）；24 行偏差 >1 万元（如 `300885.SZ` 20200331）；4,676 行 `total_current_assets` NULL |
| 估值截面 | `market_snapshot` 按 `trade_date` 分组 | 仅 `20261211(5582)/17/18/21(5583)` 4 天共 22,331 行；`pe_ratio` 无 NULL、<0 占 **30.9%**（6,906 行）；`600519` 20261221 `pe_ratio=22.84, pb_ratio=7.84, market_cap=187,628,500`（万元）；`sw_board_valuation` 648 行是板块级 |
| 行业表 | `sw_industry_class` 分组与 join 核对 | 12,929 行全 `source_system='sw'`、5,934 股、553 个 L3 `board_code`（join meta level=3 失配 0）、`(stock_code,effective_date)` 重复组 0、`effective_date` 为 `date` 1990-01-01..2026-10-14；meta 796 行（L1 38 码含 7 旧码、L2 197、L3 561）；`stock_list` 5,583 股中 5,575 在 sw 表 |
| 行业截面混版本 | 官方 `_SW_CLASS_AS_OF_SQL` 口径按日聚合 L1 | `2026-12-21` 当前 stock_list 股票全落 SW2021 31 个 L1（7 旧码挂在 25 只不在 stock_list 股票上）；`2015-06-01` 2,864 股分布在 **34** 个 L1 code（21 股挂旧码）；`2021-12-31` 4,862 股中 **25** 股仍在旧一级码 |
| ACL / 角色 / 权限设置 | `pg_roles`、`to_regclass`、`pg_default_acl`、`pg_settings` | `pg_roles` 无 `qstock%`；`overseas_daily/index_minute60/consensus_forecast/stock_fund_flow` `to_regclass` 全 NULL；`pg_default_acl` count=0、表 `relacl=NULL`（PUBLIC 无默认 SELECT）；`default_transaction_read_only` 的 `context='user'` |
| 采集停滞 | `collection_log` max(finished_at)、launchctl | `max(finished_at)='2026-12-24 10:53:38'`，12-25..30 记录 0 行；`~/Library/LaunchAgents` 与 `launchctl list` 无 qstock |
| 直连性能基准 | 300 裸码 `WHERE stock_code=ANY(%s) AND trade_date BETWEEN '20210101' AND '20251231'` | 返回 **363,600** 行，SQL **~0.55s**、Decimal→float/volume 转换 **~0.16–0.20s**；`max(trade_date)` EXPLAIN ANALYZE 0.008ms（Index Only Scan Backward） |

### 11.2 QS 仓库源码/文档证据（路径相对 `QS = /Users/noasasme/Documents/workspace/project_q_stock/q_stock_skills`）

- `scripts/mcp_pg_role.sql`：`:13-53`（`required_tables` 含 4 张不存在表 + `:44-46` 三张不授权表）、`:63-69`（`qstock.expected_database` 检查）、`:83`（`RAISE EXCEPTION`）、`:205,228-247`（REVOKE）、`:255-292`（GRANT 白名单，不含 `stock_list/stock_daily_raw/stock_qfq_event`）、`:293`（news/conclusions 写权限）、`:340-356`（自检 `allowed`）。
- `src/qstock_cli/ddl.py:10-20` 与 `src/qstock_cli/scheduler.py:880-890`（`_ensure_schema_for_write` 在 `:902..1767` 14+ 处调用）：DDL 全量重放机制。
- `src/qstock_cli/repository.py:275-291`（`upsert_qfq_raw_identity` 写 `is_st=NULL`）、`:318-362`（`reanchor_daily_qfq` 乘 `event_factor` round 10 位更新 OHLC/preclose 与 `qfq_anchor_date`、插事件、清 pending，同事务）、`:62-112`（`replace_daily_qfq_rows` DELETE+INSERT 不写 `stock_qfq_event`）、`:369-393`（`record_qfq_backfill_commit` 仅 backfill 写）、`:1363-1374`（`replace_board_classification` 按 source_system DELETE+INSERT）、`:1632-1637`（财务 upsert DO UPDATE 保留 `created_at`）。
- `src/qstock_core/read_model/daily.py:17-53,55-147`（`_mark_suspension`、Universe 门禁、mixed error 与 pending 返回 envelope；DB 错误返回 `error` 键而非 `message`）、`repository.py:128-156`（`select_qfq_mixed_window` commit 大窗口 join SQL）、`:158-190`（OHLC `format(v,'f')` 字符串化）、`:742-775`（`_SW_CLASS_AS_OF_SQL` 与 L1/L2 substr 派生）、`:904-922`（`FINANCIAL_STATEMENTS[statement]` 键为 `income/balance/cash_flow`）。
- `src/qstock_core/read_model/financials.py:10-16,61-113,335-369`（`report_date_ms_trusted=False`、`_DEADLINE_RULES`、`_disclosure_cutoff` 非 4 季末返回 None、YTD 说明）。
- `src/qstock_core/domain/codes.py:37-91`（`normalize_stock_code` 不认 `sh.600519`/`600519.SH`，`to_baostock_code` 传 `600519.SH` 错拼 `sh.600519.SH`）；`src/qstock_core/utils/dates.py:20-90`（`_MARKET_CLOSURES` 仅 2023–2026）。
- `src/qstock_cli/sql/029_financial_statements.sql:21-24,43-104`（`report_type` 存请求入参、indicators 不落库说明）；`docs/research/2026-12-20-fuyao-field-parity-302.md:183`（`operating_income↔MBRevenue`）；`src/qstock_cli/adapters/fuyao_financials_adapter.py:64,355`（请求参数仅 `thscodes, period, limit`）；`src/qstock_cli/adapters/baostock_adapter.py:48-67`（剔除退市与 BSE）；`src/qstock_cli/adapters/fuyao_adapter.py:1303-1335`（在线分红只读不落库）；`src/qstock_cli/adapters/tencent_adapter.py:19,655`（`pe_ratio` 为 pe_ttm）。
- `docs/adr/0021-raw-qfq-event-reanchor.md:14-20,45-65`、`0030-minute-weekly-frequency-adjustment-split.md:31,40-46,65,69`、`0022-cli-writes-mcp-reads.md`、`0040-factor-domain-fourth-package-and-boundary.md:15`（39 CLI / 21 MCP 为现役）、`0045-alphapurify-subproject-and-isolated-bridge.md`（隔离桥仅用于因子面板 AP IC 验证，非通用行情桥）。
- `src/qstock_mcp/server.py`（21 个 `@mcp.tool()`，无 readOnlyHint）、`src/qstock_cli/factor_staging/pg_export.py:34-56`（`export-pg-snapshot` 强制 REPEATABLE READ 只读 + sha256 前缀，仅导日历/指数/sw，不导个股 qfq）。

### 11.3 Vibe 仓库源码/测试证据（路径相对 `VT = /Users/noasasme/Documents/workspace/github/Vibe-Trading`）

- **注册与路由**：`agent/backtest/loaders/registry.py:36`（`VALID_SOURCES`）、`:66-75`（`@register` 包 `loader_read`）、`:99-127`（`_loader_modules` 静默吞 ImportError）、`:152-154`（`_NO_NETWORK_FALLBACK_SOURCES`）、`:176`（`FALLBACK_CHAINS['a_share']`）、`:264-313,330,348-380`（`PRICE_CALIBER_BY_SOURCE`、`frame_caliber`、`_A_SHARE_INDEX_CODE`）、`:495-502,519-534`（source order 全排列与迁移）、`:631-670`（`get_loader_cls_with_fallback`）。
- **Loader 契约/单位/复权/重采样**：`agent/backtest/loaders/base.py:205-240`（`wants_raw`/`stamp_raw`）、`:386`（`source_interval` 1W/1M→1D）、`:572-624`（`resample_bars`）；`tushare.py:353-357`（OHLCV 投影丢 amount）；`baostock_loader.py:405-412`（股/100 转手不取整）；`cn_adjust.py:60-77`（`ratio=series/series.iloc[-1]`、OHLC*ratio、volume/ratio）；`b3_cotahist_loader.py:38-90`（本地源 loader 模板）；`tushare_fundamentals.py:42-115,144-231,385-457`（`TableSchema`、`point_in_time_column`、`n_income` 白名单、`_query_pit_cut`、`_emit`/`enrich` 单次 merge_asof 与 `end_date>=current_end_date` 过滤）；`valuation_loader.py:38,219-321`（5 字段、不 ffill）；`industry_loader.py:71-90,145-175,213-256`（`src='SW2021'` 参数、`%Y%m%d` `errors='coerce'`、keyword-only 与返回值差异、coverage 定义）。
- **引擎/基准/runner**：`agent/backtest/runner.py:91`（extra allow）、`:222-226`（source 校验）、`:2459-2465`（必传 `fields`）、`:2468-2475,2574-2585`（只记 frame_caliber）、`:2501,2554-2558`（no-fallback 与 missing 抛错）；`agent/backtest/benchmark.py:31,134-146,218-228`（默认 `000300.SH`、source_bound 禁回退、空返回 None）；`agent/backtest/engines/base.py:139-147,631-644,704,907-923,1252,1282`（volume<=0 停牌拦截、`pre_close` 字段、limit_band 不 round、equal_weight vs external）；`agent/backtest/engines/china_a.py:34-36,57-73,104-176`（¥5 最低佣金、round_size 股网格、_blocked_by_limit、ST 10%、科创板/BJ 规则）；`agent/backtest/engines/base.py:521-584`（`_maybe_enrich_fundamentals` 硬编码 Tushare provider，实际行 `:562`）；`agent/backtest/run_card.py:267`（缺 pay_date entitlement）。
- **Gateway / HistoryStore / market_data**：`agent/src/data_gateway/history_router.py:12-67,114-198,200-225,227-305,310-409`（`_DAILY_ONLY`、inventory intervals None 陷阱、4096 parts、`_compatible`、`_normalize` Decimal 拒绝/7 天容差/`meta={**provenance}`）；`history_store.py:34,45,240-267,341-354,643-661,715-784`（256MiB/30 天、32 job 上限、downloaded 状态、read provenance 白名单与 sha256）；`calendars.json:12-18` 与 `calendars.py:87-200`（markets 映射、`CalendarCoverageError`）；`service.py:230-268,370-381`（`entry_bytes` 无条件检查与异常吞没、`:381` local 判定）；`api.py:16-38,112-116`（HTTP codes≤8、max_rows 1..1000 默认 100）；`reads.py:216-292`（`loader_read` 4 票分批、fetch_errors 合并、`managed_reader` 装饰器签名）；`config.py:24,32-35`（2MiB entry、4 codes、6s/15s 超时）；`history_data_tool.py:105-152`（codes maxItems 10000 假上限、默认 interval `'5m'`、rows 25/页）；`market_data_tool.py:57,118-180,317-335`（`_SOURCE_ENUM` 自动派生、max_rows=250、走 `fetch_market_data_json`）；`market_data.py:234-261,274-307,491-500,571-628`（`cap_rows` 抽样、`_check_adjustment`/`_raw_route`、fetch 不传 fields、`_emit` attrs 白名单仅 timezone/timestamp_basis）；`historical.py:121-168,380-435`（strict/baseline、describe_coverage 捕获 CalendarCoverageError 降级 partial）；`bar_artifact.py:13`（`_BAR_FIELDS` 仅 OHLCV）；`guidance.py:3-41`（gateway 优先与外部 MCP 规则）。
- **财务/主数据/行业工具与 MCP**：`agent/src/tools/financial_statements_tool.py:111-112,388-445,842-925`（`_VALID_PERIODS`、`_fetch_cvm_statement` 模板、默认 `indicators`、execute 局部 `source` 与 `"error" in result`）；`agent/src/tools/symbol_search_tool.py:351-365,824-869,1019-1053`（Eastmoney 先插、`_eastmoney_candidate`、`_merge_candidates` first-seen）；`agent/src/tools/stock_profile_tool.py:289-327`（海外 Yahoo）；`agent/src/factors/universes/sources.py:76-155`（估值/行业 attach、`_CN_MIN_SECTOR_COVERAGE=0.9`、低覆盖不挂 tag、sector_source 硬编码）；`agent/src/tools/mcp.py:680-824,871`（keep_alive=False、每调 spawn、is_readonly=False）；`agent/src/tools/spawn_agent_tool.py:156-175` 与 `agent/src/product/tool_invocation.py:205`（`order_retry_blocked`）；`agent/src/config/limits.py:21`（`TOOL_RESULT_LIMIT=10_000`）；`agent/src/config/env_schema.py:124-133`（只读 Field alias）；`agent/src/config/schema.py:387-454` 与 `agent/src/config/paths.py:14-97`、`loader.py:105-145`（MCPServerConfig、`~/.vibe-trading/agent.json|yaml`、`sanitize_session_overrides`）。
- **强制测试护栏**：`agent/tests/test_loader_contract.py:17-59`（`CONTRACT_SUITES` 与 AST `assert_loader_contract`）、`loader_contract.py`（OHLCV 契约允许 volume=0）、`test_loader_health.py:39` 与 `agent/backtest/loader_health.py:50-55,139-152`（`EXCLUDED_PUBLIC_SOURCES`）、`test_registry.py:365-373`、`test_data_routing_sources_subset.py`、`test_distribution_skill_manifest.py:104-109` 与 `agent/SKILL.md:4,75,208`（25 sources AST 计数校验）。

---

---

## 12. 缺口域二次拆解：哪些在 PG 自建补表，哪些保持 Vibe 现有源（2026-12-30 补充）

> **用户决策背景**：用户已确认主方案（`source='qstock'` 直连 PG 只读 QS `stock_daily_qfq`）方向可行，并要求把 §6.4–§6.6 中原本归为「保持在线源/不接」的缺口域进一步拆成两类：
> - **重要、关键的数据域** → **在我方自己的 PG 数据库里补表建设**来支撑业务；
> - **一般的其他领域** → **保持 Vibe 现有项目的源**（Tushare / Yahoo / BaoStock / Eastmoney 在线链与 `HistoryStore` 分钟缓存）。
>
> **纪律声明**：本章只做**方案设计与 DDL 草稿**，遵守 Issue #1「Plan, don't do」。本章全部 DDL **尚未在任何数据库执行**；未修改 QS 仓库任何文件，未写入 QS `public` 任何表。

### 12.1 拆解标准与总览矩阵

**判定「必须在 PG 补表」的三条硬标准（须同时满足）**：
1. **直接决定核心业务正确性**：影响回测账户的**真实成交价格、手数、分红现金到账与股数**（现金账本），或直接供给核心量化因子（基本面、估值/市值）与**无幸存者偏差的回测股票池**。
2. **现有源存在结构性缺口，在线兜底治不好**：QS 库内字段缺失/不可信（无 pay_date、原地覆盖毁版本、只有 4 天估值截面、`stock_list` 零退市股），而 Vibe 现有在线兜底**本机无 Tushare token 实测不可用**（`tushare_token` 为空，估值退回 BaoStock 缺 `pe`/`dv_ttm`），或每次回测逐股在线拉取慢且不可复现。
3. **体量可控、模式稳定、增量可幂等**：数据量级在数百万到两千万行级（PG 单机轻松承载），日增量几千到几万行，写入方可确定性幂等同步。

| 域 / 子域 | 归类 | 业务理由（为什么） | Vibe 消费挂接点（已核对源码） | 上游采集源（首选 / 免费兜底） | 优先级与体量估算 |
|---|---|---|---|---|---|
| **K1 公司行为 + 每日复权因子 + 历史未复权日线** | **PG 自建补表** | 解锁 `Action`/`cash_execution` 原生价格回测：分红按 `pay_date` 进购买力、送转调股数；精确 ¥0.01 涨跌停价、100 股手数与 ¥5 最低佣金；固定锚点后复权因子自算可复现 qfq；附送日级 PIT `is_st`/`tradestatus` | ① `src/factors/universe_history.py:35` `Action` 注入 `config['corporate_actions']`（`backtest/paper_replay.py:120-126`）；② raw bars 桥接 `local:` loader（`local_loader.py` 原生支持 Parquet/CSV/DuckDB SQL）；长期可选放开 `paper_replay.py:92` 接 `source='qstock'` raw | 首选 Tushare：`dividend`/`adj_factor`/`daily`；免费兜底 BaoStock：`query_dividend_data`（双 yearType）、`query_adjust_factor`、`query_history_k_data_plus(adjustflag='3')` | **P0**。日线/因子/估值合计约 **1,350 万行**（5,227 只 × 平均 2,600 交易日），PG 含索引约 **3–4.5 GB** |
| **K2 严格 PIT 财务三表 + 财务指标（含重述版本）** | **PG 自建补表** | 基本面因子（ROE/扣非 ROE/毛利净利率/资产负债率/归母净利/扣非净利 `profit_dedt`/自由现金流）核心依赖；消除 QS 三表法定截止日合并与同槽覆盖导致的前视与年报不可见 | 新建 `PgFundamentalProvider`（实现 `describe_table` + **`_query_pit_cut`**，见 §12.3 K2 精确契约）替换 `agent/backtest/engines/base.py:565` 硬编码实例化；新增 config 键 `fundamental_provider`（须同步加进已知键防 `runner.py:1793` 报警） | **强烈建议 Tushare**：`income`/`balancesheet`/`cashflow`/`fina_indicator`（需对应积分权限）。BaoStock 免费财报接口仅按 `code+季度` 给首次披露近似，无 `f_ann_date` 重述史，只能降级近似不能宣称严格 PIT | **P0**。4 张版本表约 **250–450 万行**（含历史多版本），< **2 GB**；Tushare 回填约 **45–90 分钟** |
| **K3 历史日频个股估值与市值** | **PG 自建补表** | 红利/价值/规模因子核心（`pe/pe_ttm/pb/ps_ttm/dv_ttm` + 总市值/流通市值）；消除 `load_valuation_panel` 每次回测逐股循环在线请求；免费兜底 BaoStock 缺 `pe` 与 `dv_ttm` | `agent/backtest/loaders/valuation_loader.py:262` 在 Tushare 循环前加 PG 批量读取分支（返回 `field -> DataFrame` 格式不变，缺字段仍走现有 Tushare→BaoStock 兜底） | 首选 Tushare `daily_basic(trade_date=...)` 按交易日整市场拉；免费兜底：与 K1 BaoStock 日线抓取**共用同一次网络返回的 `peTTM/pbMRQ/psTTM/turn`** 同批落库（+用本地 `fin_income`/换手率推算补 `pe`/流通市值） | **P0**。约 **1,350 万行**，含索引约 **2 GB**；Tushare 回填约 **15–30 分钟** |
| **K4 无幸存者偏差 PIT 证券主数据 / 名称 ST 史 / 指数成分** | **PG 自建补表** | 消除回测股票池幸存者偏差：QS `stock_list` 仅现存 5,583 只、无退市股、无 `ipoDate`/`outDate`；解决指数历史成分前视与 PIT ST 名单 | ① 回测 `universe` / `codes` 生成前过滤；② `sec_master.symbol`（标准股 6 位裸码）与 QS `stock_daily_qfq.stock_code` 跨 schema JOIN；③ ST 过滤与 5% 涨跌幅修正（后续增强） | **主源 Tushare（已授权 2000 积分，结构适配官方 doc_id=25）**：`stock_basic` 5 种 `list_status` 共 5 次请求（含北交所及北交所退市股）+ `namechange` 3 次分页出 ST 区间 + `index_weight` 月末成分。免费 BaoStock 仅作无 token 备选 | **P1（建议紧随基建第一批）**。全市场含退市/未上市合计 **~5,940 只**，`sec_master` 表 **<20 MB**；Tushare 全量 **<15 秒**（受 `stock_basic` 50 次/分限速约束） |
| **K5 全市场交易日历（A 股 / 港股 / 美股三列合一）** | **PG 自建物理表** `vibe.trade_calendar`（用户第 2 条拍板） | QS 无交易日历表、无未来日期、无港/美股日历；原「用 `index_daily('000001')` 视图代替」方案只能看已发生且已入库的 A 股日期（本机 `index_daily` 还停在 2026-12-23），不能满足统一日历需求 | 回测预期交易日核对、`is_open_a` 新鲜度基准、港股通（需 A/HK 同开）与跨市场窗口 SQL 对齐；Vibe `HistoryStore`/`calendars.json` 内存日历保持独立稳定 | **Tushare**：A 股 `trade_cal`（doc_id=26，`exchange='SSE'`）、港股 `hk_tradecal`（doc_id=250）、美股 `us_tradecal`（**实测 2000 积分可用，限频 20 次/分**） | **P1（随 W8b 同批建）**。`1990-01-01..2027-12-31` 共 **13,879 行（<2 MB）**；分段拉取合计 **18 次 HTTP**（A 股 4 段 + 港股 10 段 + 美股 4 段，美股按 3.1s 限速；`us_tradecal` 1990–1999 实测也有 2,528 个开市日、整段 3,652 行完整返回），**约 20–30 秒**拉完 |
| 申万行业分类与行业 PIT（L1/L2/L3） | **保持现有源**（QS 映射仅 opt-in） | Vibe 现有 Tushare `index_member_all` PIT 区间链已闭环；自建申万官方历史版本库维护成本极高、收益边际低 | 不改 `industry_loader.py` 默认路径；可选 `provider='qstock'` 读 QS `sw_industry_class`（按 §6.7 口径，默认关闭） | 现有 Tushare `index_member_all`（可选 QS `sw_industry_class`） | 不建 PG 新表 |
| LLM 财报展示 / 股票简称搜索（非 PIT 快照） | **保持现有源 + 原方案只读 QS** | 面向人读而非历史截面，无需严格版本史 | 按原方案 §6.5/§6.1：QS `income_statement` 等只读展示（`point_in_time=False`），简称搜索用 QS `stock_list` + `vibe.sec_master` 补退市标的；无结果回退 Eastmoney | QS `public` 只读 + Eastmoney 在线 | 不建 PG 新表（K2 建好后可优先供 LLM 展示真实披露日口径） |
| 分钟级行情（1m/5m/15m/30m/60m）与分钟缓存 | **保持现有源** | QS `stock_minute60_*` 全 0 行；全市场分钟历史体量几十至上百 GB，BaoStock 不支持 1m 且分钟深度有限；Vibe 的 `HistoryStore` 本来就是为分钟 chunk 设计的（含日历/expected_rows 校验） | 不改分钟路由与 `HistoryStore` 分钟缓存机制（`history_router.py`） | Vibe 现有 gateway verified 分钟源（`5m/15m/30m/1H`）+ `HistoryStore` | 不建 PG 新表 |
| 周线 / 月线行情 | **保持现有源（或读取层聚合）** | 无需单独存储：可由 QS `stock_daily_qfq` 或 K1 raw 按 XSHG 日历在 SQL/Python 层无损聚合 | 现有 `weekly`/`monthly` 在线源；或 qstock loader 显式声明时由 1D 聚合 | 现有 Tushare/BaoStock/akshare 在线源 | 不建 PG 周/月线表 |
| 资金流、龙虎榜/涨停池、新闻公告、宏观、一致预期、实时流式、港美股与海外基本面 | **保持现有源 / 继续 Out of scope** | Issue #1 明确列为 Out of scope 或非 A 股范围；QS 库内资金流/一致预期/海外日线表**连表都不存在**（`scripts/mcp_pg_role.sql` 引用了未迁移的 4 张表） | 完全不改 | Vibe 现有专用源 / 不接 | 不建 PG 新表 |

---

### 12.2 落库位置、角色权限与 DDL 纪律（不碰 QS 单写者铁律）

#### 推荐位置：`qstock_prod` 库内独立 **`schema vibe`**（而非 QS 的 `public`，也不必另建数据库）

| 放置方案 | 跨表 SQL JOIN 能力 | 权限与故障隔离 | 结论 |
|---|---|---|---|
| **`qstock_prod` 内独立 schema `vibe`（推荐）** | **最强**：Vibe 补的表可直接与 QS 13M 行 `public.stock_daily_qfq` 在**同一条 SQL** 内 JOIN（例如剔除退市后股票、关联 PIT 流通市值做市值中性化、校验 raw 与 qfq 的 preclose 差），无需复制 13M 行 QS 行情 | 表名全限定 `vibe.xxx`，属主角色独立；QS `ensure_schema` 只跑它自己的 `public` 裸表名 SQL，**不会碰到 `vibe` schema** | **默认推荐** |
| 同 PG 实例另建库 `vibe_market` | **不能直接 SQL JOIN**（PG 不支持跨 database 普通 JOIN，除非装 `postgres_fdw`；只能客户端 pandas merge） | 隔离更彻底，但与 QS 联表分析时多一层搬运 | 仅当用户希望完全独立备份/生命周期时选 |

#### 数据划分定稿（2026-12-30 用户拍板：建统一全市场数据源，不重复存数据、相关数据放一起）

**总原则：同库 `qstock_prod`、单一统一 schema `vibe`，不按市场拆 schema（也不拆库）。** 所有 Vibe 消费方只认 `vibe.*` 这一个命名空间；底层按「**QS 已有的数据 → 只建只读视图零复制；QS 没有/不可用的缺口数据 → 才建物理表补全**」两层组织，把相关数据放在同一个 schema 里紧挨着。不按市场（沪/深/北）分 schema 的理由：A 股选股和回测天然是跨市场联合池（沪深北 + 退市股），按市场拆 schema 会把每个查询变成拼 3 套表；北交所目前仅 ~360 只在市标的（与沪深差 15 倍），用 `exchange`/`board` 列和 `ts_code` 后缀区分 + 合理索引即可，完全没必要物理拆表/拆库。

##### 1. 每个数据集放在哪、是不是复制（一张总表看清）

| 数据域 / 数据集 | 在 `vibe` 下的形态 | 底层物理来源 | 是否重复存数据 & 理由 |
|---|---|---|---|
| **前复权日线（沪深 + 北交所统一出口）** | **视图** `vibe.daily_qfq` | 沪深：分支一直读 `public.stock_daily_qfq`；北交所：分支二用新建的 `daily_raw` × `adj_factor` 在视图里**现算**（标 `qfq_source='local_factor_qfq'`） | **沪深 1,315 万行零复制**（QS 已有直接读）；北交所 QS 本来就没有，现算 ~50 万行也**不物化** |
| **周频前复权** | **视图** `vibe.weekly_qfq` | `public.stock_weekly_qfq`（275 万行） | **零复制**，只做列名与代码格式映射 |
| `vibe.minute60_qfq` | **只读视图**（读 `public.stock_minute60_raw` 原始分钟 × 同日 `stock_daily_qfq` 比例 `scale_d`，零复制） | QS 已有 500 万行 raw/qfq 分钟落库；raw 乘日线比例统一换算到 `daily_qfq` 同一价格锚点，规避上游分钟 qfq 因子滞后；原样带裸码 `stock_code` 保证索引下推 |
| **指数日线**（上证 `000001`、沪深 300 `000300` 基准等） | **视图** `vibe.index_daily` | `public.index_daily` | **零复制** |
| **交易日历（A 股 / 港股 / 美股）** | **物理表** `vibe.trade_calendar` + Vibe 自带 `exchange_calendars`（运行时） | `vibe.trade_calendar` 为物理表：每个自然日一行（每年完整 365 / 闰年 366 行），三列 `is_open_a`（Tushare `trade_cal` `SSE`）、`is_open_hk`（`hk_tradecal`，**半日市也是 1**）、`is_open_us`（`us_tradecal`，半日市也是 1，实测 2000 积分有权限）；Vibe 运行时内存日历仍走 `exchange_calendars` 保持 `calendar_version` 不变 | **升级原决策为物理表**（见 §12.3 K5）：`index_daily` 只有已发生且已入库的 A 股日期、无未来日期（且本机停在 20261223），QS 也无港/美股日历；物理表仅 **13,879 行（<2 MB）**，与 QS 指数行情零重复 |
| **申万行业分类（个股 PIT 归属 + L1/L2/L3 目录）** | **物理表** `vibe.sw_industry_member` / `vibe.sw_industry_dict`（~8,094 / 511 行，极轻），对外视图 `vibe.sw_industry_class` / `vibe.sw_industry_meta` 指向这两张表 | Tushare `index_member_all`（doc 335）+ `index_classify`（`src='SW2021'`） | QS 的 Excel 来源表停在 2026-12-11 滞后严重且缺 `out_date`，**不复制也不读它**；Tushare 全量仅 5 次请求 3 秒刷新 |
| **证券主数据**（含退市股、上市/退市日、交易所、板块） | **物理表** `vibe.sec_master` + **统一视图** `vibe.stock_master` | `sec_master` 物理表**按 Tushare `stock_basic`（doc_id=25）17 字段 1:1 建模**（L/D/P/G/UN 全状态，沪深北含退市股）；`stock_master` 视图在 `sec_master` 基础上关联 QS `public.stock_list` 补 QS 对照与标准 `stock_code` | **不另建只有 code+name 的重复表**：QS `stock_list` 缺退市股、`list_date/delist_date`，权威性不够，不能当主表；`stock_list` 原表留给 QS 自己用，视图直接 LEFT JOIN 不拷数据 |
| **ST / 改名历史（PIT）** | **物理表** `vibe.sec_name_history` | Tushare `namechange` 全市场分页（含退市股） | QS 无此表，零重复 |
| **全历史未复权日线（raw）** | **物理表** `vibe.daily_raw` | 2010–2021 本地 #413 BaoStock/Tushare raw 分片 + 2022 至今 Tushare `daily` 全市场（含北交所与退市股） | **不与 QS 重复**：QS `stock_daily_raw` 只有 2026-12-07 起 **13 个交易日**的内部冻结窗数据，不是全历史表；Vibe 不读它也不搬它 |
| **每日复权因子** | **物理表** `vibe.adj_factor` | 本地 #413 `tushare_adj_factor`（含北交所）+ 2022 至今 Tushare `adj_factor` | QS `stock_adjust_factor` 实测 **0 行**（空表），零重复 |
| **公司行为（分红送转）** | **物理表** `vibe.corp_action_obs` + **回测视图** `vibe.corp_action_ex_day` | Tushare `dividend`（视图只取 `div_proc='实施'`） | QS 无公司行为事实表，零重复 |
| **日度历史个股估值**（`pe/pe_ttm/pb/ps_ttm/dv_ttm` 等） | **物理表** `vibe.stock_valuation_daily` | 本地 #413 `daily_basic` + 2022 至今 Tushare `daily_basic` | **不与 QS 重复**：QS `market_snapshot` 是盘中实时快照，非历史日频估值序列 |
| **宽基/大盘指数日频估值**（`index_dailybasic` 12 列） | **物理表** `vibe.index_valuation_daily` | Tushare `index_dailybasic`（doc 327，37 个宽基，约 20 万行） | 申万官网估值表不含 `pe_ttm`/股本要素，二者互补不重复 |
| **申万一级/二级行业指数估值与行情** | **视图** `vibe.sw_board_valuation`（估值）；`market_boards` 为 QS 既有申万指数行情表不另建视图（如需映射裸码可后补） | 估值直读 `public.sw_board_valuation`（申万官网每日分析报表）；历史回补由 QS 官方单日函数执行 | **零复制**，绝不把板块估值混进个股估值表，也不把 QS 原表搬库 |
| **宽基指数成分 PIT**（沪深 300 / 中证 500） | **物理表** `vibe.index_member_pit` | Tushare `index_weight`（或免费 BaoStock） | QS 无宽基成分进出表，零重复 |
| **严格 PIT 财报与指标**（income/balance/cashflow/fina_indicator） | **物理表** `vibe.fin_income` / `fin_balance` / `fin_cashflow` / `fin_indicator` | Tushare 四接口（元单位、`report_type='1'`、真实 `f_ann_date`） | **与 QS `public.income_statement` 等同主题不同口径，独立存一份的理由与边界**：QS 三表是 fuyao 源、金额万元、`report_type` 是 YTD 口径、披露日 `report_date_ms` 被跨年回填不可信且 `ON CONFLICT` 原地覆盖、无 `fina_indicator`。强行塞进 QS 表或把两套混进一个视图会口径串味。QS 原表**不动也不搬**，Vibe 只在自己的 4 张干净表上做严格 PIT；数据量仅约 60 万行（~150MB），远小于行情表 |
| **同步运维水位/状态** | **物理表** `vibe.sync_run` / `vibe.sync_state` + **只读视图** `vibe.qs_collection_log` | Vibe 自建同步记录 + QS `public.collection_log` | QS 采集日志只建视图读，零复制 |

##### 2. 统一视图的列名、代码与索引防坑契约（对外一致，对内零拷贝）

统一视图（DDL 见 §13）必须遵守以下 4 条约定，保证上层 loader/工具只学一套接口：
- **证券代码统一 `ts_code`**：一律 `'600519.SH'` / `'000001.SZ'` / `'920001.BJ'` 后缀格式。视图里对 QS 6 位裸码 `stock_code` 用 `CASE` 拼接后缀（股票只用 `stock_daily_qfq`/`stock_weekly_qfq`/`sw_industry_class`，不碰指数 `000001` 裸码混淆）；`sec_master.symbol VARCHAR(10)`（适配 Tushare 原字段宽度，标准 A 股为 6 位裸码）用于和 QS 物理表做无转换等值 JOIN（`m.symbol = s.stock_code`，**能走索引**，绝不在 WHERE 里对 QS 列做 `||` 字符串拼接导致索引失效；少数非标准特殊代码如 `T600018` 天然 JOIN 不上、不会误配）。
- **索引下推防全表扫铁律（已在本机 PG 18 临时库 EXPLAIN 实测抓到两个真坑）**：
  - QS 表的 `trade_date` 是 `'YYYYMMDD'` text。视图同时暴露 `trade_date`（原生文本，供 WHERE 过滤）和 `trade_date_iso`（`DATE`，仅展示/跨 DATE 表关联用）。**过滤日期务必用 `trade_date` 文本列**；过滤在 `to_date` 计算列上无法走文本索引。
  - **直接 `WHERE ts_code='600519.SH'` 也会导致 1,315 万行全表 Seq Scan！** 因为 `ts_code` 在 QS 分支是用 `CASE WHEN stock_code LIKE '6%' ...` 算出来的表达式列，PG 优化器（实测 PG 18）不会把表达式列等值条件反推回底层 `stock_code` 索引（临时库 `EXPLAIN` 已复现 `Seq Scan on stock_daily_qfq`）。
  - **正确写法（Vibe loader 内部一律这么做）**：`daily_qfq` / `weekly_qfq` 视图同时暴露原生 **`stock_code`（6 位裸码）**。查询大表视图时先由 Python 把 `ts_code` 转成 6 位裸码列表，拼 **`WHERE stock_code = ANY(%s) AND trade_date >= %s AND trade_date <= %s`**（6 位代码对沪深列直接等值匹配底层 `stock_daily_qfq(stock_code, trade_date)` 联合主键索引；过滤 `ts_code` 在 Python 侧拿到结果后做一次最终后缀过滤即可）。`ts_code` 视图列用于结果标识、输出以及与 `vibe` 下其他带后缀小表的 JOIN，**不要单独拿它当 13M 大表的唯一 WHERE 条件**。
- **Vibe 引擎字段名对齐**：视图统一输出 `pre_close`（下划线，Vibe 引擎只认这个名字；底层 QS 列叫 `preclose`）。
- **单位归一且列名防呆**：`vibe` 新建物理表金额列已统一叫 `amount_yuan`（元）；视图里 QS `stock_daily_qfq.amount`（万元）映射为 **`amount_yuan = s.amount * 10000.0`**（不带原 `amount` 列名，避免和万元混淆）。`volume` 统一为**股**（注意 QS qfq 的 `volume` 是未复权股数，已在 §6/§12 披露）。`index_daily` 的 `amount` 单位沿用 QS 原表口径（原样透传并在注释注明，不按股票表换算）。

##### 3. 北交所低成本并入方案（用户已拍板低成本存一下）

2026-12-30 针对北交所追加的实测结论：
- **代码跨期连续，无新旧代码断层坑**：Tushare 已把北交所历史代码统一重写为 `920xxx.BJ`——实测 `daily(trade_date='20221230')` 返回的 164 只北交所股票**前缀全部是 `920`**（`920000.BJ`、`920001.BJ`...），`daily(ts_code='920001.BJ', start_date='20150101')` 历史连续返回至 `20220107`。**不需要自己做 `83/43/87 → 920` 历史代码映射表**。
- **增量请求零边际成本**：Tushare `daily` / `daily_basic` / `adj_factor` 按 `trade_date` 拉单日全市场时，返回里**本来就包含全部 360 只北交所股票**（实测 2026-12-23：`daily` 总 5,575 行 = 沪深 5,215 + 北交所 360；`daily_basic` 同；`adj_factor` 5,584 行含 BJ 360）。→ 只要把 `.BJ` 行留着入库（入库代码过滤正则用 `^\d{6}\.(SH|SZ|BJ)$`），**北交所行情/估值/复权因子的日常采集是 0 次额外 HTTP 请求**。北交所 `dividend` 也实测可用（`920001.BJ` 返回 17 条，随 `dividend` 逐股任务顺带跑）。
- **存量历史补北交所只需几分钟**：本地 #413 的 `daily_basic`/`adj_factor` 分片实测已含北交所（`2021-12-01` 分片含 79 只 BJ，零请求直接导入）；唯独本地 `baostock_raw_daily`（BaoStock 源）不含 BJ → 对北交所标的按 `ts_code` 各拉 1 次全历史 `daily(ts_code=..., limit=5000)`（单股自 2021 年开市以来约 1,200 行一页拿全，北交所全部标的含退市约 400–500 次请求 ≈ **3–5 分钟**）即可补齐，不必按交易日重拉。
- **北交所 qfq 不落地复制**：QS `stock_daily_qfq` 没有北交所。统一视图 `vibe.daily_qfq` 的北交所分支用 `vibe.daily_raw` × `adj_factor` / 最新因子现算 qfq（并标 `qfq_source='local_factor_qfq'`），消费方在一个视图里拿到全 A（沪深+北）qfq，底层零冗余物化。

---

**三条不可违反的边界（保护 QS ADR 0022 与 Vibe 数据安全）**：
1. **单写者隔离**：`vibe` schema 的唯一写者是 **Vibe 自己的同步 CLI**（角色 `vibe_ingest`）。该角色对 QS `public` 下任何表**只有 `SELECT`，绝无 `INSERT/UPDATE/DELETE/TRUNCATE` 权限**——即使 Vibe 同步代码出 bug 或 DSN 配错，在数据库 ACL 层面也物理不可能污染 QS 的行情表。QS 采集 CLI 的角色对 `vibe` schema 也不需要任何权限（或仅只读 SELECT 供其参考，默认不给）。
2. **角色三层分离**（初始 `CREATE ROLE` 由超户手动执行一次，密码只放环境变量/密钥库，绝不入库或提交 git）：
   - `vibe_owner`（`NOLOGIN` 属主角色）：拥有 `schema vibe` 与其中所有表/索引/视图；迁移脚本执行时可 `SET ROLE vibe_owner`（或由执行迁移的超户/owner 建表后 `ALTER ... OWNER TO vibe_owner`）。
   - `vibe_ingest`（`LOGIN` 写角色，Vibe 同步 CLI 用）：`USAGE ON SCHEMA vibe`（建表/DDL 一律 `SET ROLE vibe_owner` 执行，`vibe_ingest` 平时只做 DML，不常驻 CREATE 权限）+ `vibe` 非财务业务表 `SELECT, INSERT, UPDATE, DELETE`（**注意：版本化财务表 `fin_*` 应用层只发 `INSERT ... ON CONFLICT DO NOTHING`，从不发 `UPDATE/DELETE`，从代码与约定双保险保证 append-only**；如需更强物理约束，可给 `vibe_ingest` 在 `vibe.fin_*` 上**只授 `SELECT, INSERT`**、把幂等冲突改由 `ON CONFLICT DO NOTHING` 吞掉——PostgreSQL 的 `ON CONFLICT DO NOTHING` **不需要 UPDATE 权限**，这一点比 `DO UPDATE` 更干净！推荐这么做，从 DB 权限上物理锁死财务历史不被篡改）+ `vibe.sync_run`/`vibe.sync_state` 全写权限 + QS `public` 白名单只读（对账校验用）。
   - `vibe_qstock_ro`（`LOGIN` 只读角色，Vibe 回测/loader/工具共用，与 §5 同一个角色即可，无需另起角色）：原 §5 的 QS `public` 8 张表 `SELECT` + 追加 `USAGE ON SCHEMA vibe` 和 `vibe` 全部业务表/视图 `SELECT`（**不授 `vibe.sync_state` 内部运维列敏感信息无所谓，可直接授 `vibe` 全 schema SELECT**）。
3. **DDL 版本化迁移纪律（反向吸取 QS `ensure_schema` 教训）**：
   - 迁移 SQL 文件放 **Vibe 仓库**：`agent/src/data_ingest/sql/000_bootstrap_roles.sql`（超户手跑）、`001_init_vibe_schema.sql`、`002_*.sql`。
   - **绝不放进 QS `src/qstock_cli/sql/`**：QS 每次 CLI 写命令都会重跑该目录全部 SQL，非超户必炸且越权。
   - **绝不在 loader 查询或 `get_conn()` 时自动执行 DDL**（读侧零 DDL）。迁移只由显式命令执行：`python -m src.data_ingest.migrate --dsn-env VIBE_STOCK_PG_DSN`（内部以 `psycopg2` 跑 `psql` 等价脚本，记录 `vibe.schema_migrations(version PK, sha256, applied_at)`，校验已执行文件 sha256 未变）。
   - **显式 schema 限定**：所有 Vibe 写入与查询 SQL 一律写全名 `vibe.xxx` / `public.xxx`；Vibe 连接把 `search_path` 固定为 `vibe, public`（仅对本 Vibe 会话生效，`ALTER ROLE vibe_ingest SET search_path = vibe, pg_catalog` 更稳妥——但**绝不**在数据库级 `ALTER DATABASE qstock_prod SET search_path` 改全局默认，免得干扰 QS 自身裸表名 DDL！）。

---

### 12.3 PG 自建关键域与补充域的详细规格（K1–K7）

#### 统一入库单位约定（避免 QS 万元 vs BaoStock 元 vs Tushare 千元混用）

在 **ingest 适配器入库前一次性完成单位归一**，库内列一律用 `COMMENT ON COLUMN` 写死单位：

| 物理量 | `vibe` 表统一单位 | 上游原始单位与转换 |
|---|---|---|
| 价格（OHLC、pre_close、除权价、分红） | **元 / 股**（税前现金红利 `cash_div_tax` 也是每股元，**不做每 10 股**） | BaoStock 已是元/股（注意其文档字符串写「每10股」但实测字段名 `dividCashPsBeforeTax` 600519 2024 返回 `30.876` 元/股，即每 10 股 308.76 元——**入库前用样本实测断言量级：茅台现金分红应在 20–40 元/股而非 300 元/股**，设 sanity 阈值报警）；Tushare `cash_div_tax` 本身就是每股元；Tushare `daily` 价格元 |
| 成交量 `volume` | **股**（bigint） | BaoStock 已是股；Tushare `daily.vol` 是**手 → ×100** |
| 成交额 `amount` | **元**（double precision，列名 `amount_yuan` 彻底防呆） | BaoStock `amount` 已是元；Tushare `daily.amount` 是**千元 → ×1000** |
| 市值 `total_mv` / `circ_mv` | **万元**（对齐 Tushare `daily_basic` 原字段名与单位，Python 读侧变量命名 `*_mv_wan`） | Tushare `daily_basic` 直接是万元；BaoStock 兜底由 `close × float_shares(股)` 算出后 **÷ 10,000** |
| 比率 `ratio` / 复权因子 | 无量纲（`ratio = 新股数/旧股数 = 1 + 每股送股 + 每股转增`） | Tushare `stk_div`/`stk_bo` 为每股股数直接相加；BaoStock `dividStocksPs`/`dividReserveToStockPs` 为每股送转数直接相加 |
| 换手率 / 股息率 `turn` / `dv_ttm` | **百分数数值**（如 2.35 表示 2.35%，对齐 Tushare `daily_basic.dv_ttm` 与 BaoStock `turn`） | 两源均已是 % 数值，不乘 100 |
| 日期 | PG 内 `DATE` 类型 | 出 Python 给 Vibe loader 时：loader 索引转 `pd.Timestamp`；`fundamental` / `Action` 契约转 **`YYYYMMDD` / ISO `YYYY-MM-DD` 字符串**（见各域细则） |

---

#### K1. 公司行为 + 每日复权因子 + 历史未复权日线（P0，最优先）

**业务价值（为什么排第一）**：
- Vibe 引擎（`agent/src/factors/universe_history.py:35-53` 与 `backtest/paper_replay.py:120`）**原生已经支持**基于真实未复权价（raw bars）+ 外部注入 `corporate_actions` 的现金账本回测：除息日冻结股数并把分红挂应收、到 `pay_date` 才释放为可用购买力；送转日按 `ratio` 增加股数且摊薄每股成本；退市事件 `delist=True` 显式结算。**目前这套引擎的唯一卡点是没有结构化数据自动喂给它**（只能用户在 JSON config 里手写 `corporate_actions`）。自建这三张表直接激活 Vibe 已有的机构级现金账本能力。
- 同时解决 qfq 回测的三大失真（已由证伪 agent 与法官共同指出）：① 历史缩放价导致整手 100 股与 ¥5 最低佣金偏离真实金额；② 缩放 `preclose` 算涨停价不按 ¥0.01 tick 取整（76/81 除权样本涨停价差 1 分钱以上，`1e-9` 容差把一字板误判为未涨停）；③ QS `qfq_anchor_date` 每次新除权整段历史平移，跨日重跑结果不完全可复现。有了精确 `back_adj_factor` + `daily_raw`，可在本地按**固定锚点日** `anchor` 计算 `qfq_anchor(d) = raw(d) × back_adj_factor(d) / back_adj_factor(anchor)`，回测期内锚点恒定不变。

**表设计（DDL 见 §13）**：
1. `vibe.corp_action_obs`（append-only 原始计划/实施观察表）：记录每次抓到的公司行为披露行，`obs_id BIGSERIAL` 主键 + 内容哈希唯一索引 `(source, ts_code, COALESCE(end_date,'1900-01-01'), COALESCE(ann_date,'1900-01-01'), COALESCE(ex_date,'1900-01-01'), content_hash)`，`ON CONFLICT DO NOTHING` 永不覆盖。字段：
   `ts_code`（`'600519.SH'`）、`end_date DATE`（分红对应报告期）、`ann_date DATE`（预案/首次公告日）、`impl_ann_date DATE`（实施公告日，**由 Tushare `imp_ann_date` 映射——注意 Tushare 返回列名是 `imp_ann_date` 无 l**）、`record_date DATE`（股权登记日）、`ex_date DATE`（除权除息日）、`pay_date DATE`（派息日）、`div_listdate DATE`（红股/转增上市日）、`div_proc VARCHAR(16) NOT NULL DEFAULT '实施'`（Tushare 流程阶段原文：`预案`/`股东大会通过`/`实施`；**万科实测 93 行中预案 18、股东大会 40、实施 35，同一笔分红有 3 阶段行！**）、`cash_div_tax NUMERIC/DOUBLE`（每股税前现金，元）、`cash_div_net`（每股税后，**BaoStock `dividCashPsAfterTax` 实测存在 `'27.7884或30.876'` 带“或”多档字符串 → 单独存文本列 `cash_div_net_raw TEXT`，数值列只写能解析的纯数字，解析不了置 NULL，绝不硬转报错或写错值**；Tushare `cash_div` 为税后数值）、`stk_div`（每股送股，Tushare `stk_div`）、`stk_bo`（每股转增，**由 Tushare `stk_bo_rate` 映射**——实测 Tushare 返回的列名是 `stk_bo_rate` 和 `stk_co_rate`，**没有 `stk_bo`**！不映射会漏掉全部转增股本）、`rights_ratio`（每股配股比例，**由 Tushare `stk_co_rate` 映射**，`stk_co_rate` 不是 `rights_ratio`！）、`rights_price`（配股价，元，若源提供）、`source`、`content_hash`、`ingested_at`、`raw JSONB`。
2. **`vibe.corp_action_ex_day`（数据库视图，直接产出回测 `Action` 原料，保证 `(symbol, day)` 唯一）**：
   - Vibe `ActionReference` / `cash_execution` 校验**同一 `(symbol, day)` 只能有一条记录**（`universe_history.py:74-76` 与 `paper_replay.py:121-123`），所以同一天「派现 + 10送3」必须在视图里合并成**一行**：
     ```sql
     SELECT DISTINCT ON (ts_code, ex_date)
            ts_code, ex_date,
            (1.0 + COALESCE(stk_div,0) + COALESCE(stk_bo,0)) AS ratio,
            COALESCE(cash_div_tax, 0.0)                      AS cash,  -- 税前每股现金(元)
            pay_date, record_date
     FROM vibe.corp_action_obs
     WHERE ex_date IS NOT NULL AND div_proc = '实施'  -- 只用已实施记录！预案/股东大会阶段即使预填了 ex_date 也绝不喂给 Action
     ORDER BY ts_code, ex_date,
              COALESCE(impl_ann_date, ann_date, ex_date) DESC,
              obs_id DESC
     ```
   - **配股（rights issue）显式红线**：Vibe `Action.cash` 校验器写死 `ge=0`（`universe_history.py:40`），**表达不了配股认购扣款（现金流出）**。若把配股新股数乘进 `ratio` 而不扣认购款，等于凭空给账户发免费股票！因此：**`ratio` 只计送股+转增，不计配股**；配股事件在表中保留字段并打 `has_rights_issue` 标志（视图可暴露标志列，Python 侧遇到 `has_rights_issue=True` 的事件在报告中显式 warning 告知该窗口的现金执行近似，或走 `adj_factor` 复权收益）。
   - **`pay_date` 缺失红线**：`cash > 0` 且 `pay_date IS NULL`（或 `pay_date < ex_date`）时，`Action` 模型虽允许 `pay_date=None` 但引擎会把钱永远挂在应收（`paper_replay.py` / `run_card.py:267`），也绝不能自作主张填 `pay_date = ex_date`（会提前释放购买力造成资金占用前视）。规则：同步时记录质量告警；生成 `Action` 时若 `pay_date` 缺失则**跳过该条现金注入并在结果 envelope 报告 `skipped_unpaid_dividend_count`**（宁可不用公司行为回测，也不悄悄错账）。
   - **退市 `delist` 红线**：不自动给退市股生成 `delist=True, cash=0`（那等于把股东退市剩余价值清零）。退市清算/退市整理期价格由 `vibe.daily_raw` 最后真实成交 bar 体现；`delist=True` 仅在用户显式提供 `cash` 对价表时注入（`universe_history.py:51-52` 本来就强制要求显式 `cash`）。
3. `vibe.adj_factor`：`PRIMARY KEY (ts_code, trade_date)`，列 `fore_adj_factor`、`back_adj_factor`（均 `DOUBLE PRECISION`，存**精确源值不做四舍五入**）、`source`、`ingested_at`。存后复权因子 `back_adj_factor` 是跨日锚点稳定的关键。
4. `vibe.daily_raw`（历史未复权日线）：`PRIMARY KEY (trade_date, ts_code)`（按日期批量 upsert 最快），另建反向索引 `(ts_code, trade_date)`；列：
   `open, high, low, close, pre_close`（**下划线 `pre_close`**，对齐 Vibe 引擎预收盘价列名与涨停价计算）, `volume BIGINT`（股，停牌填 0 而非 NULL）、`amount_yuan DOUBLE PRECISION`（元）、`turn DOUBLE PRECISION`（换手率 %）、`tradestatus SMALLINT`（1 正常 / 0 停牌）、`is_st SMALLINT`（0/1，**日级 PIT ST 标签！**）、`source`、`ingested_at`、`updated_at`。

**采集源与字段映射（精确到接口字段）**：

| 目标表 | Tushare 首选 | BaoStock 免费兜底 | 关键坑与校验 |
|---|---|---|---|
| `corp_action_obs` | **已实测 2000 积分可用**：`dividend(ts_code=..., limit=500, offset=...)`（`limit=10` 精确返回 10 行证明分页生效）。**不要用 `start_date/end_date` 参数（Tushare `dividend` 不支持，会被忽略）**；参数用 `ts_code`（或 `ann_date`/`ex_date` 精确日）。实测返回列：`ts_code,end_date,ann_date,imp_ann_date,record_date,ex_date,pay_date,div_listdate,div_proc,stk_div,stk_bo_rate,stk_co_rate,cash_div,cash_div_tax`（映射：`stk_bo←stk_bo_rate`、`rights_ratio←stk_co_rate`、`impl_ann_date←imp_ann_date`，`cash_div` 为税后、`cash_div_tax` 为税前每股元） | `query_dividend_data(code='sh.600519', year='2024', yearType='report')` **与 `yearType='operate'` 各拉一次，按 `(dividOperateDate, dividPreNoticeDate)` 合并去重**；字段：`dividPreNoticeDate`(预案公告日)、`dividPlanDate`/`dividAgmPumDate`(股东大会日)、`dividPlanAnnounceDate`(实施公告日)、`dividRegistDate`(登记日)、`dividOperateDate`(除权除息日)、`dividPayDate`(派息日)、`dividStockMarketDate`(红股上市日)、`dividCashPsBeforeTax`(税前每股现金)、`dividCashPsAfterTax`(税后，存 raw 文本)、`dividStocksPs`(每股送股)、`dividReserveToStockPs`(每股转增) | **BaoStock `yearType` 陷阱**：只查 `'report'` 会漏「上年年报、次年实施但跨年归属」与年中特别分红归属错位，只查 `'operate'` 会漏尚未除权的预案 → **必须两个都拉后按 ex_date/报告期合并**。预案无 `ex_date` 也存 `obs` 表（`ex_date=NULL`）供 PIT 选股（「高股息预案已公告未除息」策略！），但视图 `corp_action_ex_day` 只取 `ex_date IS NOT NULL` |
| `adj_factor` | `pro.adj_factor(trade_date=YYYYMMDD)`（按交易日整市场一次拉全）字段 `ts_code,trade_date,adj_factor`（Tushare `adj_factor` 即基于首日的累计复权因子，等价后复权口径；与 BaoStock `backAdjustFactor` 同性质但基准起点不同——**同一张表内固定单一 `source` 优先，或另加 `source` 列并按 `(source, ts_code, trade_date)` 取数**，防止 Tushare 因子与 BaoStock 因子混拼导致比值跳变！） | `query_adjust_factor(code='sh.600519', start_date='1990-12-19', end_date=...)` 一次拿全段 `foreAdjustFactor, backAdjustFactor`，只落 `backAdjustFactor` 进 `back_adj_factor` | **严禁混源拼因子序列**：为省事，`adj_factor` 主键用 `(ts_code, trade_date)`，默认写首选源；若首次用 BaoStock 回填，后续增量也继续用 BaoStock（在 `sync_state` 记录该 dataset 固定 source，除非全表重建） |
| `daily_raw` | `pro.daily(trade_date=YYYYMMDD)` 按交易日整市场拉：`open,high,low,close,pre_close,vol(手×100),amount(千元×1000)`；`tradestatus` 对有成交行=1，`turn` 从 `daily_basic` 或 `adj_factor` 批次顺带拉；**Tushare `daily` 不直接给 `is_st`/`tradestatus=0` 停牌行**（停牌股当日无 `daily` 行！） | `query_history_k_data_plus(code, fields="date,open,high,low,close,preclose,volume,amount,turn,tradestatus,isST", start_date=..., end_date=..., frequency="d", adjustflag="3")` **一次全部给到**（含停牌日行：`tradestatus=0`、价格=preclose 或平盘、`isST` 当日精确值） | **停牌行与 `is_st` 是 BaoStock 独家优势**：Tushare 走整市场日拉速度快但没有停牌日行与 PIT `is_st`；若 K1 用 BaoStock 兜底回填（或专门用 BaoStock 补 `is_st` 列），`daily_raw` 才能同时提供 PIT 停牌与 PIT ST。建议策略：**有 Tushare token 时用 `daily` 快速拉骨架 + BaoStock 增量补 `is_st`/`tradestatus`；无 Tushare token 时全程 BaoStock 一把梭（最干净）** |

**Tushare 2000 积分 + 本地 #413 Parquet 缓存实测（2026-12-30 最新实测，优先于下方纯 BaoStock 兜底估算）**：

已确认 Vibe 可用的 **Tushare Pro 2000 积分 token**（位于 QS 仓库 `spec/459-factor-system` 分支 `.env` 的 `TUSHARE_TOKEN`）以及 QS 本机已跑完的 **3.7GB SHA256 校验 Parquet 缓存**（目录已迁移到 `/Users/noasasme/Documents/qstock_research_data/issue-413/staging/`，总 manifest `INPUT_SNAPSHOT_MANIFEST_FULL.json`）。本文对 Tushare 做了 **38 次受控只读 HTTP 探针**（0.55s 间隔，全部 `https://api.tushare.pro` 直连）：

| 资产 | 实测结果 | 对 Vibe 采集的意义 |
|---|---|---|
| `daily_basic` | 单日全市场 **5,508 行一次返回不截断**（含 `.BJ`），`limit=1000, offset=5000` 返回 508 行证明分页有效；`pe` 非空 4,060 / `pe_ttm` 3,973 / `pb` 5,465 / `ps_ttm` 5,506 / `dv_ttm` 3,567 / `total_mv` 5,508（NULL 主要为亏损/未分红股，非权限缺失） | K3 五个估值字段 2000 积分**全齐**，按日 1 次拉全（用 `sec_master` 沪深白名单过滤 `.BJ`、B 股与指数裸码） |
| `adj_factor` | 单日 **5,528 行一次返回不截断**，`limit=5000, offset=5000` 返回 528 行；Tushare 单因子 `adj_factor` 即后复权累计乘数（#413 已验证与 QS qfq 跨期收益比值误差 ~1e-5 量级） | 存进 `back_adj_factor`，固定单一 `source='tushare'` |
| `daily`（未复权） | `daily(trade_date='20250630')` **5,405 行一次返回**；`vol` 单位**手**、`amount` 单位**千元**（×100/×1000）；**无 `is_st`、停牌股当日无行** | K1 raw 骨架快速拉取；`is_st` 改由下方 `namechange` 提供（`stock_st` 接口需 **3000 积分**，2000 档不可用，不要依赖 `stock_st`） |
| **`namechange`（重磅降本）** | **不带 `ts_code` 全市场分页实测可用**：`limit=6000, offset=0/6000/12000` 共 **3 次 HTTP** 拿到全部 **14,308** 条改名记录（覆盖 1990-12 至 2027-01，含退市股，5,953 条开口区间） | QS #413 已验证规则：`name` 含 `'ST'` 记 `is_st=1`（同日多记录按最新 `start_date` 决胜），与 BaoStock 日线 `isST` 在 **20 个随机交易日 60,222 个股日上对比误差率 = 0.0%（0 不一致）**！→ **全市场含退市股 PIT `is_st` 只需 3 次 Tushare 请求**，不必再跑十几小时 BaoStock 补 `is_st`！ |
| `dividend` | 2000 积分**正式可用**，`limit` 分页有效 | K1 公司行为按 `ts_code` 逐股拉全（约 5,570 只沪深含退市 × 1–2 次 ≈ **5,600–8,000 次，30–50 分钟**） |
| `stock_basic`（doc_id=25）/ `disclosure_date` / `index_weight` | **`stock_basic` 17 字段顶层 `fields` 全返回**（默认仅 10 列，另 7 列 `fullname,enname,exchange,curr_type,list_status,delist_date,is_hs` 必须顶层 `fields` 显式请求；单次上限 6,000 行；权限 2000 积分起、**50 次/分钟**）：`L` 5,585 行（SSE 2,319 / SZSE 2,906 / **BSE 360**；主板 3,193/创业板 1,413/科创板 619/北交所 360；`is_hs` S=1,805/H=1,613/N=2,167；B 股 0 行）；`D` **347 行退市股**（SSE 151 / SZSE 191 / **BSE 5**，`delist_date` 347/347 非空，含 1 行特殊代码 `T600018.SH` 其 `market=NULL`）；`P`=0、`G`（过会未交易）=0、`UN`（未上市）=8。`disclosure_date` 正确参数是 **`end_date`**（不是 `period`），`end_date='20241231', limit=6000` 返回 5,422 行。`index_weight` 月末一次返回 300 行 | K4 主数据 **5 个状态各 1 次共 5 次请求（约 6 秒）建成**，表结构原样适配 17 字段；`disclosure_date` 用于 K2 财报增量预筛 |

**本地 #413 Parquet 缓存直接导入种子（2010-06-30–2021-12-31，共 2,800 个交易日，0 上游请求）**：
- 已核验 `raw_sha256_verify_latest.json`：2,632 个 BaoStock raw 分片 + 168 个 Tushare 补齐分片 = **2,800/2,800 天 100% 覆盖，`uncovered_days_count=0`、`bad_sha256_count=0`**，总 SHA256 冻结哈希 `sha256:e6eaad2e69cbda85508a26efe78ed2e0c30310854793eaa3fa0d35d734261419`。
- **可直接复用导入 K1/K3**（都是按 `trade_date` 截面采集的行情/估值/因子，**不涉及 `f_ann_date` Holdout 过滤**）：
  1. `tushare_daily_basic/`（2,800 分片，8,114,836 行）→ 直接灌 `vibe.stock_valuation_daily`（2010–2021 估值**零网络请求**；实测茅台 2021-04-27 Tushare fill 行 `peTTM` 是空串，所以估值**一律以 `daily_basic` 为准**，不从 raw 分片取 `peTTM`）。
  2. `tushare_adj_factor/`（2,800 分片，8,492,953 行）→ 直接灌 `vibe.adj_factor`（复权因子**零网络请求**）。
  3. `baostock_raw_daily/` + `tushare_raw_daily_fill/` → 灌 `vibe.daily_raw`（**注意 Tushare fill 的 168 天分片里 `turn`/`peTTM`/`pbMRQ`/`psTTM` 列是空字符串 `''`，入库 `double precision` 前必须把 `''` 清洗成 NULL，且 `turn` 用同日 `daily_basic.turnover_rate` 回填**；`volume` 已是股、`amount_yuan` 已是元、OHLC 已是元）。
  4. `tushare_namechange/` 本地 Parquet + 3 次最新全量 `namechange` 分页合并 → 直接产出 K1 `daily_raw.is_st`（2010–2021 按日贴 `is_st`）和 K4 `sec_name_history`。
- **不可直接导入生产的陷阱——`tushare_balancesheet/` 本地缓存有 Holdout 截断**：QS #413 采集 `balancesheet`（4,752 股 156,265 行）时执行了 Holdout 规则，**主动剔除了 695 行 `ann_date` 在 2010–2021 但 `f_ann_date` 落在 2022–2024 的重述版本**！对 2021 年因子形成日这合法，但 Vibe 回测 2022–2026 年**必须看到这些重述版本**。因此 **K2 四张表（含 `balancesheet`）一律从 Tushare 全新拉全量**，不直接复用该 Parquet。
- **复用后的增量 Tushare 成本（2010–2021 已由本地缓存覆盖，只需补 2022-01-01 至今日）**：
  - K3 `daily_basic` + K1 `adj_factor` + K1 `daily`：2022 至今约 **1,205 个交易日** × 3 接口 = **约 3,615 次请求**（按 0.35–0.4s 间隔仅 **约 21–25 分钟**）。
  - K1 `dividend` 全历史：约 **5,600 次请求（约 35 分钟）**。
  - **K1+K3 全量落库（含 2010–2021 本地缓存导入 + 2022 至今增量）总耗时仅约 1 小时串行**（原先纯 BaoStock 方案需 6–21 小时且没有 `dv_ttm`）。

以下为**无 Tushare token 时的纯 BaoStock 兜底估算（现已非首选路径，留作备份参考）**：
- 实测 BaoStock `600519` 14 年全量 `adjustflag='3'` 带全部估值/ST 字段返回 **3,636 行耗时 7.59s**；`query_stock_basic(code=...)` 仅 **0.04s/次**。
- BaoStock 全市场 5,500 股（含北交所/历史退市按 `sec_master` 全集算 ~6,800 股）初始串行回填：按 code 拉 `daily_raw`（内含估值字段一并暂存喂 K3）+ `adj_factor` 全段 + `dividend` 按年份（1990–2026 若按年循环太慢——**优化：BaoStock `year` 参数一次查多年？不支持，必须逐年；但 `query_dividend_data` 单次实测也很快（0.2–0.5s 量级，含网络往返），为控制调用次数可按股近 15 年约 15 次/股 → 6,800×15 = 10.2 万次调用就太多了！**）。
  - **重要优化决策**：BaoStock `query_dividend_data` 按「股 × 年」调用次数高达 10 万次级，**公司行为历史回填首选 Tushare `dividend`**（支持按 `ann_date` 窗口或按 `ts_code` 一次拉全该股全部年度分红记录，5,500 股 × 1 次 = 5,500 次调用，或按 30 天 `ann_date` 窗口整市场拉 14 年 = **仅 ~170 次调用**！`dividend` 接口按 `ann_date` 起止日期参数即可整市场窗口拉，注意分页循环 `limit=2000/offset` 防单次行数上限）。若坚持纯 BaoStock 零成本：公司行为按 **2012 年至今 × 只对 K1 需要的池子** 或 `yearType='operate'` 逐年并发 3 路分片（预计 **2–4 小时**），且必须写 `sync_state` 断点续传。
  - BaoStock 日线 + 估值 + 复权因子按 code 拉：每股约 `7.6s(行情估值) + 2–4s(复权因子)` ≈ 10s，6,800 股串行约 **18 小时**；用 **3 个独立 `bs.login()` 会话进程分片并行**（BaoStock 会话是进程内 socket 状态，不能跨线程共享一个 session！多进程各自 login）压到 **~6 小时**（夜间跑一轮即可，之后每日增量每股只拉最近 15 天 → 每股 0.5s 以内，全市场增量 **~15–25 分钟**）。**严禁无参 `bs.query_stock_basic()`**（实测卡死 >120s），BaoStock 所有调用外层包 30s 超时守护，卡死杀 socket 重 `login` 重试，写 `sync_state` 按 `(dataset, scope_key=ts_code)` 记录游标。

**Vibe 消费挂接（两条路径，先零侵入后原生）**：
- **路径 1（零改 runner 核心守卫，立即可用）：DuckDB / Parquet 物化桥喂 `local:` loader**
  - 已核实 `agent/backtest/loaders/local_loader.py:1-45` 原生支持 `type: duckdb`（`db_path` + `query` SQL）以及 `parquet`/`csv`，配置文件在 `~/.vibe-trading/data-bridge/config.yaml`。
  - 同步 CLI 提供子命令 `python -m src.data_ingest.materialize_local --out ~/.vibe-trading/data-bridge/qstock_raw.duckdb`：从 PG 读 `vibe.daily_raw` 增量刷新本地 DuckDB 表 `daily_raw`（含 `trade_date, open, high, low, close, pre_close, volume, amount`），并在 `config.yaml` 为请求的标的生成/更新映射条目（`columns.date: 'trade_date'`, `date_format: '%Y-%m-%d'`, `timestamp_basis: session_date`）。
  - 同时同步 CLI 提供 `--write-actions-json <path>`：查询 `vibe.corp_action_ex_day`，按 `Action` 模型严格校验输出 `[{symbol, day: 'YYYY-MM-DD', ratio, cash, pay_date: 'YYYY-MM-DD', delist: false}, ...]`，用户 config 写 `source: 'local'`、`codes: ['local:600519.SH']` 即可直接跑通现有 `prepare_python_cash`（`paper_replay.py:92` 要求的 `config['source']=='local'`）。
- **路径 2（原生体验增强，小改动）**：允许 `source='qstock'` 传 `adjustment='raw'` 读 `vibe.daily_raw`（注意主方案 §6.3 规定 `market_data._check_adjustment` 只允许 `None/'raw'`，因此 `adjustment='raw'` 恰好能穿过 gateway 现有校验而**不会被 `cn_adjust` 二次复权**！loader 收到 `adjustment` 参数时若 `None` 默认返回 qfq、`'raw'` 返回 `vibe.daily_raw`——显式区分，绝不暗换），并修改 `paper_replay.py:92` 允许 `source='qstock'` + raw 模式自动从 PG `vibe.corp_action_ex_day` 填充 `config['corporate_actions']`（config 未显式给时）。路径 2 单独立 W8d 票做评审，避免跟主 MVP 的 qfq loader 混在一起。

---

#### K2. 严格 PIT 财务报表与财务指标（P0）

**【2026-12-30 第 5a 问专项裁定】`spec/459-factor-system` 已下载的三表能不能用？**

**一句话结论（用户已于 2026-12-30 拍板「选 A」定稿）：正式回测/因子截面只走自建 K2 四表（Tushare 源）这一条路，不建 QS fuyao 三表的过渡桥，QS PG 里那三张 fuyao 表不进回测（仅保留 §6.5 的 LLM 非 PIT 展示）。** 分支里 `qstock_factor.risk.financials` 的 PIT 规则吸收进 K2 provider；`fin_report_disclosure` 小表保留给 K2 自身的每日增量预筛与披露日对拍使用。这个结论和你在 QS 自己的 Issue **#401**（CNE5 数据源终裁，已关闭）里的拍板一致。

- **1. 先分清两套「三表」——QS 分支上代码读的根本不是 PG 这三张表**
  - **PG 表**：由 `qstock-scheduler financials-store`（issue #331）写入 `public.income_statement`（202,089 行）、`balance_sheet`（197,425 行）、`cash_flow_statement`（201,659 行），来源同花顺 fuyao 在线接口。本地实际由脚本 `files/backfill-359-20261222/financials_backfill.py` 在 **2026-12-22 当天一次性全量回补**（参数 `--start 20190101 --end 20261221 --period both`，280 批 / 3,354 次请求 / 322.3 分钟 / `failed_batches=0`）。
  - **PIT 代码**：分支 `spec/459-factor-system` 里的 `src/qstock_factor/risk/financials.py`（`FinancialStatementIndex` + `ttm_at`）确实是专门算财报 PIT 和 TTM 的。但看它的上游 `src/qstock_factor/risk/snapshot_data.py:114-116,288-294`：它读取的是**冻结快照目录里的 Tushare Parquet 文件**（manifest `kind ∈ {('income',), ('balancesheet','balance_sheet'), ('cashflow','cash_flow')}`，字段 `ts_code/end_date/f_ann_date/report_type`），**根本不读 PG 的 `income_statement` 三表**！QS 自己的 CNE5 风险模型在 #401 终裁里就明确记录 fuyao 本地三表不够用、选 **Tushare 2000 积分**（`total_ncl`、`total_hldr_eqy_exc_min_int`、`oth_eqt_tools`、D&A 现金流、2012–2018 基期与真实 `f_ann_date`）。

- **2. PG 这三张 fuyao 表不能做严格 PIT 回测的四条铁证（全部只读实测）**
  1. **`report_date_ms` 不是首披露日，而是「比较数据最近一次被后续报表引用的披露日」**：QS 自己的审计（#398 `report-date-ms-audit.json`）对 228 行巨潮基准对拍 `lag<0`（早于真实披露）为 **0 行**，但**中位滞后 365 天、最大 401 天**——它虽然不漏未来，却把信息晚了整整一年才给你看。拿茅台 `600519.SH` 2019 年实测行举例（`period_end_ms` 正常，问题全在 `report_date_ms`）：

     | 报告期 `report_period` | 类型 | 营业收入（万元） | 真实首披露日（Tushare `disclosure_date.actual_date` 实测） | PG 库内 `report_date_ms` 折算日期 | 失真后果 |
     |---|---|---:|---|---|---|
     | `20190331` | quarterly | 2,164,400.27 | `2019-04-25` | **`2020-04-27`** | 晚了 367 天（变成 2020 一季报的披露日） |
     | `20190630` | quarterly | 3,948,778.83 | 2019-07 中旬 | **`2020-07-28`** | 晚了约 1 年（变成 2020 中报披露日） |
     | `20190930` | quarterly | 6,093,465.81 | 2019-10 中旬 | **`2020-10-25`** | 晚了整 1 年（变成 2020 三季报披露日） |
     | `20191231` | annual / quarterly | 8,542,957.35 | `2020-04-22` 前后（2019 年报披露季） | **`2021-03-30`** | 晚了近 11 个月（变成 2020 年报披露日） |

     **直接后果**：2020-05-01 做回测时，如果按库内 `report_date_ms <= t` 过滤，**连 2019 年报都看不到，最新能看到的财报只有 2019Q3**。这就是「时间戳失真导致因子截面严重退化」的实证。
  2. **原地 UPSERT 销毁历史版本**：表约束 `ON CONFLICT (thscode, report_period, report_type) DO UPDATE` 直接覆盖旧值，所有 `created_at` 都是 `2026-12-22` 一次写入。即使补上真实首披露日，你在 2020 年看到的数值也是 2026 年修正后的最新重述版（存在未观测重述偏差）。
  3. **历史深度只有 `2019Q1`–`2026Q3`**：`min(report_period)='20190331'`，2012–2018 一行没有（已实测 <20190331 为 **0 行**）。意味着若回测从 2012 年开始，前 7 年全空；2019 全年算同比和 TTM 还缺 **2018 年四季基期**（没基期算不出 2019 TTM）。另外 `20191231` 有 **5,403** 个不同 `thscode`（而 2019 年底 A 股实际在市仅约 3,800 只），多出来的都是 2020 年后才上市次新股回溯披露的招股书/早期年报财务——其真实首次披露在招股书日，定期报告预约披露表里查不到它们。
  4. **科目太少撑不起主流因子**：上游 fuyao `balance_sheet` 本身只给 **7 个金额科目**（没有 `total_ncl` 非流动负债、没有 `total_hldr_eqy_exc_min_int` 归母权益，`holder_equity_total` 含少数股东）；`cash_flow_statement` 只有 **6 个金额列**（无折旧摊销）；`income_statement` 的 `operating_income` 是营业收入（不是含财务公司利息的营业总收入，茅台 2024 两者差约 32.45 亿元，见 §3 第 1 条）；`fina_indicator`（ROE/毛利率/扣非 `profit_dedt` 等）按 QS 的 O3 决策**明确不落库**，全库没有。

- **3. 那能不能把 fuyao 表的时间戳修好继续用？——三条路实测对比（含本轮真实调用）**
  - **路 ① 巨潮预约披露接口 `getPrbookInfo`（QS #401 曾提过 pagesize=10000 一次拉全）**：本轮实测**已失效**——`akshare.stock_report_disclosure` 底层调 `http://www.cninfo.com.cn/new/information/getPrbookInfo` 对 `2019年报` / `2025年报` / `2026三季` 全部返回 **HTTP 500 / 非 JSON（JSONDecodeError）**，直接探针也是 500。**这条路现在不能用**（且其官方说明本来就只支持最近四期）。
  - **路 ② 巨潮公告检索 `hisAnnouncement/query` 爬标题建首披露日**：本轮实测**接口可用**（`POST https://www.cninfo.com.cn/new/hisAnnouncement/query` 返回 `code=0` 正常 JSON），但 **`pageSize` 请求 50 实测只返回 30 行**（服务端单页硬顶 30）。2025 年 4 月一个月年报公告就 `totalAnnouncement=8,964`（298 页）；覆盖 2019–2026 每年年报/半年报/季报披露高峰窗口重建全量首披露日，大约需要 **~3 万次 HTTP 请求**，重且脆。**不划算，仅作仲裁兜底抽样。**
  - **路 ③ 用 Tushare 官方 `disclosure_date` 接口拉真实首披露日（实测最便宜、最干净，强烈推荐）**：
    - 接口名 `disclosure_date`，参数 **`end_date='YYYYMMDD'`（注意参数名是 `end_date` 不是 `period`）+ `limit=6000`**，字段 `ts_code, end_date, pre_date, actual_date`（`actual_date` 就是真实披露日），含 `.SH/.SZ/.BJ`（20241231 含北交所 265 只）。
    - 本轮**真实调了 31 个报告期（`20181231` 到 `20260930` 全部季末）**：31 次请求按 0.4s 间隔约 **15 秒跑完**，每期返回 3,624–5,587 行，`actual_date` 非空率 **>99%**（茅台 2024 年报 `actual_date='20250403'`、2025 年报 `'20260417'`）。
    - 与 Tushare `income.f_ann_date` 抽样对拍（茅台 9 个关键报告期）：**15/15 完全一致，0 差异**。
    - 拿它和 QS 三表去重后的 **163,426 个 `(thscode, report_period)` 对**做匹配：**命中 145,531 对，覆盖率 89.05%**。剩下 13,895 对未覆盖主要是**上市前招股书披露的 pre-IPO 报告期**（Tushare 定期报告预约披露表只跟踪在市公司的定期报告预约，不收录上市前招股书披露日）；若要把这 11% 也补齐，只需对未覆盖涉及的股票（按缺失期数聚集）补拉少量 `income(ts_code=...)` 即可，或桥接视图直接只输出有可靠 `actual_date` 的行、绝不拿 `report_date_ms` 兜底。

- **4. QS 分支 PIT 代码逻辑里直接搬进 Vibe 的 4 个规则（吸收 `qstock_factor/risk/financials.py`）**
  1. **报表口径过滤**：只取合并报表 `report_type='1'`（QS `FinancialStatementIndex` 同样强制 `report_type='1'`）。注意 fuyao 表的 `report_type` 列含义不同——它是 `'annual'`/`'quarterly'`，其中 `'quarterly'` 在 `0331/0630/0930` 是累计值，在 `1231` 的值与 `'annual'` **100% 相同**（茅台 `20191231` 两者 `operating_income` 均为 `8,542,957.346725` 万元），所以过渡桥读取 fuyao 时**统一只取 `report_type='quarterly'` 并按 MMDD ∈ `0331/0630/0930/1231` 过滤**（顺带剔除 26 行北交所非季末异常 `report_period` 如 `'20220531'`），绝不同时取 `annual` 造成 FY 双行。
  2. **PIT 门控列**：`income/balancesheet/cashflow` 严格用 `COALESCE(f_ann_date, ann_date) <= as_of`（`f_ann_date` 为首次实际公告日优先），`fina_indicator` 用 `ann_date <= as_of`（与 Vibe `_SCHEMAS` 的 `point_in_time_column` 完全一致，也与 QS `FinancialStatementIndex` 主门控一致）。
  3. **TTM 计算（YTD 累计差分法）**：流量科目 `TTM(y, q) = Cum(y, q) + FY(y-1) - Cum(y-1, q)`（Q4/1231 时 TTM 即 FY 全年本身）；缺上年同期累计或缺上年全年时返回 `NaN` 不瞎凑——比 QS 法定截止日方案干净得多，但必须 2018 年起有数据（所以 K2 回填从 **2012 年甚至更早**开始，不能用只到 2019 的 fuyao 表凑）。Vibe 现有 `enrich_price_frames_with_fundamentals` 本身按 `merge_asof(_pit_date, end_date)` 对齐披露截面，若在因子层做 TTM 由统一工具函数复用上述公式。
  4. **诚实标注版本观测边界**：沿用 QS 已定的两个 provenance 标签——`version_observation_mode='single_f_ann_date_observed_only'` 与 `restatement_bias='possible_unobserved_in_place_revision'`。因为 Tushare 同一 `end_date` 在 `f_ann_date` 不变时也会被原地修订（前面实测茅台 121 行 `income` 中 `end_dates_with_multi_f_ann=0` 但 `end_date` 去重仅 104 个、存在同 `f_ann_date` 重复行），2000 积分档无法保证拿到全部历史中间版本；我们入库时用 `content_hash` 对整行业务字段去重保留多版本、并在 `attrs`/run card 透传上述标签，绝不假装零重述偏差。

- **5. 落地（已拍板只选路 A：严格 PIT 主源，单一路径）**
  - **唯一主源：自建 `vibe.fin_income / fin_balance / fin_cashflow / fin_indicator` 四表**（完整 DDL 见 §13，字段对齐 Vibe `_SCHEMAS` 键名 **`balancesheet`/`cashflow`/`fina_indicator`/`income`**，映射 `fin_balance`↔`balancesheet` 等）：
    - 新建 `PgFundamentalProvider`（`agent/backtest/loaders/pg_fundamentals.py`）：实现与 `TushareFundamentalProvider` 完全相同的 `describe_table(table) -> TableSchema`（复用 `_SCHEMAS`）与 `_query_pit_cut(table, codes, *, as_of, periods=None, fields=None)`（按 `ts_code IN (...)` + `pit_column <= as_of` + `end_date` 过滤走本地 PG 索引，返回未去重多版本 DataFrame，排序用 `obs_id` 保证同日决胜稳定），这样 Vibe 现成的 `enrich_price_frames_with_fundamentals` **一行不用改**即可从 PG 读取本地 PIT 数据。在 `agent/backtest/engines/base.py:565` 处根据 config 键（`fundamental_provider: 'pg'`，需加进 `runner.py:1793` 已知 config 键白名单；无配置时回退原 Tushare 在线 provider）选择注入。**回测 `enrich` 不允许回退到 QS fuyao 三表。**
    - 数据抓取成本按前面实测（`ts_code` 显式 `limit=500` 分页 + `offset += len(page_rows)` 空页终止）：约 **3–3.8 万次请求 @ 0.4s ≈ 3.5–4.2 小时**一次性后台跑完（`sync_state` 断点续传）。**每日增量与对拍用 `vibe.fin_report_disclosure` 小表**（存 `disclosure_date` 拉来的 `actual_date`，31 期约 15.4 万行、15 秒全量刷一次）：筛出 `actual_date` 落在近 10 天的 `ts_code`（并并入超 30 天未刷的兜底名单），只对这些股票拉 4 接口增量（通常几百到 2,000 次请求），并与库内 `f_ann_date` 对拍校验。W8d 顺带修复 Vibe 在线 `tushare_fundamentals.py` `_query_pit_cut` 内 `ts_code=code, period=None` 未传 `limit` 导致 100 行默认截断的 bug。
  - **明确取消路 B 过渡桥**：按用户拍板，**不建** `vibe.qs_fin_income_quasi` 或任何 QS fuyao 三表的回测过渡视图，不搬也不混用 fuyao 三表数据。QS `public.income_statement` 等三张原表保持原样不动（不删、不改、不重复存），仅继续服务 QS 自身与 §6.5 的 LLM 非 PIT 展示（显式 `point_in_time=False`）。

**为什么必须自建而非复用 QS 三表**：§6.5 已用茅台真实数据证明 QS 三表「法定截止日让 FY 与次年 Q1 同日撞车被 `merge_asof` 吞掉」「原地 UPSERT 销毁重述前旧值」「`report_date_ms` 被跨年修订」「缺 `profit_dedt`/归母权益/期末现金/`fina_indicator`」。自建表**直接对齐 Vibe 已定义好的 Tushare `_SCHEMAS` 契约**，等于把 Tushare PIT 能力本地化、可复现化。

**表结构（4 张版本表，DDL 见 §13）**：
- `vibe.fin_income`、`vibe.fin_balance`、`vibe.fin_cashflow`、`vibe.fin_indicator`。
- 公共列（4 张表都有）：
  `obs_id BIGSERIAL PRIMARY KEY`（插入顺序，用于同日多版本稳定决胜，对齐 `query_fundamentals` docstring 中「Ties on the same pit date preserve the last row in input order, which matches the natural Tushare ordering where restatements appear after originals」）、
  `ts_code VARCHAR(10) NOT NULL`（`'600519.SH'`）、
  `end_date DATE NOT NULL`（报告期期末日，如 `'2024-12-31'`）、
  `ann_date DATE NOT NULL`（首次公告日期）、
  `f_ann_date DATE`（实际/调整公告日期，`_SCHEMAS` 中前三张表的 `point_in_time_column='f_ann_date'`；`fina_indicator` 的 `point_in_time_column='ann_date'` 但也保留该列供需要时用）、
  `report_type VARCHAR(8)`（Tushare 真实报表类型代码，**默认取 `'1'` 合并报表**；剔除单季合并 `'2'`、调整母公司报表等混杂口径，防止单季流量与累计流量混进一条序列）、`comp_type VARCHAR(4)`、`update_flag VARCHAR(2)`、`content_hash CHAR(64) NOT NULL`、`source VARCHAR(16) NOT NULL DEFAULT 'tushare'`、`ingested_at TIMESTAMPTZ NOT NULL DEFAULT now()`、`raw JSONB NOT NULL`。
- 防重唯一表达式索引（允许 NULL 日期不撞车，且重复拉取幂等 `ON CONFLICT DO NOTHING`）：
  `CREATE UNIQUE INDEX ... ON vibe.fin_income (ts_code, end_date, report_type, COALESCE(f_ann_date, ann_date), content_hash);`
- 各表精确业务列（**严格抄 `_SCHEMAS` 字段名，保证 Vibe 校验与白名单零修改通过**）：

| 表 | 必须包含的 `_SCHEMAS` 字段（float8） | 额外补充的高价值字段（同存 float8） |
|---|---|---|
| `fin_income` | `total_revenue`（营业总收入，元）, `revenue`（营业收入，元）, `operate_profit`（营业利润，元）, `n_income`（净利润含少数，元） | `n_income_attr_p`（**归属母公司净利润**，比 QS `parent_holder_net_profit` 权威且同名）、`total_profit`、`income_tax`、`basic_eps`、`diluted_eps` |
| `fin_balance` | `total_assets`, `total_liab`, `total_hldr_eqy_exc_min_int`（**归属母公司股东权益，不含少数股东**——QS 没有的字段） | `money_cap`（货币资金）, `inventories`（存货）, `accounts_receiv`（应收账款）, `total_cur_assets`, `total_cur_liab`（流动比率/速动比率因子用） |
| `fin_cashflow` | `net_profit`（现金流补充表口径净利润）, `n_cashflow_act`（经营活动现金流净额）, `c_cash_equ_end_period`（期末现金及现金等价物余额） | `c_pay_acq_const_fiolta`（购建固定资产无形资产支付现金 → **FCF = `n_cashflow_act - c_pay_acq_const_fiolta`**） |
| `fin_indicator` | `eps`, `grossprofit_margin`, `netprofit_margin`, `roe`, `debt_to_assets`（**注意 Tushare `fina_indicator` 这几个利润率/负债率字段单位是 %**，入库原样保留与 Tushare 完全一致） | `roe_dt`（**扣非加权 ROE**）, `profit_dedt`（**扣非归母净利润，元**，A 股 ST/退市财务类指标 `min(归母净利,扣非净利)` 核心）、`bps`, `ocfps`, `q_roe`（单季 ROE） |

> **单位一致性说明**：K2 的金额字段（`total_revenue` 等）**直接存 Tushare 原生单位「元」**，不乘不除——因为 Vibe 现有 `tushare_fundamentals.py` 从 Tushare 拿到的就是这些数值，`enrich_price_frames_with_fundamentals` 与下游策略代码已经按 Tushare 单位编写。这与 K1 的 `amount_yuan`、QS 的万元互不干扰，靠列注释 + 来源隔离保证清晰。

**PIT 语义与真实性承诺（写到用户能看懂的程度）**：
1. 每条版本行的有效可见日期 = `COALESCE(f_ann_date, ann_date)`（`fin_indicator` 按 `_SCHEMAS` 用 `ann_date`）。
2. **上线前历史回填**：Tushare 对同一报告期保留首发版（`update_flag='0'`，`ann_date` 为首披露日）和修订版（`update_flag='1'`，`f_ann_date` 为修订披露日）。全部 insert 进版本表，天然保留「首发公告日看到首发值、修订公告日看到修订值」的双时点历史。对于上游已把中间多次修订压成最终修订版的极早期历史，在元数据里标 `pit_coverage_note: 'tushare_vintage_plus_observed_revisions'`，不吹成绝对无损审计级，但**远胜 QS 单版本覆盖**。
3. **上线后每日增量**：每天收盘后按当日新披露公告拉取并 `INSERT ... ON CONFLICT DO NOTHING`——**永不 UPDATE 老 `content_hash` 行**。配合 `vibe_ingest` 角色在 `vibe.fin_*` 上**只授 `SELECT, INSERT`（不授 `UPDATE/DELETE`）**，从数据库权限层面物理杜绝未来重述覆盖历史版本。
4. **TTM / 单季流量问题（诚实边界）**：Tushare `income`/`cashflow` 的 `report_type='1'` 流量字段是**年初至报告期末累计（YTD）**。Vibe 现有 `tushare_fundamentals.py` enrich 也是直接把 YTD 原值 attach 到日线上（这是 Vibe 现有行为，用户写 Tushare 财务策略已在此口径下）。为与 Tushare 行为 **100% 等价、不引入新的转换 bug**，`PgFundamentalProvider` **返回与 Tushare 完全相同的 YTD 原值**（不在 provider 内偷偷做单季差分）；如果用户后续需要 TTM 营收/TTM 净利，用 K2 表里干净的同口径 YTD 序列做四期滚动或相邻差分（单独立一个小 feature，配单测验证 Q1–Q4 差分与年报吻合）。

**Vibe 消费挂接（精确契约，已核对 `tushare_fundamentals.py` 真实调用点）**：
- **关键纠错点**：`enrich_price_frames_with_fundamentals` 在 `tushare_fundamentals.py:385` 调用的不是公开的 `query_fundamentals`，而是 **`provider._query_pit_cut(table, codes, as_of=as_of, periods=periods, fields=field_list)`**，且期望返回**未去重的全版本 DataFrame**（之后 `:394-408` 自己算 `_pit_date = f_ann_date` 并回退 `ann_date`、过滤 `<= as_of`、按 `['_pit_date','_end_date_parsed']` 稳定排序后 `merge_asof` 逐日生效）。同时它还调用 `provider.describe_table(table)` 读取 `point_in_time_column`。
- 因此新建 `agent/backtest/loaders/pg_fundamentals.py` 的 `PgFundamentalProvider`：
  - `list_tables()` → `sorted(_SCHEMAS)`（直接 `from backtest.loaders.tushare_fundamentals import _SCHEMAS` 或把 `_SCHEMAS` 提升为公共 `FUNDAMENTAL_SCHEMAS` 复用，避免私有名硬依赖——推荐在 `tushare_fundamentals.py` 加一个公共别名 `SCHEMAS = _SCHEMAS`）。
  - `describe_table(table)` → 返回与 Tushare 完全相同的 `TableSchema`（直接委托模块级 `_SCHEMAS`）。
  - `_query_pit_cut(table, codes, *, as_of, periods=None, fields=None) -> pd.DataFrame`：SQL 查出 `ts_code, end_date, ann_date, f_ann_date`（若 schema 有）及请求 `fields`（只从 `_SCHEMAS[table].fields` 白名单里选列，防 SQL 注入列名），`WHERE ts_code = ANY(%s) AND report_type = '1' AND COALESCE(f_ann_date, ann_date) <= %s`（若 `periods` 非空再 `AND end_date = ANY(%s)`），`ORDER BY COALESCE(f_ann_date, ann_date), ts_code, end_date, obs_id`；**Python 出口把三个日期列格式化为 `'YYYYMMDD'` 字符串（`d.strftime('%Y%m%d')`）、数值列转 `float`**，与 Tushare 返回类型完全一致。不在 provider 内做 DISTINCT ON 去重（把去重留给 `enrich` 的逐日 `merge_asof`，这样 4 月 25 日年报可见、4 月 30 日一季报再覆盖的逻辑完全自然发生，绝不重演 §6.5 同日撞车 bug，因为真实 `ann_date` 不会把年报和 Q1 钉死在同一天——即使真实同日公告，`_end_date_parsed` 排序让较新的 Q1 在当天生效，而年报在「年报已发、Q1 未发」的整个时间窗内都是可见的）。
- 切换开关（最小侵入 `engines/base.py:565`）：
  - 新增工厂函数 `build_fundamental_provider(config)`：`fundamental_provider='tushare'`（默认不变）走 `TushareFundamentalProvider()`；`'pg'` 强制 `PgFundamentalProvider`（缺表/缺 DSN 直接报错，不静默联网）；`'auto'` 在配置了 PG DSN 且 `vibe` 表存在且最新同步水位覆盖回测 `end_date` 前 N 天内时选 PG，否则回退 Tushare 并在 run 元数据里记录 `fundamental_provider_used`。
  - 把 `fundamental_provider` 加进 `BacktestConfigSchema` 已知字段（`runner.py:1793` `_unrecognized_config_keys` 会对未知键打「was silently ignored」警告，必须登记）。同时把 `_maybe_enrich_fundamentals` 报错文案（`base.py:582` 写死 `"fundamental_fields requested but Tushare enrichment failed"`）改为包含实际 provider 名的通用文案。

**K2 采集参数、分页保护与耗时估算（2026-12-30 按 2000 积分实测重写）**：

QS 已有相关研究：#450（2000 积分最小权限核验，CLOSED）、#461（财报多版本与分页探针，**截至今日仍 OPEN 未执行——本文已用受控探针把它验证完了**）、#462（`factor_staging` 采集工具）、#474（按窄窗二分估算 3 表需 10 万+ 次请求）。本文实测给出更准确且成本**低一个数量级**的结论：

1. **2000 积分硬约束：`ts_code` 必填！**
   - 实测 `income`/`balancesheet`/`cashflow`/`fina_indicator` **不传 `ts_code`**（无论传 `period='20241231'` 还是 `f_ann_date='20250429'`）全部立即返回 `code=50101, msg='必填参数, ts_code'`（参数校验拒绝，0.3s 返回）。→ **绝不能按报告期或公告日一次拉全市场财报，也不能按日按公告日整市场扫增量**。
2. **突破 100 行截断的正确分页法（实测）**：
   - 不传 `limit` 裸调 `income(ts_code=...)` 默认只返回最近 **100 行**（2010 年前的数据会被悄悄截掉；QS #450 实测平安银行恰好 100 行截断）。
   - **对 `income`/`balancesheet`/`cashflow`：显式传 `limit=500` 可突破 100 行默认上限，且 `offset` 生效！** 实测 `income(ts_code='600519.SH', limit=500, offset=0)` 一次返回 **121 行**（1998–2026 全部历史），`limit=50, offset=100` 精确返回剩余 **21 行**最老数据。→ 单股全历史一般 **1 次调用**即可拿全（最多 2 页）。
   - **`fina_indicator` 例外——服务端硬顶 100 行，`limit=500` 也只给 100 行！** 实测 `fina_indicator(ts_code='600519.SH', limit=500, offset=0)` 仍返回恰好 **100 行**（且响应**无 `f_ann_date` 列**，与 `_SCHEMAS` `point_in_time_column='ann_date'` 一致）。→ 必须按 **`limit=100, offset=0,100,...` 翻页**（每股约 2–3 页）。
   - **通用安全分页器（防 `fina_indicator` 式服务端改小 page size 陷阱）**：所有接口统一用「`offset += len(page_rows)`，直到返回**空页 `len==0`** 才停」（外加 `max_pages=30` 硬护栏，达到 30 页仍未空页则报错不静默截尾）。**绝不能用 `offset += requested_limit` 或 `len(page) < requested_limit` 提前退出**——否则 `fina_indicator` 请求 500 返回 100 时会误以为已到尾页而丢掉 2012 年前的指标！
   - **财报重复行与多版本真相**：实测茅台 `income` 121 行里 `distinct end_date` 104 个，17 个 `end_date` 出现 2 行，但 **`end_dates_with_multi_f_ann = 0`（同一 `end_date` 对应多个不同 `f_ann_date` 的版本数为 0）**，重复行是同 `(ts_code, end_date, report_type, f_ann_date)` 的**整行完全相同重复**（2000 积分默认只返回 `report_type='1'` 合并报表）。
     - 入库幂等：用 `raw JSONB` 规范化 JSON（key 排序）算 `content_hash` 并先按整行去重，再 `INSERT ... ON CONFLICT DO NOTHING`。
     - **残余重述偏差必须诚实披露**：2000 积分接口观测不到「同一 `f_ann_date` 原地改数前后的快照差」（QS #474 称为 `restatement_bias='possible_unobserved_in_place_revision'`）。但相比 QS 现有三表用**法定截止日伪造披露日**，我们用的是**真实 `f_ann_date`/`ann_date`**，配合 Vibe 现有 `merge_asof` 能保证「绝不在真实披露日之前看到数据」。在 run 元数据与 `fin_*` 表注释中如实标注 `version_observation_mode='single_f_ann_date_observed_only'`，不夸大为审计级全版本快照。
3. **存量全量回填成本（沪深含退市约 5,570 只，以 `vibe.sec_master` 白名单为准）**：
   - `income`/`balancesheet`/`cashflow` 各约 **1–2 次/股**（共 ~16k–22k 次），`fina_indicator` 约 **2–3 次/股**（~12k–16k 次）→ 合计约 **2.8–3.8 万次 HTTP**。
   - 限流频率：2000 积分官方频次 **200 次/分钟**；QS #413 实测以 **0.35s 间隔（约 171 次/分）**跑完 10,528 次 Tushare 请求 **0 次限流拒绝**（QS 代码库默认 0.5s、硬下限 0.4s 更保守）。本方案默认 **`min_interval_s=0.4s`**（150 次/分，更稳），2.8–3.8 万次 ≈ **3.1–4.2 小时串行**（若用 0.35s 约 2.7–3.7 小时）。每个接口每日请求量仅 ~5.5k–16k 次，远低于官方 **100,000 次/接口/日** 上限。
   - **断点续传**：`sync_state` 按 `(dataset=api_name, scope_key=ts_code)` 记录已完整同步的股票（含最后一页空页确认），进程中断/夜间窗口重启后已完成股票 **0 重复请求**。
   - **不直接复用本地 `tushare_balancesheet` Parquet**（理由见上文：QS 采集时剔除了 695 行 2022–2024 `f_ann_date` 的重述版本，不满足 Vibe 跨 2022 回测的 PIT 完整性），四表统一从 Tushare 重拉干净全量。
4. **每日增量成本（利用 `disclosure_date` 预筛，避免每天 2 万次重拉）**：
   - 因 `ts_code` 必填，不能按 `f_ann_date` 整市场扫公告；若每天对 5,570 股全刷 4 接口要 ~2 万次（~2.5 小时/天），太浪费。
   - **优化**：用 `disclosure_date(end_date=当前及上一报告期, limit=6000)`（实测一次返回 5,422 行）拿到全市场预约/实际披露日 `actual_date`，只挑出 **`actual_date` 落在最近 10 个自然日内**的 `ts_code`（财报季每天几百只，非财报季接近 0 只；另并入 `sync_state.cursor_date` 超 30 天未刷新的兜底名单），对这些股票按 `ts_code` + `start_date=最近30天`（公告日参数）拉 4 接口增量。日增量通常只需 **几百到 2,000 次请求（3–15 分钟）**。晚间 20:30 调度完全跑得完。
5. **顺手发现 Vibe 现有在线 `TushareFundamentalProvider` 的截断缺陷（W8d 顺带修）**：
   - `agent/backtest/loaders/tushare_fundamentals.py:217` 现有代码为 `managed_reader(api_method)(ts_code=code, period=None)`——**没传 `limit`、也没传 `start_date/end_date`**！在 2000 积分下会被服务端默认 **100 行截断**（回测 2010–2015 年的基本面在茅台等老股上会悄悄缺早期财报）。
   - 在 W8d 中给该在线 provider 也加上 `limit` 分页循环（`income/balancesheet/cashflow` 用 `limit=500` 空页终止，`fina_indicator` 用 `limit=100`），并加离线单测覆盖。这也让没有配置 PG 的用户走默认 Tushare 链同样受益。

- 字段过滤：落库时**只保留标准合并报表口径**（Tushare 请求参数显式传 `report_type='1'`；同时把 `comp_type` 金融报表类型差异在 `raw` JSONB 留档，金融股专用科目后续需要再从 `raw` 扩列；`balancesheet.total_share` 单位实测是**股**，而 `daily_basic.total_share` 是**万股**，注意区分）。日期范围：不传 `start_date/end_date` 由 `ts_code` 直接拉全上市以来历史（`income` 用 `limit=500` 1 页即全），更彻底且无需为报告期分窗。
- **单位一致性说明**：K2 的金额字段（`total_revenue` 等）**直接存 Tushare 原生单位「元」**，不乘不除——与 Vibe 现有 `tushare_fundamentals.py` 完全一致（QS 三表是万元、且收入字段名与口径不同，互不混用）。

---

#### K3. 历史日频个股估值与市值（P0）

**表 `vibe.stock_valuation_daily`**（DDL 见 §13）：
- `PRIMARY KEY (trade_date, ts_code)`，另建索引 `(ts_code, trade_date)`。
- 估值五字段严格对齐 `valuation_loader.py:38` `VALUATION_FIELDS`：`pe`, `pe_ttm`, `pb`, `ps_ttm`, `dv_ttm`（全 `DOUBLE PRECISION`，单位与 Tushare `daily_basic` 完全一致，`dv_ttm` 为 %）。
- 扩展市值与换手列：`total_mv_wan`, `circ_mv_wan`（**列名直接带 `_wan` 后缀标明万元**，消除一切单位歧义；提供视图或 Python 常量说明乘 1e4 为元）、`total_share_wan`, `float_share_wan`（万股）、`turnover_rate`（%）。
- 幂等与覆盖规则：估值是**当日收盘截面事实**，不像财报有事后会计重述（偶有股本微调的口径刷新），用 `INSERT ... ON CONFLICT (trade_date, ts_code) DO UPDATE SET ... updated_at = now()` 按交易日整体幂等刷新是安全且标准的（仅限同一 `trade_date` 内刷新，绝不跨日重算历史估值口径）。

**采集与 K1 共批次优化（省一半网络时间）**：
- **首选 Tushare + 本地 #413 缓存（已实测 2000 积分全部可行）**：2010-06-30–2021-12-31 直接导入本地 `tushare_daily_basic` 2,800 个 Parquet 分片（8,114,836 行，含全部五估值字段 + `total_mv/circ_mv/total_share/float_share/turnover_rate`，**0 网络请求**）；2022-01-01 至今用 `daily_basic(trade_date=...)` 按交易日拉（单日实测 5,508 行一次返回，`limit=6000, offset` 空页终止兜底分页），约 1,205 个交易日 ≈ **1,205–2,400 次请求（10–20 分钟）**。`total_mv/circ_mv/pe/dv_ttm` 全部一手精确。
- **纯免费 BaoStock（与 K1 同批，仅作无 token 兜底）**：前面实测 `query_history_k_data_plus(adjustflag='3')` **同一次 HTTP 返回里就带 `peTTM, pbMRQ, psTTM, turn, isST`**。因此 ingest 设计一个 BaoStock 原始行解析器，**一次抓取同时写 `vibe.daily_raw` 和 `vibe.stock_valuation_daily` 两张表**（零额外网络调用）：
  - `pe_ttm ← peTTM`, `pb ← pbMRQ`, `ps_ttm ← psTTM`；
  - `circ_mv_wan`（流通市值，万元）：非停牌日（`turn > 0` 且 `volume > 0`）用 `float_shares = volume / (turn / 100.0)`，`circ_mv_wan = close * float_shares / 1e4`（当 `volume` 与 `turn` 单位同口径，二者比值即流通股数；停牌日 `turn=0` 则沿用上一条非停牌流通股本快照）；
  - 缺失字段 `dv_ttm` 与静态 `pe` 标 NULL（`load_valuation_panel` 对 PG 未覆盖的 field 自动落回 Tushare/BaoStock 在线分支，接口天然支持按 field 补空，见 `valuation_loader.py:293-300` 现有的按字段 `fallback_fields` 逻辑——**我们的 PG 分支必须复用这套「按字段找缺口补漏」的设计，而不是整批非黑即白**）。

**Vibe 消费挂接（`agent/backtest/loaders/valuation_loader.py:258-300`）**：
- 在 `cn_symbols` 过滤之后、`api = _resolve_tushare_api(api)` 之前插入 PG 批量读取（仅当配置开关 `valuation_source` 或 env `VIBE_VALUATION_PG_FIRST=true` 开启，或 `auto` 模式且 PG 覆盖请求区间）：
  - 一次 SQL：`SELECT trade_date, ts_code, pe, pe_ttm, pb, ps_ttm, dv_ttm FROM vibe.stock_valuation_daily WHERE ts_code = ANY(%s) AND trade_date BETWEEN %s AND %s`（**一条 SQL 取代现有 `:269-290` 每只股票一次 `api.daily_basic` 的网络循环**）。
  - 在内存中按 `ts_code` pivot 成 `series_by_field: dict[field, dict[code, pd.Series]]`，保持与现有 `:266` 完全相同的数据结构！
  - 之后继续执行现有的 `tushare_served = {field ...}` / `fallback_fields` / `_load_baostock_valuation` 段落，让 PG 没覆盖的字段或股票缺口照旧走 Tushare→BaoStock→NaN 兜底。`load_valuation_panel` 函数签名与返回类型完全不变，两个现有调用方（`runner._inject_valuation_panel` 与 `attach_cn_valuation`）零改动受益。

---

#### K4. 无幸存者偏差 PIT 证券主数据 / 名称 ST 史 / 指数成分（P1，建议首批一起建）

虽然 §6.1 主方案用 QS `stock_list` 支撑**当日**股票简称搜索已经够好，但**回测股票池（universe）不能只看今天还活着的股票**。用 2026 年的 5,227 只 A 股回测 2012–2025，会自动删掉这 14 年间退市的几百只股票（`PT金田A` 等已退市标的），产生严重幸存者偏差；同样拿今天的沪深 300 成分去回测 2018 年也是前视。这张表体量极小、Tushare 已授权，十几秒就能建准，性价比极高。

##### `vibe.sec_master`：严格适配 Tushare `stock_basic`（官方文档 doc_id=25）

**设计原则**：既然用户明确要求「证券主数据从 Tushare 补，表结构适配 doc_id=25」，主表就**原样保留 Tushare 全部 17 个输出字段名与业务含义**（不改名成 `board`/`bs_code` 等私有字段，不加与 Tushare 冲突的枚举约束），只在 PG 侧做三件事：① 日期由 `'YYYYMMDD'` 字符串解析为 `DATE`；② 补充两个本地审计列（`source`、`updated_at`）；③ 去掉不合理的非空假设（如未上市股无 `list_date`、个别特殊退市代码 `market=NULL`）。

官方 doc_id=25 核对要点（**2026-12-30 已抓官方页面 + 2000 积分实测双重确认**）：
- **权限与限量**：2000 积分起；单次最多 **6,000 行**；**每分钟 50 次**（`stock_basic` 接口级独立限频，比普通接口严，必须单独限速 ≥1.25s/次）。
- **17 个输出字段中 7 个非默认显示**：默认只回 10 列（`ts_code, symbol, name, area, industry, cnspell, market, list_date, act_name, act_ent_type`），其余 **7 列必须在 HTTP 顶层 `fields` 参数显式声明**才返回：`fullname, enname, exchange, curr_type, list_status, delist_date, is_hs`。实测顶层传全 17 列 → **17 列全部成功返回**；误放 `params` 里 → 只回 10 列。
- **`list_status` 有 5 种（不是 3 种）**：`L` 上市、`D` 退市、`G` 过会未交易、`P` 暂停上市、`UN` 未上市（默认 L）。**所以 `list_status` 列类型必须 `VARCHAR(4)`，绝不能 `CHAR(1)`**（`'UN'` 两个字符会被 `CHAR(1)` 截断/报错）。
- **`exchange` 与 `market` 都是中文/官方原值**：`exchange` ∈ `'SSE'/'SZSE'/'BSE'`；`market` ∈ `'主板'/'创业板'/'科创板'/'北交所'`（文档另提可能含 `'CDR'`，实测 `D` 里 1 行 `T600018.SH` 的 `market` 为 NULL）。**不加会误伤新板块或 NULL 值的死枚举 CHECK**。
- **官方边界提示**：doc_id=25 明确注明「旧版上的 PE/PB/股本等字段请在每日指标（`daily_basic`）中获取」——因此 `sec_master` 不存任何估值/股本时序（估值归 K3 `stock_valuation_daily`，股本变化后续若需精确股本也放日频表按 `daily_basic.total_share/float_share` 补），与本文划分完全一致。

**17 个 Tushare 原字段 + 2 个审计列（DDL 见 §13）**：

| 列名 | PG 类型 | 官方含义 / 实测取值（2026-12-30） | 是否可直接当 PIT 用 |
|---|---|---|---|
| `ts_code` | `VARCHAR(12) PRIMARY KEY` | TS 代码 `'600519.SH'` / `'920001.BJ'`（沪深北后缀 `.SH/.SZ/.BJ`） | ✅ 标识列 |
| `symbol` | `VARCHAR(10) NOT NULL` | 股票代码（标准 A 股 6 位如 `'600519'`；D 中 1 行特殊代码 `'T600018'` 为 7 位） | ✅ 用于 JOIN QS `stock_code`（限 6 位标准码） |
| `name` | `VARCHAR(64) NOT NULL` | 股票简称（当前简称！历史简称见 `sec_name_history`） | ⚠️ **当前值**，历史名称/ST 用 `sec_name_history` |
| `area` | `VARCHAR(32)` | 地域（如 `'贵州'`，可 NULL） | ⚠️ 当前静态属性 |
| `industry` | `VARCHAR(64)` | 所属行业（Tushare 自带静态行业粗标签，**非申万 PIT**） | ❌ **禁止用于回测 PIT 行业中性化**（历史行业一律用申万 `vibe.sw_industry_class` 或 Tushare `index_member_all`） |
| `cnspell` | `VARCHAR(32)` | 拼音缩写 | ✅ 检索辅助 |
| `market` | `VARCHAR(16)` | 市场类型：主板/创业板/科创板/北交所（D 中 1 行 NULL） | ✅ 板块标签（板块规则仍按代码前缀+日期判更稳） |
| `list_date` | `DATE`（可 NULL） | 上市日期（原 `'YYYYMMDD'` 转 DATE；`UN` 未上市可 NULL） | ✅ **PIT 上市日**（与 `delist_date` 联合判断历史在市状态） |
| `fullname` | `VARCHAR(128)` | 股票全称 | ⚠️ 当前值 |
| `enname` | `VARCHAR(256)` | 英文全称 | ⚠️ 当前值 |
| `exchange` | `VARCHAR(8)` | 交易所代码：`'SSE'/'SZSE'/'BSE'` | ✅ 交易所归属 |
| `curr_type` | `VARCHAR(8)` | 交易货币（实测全 `'CNY'`） | ✅ 币种 |
| `list_status` | `VARCHAR(4) NOT NULL` | 当前上市状态：`'L'/'D'/'G'/'P'/'UN'` | ❌ **当前截面快照，绝不能直接当历史在市过滤**（2015 年回测不能用今天 `list_status='L'` 滤掉当时在市、后来才退市的 `'D'` 股！历史在市一律用 `list_date/delist_date` 区间） |
| `delist_date` | `DATE`（可 NULL） | 退市日期（D 类 347/347 非空；在市 NULL） | ✅ **PIT 退市日** |
| `is_hs` | `VARCHAR(4)` | 是否沪深港通标的：`'N'` 否 / `'H'` 沪股通 / `'S'` 深股通 | ⚠️ **当前截面值，非历史纳入时点**（历史港股通成分未建表前不得当 PIT 过滤器） |
| `act_name` | `VARCHAR(128)` | 实控人名称 | ⚠️ 当前值，非 PIT |
| `act_ent_type` | `VARCHAR(64)` | 实控人企业性质 | ⚠️ 当前值，非 PIT |
| `source` | `VARCHAR(16) NOT NULL DEFAULT 'tushare'` | 本地审计列：数据来源 | — |
| `updated_at` | `TIMESTAMPTZ NOT NULL DEFAULT now()` | 本地审计列：本行最近同步时间 | — |

**索引与容量**：主键 `ts_code`；普通索引 `(symbol)`（JOIN QS 6 位裸码用）、`(list_date, delist_date)`（历史截面在市查询用）、`(exchange, list_status)`（按交易所筛选）。全量 L+D+P+G+UN 共约 **5,940 行，<20 MB**。

**另外两张表**：
1. `vibe.sec_name_history`（名称与 ST 状态区间表，**区间统一左闭右开 `[start_date, end_date)`**，与 Vibe `industry_loader.py:68` `_OPEN_ENDED` 区间惯例一致）：
   - 复合主键 `(ts_code, start_date)`，列 `end_date DATE`（当前有效 NULL 表示开口，查询条件 `start_date <= d AND (end_date IS NULL OR d < end_date)`）、`name TEXT NOT NULL`、`is_st SMALLINT NOT NULL DEFAULT 0`、`source`。外键 `REFERENCES vibe.sec_master(ts_code)`（因为 `sec_master` 保留全部原始行，外键绝不悬空）。
   - 数据来源（Tushare `namechange` 优先）：**不带 `ts_code` 按 `limit=6000, offset=...` 全市场分页，实测仅 3 次请求拿全 14,308 条记录（含退市股，如 `000018.SZ` 神城A退的完整 ST 改名链）**。注意 Tushare 原始 `end_date` 是**闭区间（含当天）**（实测前一条 `end_date='20191124'`、下一条 `start_date='20191125'`）→ 入库转成左闭右开 `[start_date, end_date)` 时用 **`end_exclusive = next_start_date`（同股按 `start_date` 排序取下一条 `start_date`，缺失时才回退 `end_date + 1 day`，当前有效则 NULL）**，`is_st = 1 if 'ST' in name else 0`（含 `*ST`、`ST`、`S*ST` 等，QS #413 与 BaoStock `isST` 在 60,222 个股日上验证 **0 误差**）。
2. `vibe.index_member_pit`（指数成分进出区间表，统一 `[in_date, out_date)`）：
   - 主键 `(index_code, ts_code, in_date)`，列 `out_date DATE`（NULL = 当前仍在册）、`source`；
   - 查询某日 `d` 在册成分：`WHERE index_code = '000300.SH' AND in_date <= %s AND (out_date IS NULL OR %s < out_date)`。

**采集策略（`sec_master` 全量 5 次请求约 6 秒，零截断零丢行）**：
- **`sec_master`（Tushare 首选，已实测）**：
  - 循环 `list_status` ∈ `('L', 'D', 'P', 'G', 'UN')` 共 **5 次调用**，每次传顶层 `fields` = 全部 17 字段、`limit=6000`（或留默认，因单次最大 6,000 行 > L 的 5,585 行已能一次装下；显式传 `limit=6000, offset=0` 且若返回恰好 6,000 行则继续翻页更稳妥）。
  - 限速：`stock_basic` 单独节流 `min_interval_s=1.25s`（50 次/分），5 次调用约 6 秒全部完成。
  - 写入采用 `INSERT ... ON CONFLICT (ts_code) DO UPDATE` 全 17 字段覆盖 + `updated_at=now()`（主数据表允许 UPSERT 维护当前状态，`list_date/delist_date` 落历史事实；`sync_run` 记录本次各状态行数）。
  - **原样保留所有返回行**（含 `UN` 的 8 行未上市新股与 `D` 里的 `T600018.SH`），不静默删行破坏可审计性；在 `stock_master` 统一视图与回测查询辅助函数里用**标准 A 股代码谓词**隔离非标准代码。
- **`sec_name_history`**：优先 Tushare `namechange` 3 次全市场分页直接生成半开区间（已授权 2000 积分，`namechange` 实测无积分特殊限制）；`daily_raw.is_st` 若后续从 BaoStock 同步可作交叉校验。
- **`index_member_pit`**：Tushare `index_weight(index_code='000300.SH', trade_date=月末交易日)` 月末成分权重（已实测 300 行一次返回），或 BaoStock 免费 `query_hs300_stocks(date=月末日)` / `query_zz500_stocks(date=月末日)` 兜底；相邻两期差集推导 `in_date/out_date`，注释写明采样粒度。

**业务挂接与三条铁律（防误用）**：
1. **标准 A 股可回测代码过滤**（隔离 `T600018.SH`、B 股、未来 `UN` 股）：代码与日期先判 `m.symbol ~ '^[0-9]{6}$'`（标准 6 位数字代码，北交所 `920xxx` 自动包含）；若只跑沪深则再加 `m.exchange IN ('SSE','SZSE')`。统一视图 `vibe.stock_master` 同时提供 `stock_code` 列（非 6 位数字时为 NULL，可直接 `WHERE stock_code IS NOT NULL`）。
2. **历史在市截面用 `list_date` / `delist_date`，绝不用当前 `list_status`**：
   ```sql
   -- 某交易日 d 的全部真实在市标准 A 股（含当时在市、后来退市的股票，自动剔除未上市与已退市）
   -- :d 为 DATE（例如 DATE '2015-06-12'），返回的 stock_code 可直接 JOIN QS 的 6 位裸码
   SELECT m.stock_code, m.ts_code, q.close, q.volume
   FROM vibe.stock_master m
   JOIN public.stock_daily_qfq q
     ON q.stock_code = m.stock_code
    AND q.trade_date = to_char(DATE '2015-06-12', 'YYYYMMDD')
   WHERE m.stock_code IS NOT NULL                -- 标准 6 位数字 A 股（排除 T600018 等特殊代码）
     AND m.list_date <= DATE '2015-06-12'
     AND (m.delist_date IS NULL OR DATE '2015-06-12' < m.delist_date)
     AND m.exchange IN ('SSE', 'SZSE');          -- 若想连北交所一起选，去掉本行即可（QS qfq 本身无 BJ）
   ```
   （注：QS `stock_daily_qfq.trade_date` 是 `'YYYYMMDD'` text、`stock_code` 是 6 位裸码；用 `to_char(:d, 'YYYYMMDD')` 显式格式化，不在 `q.trade_date` 列上做隐式 cast，保住 `(stock_code, trade_date)` 主键索引。）
3. **`industry`、`is_hs`、`act_name`、`act_ent_type` 仅作展示/参考，不作 PIT 回测过滤因子**：历史行业用 `vibe.sw_industry_class`（申万 PIT）或 Tushare `index_member_all`，历史 ST 用 `vibe.sec_name_history`。
4. **股票名称与代码搜索**：当日简称搜索仍可用 QS `stock_list`（5,583 只在市股）保持原方案不变；退市股或全字段搜索可只读查 `vibe.stock_master`（无需改 QS）。

#### K5. 全市场交易日历表 `vibe.trade_calendar`（用户第 2 条拍板：A / 港股 / 美股各一列，一年 365/366 行）

> 本节**取代**早期「交易日历不建物理表、只建 `index_daily WHERE index_code='000001'` 视图」的建议（§6.2 与 §12.2 已同步更新），但**不改变** Vibe 进程内部 `calendars.json` + 内存 `exchange_calendars` 的运行时日历机制（防止 `calendar_version` 哈希随 PG 数据更新漂移而破坏 `HistoryStore` chunk 一致性）。

**1. 表结构原则（严格按用户要求的最小对称结构）**
- **主键 `cal_date DATE`**：按自然日连续铺满，**每个完整年份恰好 365 行（闰年 366 行）**，不跳周末/节假日；起始 `1990-01-01`（1990 年 1–12 月整年铺满，`is_open_a` 在 `19901219` 上交所开市前自然为 `0`），终止到 Tushare 当前已发布的最末年 12 月 31 日（实测**已到 `2027-12-31`**），共 **13,879 行（<2 MB）**。
- **三个市场开市标志列**：`is_open_a SMALLINT`、`is_open_hk SMALLINT`、`is_open_us SMALLINT`，均 `NOT NULL DEFAULT 0 CHECK (... IN (0,1))`。
  - A 股一列即可：实测沪深 `trade_cal` `exchange='SSE'` 与 `'SZSE'` 在 2023–2026 共 1,461 天 **0 差异**，沪深北法定节假日与休市安排相同（北交所同为证监会统一休市安排，可用 `'BSE'` 参数做年检对账）。
- **辅助列只保留溯源信息**：`source VARCHAR(24)`（`'tushare'`，未来若有手工特殊休市修正可用 `'tushare+manual'` 标识）与 `updated_at TIMESTAMPTZ`。上一交易日等需求用 SQL `MAX(cal_date) WHERE cal_date < :d AND is_open_a = 1` 即毫秒级得出（1.4 万行小表无需额外冗余 `pretrade_date_*` 三列）。

**2. 回答「港股休息半天应该也算是开市吧」——是的，数据实测确认你的判断**
- Tushare `hk_tradecal.is_open` 的语义就是「**当日是否开市（有连续竞价或上下午交易时段）**」，**半日市也是 `1`**：
  - 实测半日市全部为 `1`：`2024-02-09`（除夕）、`2024-12-24`（平安夜）、`2024-12-31`、`2025-12-24`、`2025-12-31`、`2026-02-16`（2026 除夕）；
  - 与 Vibe 自带 `exchange_calendars` 的 `XHKG` 核对：2015 年以来全部 **26 个 `<13:00 HKT` 收盘的半日市**，`hk_tradecal.is_open=1` 命中 **26/26（100%）**；`XHKG` 本身也把这些半日市视为有效 session（收盘 UTC 04:00 = 香港 12:00）。
  - 对照全天休市日均为 `0`：`2024-12-25`（圣诞节）、`2024-07-01`（香港回归纪念日）等。
- **需要写进契约的边界**：`is_open_* = 1` 只代表「今天开市」，**不代表今天是完整 4/5.5/6.5 小时交易日**。港美股半日市收盘时间分别是香港 **12:00**（通常为 12:00 或 13:00，以 `XHKG` 为准）与纽约 **13:00 ET**。日频回测不受影响；分钟级或按收盘时间截断的场景要同时查本地 `exchange_calendars` 的 `session_close`（或者后续确有需求再加一张仅记录半日市的附表，当前按你定的 3 列简洁结构不加）。
- **美股同理**：`us_tradecal` 在美股半日市（独立日前一日 `2024-07-03`、感恩节后次日 `2024-11-29`、平安夜 `2024-12-24`）也全部 `is_open=1`，全天假日（感恩节 `2024-11-28`、圣诞节、Labor Day `2026-09-07`）为 `0`。

**3. 三个数据源接口实测对照（用 QS `.env` 的 2000 积分 token 真实调用，未回显 token）**

| 市场列 | Tushare 接口与文档 | 实测返回字段 | 半日市 `is_open` | 单次行数硬上限与超限行为 | 独立限频 | 推荐分段拉法（全历史） | 与本地 `exchange_calendars` 对账 |
|---|---|---|---|---|---|---|---|
| `is_open_a` | **`trade_cal`**（doc_id=26） | `exchange, cal_date, is_open, pretrade_date`（`is_open` 为整数 0/1，`cal_date` 含非交易日，2024 恰好 366 行：242 开 / 124 休） | 港股才涉及；A 股不午休（中午休市整天仍开市=1） | 实测一次拉 1990–2027（13,527 行）**未截断**（保守起见仍按 10 年一段拉） | 无特殊低限频，走全局 ≥0.4s 间隔即可 | 1990 起按 **10 年一段**（~3,653 行）共 **4 段 4 次请求** | 与 `XSHG` 在 1991-01-01..2026-12-31 对比 **8,788 == 8,788，0 差异**；已发布 **2027 全年 365 行（243 个开市日）** |
| `is_open_hk` | **`hk_tradecal`**（doc_id=250） | 仅 3 列 `cal_date, is_open, pretrade_date`（**无 `exchange` 列**；顶层 `fields` 传 `half_day` 等额外字段会被静默忽略仍只回这 3 列） | **1 = 开市**（26/26 半日市全部为 1） | **硬上限 2,000 行，超限只返回「最新的 2,000 行」**（一次拉 1980–2030 只拿到 `20220711–20271231` 共 2,000 行，静默丢掉 2012 年以前全部历史！） | 无特殊低限频，走全局 ≥0.4s | 按 **4 年一段**（4×366=1,464 < 2,000）拉 1980/1990–2027 共 **10–12 次请求**（若从 1990 年起算只需 10 段） | **1999-01-01 至今**与 `XHKG` 只差 **2 天**：`2023-09-01`（台风苏拉）和 `2023-09-08`（世纪黑雨），这 2 天港交所**实际临时停市** Tushare 为 `0` 更准，规则日历 `XHKG` 仍算开市。**1986–1998 早期**有 **145 天**差异（回归前后佛诞/重光等法定假规则简化差异），PG 表以 Tushare 交易所记录为准 |
| `is_open_us` | **`us_tradecal`**（注意接口名不是 `us_trade_cal`，后者报 `40101 请指定正确的接口名`） | 仅 3 列 `cal_date, is_open, pretrade_date` | **1 = 开市** | **硬上限 6,000 行，超限同样只返回最新 6,000 行**（一次拉 1990–2030 只拿到 `20110729–20271231`） | **20 次/分钟**（实测触发 `code=40203`：`抱歉，您访问接口(us_tradecal)频率超限(20次/分钟)`） | 按 **10 年一段**（~3,653 行 < 6,000）拉 1990–2027 共 **4 段 4 次请求**（客户端节流间隔 `3.1s`） | 与 `XNYS` 在 2000-01-01..2027-12-31 对比 **7,041 == 7,041，0 差异**；同样已发布到 **2027-12-31** |

- **关于「美股我们没有数据权限」的实测纠正**：本 token（Tushare Pro 2000 积分）调用 `us_tradecal` 返回 **`code=0` 正常数据**，美股日历**有权限、可直接填满 `is_open_us`**。顺手实测 `us_daily`（AAPL 2024-01 日线 7 行）与 `hk_daily`（00700.HK 7 行）在这 2000 积分下也都返回 **`code=0`**——所以至少 Tushare 2000 档的美股/港股日历和日线行情接口当前都是通的（港美股财报/特色数据是否受限未逐项测，不在本轮范围）。
- **总请求量**：从 1990-01-01 起铺满到 2027-12-31：A 股 4 次 + 港股 10 次 + 美股 4 次 ≈ **18 次请求**，考虑 `us_tradecal` 的 3.1s 间隔（12 秒）和其余接口 0.4s 间隔（约 6 秒），**约 20 秒左右**全部拉完。
- **Vibe 现有环境的两个离线日历陷阱（本次顺带实测发现，落实施时绕开）**：
  1. **本机 `exchange_calendars` 4.13.2 的 XSHG 节假日只预置到 2026 年**：默认工厂 `xc.get_calendar('XSHG')` 会话范围仅 `2007-01-04..2026-12-31`（起始 2007 是预计算 sidecar 默认切片，非规则不支持 1991 年；显式 `XSHGExchangeCalendar(start=..., end=..., side='left')` 可覆盖 1991 起且与 Tushare 0 差异）。但 `end` 不能超过 **2026-12-31**——而 Vibe `agent/src/data_gateway/calendars.py:schedule` 会传 `end = upper + timedelta(days=7)`！一旦后续把 `a_share -> XSHG` 加进 `calendars.json` 并查询 **2026-12-25 之后**的区间，会直接抛 `ValueError: The XSHG holidays are only recorded to the year 2026`。解法：升级 `exchange_calendars` 包，或把 PG `vibe.trade_calendar` 的 `is_open_a` 作为补充日历源 / 截断 `upper` 缓冲并同步更新依赖锁。PG `vibe.trade_calendar` 已有 **2027 全年 243 个 A 股交易日**，不受此库版本限制。
  2. **Vibe 现有 `hk_equity -> XHKG` 规则日历的已知小误差**：`2023-09-01`、`2023-09-08` 两个极端天气停市日在 `XHKG` 里仍被算作交易日，PG `vibe.trade_calendar` 与 Tushare 一致记为 `0`（以真实休市为准）。
- **维护策略（防未来日期滞后）**：每年 **11 月或 12 月**（Tushare 通常年末发布次年节假日历，当前已含 2027）以及每次月度常规同步时，滚动检查 `max(cal_date)`：若小于「当前自然年的次年 12-31」，就按分段上限自动向未来补拉新年份（只 UPSERT 增量年份区间，不整表重写历史；如某历史年份被交易所临时调休修订，按近 2 年滚动窗口覆盖 UPSERT）。

---

#### K6. 60 分钟线（`1H`）接入与「DB 优先 + 缺口动态回退」（用户第 3 条拍板）

**用户原意**：60 分钟线在 `20260101` 至今窗口内已经（或将由另一工作树的收盘批 issue #496）落库；`20260101` 起优先用数据库，**数据库没有或数据不全的地方动态切到现有回退逻辑**。

**结论：可以用，且非常合适**。`qstock` loader 的 interval 能力从仅 `1D` 扩展为支持 **`1D` / `1W` / `1M` / `1H`**，其中 `1H` 走 **DB 完整交易日优先 + 缺口按（票、日）粒度回退 + 回退 raw bar 按同日复权比缩放到同一 qfq 水平**。下面是经过实测与官方契约核对的精确方案。

**K6.1 范围、表契约与「本机库当前状态」的重要实测差异**

| 项 | 已核实事实与方案约束 |
|---|---|
| QS 目标表 | `public.stock_minute60_qfq`（DDL `033_minute_weekly_qfq_tables.sql` + `034_minute60_qfq_upstream_origin.sql` **已在 QS 本地源码树**）。PK `(stock_code, trade_date, bar_time)`，另有索引 `idx_stock_minute60_qfq_date(trade_date)`。`stock_code` **6 位裸码**、`trade_date` **`'YYYYMMDD'` 文本**、`bar_time` **17 位字符串**（如 `'20260601103000000'`，前 8 位日期、第 9–16 位 `HHMMSS` 为 **bar 收盘时刻**、后 3 位毫秒）。 |
| 价格/量/金额口径（重要修订） | **`stock_minute60_raw` 才是稳定的价格基底**：raw 四价均为未复权价（`float8`），`volume` 为**股**，`amount` 在 `stock_minute60_raw` 中实测也是**万元**（600519 10:30 量 968,401 股、均价 ~1540、amount `149,184.098` 万元）。**实测发现 `stock_minute60_qfq` 部分个股的上游复权因子滞后、与日线 `stock_daily_qfq` 不同尺度**：在真实 `main` 库全量 1,250,424 个（票、日）对拍 15:00 bar close vs 日线 qfq close，有 **772 个偏差 >50bp、237 个偏差 >5%**（典型如 `002528` 在 `2026-06-01` 分钟 qfq close `3.39018` vs 日线 qfq close `4.35` 差 22%，而当日 `stock_minute60_raw` close 恰为 `4.35` 与日线一致；`301158` 分钟 qfq `16.3516` vs 日线 `16.47`）。因此 **`vibe.minute60_qfq` 不直接用 `stock_minute60_qfq` 的价，而用 `stock_minute60_raw` × 当日日线缩放比 `scale_d = stock_daily_qfq.close(d) / raw_1500_close(d)` 逐日换算到日线 qfq 同一价格水平**（对 OHLC 缩放、volume 不缩放保持股数，数学上严格保证与日线同尺度，且与回退片段的 `scale_d` 公式完全统一）。`preclose` 分钟常为 NULL 不使用。 |
| 窗口与 Universe | QS `MINUTE60_WINDOW_START = '20260101'`（Spec #354 / ADR 0036 / #390 / #451 / #496 一致）：**只覆盖 `20260101` 至今、沪深 A 股、排除北交所**。因此 `.BJ` 代码的 `1H` 不查此表，直接走回退；`20260101` 之前的日期直接走回退。 |
| 上游到达时间 | 当日 60m 上游 **20:00 才齐**，#496 计划放进 `close` 批（20:30 跑）。因此**当日收盘后 20:30 之前**（以及当天盘中）当天在 DB 里尚未完整落库——属正常「尚未落库窗口」，不是脏数据。 |
| QS 行级特殊列 | `adjustflag` ∈ `{2,3}`（#451 允许少量行级 `3` 混合存在，不一刀切拒整票）；`adjustment_status` ∈ `{NULL,'reanchor_pending','factor_unverified'}`；`tradestatus/is_st/turnover_rate` 在分钟行常为 NULL（**判停牌必须查日线 `stock_daily_qfq.tradestatus` 或 `vibe.trade_calendar`+日线行，不能用分钟表 `tradestatus`**）。 |
| **本机双库实测对比（2026-12-31 上午已恢复备份验证）** | ① **旧本机库 `localhost:5432/qstock_prod`（保持原样未覆盖，已先完整备份）**：`stock_minute60_qfq/raw` 均 0 行、`index_minute60` 不存在、日线停在 `20261223`（2026-12-23/24 旧快照）。已用 `pg_dump -Fc` 备份至 **`~/Documents/workspace/project_q_stock/DBbackup/qstock_prod-local-backup-20261231-091909.dump`**（717MB，`pg_restore --list` 校验通过，SHA256 `8b6bb85b…6858` 记在同名 `.sha256` 旁文件）。<br>② **新恢复库 `localhost:5432/qstock_prod-main`**（库名含连字符，SQL 标识符需加双引号，URI DSN 写作 `postgresql://localhost:5432/qstock_prod-main` 可直接连接）：从远端 `main` 分支长期运行生产库备份 `qstock_prod-main-20261231-063430/backup.dump`（PG 18.7 自定义格式，备份 sha256 与 manifest 完全一致）恢复，**manifest 里全部 40 张表的行数与恢复后实测 100% 逐一相等（0 差异）**。共 **45 张 public 基础表**（含 `index_minute60`、`consensus_forecast`、`overseas_daily`、`stock_fund_flow` 等 main 分支新表），数据已更新到 **`20261230`**：`stock_daily_qfq` **13,178,761** 行（`20120104–20261230`），`stock_minute60_raw` 与 `stock_minute60_qfq` **各 5,001,696 行**（`20260105–20261230`、5,226 只，`index_minute60` 8,352 行/9 指数，`stock_daily_raw` 94,032 行覆盖 `20261207–20261230`）。`stock_minute60_raw` 上 0 行 NULL OHLC/volume、0 行 OHLC 逻辑倒挂，PK `(stock_code, trade_date, bar_time)` 与 `idx_stock_minute60_qfq_date(trade_date)` 均在。**K6 与 Vibe 接入目标应以这份 `qstock_prod-main`（或同源远端 `main` 生产库）结构为准，不要连旧的 `qstock_prod` 快照**（正式 `QSTOCK_PG_DSN` 最终指向本地恢复库还是远端实时库，上线时由用户拍板）。 |
| #496 代码状态 | issue #496（把 `run_minute60_daily` 加进每日 `close` 批）当前 **OPEN**；实测 QS `origin/main`、全部本地分支与全部 worktree 源码中**均尚无 `run_minute60_daily` 函数**，也无关联 PR（代码可能在用户提到的尚未推送的本地工作树里）。不影响接口设计：表结构（033/034）与数据契约（17 位 bar_time、4 根标准时刻、20260101 窗口）已经确定，动态切换按该契约编码即可。 |

**K6.2 统一出口视图 `vibe.minute60_qfq`（raw 分钟按日线比例换算 qfq、零复制）**

在 `vibe` schema 建**只读视图** `vibe.minute60_qfq`（DDL 见 §13，带 `to_regclass` 存在性守卫，QS 未跑 033 迁移时迁移脚本不报错）：
- **底层数据源为 `public.stock_minute60_raw` + `public.stock_daily_qfq`（而非 `stock_minute60_qfq`）**：
  - 每根 bar 的复权缩放系数 `scale_d = d.close / NULLIF(l.close, 0)`，其中 `d` 是同日 `stock_daily_qfq` 日线，`l` 是同日 15:00 收盘的 raw 分钟行（用精确主键等值连接 `l.bar_time = m.trade_date || '150000000'` 命中 PK 最后一列）。
  - `open/high/low/close` 输出 `(m.price * scale_d)::double precision`，`volume` 输出原始股数 `m.volume`（不缩放），`amount_yuan = m.amount * 10000`（万元→元）。
  - 过滤条件 **`m.close > 0 AND l.close > 0`**（同时剔除零价停牌占位 bar）。
  - 输出列保留原生 `stock_code`（第一列，供索引下推）、`ts_code`（`'600519.SH'`）、`trade_date`（原生 `'YYYYMMDD'` 文本）、`trade_date_iso`、`bar_time`（17 位原串）、`bar_end_hhmm`（`'10:30'/'11:30'/'14:00'/'15:00'`）、缩放后 OHLC、`volume`、`amount_yuan`，以及 `scale_factor`（`scale_d`）与 `price_basis='daily_anchor_qfq'` 标识。下游行转换**固定用 `stock_daily_qfq` 锚点**，不依赖上游分钟 qfq 因子，所以天然没有 `reanchor_pending` / `local_reanchor` 混杂问题。
- **已在真实 `qstock_prod-main`（5M 行分钟表）上 `EXPLAIN (ANALYZE)` 验证**：单票拉一年（茅台 `600519` 2026 全年 964 根）**执行耗时 2.03 ms**，`m` 与 `d` 均走 `(stock_code, trade_date)` PK 索引，`l` 15:00 收盘行 `l.bar_time = m.trade_date || '150000000'` 也走 PK 且被 PG `Memoize` 缓存 4 根内复用（723 次命中 / 241 次查询）。抽查 `301158` 2026-06-01 四根缩放后 close：`16.73, 16.62, 16.50, 16.47`——**15:00 收盘 `16.47` 与日线 `daily_qfq.close` 精确相等**（而原 `stock_minute60_qfq` 是 `16.3516` 偏差）。
- **查询索引铁律**：loader SQL 用 `WHERE stock_code = ANY(%s) AND trade_date >= %s AND trade_date <= %s`（原生列 `'YYYYMMDD'` 字符串谓词），禁止只按计算列 `ts_code` 或 `trade_date_iso` 过滤。
- **角色权限**：`b0` 对 `public.stock_minute60_raw` 与 `public.stock_daily_qfq` 的 `GRANT SELECT` 放在 `to_regclass` 守卫里（幂等，可补跑）。


**K6.3 「数据库有没有 / 全不全」的判定：先用日线成交事实豁免「本就没交易」的日子，绝不盲目触发外部请求**

请求窗口 `[start_date, end_date]`、请求股票集合 `S`（已剔除 `.BJ`）按下面切分：
- **默认窗口铁律（对齐 Spec #354 / ADR 0030 的 `MINUTE60_WINDOW_START='20260101'`）**：`qstock` loader 的 `1H` 默认服务窗口就是 **`20260101` 起**。若请求 `start_date < '2026-01-01'`，默认**截断到 `2026-01-01`** 并在 `attrs['clipped_start_date']` 中如实标注（回测若确实需要 2026 年以前的 `1H`，请用其他历史分钟源；仅当用户显式设 `QSTOCK_MINUTE60_PRE2026_BAOSTOCK=true` 才允许用 BaoStock 官方分钟接口拉长窗回退，防误把 5 年回测变成几万次请求打爆 BaoStock 日预算）。
- 对窗口内（`d >= 2026-01-01`）的每个非北交所请求，按（票、日）分成**三类**（先看日线有没有交易，再看分钟库齐不齐）：

1. **非交易日 / 停牌 / 未上市豁免（`non_traded_exempt`，绝不触发任何外部请求）**：满足以下任一条件即判「当日该票本就无成交 bar」，DB 0 根就是正确答案：
   - `d` 不是 A 股交易日（`vibe.trade_calendar.is_open_a != 1`）；
   - `d` 在该股票上市日之前（`vibe.sec_master.list_date IS NOT NULL AND d < list_date`；K4 表提供，防新股上市前 200 天被误判成「60m 缺失」去全网狂抓）；
   - **`d` 当天该票在日线表里根本没有行**（`public.stock_daily_qfq` 与 `vibe.daily_raw` 均无行——前面已证实 QS 长停牌股的常见形态是「长停后段直接缺日线行」而非 `tradestatus=0` 行！只看 `tradestatus=0` 会漏掉长停牌）；
   - 日线行存在且满足停牌判据：`stock_daily_qfq.tradestatus = 0` **或 `volume IS NULL OR volume <= 0`**（分钟层全天 `volume=0 / close=0` 的停牌占位零价 bar 就属于这一类；实测在 `qstock_prod-main` 里所有 263 个不满足干净条件的（票、日）100% 对应日线 `volume` 空/0 或 `tradestatus=0`，全部豁免，不进回测也不塞给回退源）。
2. **DB 完整可用日（`db_days`，直接用 PG）**：只有「**当天日线明确有成交（日线行存在、`volume > 0` 且 `COALESCE(tradestatus,1) != 0`）**」才进入这里的完整性判定。完整日必须同时满足下面 4 条（已按 `qstock_prod-main` 真实数据校准）：
   - 该日**恰好 4 根**且 `bar_time` 第 9–16 位（`HHMMSS`）后缀集合精确等于 `('103000000','113000000','140000000','150000000')`（即 `10:30/11:30/14:00/15:00` 各一根，无重复无多根）。
   - 在 `stock_minute60_raw` 上 `open/high/low/close` 全部 `> 0`、无 NULL 且满足 OHLC 大小关系（`low <= least(open,close)`、`high >= greatest(open,close)`），15:00 收盘行存在且 `close > 0`（保证 `scale_d` 有效非零）。**因统一视图底层改为 raw 分钟乘日线比例，不再受 `stock_minute60_qfq` 上游 qfq 因子滞后或 `adjustment_status` 影响**（日线 `stock_daily_qfq` 自身的 `adjustflag/adjustment_status` 门禁仍按 §6.1 日线规则执行）。
   - **量能对拍（可选开关 `QSTOCK_MINUTE60_VOLUME_CHECK`，默认开）**：当日 `sum(bar.volume)` 与 `COALESCE(vibe.daily_raw.volume, public.stock_daily_raw.volume)`（两边单位都是**股**）满足 `abs(sum_vol - dvol) <= greatest(100.0, dvol * 0.001)`（QS 官方 0.1% + 100 股容差）。`COALESCE` 让 K1 补表覆盖 `20260101` 起整个窗口（QS `stock_daily_raw` 只覆盖 `20261207` 起）；若两张 raw 表都没有该日参考值则跳过 volume 判据但记 `volume_check_skipped=True`。
   - **实现**：用**一条分组 SQL** 对 `stock_code = ANY(%s) AND trade_date BETWEEN %s AND %s` 做 `GROUP BY stock_code, trade_date` 聚合（原生 `stock_code`/`trade_date` 谓词走索引），再与日线当日行（一次 `WHERE stock_code = ANY(...) AND trade_date BETWEEN ...` 查出 `volume/tradestatus`）在 Python 侧一次算清每票的 `db_days`、`fallback_days`、`non_traded_exempt_days`。**绝不调 QS MCP `query_minute60_qfq`**（单票默认 limit 200 / 上限 1000 行按 `DESC` 截断，一年约 960 根逼近上限，年初会被悄悄截掉）。
3. **真缺口日（`fallback_days`）**：日线明确有成交、但 DB 分钟行不满足上面质量条件（缺 1–3 根、OHLC 非正或异常、量对拍不符）的日子。**只有这一类才允许进入受控回退**。在真实恢复的 `qstock_prod-main` 上实测：2026-01-05 至 2026-12-30 间日线明确成交的（票、日）共 **1,250,171 个**，其中 **1,250,161 个 DB 干净命中（命中率 99.9992%）**，真缺口仅 **10 个（票、日）**，且全部集中在 **2 只 12 月下旬新上市股票**（`301639` 缺 `12-23` 至 `12-30` 共 6 天、`688815` 缺 `12-25` 至 `12-30` 共 4 天，均为 #451 回填之后的新股）。按日线成交量 >0 豁免后，全市场一整年的 60m 在线回退压力小到仅需补这 2 只票的几段短窗口！

**K6.4 缺口回退：彻底移除东财等非官方网页接口，只走官方/授权渠道**

**用户第 3 条补充铁律（2026-12-30 16:28）**：不应指望东财等非官方网页接口——之前的研究已证明这类接口 TPS 很低、封 IP 概率极高。核对 QS 仓库既有研究，证据确凿：
- `q_stock_skills/docs/research/2026-12-25-akshare-index-intraday-source.md:115`：AKShare 源码限流注释记录 2026-10-30 起东方财富 `push2` 系**「翻页约 5 页即被封，首次约 5 分钟恢复，反复触发可能 40 分钟以上」**，且「**没有任何官方 TPS/最小间隔/SLA 数字**」；同页指出新浪/腾讯接口同样只写「注意调用频率」「大量抓取容易封 IP」。
- `q_stock_skills/docs/research/2026-12-25-akshare-index-minute-source.md:16,19`：东财 `index_zh_hist_min_em` 每次调用还附带 `_index_code_id_map()` 未知页数翻页抓取，易触发上游限流，无官方 SLA。
- `q_stock_skills/docs/research/2026-10-25-migration-parity-report.md:20,258`：QS 早已把**「东财不可达」作为迁移前提**，记录「封禁状态不稳定（同日一成一败）」。

因此 **60m 动态回退自动链中硬编码剔除东财（Eastmoney push2/fqt）、新浪、腾讯网页分钟、AKShare 网页封装接口等一切非官方网页源**，不进入自动回退、也不提供默认开启的环境变量（连手动 opt-in 都不开放，防误开）。这些接口在回测热路径返回半截或被封后静默断流，比显式报缺口危险得多。（注：Vibe 原有的 `auto` 股票日线默认链和 `search_symbol` 等 LLM 工具是 Vibe 既有实现，属「保持现有源」范围不改；本节只约束**我们新接入的 qstock `1H` 回退逻辑不再新增对网页源的依赖**。）

**（A）在线受控回退（回测 loader 内执行，只读外部源、绝不写 QS 表；仅对真缺口日执行）**

回退源只保留**官方/正式授权渠道**（有明确配额/预算机制，不靠网页爬虫对抗）：

1. **首选 BaoStock 官方数据接口 `query_history_k_data_plus(frequency='60', adjustflag='3')`**（拿不复权 raw）
   - **为什么它不是东财**：BaoStock 是正式授权证券数据服务，官方公开配额是**每日 API 请求协议动作 ≤ 50,000 次**（QS ADR 0019 保守口径把 login/logout/query/page 全部计入预算，45,000 预警、50,000 熔断），超额是配额拒绝而非东财式网页反爬封 IP；`adjustflag='3'` 明确取 raw，与日线判据可对拍。
   - **必须严格与 QS 的 BaoStock 租约互斥（不能裸调 `baostock.login()` 并发抢会话）**：核实 QS 源码 `src/qstock_core/runtime/baostock_lease.py` 与 ADR 0019：
     - 租约是**本机文件协作锁**（状态目录 `baostock.lock` `fcntl` 0600 + `baostock-operation.lock` 操作互斥 + `baostock-budget.json` 日动作计数），**不是数据库行锁**；BaoStock 服务端对并发登录/频繁登录有限制（QS 定义了 `baostock_locked` / `baostock_login_limit` / `baostock_blacklisted` 错误）。
     - **Vibe 安全接入方式（二选一，默认方式 1）**：
       - **方式 1（推荐）**：Vibe 的 BaoStock 回退以**独立小 helper 子进程**调用同机 QS 虚拟环境的 Python（调用 `qstock_core.runtime.baostock_lock` / QS 内部已受租约保护的 BaoStock 会话封装执行只读 `query_history_k_data_plus`，输出 JSON/Arrow 回传）——直接复用 QS 经过验收的租约 acquire/finally release、代际防误删、token 与预算记账，Vibe 进程零裸 `login()`。租约返回 `baostock_locked`（QS 正在采集）时**立即放弃本轮在线回退**，不阻塞、不重试轰炸。
       - **方式 2（若部署环境未装 QS 包）**：仅当用户显式开启 BaoStock 回退且无 QS CLI 同时运行时，用 BaoStock 单会话在进程内串行拉取（一个 loader 实例只 `login` 一次、批量查完所有缺口再 `logout`，绝不逐股 login/logout），并把协议动作数计入本地预算文件；**若同机存在 QS `baostock.lock` 则必须非阻塞 `fcntl.flock(LOCK_EX | LOCK_NB)` 共享同一租约文件与预算**，抢不到立即放弃。
   - **拉取形态与单位（实测核实）**：按票把连续真缺口日合并成尽量少的 `(start_date, end_date)` 段一次查询（60m 单段建议 ≤ 1 个自然年，BaoStock 直接一次返回全部 bar 行无需逐页翻）。BaoStock 返回列 `date, time, code, open, high, low, close, volume, amount, adjustflag`：`time` 是 17 位 bar 收盘原串（与 QS `bar_time` 同源格式），`volume` 单位为**股**，`amount` 原始单位是**元**（注意：QS 数据库 `stock_daily_qfq.amount` 存的是万元，是 QS adapter 在入库前把 BaoStock 原始元金额除以了 10,000；所以**我们在线从 BaoStock 拉到的 `amount` 直接就是元，绝对不能再乘 10,000**！loader 加一条量级断言 `0.5 * volume*close <= amount <= 2.0 * volume*close`（允许平盘差异）防单位错位）。`1H` BaoStock 每日同样 4 根（10:30/11:30/14:00/15:00），无 Tushare 的 `09:30` 伪 bar（若出现非 4 标准收盘时刻一律过滤）。
   - **切勿调 Vibe 的 `baostock_loader`**（`agent/backtest/loaders/baostock_loader.py:294` 明确只支持 `1D`）。直接实现一个内部轻量只读 BaoStock `60m` raw fetch（或复用 `history_source.py` 中 BaoStock 分钟取数底层，但绕开其只对 `SH/SZ` verified 5m..1H 特定 chunk 整窗严格拒错的耦合，做按票按段取数）。
2. **Tushare `stk_mins`（官方 API，配额安全不封 IP，但 2000 积分档限频 1 次/分钟，默认关闭）**
   - 它是官方付费接口，超限返回 `40203 抱歉，您访问接口(stk_mins)频率超限(1次/分钟)` 明确错误码，不会像东财那样封 IP；但 1 次/分钟决定它只适合**极小应急**：仅当本次真缺口股票数 ≤ `3` 且显式 `QSTOCK_MINUTE60_ALLOW_STK_MINS=true` 时启用（限频间隔 ≥62 秒）。
   - 强制过滤掉 `09:30` 集合竞价伪 bar（实测每天 5 根：`09:30, 10:30, 11:30, 14:00, 15:00`，只保留后 4 个收盘时刻）。`vol` 单位为**股**、`amount` 单位为**元**、`trade_time` 为 `'YYYY-MM-DD HH:MM:SS'` bar 收盘。
3. **官方源也拿不到时的行为：如实报告，绝不降级到网页源**
   - 若租约被 QS 占用（`baostock_locked`）、官方源超预算/超时或该缺口日在官方源也没有 bar（如官方源本身亦缺该历史段），**直接保留缺口并在结果 `attrs` 与返回元数据中标明 `missing_1h_days`（按票列出日期列表）**。
   - Vibe 回测 `runner.py:2552-2556` 对 `if missing: raise NoAvailableSourceError` 是整篮全或无失败：因此 `qstock` loader 支持 `missing_policy`（默认 `'partial'` 与 loader 协议一致返回可用列 + attrs 缺口清单，同时给 `QSTOCK_MINUTE60_STRICT=true` 严格模式在有任何真缺口未补齐时立即抛错）。运维看到缺口后走下面（B）离线补齐即可，**绝不用东财等网页源顶替**。

**回退 raw → qfq 逐日尺度对齐（防止拼接假跳空，无论哪个官方源都必做）**
- DB 分钟行是 qfq，官方源 `adjustflag=3` 拿回的是 raw，直接拼接会在除权日产生 3%–10% 的假跳空。**按同日日线复权比对每个回退日 `d` 单独缩放**：
  - `scale_d = qs_daily_qfq_close(d) / raw_daily_close(d)`：
    - `qs_daily_qfq_close(d)` 取 `public.stock_daily_qfq` 同日 `close`（与 `stock_minute60_qfq` 同锚点）；若该票因窗口内 `adjustment_status` pending 被判 DB 不可用，则该票整段回退改用自建 `vibe.adj_factor` 口径 `scale_d = fore_adj_factor(d) / fore_adj_factor(anchor_d)`（锚取请求末交易日因子，整段内部自洽且等价 qfq）。
    - `raw_daily_close(d)` 优先取 `vibe.daily_raw.close(d)`，其次 `public.stock_daily_qfq.preclose`（仅当确认该日 `preclose` 为未复权昨收时——QS qfq 表 `preclose` 是复权后的昨收，**不能用 `stock_daily_qfq.preclose` 当 raw close！已核实 QS qfq preclose 也是复权口径**，故 `raw_daily_close(d)` 只能取 `vibe.daily_raw.close(d)` 或回退当天最后一根 `15:00` raw bar 的 `close`——后者天然就是当天 raw 收盘价，零表依赖自洽！若与 `vibe.daily_raw.close(d)` 都有则交叉核对差异 <0.5% 防错配）。
  - 缩放规则：OHLC 乘 `scale_d`；**`volume` 不缩放**（QS `stock_minute60_qfq.volume` 本来就是未复权股数，两边单位统一为股）；`amount` 统一为**元**（BaoStock 原始就是元，QS 视图 `amount_yuan` 已乘 10,000）。

**统一时间标签与网格校验（拼接前的最后一道门）**
- QS 分钟表 `bar_time` 是 bar 收盘（10:30/11:30/14:00/15:00），Vibe 回测分钟 loader 契约是 **`label_intraday_bars` 输出的 tz-aware `Asia/Shanghai`、按 bar OPEN 标记的 DatetimeIndex**（`09:30, 10:30, 13:00, 14:00`）。
- **必改配置文件**：在 `agent/src/data_gateway/calendars.json` 的 `intraday_sources` 加 `"qstock": {"timezone":"Asia/Shanghai","timestamp_basis":"bar_end","evidence":"QS stock_minute60_qfq.bar_time is 17-digit bar close 10:30/11:30/14:00/15:00 Asia/Shanghai"}`。否则 `intraday_source_clock('qstock')` 会直接抛 `ValueError`（`calendars.py:79-81`）。
- 回退侧更省事：BaoStock 官方源直接复用 Vibe **已注册好的** `source='baostock'`（`calendars.json` 已是 `bar_end` / `Asia/Shanghai`）调 `label_intraday_bars`，Tushare 应急用 `source='tushare'`（已注册 `bar_end`）。DB 侧用 `source='qstock'` 转成 bar_open，**两边统一在 bar_open 坐标系下合并，再用 `09:30, 10:30, 13:00, 14:00` 标准网格做集合相等校验**，网格不齐的一天宁可不进输出并记 `missing_1h_days`。
- **时间分辨率陷阱（实测验证）**：Vibe `pyproject.toml` 锁 `pandas>=2.0.0,<3.0.0`，但 `label_intraday_bars` 内部用 `values = opens.asi8` + `pd.to_datetime(values, utc=True)`（`base.py:540-544`），隐含假设 `asi8` 是纳秒——若传入 `datetime64[us]` 索引（pandas 2.2+ 字符串解析默认就是 `us`），`asi8` 微秒会被当成纳秒解释成 **1970 年**再被窗口过滤成 **0 行**（本次实测在 pandas 3.0.2 复现）。因此 **qstock loader 在调 `label_intraday_bars` 前必须显式 `idx = idx.as_unit('ns')`** 并写单元测试。

**（B）离线补库（首选把库本身补齐，不建重复补洞表）**
- 用户明早会把**已补全 `20260101` 至今 60m 的远端库备份**恢复到本地——备份库本身的 DB 覆盖率已经很高。恢复后若抽查发现少量日期缺口或后续每日新增交易日前需要增量，**首选直接用 QS 官方 CLI 对本地副本库做离线增量/补齐**：
  `qstock-scheduler qfq-backfill --frequency 60 --start 20260101 --resume`（日常增量用 QS 收盘批 #496 上线后的 `close` 批）。这是 QS 单写者正道（自动持有 BaoStock 租约与预算、按 ADR #451 上游 qfq 同构 + 事件重锚落 `public.stock_minute60_qfq`），**直接补进原表、零新增冗余表、回测读时纯 PG 连缩放都不需要**。
- 注意该补库命令只对**本地可写副本库**执行（把 `PG_DSN` 指向本地副本库），绝不对远端生产库乱写；Vibe 回测 loader 本身保持只读不改库。

**K6.5 切换粒度、未闭合当日防护、provenance 与 interval 映射陷阱**

- **按（票、日）粒度拼接，不按股票一刀切**：一只票一年 240 天里只有 5 天不全，只回退那 5 天，其余 235 天直接用 PG（PG 查询一次批量拉所有票完整日，回退只针对少量缺口日合并小窗拉取）。
- **当日未完整闭合保护**：只从在线源回退**已经收市的完整交易日**（`d <= 北京时间最近已收盘交易日` 且非今天盘中）；今天 15:00 前或未走完 4 根时，不拼当天半成品在线 bar（QS 要 20:00 上游才齐、20:30 落库，落库前回测默认只跑到前一交易日，避免回测含未来函数或半截 bar）。
- **provenance 与可观测性**：返回 DataFrame 的 `attrs` 标注 `interval='1H'`, `timestamp_basis='bar_open'`, `timezone='Asia/Shanghai'`, `volume_unit='shares'`, `price_basis='qfq'`、`db_day_count`, `fallback_day_count`（含各回退源计数）、`non_traded_exempt_day_count`、`volume_check_skipped_days`。`strict_db`（env `QSTOCK_MINUTE60_STRICT_DB`，或 `QSTOCK_MINUTE60_STRICT=true`）开启时，若存在官方源也未能补齐的**真缺口日**则显式抛 `QstockMinuteIncompleteError`（非交易日/停牌/未上市豁免日不算缺口）；默认 `missing_policy='partial'` 返回可用 bar 并在 `attrs['missing_1h_days']` 列出未补齐真缺口，绝不静默换东财等网页源顶替。默认 `allow_official_fallback=True` 即用户要的「DB 没有就动态切官方源」逻辑。
- **`history_router.inventory()` 的 `_INTERVAL_MAP` 陷阱（源码 `history_router.py:42-52` 实测）**：只要模块 `_INTERVAL_MAP` 含 `'1D'`，gateway `inventory()` **会自动把 `'1W'` 和 `'1M'` 也加进该 source 的公开 intervals 列表**！所以不能写 `{'1D':'day','1H':'hour'}` 却让 loader 只收 `1D/1H`（用户或 gateway 传 `1W` 进来会被拒）。推荐做法：`_INTERVAL_MAP = {'1D': 'day', '1H': 'hour', '1W': 'week', '1M': 'month'}`，一并实现 `1W`（直接读 `vibe.weekly_qfq` / `stock_weekly_qfq`）和 `1M`（对 `vibe.daily_qfq` 月内首尾 OHLCV 聚合），这样日线/周线/月线/60m 四档全部自洽；同时在 `agent/tests/test_qstock_loader.py` 契约测试里断言 `inventory()` 公布的 intervals 与 loader 实际接受集合一致。
  - 顺带核实过：gateway `history` 对非 verified_minute 的 `1H` 按 **31 天以内**切 chunk（`history_router.py:156`），每票每 chunk 最多约 23 个交易日 × 4 = **92 根 bar**，低于 `market_data` 默认 `max_rows=250`，因此走 gateway 读取 `1H` 不会触发 250 行等步长抽稀（直连 backtest loader `fetch` 本身本来就不走 `cap_rows`）。
- **60m 不存 HistoryStore**：与日线同理，全市场 60m 一年约 494 万行，远超 HistoryStore 默认配额/32 job 上限；qstock `1H` 直读 PG + 内存缺口回退即可，不接 HistoryStore 持久化（保留 loader 内存缓存 per `(code, interval, start, end, db_max_updated_at)` 或进程内短 TTL 即可）。

#### K7. 板块与宽基指数日频估值（5b 专项定稿：Tushare `index_dailybasic` + QS 申万估值整合）

**用户指正（2026-12-30）**：旧文把 QS 三张表说混了，经实测逐一核实修正如下：

| QS 表 | 真实定位（已核实列与数据） | 旧文错误 / 纠正点 |
|---|---|---|
| `public.market_snapshot` | **看盘实时信息快照表**（22 列：`latest_price, volume_ratio` 量比, `pe_ratio, pb_ratio, market_cap, float_cap` 等，22,331 行） | 之前说「4 个交易日截面」只是描述了当前行数现象，本质它不是日频估值事实表，而是实时看盘快照，**绝不拿来做历史估值序列或 ffill** |
| `public.market_boards` | **申万一级/二级指数历史行情**（571,525 行，`19991230`–`20261223`，155 个 `board_code`，`source='swsresearch'`，字段为 `latest_price, open/high/low, pre_close, volume, amount, stock_count, leading_stock`） | 它是申万官网来的**板块指数行情**，**没有 PE/PB 估值列**；和估值表不是一回事 |
| `public.sw_board_valuation` | **申万官网「每日分析报表」估值**（字段 `close_index, turnover_rate, pe_ratio, pb_ratio, float_cap, dividend_yield`，`level` 区分一级/二级，`float_cap` 由上游亿元×10000 存为**万元**） | 当前库里只有 **5 天**（`20261217`–`20261223`，648 行）只是**日常只跑了最近几天**，**不是上游只能给 5 天**——QS 已有官方按日抓取函数，能补历史！ |

**Tushare doc_id=327（`index_dailybasic`）+ 申万专用接口实测（2000 积分 token，直连 API 验证）**：

1. **`index_dailybasic` 字段确实比申万官网丰富很多（用户判断正确）**：固定返回 12 列：
   `ts_code, trade_date, total_mv, float_mv, total_share, float_share, free_share, turnover_rate, turnover_rate_f, pe, pe_ttm, pb`。
   - 比申万估值表多了 **`pe_ttm`（滚动市盈率）**、`pe`（静态）与 `pb` 分开、**总/流通/自由流通股本与市值**、**自由流通换手率 `turnover_rate_f`**。
   - 比申万估值表**少一列 `dividend_yield`（股息率）**（`index_dailybasic` 无 `dv_ttm`）。
2. **权限有、但范围只有 37 个大盘/宽基指数，不含申万行业指数（关键边界！）**：
   - 2000 积分调用 `index_dailybasic` 返回 `code=0`。
   - 实测 `trade_date='20250630'` 全量拉取只返回 **37 行**，代码全集为：`000001.SH, 000005.SH, 000006.SH, 000016.SH, 000300.SH, 000510.SH, 000688.SH, 000852.SH, 000905.SH, 000918.CSI, 000919.CSI, 000922.CSI, 000941.CSI, 000985.CSI, 000986.SH, 000987.SH, 000988.CSI, 000989.SH, 000990.CSI, 000991.SH, 000993.SH, 000994.CSI, 000995.CSI, 399001.SZ, 399005.SZ, 399006.SZ, 399016.SZ, 399300.SZ, 399303.SZ, 399673.SZ, 399967.SZ, 399975.SZ, 399986.SZ, 399998.SZ, 932000.CSI, H30184.CSI, H30269.CSI`（含 4 个 `.CSI` 尾缀的指数代码）。
   - **实测申万代码查不到**：`ts_code='801010.SI'`、`'801011.SI'` 调用 `index_dailybasic` 均返回 **`code=0, rows=0`**。所以 `index_dailybasic` **只能管宽基，管不了申万 801 行业**。
   - Tushare 申万行业专用接口 **`sw_daily`**（本来含申万 pe/pb 和行情）：用当前 **2000 积分 token 实测报 `40203 抱歉，您没有接口(sw_daily)访问权限`**（需更高积分档/单独权限，当前不可用）。
3. **`index_dailybasic` 分页与历史深度实测**：
   - **单次硬上限 3,000 行**：传 `limit=5000` 也只返回 3,000 行；`limit=3000, offset=3000` 分页生效（第 2 页返回剩余 2,281 行）。
   - `000300.SH` 全历史从 **`20050408`** 起共 **5,281 行**，**每只指数 2 次请求就能拉全历史**；37 只全部拉一遍只需 **~74 次请求（按 0.4s 间隔约 30 秒）**。每日增量按 `trade_date` 拉一次仅 **1 次请求 37 行**。
4. **重大单位陷阱（按返回数值量级实测核实，务必防呆）**：
   - `index_dailybasic` 的 **`total_mv` / `float_mv` 单位是「元」**：`000001.SH` 在 `20250630` 的 `total_mv = 66,481,760,457,704`（即 **66.48 万亿元**），`total_share = 5,840,907,349,895`（即 **5.84 万亿股**）。
   - 也就是说它的**市值单位是「元」、股本单位是「股」**，而个股 `daily_basic` 是「万元 / 万股」——两者**相差整整 10,000 倍**！DDL 里保留原名时必须写死列注释，并额外提供 `/10000.0` 的 `*_wanyuan` 生成列对齐口径。
   - 同理 `pe` 与 `pe_ttm` 是**倍数**、`turnover_rate` 与 `turnover_rate_f` 是 **%（百分数数值，如 0.95 表示 0.95%）**。

**5b 定稿架构（宽基与申万分治、互补且不重复存储）**：

- **A. 宽基 / 大盘指数日频估值（37 个） → 建物理表 `vibe.index_valuation_daily`**（采用用户推荐的 Tushare `index_dailybasic`）：
  - 数据量极小（37 只 × 约 5,300 个交易日 ≈ **20 万行**），一次拉全历史约 30 秒。
  - 列结构保留 Tushare 原字段名，**附 `total_mv_wanyuan`、`float_mv_wanyuan` 生成列**方便跨表比对；列注释明确标注原列单位为「元 / 股」。
  - **消费方式**：供大盘择时、市场温度、估值分位策略或 LLM 查询工具直接 SQL/薄函数读取（例如计算 `000300.SH` 的 `pe_ttm` 近 10 年分位数）；Vibe 现有 `load_valuation_panel`（`val:pe_ttm` 等）是**个股截面**加载器，不往里面塞指数代码，两者互不污染。
- **B. 申万一级/二级行业指数日频估值（801xxx） → 只读视图 `vibe.sw_board_valuation`（零复制映射 `public.sw_board_valuation`）**：
  - **为什么不另建申万估值物理表**：QS 这张表本来就是从申万官网每日分析报表落库的权威数据（还有 `dividend_yield` 股息率，Tushare 327 反而没有），同一份数据没必要在 `vibe` 里再存一份。
  - **视图契约**：同时输出原生 `trade_date`（`'YYYYMMDD'` 文本）+ `trade_date_iso`（`DATE`）、原生 `board_code`（`'801010'` 6 位裸码，**查询过滤必须用它才能下推命中底层索引**）+ `ts_code`（`board_code || '.SI'`）、`level`（1/2）、`board_name`、`close_index`、`pe_ratio`、`pb_ratio`、`dividend_yield`、`turnover_rate`、`float_cap`（万元）。
  - **申万官网页面背后的「综合查询接口」实测规格（用户给出 `analysisIndex` 页面后反查 + 直连实测）**：
    - 页面 `https://www.swsresearch.com/institute_sw/allIndex/analysisIndex` 对应的真实接口是：
      **`GET https://www.swsresearch.com/institute-sw/api/index_analysis/index_analysis_report/`**（QS `SwSResearchAdapter.ANALYSIS_URL` 已在用，源码见 QS `src/qstock_cli/adapters/sw_adapter.py` 与 `_sw_board.py`）。
    - 请求参数（全部实测）：`index_type` **必填且取值只能是 `'一级行业'` 或 `'二级行业'`**（不传或传 `'all'` 返回 `code=200` 但 `count=0`）、`start_date`/`end_date`（`YYYY-MM-DD` 闭区间）、`type='DAY'`（实测传 `WEEK` 返回的仍是相同的日频行）、`swindexcode='all'`、`page`（从 1 开始）、`page_size`。请求需带浏览器 UA + `Referer`，并需关闭 SSL 校验（QS 源码即如此处理官网证书链）。返回信封 `{"code":"200","data":{"count":N,"results":[...]}}`，按日期**倒序**排列。
    - **一次最多能返回多少行（直接回答用户）**：
      - **服务端没有「50 或 1,000 行」的小上限**：实测 `page_size=50 / 200 / 1000 / 5000 / 20000 / 50000` 均**精确按请求行数返回**；用 `page_size=50000` 拉二级 2024 全年（`count=31,680`），**一次请求完整返回全部 31,680 行**（响应体 10.3MB，未截断）→ **实测单页返回能力 ≥50,000 行**。跨页一致性也验证过：`page=1, page_size=5000` 给 5,000 行（`2024-12-31` 倒序到 `2024-05-08`），`page=2` 精确给剩余 **2,502 行**衔接至 `2024-01-02`，无重无漏。
      - **QS 之前注释说的「跨日窗口只回 1,000 行」其实是 QS 客户端自己的防呆上限**：QS 适配器写死了 `_PAGE_SIZE = 50`、`_MAX_PAGES = 20`（`50 × 20 = 1,000` 行），代码翻到第 20 页就自己停了，不是申万服务端只给 1,000 行！
    - **历史深度**：一级行业 `start_date='1990-01-01'` 查全区间返回 `count=144,097` 行，最早数据从 **`1999-12-30`** 起（与 `market_boards` 指数基期 `1999-12-30` 完全对齐！2000 年起完整每年约 3,824–7,502 行）；二级 2024 全年 `count=31,680`（约 131 个二级 × 242 交易日）。
    - **原始接口有 14 个字段，QS 落库只取了 9 个**（`pe, pb, closeindex, turnoverrate, dp` 股息率, `negotiablessharesum1` 流通市值亿元, `swindexcode, swindexname, bargaindate`），另外 5 个原始字段（`bargainamount` 成交量亿股、`markup` 涨跌幅%、`meanprice` 平均价、`bargainsumrate`、`negotiablessharesum2`）被 QS 丢弃——当前估值需求用落库的 9 个字段足够；若以后想多存那 5 列只需 QS 侧扩表。
    - **限流与稳定性实测警示（重要，不能猛拉）**：按 2.2–2.5s 间隔连续探测约 18 次（含多次 10MB 大页下载）后，紧接着连极轻量的 `page_size=1` 请求也连续出现 **15s 读取超时**（说明申万官网网关/后端在连续抓取后会触发连接限速或保护，QS 默认 `0.4s` 间隔对大批量历史回补**过于激进**）。
  - **修订后的历史回补方案（季度窗口 + 中等页大小 + 保守节流，由 QS 侧写库）**：
    - **不要再按单日循环几千次，也不要用 50,000 一页猛拉**：推荐 **季度窗口（3 个月一段）+ `page_size=2000` + 每次请求间隔 ≥1.5–2.0s + 超时指数退避（15s→30s→60s）**。
    - 请求量与耗时：一级行业每季度约 1,900 行（**1 页搞定**），二级行业每季度约 8,000 行（**4 页**）→ **每个季度仅 5 次请求**，一年约 20 次请求。从 2000 年或 2010 年补到今，只需 **约 350–530 次请求**，按 1.5–2s 间隔加请求耗时 **约 20–35 分钟**就能稳稳拉完全部申万一级/二级历史（比 QS 单日循环几千次请求快且温和得多）。
    - **写入纪律**：写 `public.sw_board_valuation`（唯一键 `(trade_date, board_code)`，走 QS 现有 `upsert_sw_board_valuation` 幂等 upsert）由 **QS 侧脚本/CLI 执行**（建议给 QS 提一个小任务，在 QS CLI 增加一个窗口回补参数或离线脚本，复用 `map_sw_analysis_rows` 与 `upsert_sw_board_valuation`），Vibe **绝不直接写 `public.*`**；日常 T+1 增量继续走 QS 已有的单日 `fetch_sw_board_valuation_day`。跑完后 Vibe 只读视图 `vibe.sw_board_valuation` **自动就有全量历史，零数据搬迁**。

#### K8. 申万行业分类（含 PIT）（5c 专项定稿：改用 Tushare `index_member_all`，doc 335）

**用户拍板与痛点**：原先 QS 从申万官网 Excel 下载落库，库里的数据有延迟（用户估「12 月初」）。只读查 PG 核实：
- `public.sw_industry_class` 共 12,929 行，`updated_at` 全部停在 **`2026-12-11 16:40:48`**（12 月 11 日，距当前已约 19 天未刷新），最大 `effective_date` 停在 **`2026-10-14`**（12 月的行业调整全部缺失！）。
- 它只存 `board_code` 的 L3 裸码（L1/L2 要靠字符串截位派生），**没有 `out_date`**（隐含右端有歧义），历史名称混有 SW2014 与 SW2021 两套体系，`sw_industry_meta` 表连 `updated_at` 列都没有。

**Tushare doc 335 `index_member_all` + `index_classify` 在 2000 积分 token 上全量实测（全部 `code=0` 直接可用）**：

1. **`index_member_all`（11 个字段，一次给齐 L1/L2/L3 代码和名称）**：
   返回字段：`['l1_code','l1_name','l2_code','l2_name','l3_code','l3_name','ts_code','name','in_date','out_date','is_new']`。
   - **`is_new='Y'`（当前有效归属）**：**一次请求完整返回 5,896 行**（`limit=6000` 同样 5,896 行，本 token 实测**没有 2,000 行截断**）。后缀分布 **SH 2,455 + SZ 3,075 + BJ 366 = 5,896**——**366 只北交所股票 100% 全覆盖**（比 QS 旧 Excel 里的 355 只更全，且代码统一标准 `'920001.BJ'` 无老码问题）！`in_date` 100% 非空，`out_date` 全为 `None`。
   - **`is_new='N'`（历史已调出归属）**：**一次请求完整返回 2,198 行**（`limit/offset` 分页也实测有效，如 `limit=6000, offset=2000` 返回剩余 198 行）。`out_date` **100% 非空（2,198/2,198）**。
   - 合并 Y+N 共 **8,094 行**，实测 **`(ts_code, in_date)` 组合键零重复**（PK 直接用 `(ts_code, in_date)` 即可！），且 `is_new` 与 `out_date IS NULL` 关系 100% 自洽（`Y` 无 `out_date` 0 例外，`N` 缺 `out_date` 0 例外）。
   - **新鲜度碾压 QS**：合并全集最新 `in_date = '20261225'`（12 月 25 日调入）、最新 `out_date = '20261214'`（12 月 14 日调出）——12 月最新申万调整全在里面，比 QS 最大 `effective_date='2026-10-14'` **新了两个多月**！
   - 代码格式全部直接就是 Vibe 标准格式（个股 `ts_code` 为 `'000001.SZ'`、`'920001.BJ'`，行业 `l1_code` 等为 `'801010.SI'`、`'857831.SI'`），**零代码转换函数**。
2. **`index_classify(level='L1'/'L2'/'L3', src='SW2021')`（行业目录字典）**：
   - L1 **31** 个、L2 **134** 个、L3 **346** 个，共 **511** 个行业目录，2000 积分全部可调。
   - 字段：`['index_code','industry_name','level','industry_code','is_pub','parent_code','src']`（含申万官方 `industry_code` 如 `'110000'` 和层级父子指针 `parent_code`，L1 的 `parent_code` 为 `'0'`）——比 QS 的行业 meta 表信息完整得多。
3. **三条防坑铁律（Vibe `industry_loader.py:14-32` 源码注释也明确踩过并钉了测试）**：
   - **不传 `is_new` 时服务端默认只给 `'Y'`**：只拉默认结果等于拿今天的行业归属回贴全部历史，PIT 完全失真。必须**显式拉 `is_new='Y'` 和 `'N'` 两次再合并**。
   - **严禁给 `index_member_all` 传未文档化的 `src='SW2021'` 参数**：传了会被服务端静默忽略过滤返回空结果；`src='SW2021'` 只在 `index_classify` 里传。
   - **防 2,000 行截断护栏保留**：官方文档标称上限 2,000 行（当前 token 实测未截断）。同步器仍需保留「若某次响应**恰好**等于 2,000 行则视为疑似截断，用 `index_classify` 拿到 31 个 L1 代码按 `l1_code` 逐个补拉合并」的护栏（31×2=62 次请求也就 30 秒），代码逻辑可直接参考 Vibe 现成 `_fetch_membership_part`（`industry_loader.py:92`）。

**PIT 区间口径与分类学披露（与 Vibe 现有 `industry_loader.py` 完全对齐）**：
- **区间判定**：半开区间 **`in_date <= d < out_date`**（`out_date IS NULL` 代表仍在该行业，右端开放）；同一股票同日若有多条区间重叠，按 Vibe 现有固定决胜规则：**`in_date` 较晚者胜，若 `in_date` 相同则 `out_date` 较晚（或 NULL 开放）者胜**——结果与 API 返回顺序无关、完全确定。
- **SW2021 分类学回溯披露**（沿用 Vibe `industry_loader.py:11-14` 原文声明）：`index_member_all` 按 SW2021 分类体系组织，对 2021 版大改版之前的归类存在 taxonomy 上的回溯适用特性（与沪深300历史成分回溯类似的分类口径 caveat，不属于行情/估值数值层面的未来函数）；回测卡片应如实附带此说明。

**Vibe 接入改造（把现有成熟计算函数留下，只换数据源）**：
- Vibe 的 `agent/backtest/loaders/industry_loader.py` 里 `load_industry_frame_with_coverage` **本来就是调 `index_member_all`**，内部已实现上面完全一致的 `in_date/out_date` PIT 打标签与决胜逻辑（产出 `dates × symbols` 的**行业名称字符串矩阵**，L1/L2/L3 由 `level` 参数选择）。
- **最小侵入改法**：给 `load_industry_frame_with_coverage` 加一个可选参数 `membership: pd.DataFrame | None = None`——传入时**跳过在线 `_fetch_membership`** 直接使用给定 DataFrame（列名即 `index_member_all` 的列），后续的 `pd.to_datetime(..., format='%Y%m%d')`、过滤与 lexsort 打标签逻辑**一行不改**（同时建议把 `pd.to_datetime` 输入统一兼容已解析的 `DATE` 类型或 SQL 查出来时格式化为 `'YYYYMMDD'` 字符串）。
- **消除静默降级陷阱（本地 PG 的一大收益）**：现有在线路径一旦 Tushare 接口报错/超时，会进入 `except Exception` 分支打 warning 并**返回全 NaN 矩阵（`coverage=0.0`）**，回测里行业中性因子直接 `requires_sector` 静默跳过（`SkipAlpha`），很难察觉。改成 **PG 本地优先（默认）+ 显式在线回退（可配 `QSTOCK_INDUSTRY_ONLINE_FALLBACK=0` 关闭）** 后：读本地 PG 毫秒级、可缓存（按表 `max(updated_at)` 失效）；PG 无数据且严格模式下直接抛出明确错误，**绝不悄悄把行业标签变成全 NaN**。
- 调用链：`industry_loader`（`load_industry_frame_with_coverage` 支持注入 `membership`）→ `agent/src/factors/sources.py` `attach_cn_sector` 传入 PG 预取的 membership（或新增 `load_pg_industry_membership()` 薄函数）。

**同步策略（全市场一次仅需 5 次请求，约 3 秒）**：
- 每次同步拉取：`index_member_all(is_new='Y')` + `index_member_all(is_new='N')` + `index_classify`（L1/L2/L3 三次）= **共 5 次 API 请求**，按 0.4s 间隔约 **2–3 秒完成**。
- 入库采用**单事务整表快照替换**（两表分别 8,094 行、511 行，极小）：在 `BEGIN ... COMMIT` 中先校验 Y/N 非空、行数在合理区间（如 Y ≥ 5,000、N ≥ 1,000，防上游抽风返回空表导致清库！），再 `DELETE` + 批量 `INSERT`（`vibe_ingest` 对这两表有 `DELETE` 权限）。PostgreSQL 的 MVCC 保证并发查询**要么看到旧快照、要么看到新快照，绝不会读到清空半途的空表**；只有写入角色能执行，只读角色完全无感。
- **与 QS 表的关系**：QS `public.sw_industry_class` 保持原样不动，**我们不复制它、也不再从它建视图**；对外的 `vibe.sw_industry_class` / `vibe.sw_industry_meta` 视图名称保留（方便外部统一入口），但底层改指我们自己的 Tushare 物理表，绝不产生「两张表两套行业数据不一致」的问题。

### 12.4 「一般/其他领域」保持现有源的具体边界（防范围蔓延）

1. ~~申万行业分类~~（**已在 5c 改判为 PG 自建**，见 §12.3 K8：用户拍板改用 Tushare `index_member_all` 建 `vibe.sw_industry_member` / `sw_industry_dict`，不再用 QS Excel 表做默认，也不再让它只是 opt-in）。行业 PIT 标签仍沿用 `industry_loader.py` 的 Tushare 区间语义与计算函数，只是把数据源从每次在线拉 Tushare 换成本地 PG（在线源作为 PG 不可用时的显式回退）。
2. **公司财报的 LLM 问答/展示（非回测截面）**：维持原方案 §6.5 下半节（QS 三表只读展示 + `point_in_time=False` 标注 + Eastmoney 兜底）。K2 表建好后，如果 `get_financial_statements` 请求正好命中 K2 已覆盖字段，可加一层 K2 优先并附带真实 `ann_date` 披露日展示（属增量优化，非必须）。
3. **股票名称与代码搜索**：当日搜索用 QS `stock_list`（5,583 只在市股）已够；若用户搜退市历史股票（如「金田」），可顺带从 `vibe.sec_master` 只读兜底（一行 SQL，不需要任何同步任务改动）。
4. **分钟行情与日内回测**：继续走 Vibe gateway 现有 verified 分钟源与 `HistoryStore`（`HistoryStore` 对分钟 chunk 的日历/expected_rows 校验就是为这个场景设计的；它的问题只在全市场日线同步，不在分钟缓存）。QS 的 `stock_minute60_*` 表为 0 行，**不在 PG 自建全市场分钟表**。
5. **周/月线**：不在 PG 存周/月线冗余表。若 `source='qstock'` 被请求 `1W`/`1M`，在 loader 内由 `stock_daily_qfq` 日线按 XSHG 周/月边界聚合（显式声明，不跨源混拼）；默认不主动开启（保持 `_INTERVAL_MAP={'1D':'day'}` 收窄，主方案已论证）。
6. **资金流、龙虎榜/涨停池、新闻公告、宏观、一致预期、实时流式、港美股行情与基本面**：维持 Issue #1 Out of scope 或 Vibe 现有在线链，不建 PG 表。特别提醒：QS MCP 工具列表里出现的 `query_stock_fund_flow`、`query_consensus_forecast`、`query_overseas_daily` 在本库对应的表**根本不存在**（`scripts/mcp_pg_role.sql` 因同样引用这 4 张不存在的表而直接执行必失败），切勿因 MCP 工具清单误判这些数据已落库。

---

### 12.5 统一同步子系统（写入方）工程方案

**定位与包位置**：
- Vibe 目前只有 `agent/src/br_data/store.py` 这种特定市场独立 SQLite 持久化先例，没有通用 PG ETL。新建独立包 **`agent/src/data_ingest/`**（**刻意不放进 `agent/src/data_gateway/`**——`data_gateway` 是只读路由/网关，写库代码混进去会污染其职责边界和只读测试）。
- 目录结构建议：
  ```text
  agent/src/data_ingest/
    __init__.py
    __main__.py              # python -m src.data_ingest sync|status|migrate|materialize-local
    cli.py                   # argparse 子命令入口（无需改 pyproject.toml scripts 也能用）
    db.py                    # psycopg2 连接与连接池；写连接 read-write，读连接强制 read-only
    migrations.py            # 版本化 SQL 迁移执行器 + vibe.schema_migrations 哈希校验
    sql/
      001_init_vibe_schema.sql
      ...
    sources/
      tushare_client.py      # token 从 get_env_config().data.tushare_token 读；令牌桶限速 + 分页循环
      baostock_pool.py       # 多进程独立 login 会话、30s 硬超时守护、卡死重连、禁止无参 query_stock_basic
    domains/
      sec_master.py          # K4
      valuation.py           # K3（Tushare 按日 / BaoStock 解析器同批输出）
      corp_action.py         # K1 公司行为
      raw_bars.py            # K1 日线 + 复权因子（BaoStock 解析器同批输出估值写 K3）
      fundamentals.py        # K2 四表 append-only
    materialize.py           # 导出 DuckDB/Parquet 给 local_loader + 导出 Action JSON
  ```
- 依赖声明：根 `pyproject.toml` **目前没有任何 PG 驱动**（§3 已核实）。在 `[project.optional-dependencies]` 增加 `pg = ["psycopg2-binary>=2.9,<3"]`（或核心 dependencies，若团队决定内置），同步 CLI 与 loader 内 lazy import 并给清晰报错（`pip install vibe-trading[pg]`），未装 PG 依赖的用户跑原有 Yahoo/Tushare 路径完全不受影响。`psycopg2` 与 QS venv 实测可用版本一致（本机已装 `psycopg2` 2.9.12，无 `psycopg` v3）。

**两个核心配置 DSN（权限物理分离）**：
- `VIBE_STOCK_PG_DSN`：给**同步 CLI** 用（连接用户 = `vibe_ingest`；默认 host/port/dbname 可与 QS 相同，即 `postgresql://vibe_ingest:***@localhost/qstock_prod`）。
- `QSTOCK_PG_DSN`：给 **Vibe 回测 loader / 工具只读**用（连接用户 = `vibe_qstock_ro`；该角色同时被授予 QS `public` 白名单 8 表与 `vibe` schema 全部表的 `SELECT`）。
- 若只配了 `QSTOCK_PG_DSN` 而没配 `VIBE_STOCK_PG_DSN`，loader 照常只读运行，同步命令明确报「缺少写权限 DSN」，**绝不拿只读账号去试写**。

**账本、幂等与 freshness（对读侧开放）**：
- `vibe.schema_migrations(version VARCHAR(32) PRIMARY KEY, filename TEXT NOT NULL, sha256 CHAR(64) NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())`
- `vibe.sync_run(run_id UUID PRIMARY KEY, dataset VARCHAR(40) NOT NULL, mode VARCHAR(16) NOT NULL, source VARCHAR(16) NOT NULL, started_at TIMESTAMPTZ NOT NULL DEFAULT now(), finished_at TIMESTAMPTZ, status VARCHAR(16) NOT NULL, rows_written BIGINT NOT NULL DEFAULT 0, error TEXT, stats JSONB)`——状态只允许 `running/success/failed/partial`。
- `vibe.sync_state(dataset VARCHAR(40) NOT NULL, scope_key VARCHAR(32) NOT NULL, cursor_date DATE, rows_written BIGINT NOT NULL DEFAULT 0, last_run_id UUID, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (dataset, scope_key))`：
  - 按交易日整市场同步（`daily_basic`/`adj_factor`/`daily`）的 `scope_key` = `'market'`，`cursor_date` 为最近完整成功同步的交易日。
  - 按股票同步（BaoStock 逐股、Tushare 财报逐股）的 `scope_key` = `ts_code`，记录该股已同步到的最大业务日期；中断重启跳过 `cursor_date >= 目标日` 的 scope_key。
- **strict freshness 契约**：读侧判断「PG 数据是否新鲜到回测 `end_date`」时，**不能只看 `max(trade_date)`**（法定节假日/休市日没有新数据是正常的），而是查 `vibe.sync_run` 中该 dataset 最近一次 `status='success'` 的 run 覆盖到了哪个交易日，并与 XSHG 交易日历比较（默认容忍最近 1–2 个已收盘交易日延迟，参数 `QSTOCK_STRICT_FRESHNESS` 在主方案 §5 统一配置）。

**BaoStock 稳定性护栏（来自本机实测踩坑）**：
- BaoStock Python SDK 内部 socket 在超大全表请求（无参 `query_stock_basic()`）下会阻塞超过 120s 不返回，且跨线程共享一个 login session 会串包/卡死。
- 因此 `baostock_pool.py` 强制：① **每个 worker 进程独立 `bs.login()` / `bs.logout()`**（多进程，不用多线程共享 socket）；② 每次查询包 30s 硬超时（`signal.setitimer` + 超时后关闭重建 session），重试最多 3 次（指数退避 + 重新 login）；③ 调用白名单只放行 `query_history_k_data_plus`、`query_adjust_factor`、`query_dividend_data`、`query_all_stock`、`query_stock_basic`（**仅当 `code` 或 `code_name` 参数非空时放行，空参直接抛 `ValueError` 拦住**）、`query_hs300_stocks`、`query_zz500_stocks`；④ 默认并发 2–3 进程，宁可慢点也不把上游服务打挂。

- **Tushare 稳定性护栏（按 2000 积分实测调整）**：
- token 解析顺序：进程环境变量 `TUSHARE_TOKEN` → `get_env_config().data.tushare_token`（过滤 placeholder 字符串）→ 可选 CLI 参数 `--env-file` 指定 `.env` 文件读取（例如本机首次导入可显式指向 QS 的 `.env`，但**生产代码绝不硬编码 QS 仓库路径**，也不打印 token 原文或写入日志——异常消息须做 token 子串脱敏，参照 QS `mask_secret`）。token 为空时 Tushare 适配器立即报明确错误并（若该 domain 配了 BaoStock 免费兜底策略）降级到 BaoStock，绝不带着空 token 盲目重试烧时间。
- HTTP 通道：与 QS `factor_staging/tushare.py` 一致，用 **stdlib `urllib` POST `https://api.tushare.pro`**（零新增 `tushare` 包依赖，避开 SDK 默认非 HTTPS 端点差异；本文 38 次直连探针全部一次成功，响应约 0.3s）。
- **`fields` 必须放 HTTP 顶层参数，不能塞进 `params`**：Tushare 原始 JSON 协议形如 `{"api_name":..., "token":..., "params":{...}, "fields":"a,b,c"}`。实测把 `fields` 放进 `params` 字典会被**静默忽略**，`stock_basic` 只返回默认 10 列（缺 `exchange/list_status/delist_date/is_hs` 等关键列）且不报任何错！`tushare_client.py` 必须把 `fields` 提到请求体顶层，并在客户端校验响应 `data.fields` 集合覆盖期望字段（缺一列立即报错中止，绝不把缺列写成 NULL 落库）。
- **接口级独立限频**：全局 `min_interval_s=0.4s` 之外，官方文档标明部分接口有独立更低限频——如 `stock_basic` 为 **50 次/分钟**（单次调用间隔须 **≥1.25s**），美股日历 `us_tradecal` 实测为 **20 次/分钟**（单次调用间隔须 **≥3.1s**，实测超频报 `40203`）。客户端限流器按「全局节流器 + 按 `api_name` 独立节流表（配置 `api_min_interval_s={'stock_basic': 1.25, 'us_tradecal': 3.1}`）」双层限速，取「距上次调用已过时间」与「本接口最小间隔」的较大者睡眠。
- **分页必须空页终止（`offset += len(page_rows)`）**：`daily_basic`/`adj_factor`/`daily`/`disclosure_date`/`namechange` 用 `limit=6000`（`daily_basic`/`adj_factor` 实测单页 >5,500 行可一次返回，`limit/offset` 实测有效；分页器用空页终止，即使未来标的数超过单页也不会截断）；`income`/`balancesheet`/`cashflow` 用 `limit=500`；`fina_indicator` 用 `limit=100`（硬顶 100）；`dividend` 用 `limit=500`。**禁止 `ts_code` 财报不带 `limit` 裸调**（默认 100 行截断）。
- 限速与熔断：`min_interval_s=0.4s`（默认，可配 `0.35s` 硬下限，对应 150–171 次/分 < 官方 200 次/分）；遇 `code` 为权限/积分/配额类错误或消息含权限关键词**立即熔断该接口并报告**（绝不自动换参数死循环重试）；单股业务失败记录到 `sync_run.stats.failed_codes` 与本地 staging 分片回执（沿用 QS #462 Parquet + SHA256 receipts 模式），跑完统一补漏 1 次，已完成股票 0 重复请求。
- **建议每日调度时间**：A 股收盘 15:00 后，Tushare 日线/估值/复权因子一般 15:30–17:00 间更新完毕、公司行为公告晚间披露。推荐 **每个交易日 20:30 用 `disclosure_date` 预筛跑 K2 财报增量 + `dividend` 按近期变动股票增量（10–20 分钟），21:00 跑 K1 日线/复权因子与 K3 估值按日增量（3–5 分钟）**（避开 QS 自身的收盘采集窗口）。本机当前未安装 QS 的 launchd 任务、QS 行情停在 2026-12-23，自建表的新鲜度应由 `vibe.sync_run` 独立保障——**Vibe 补表的新鲜与 QS `stock_daily_qfq` 是否停更是两件事，前端/run 卡片上应分别展示两条数据水位**。

---

### 12.6 验证与对账方案（建表后必须过的验收测试）

1. **权限正负向测试（非超户实连）**：
   - `vibe_ingest` 执行 `INSERT INTO public.stock_daily_qfq (...) ...` 必须报 `InsufficientPrivilege`；`DELETE FROM public.stock_list` 必须报权限错。
   - `vibe_ingest` 执行 `UPDATE vibe.fin_income SET ...` 与 `DELETE FROM vibe.fin_income` 必须报 `InsufficientPrivilege`（验证 K2 数据库级 append-only）。
   - `vibe_qstock_ro` 对 `public.stock_daily_qfq`、`vibe.daily_raw`、`vibe.fin_income` `SELECT` 成功；对 `vibe.daily_raw` `INSERT` 必须失败；跨 schema JOIN 查询成功。
2. **K1 公司行为与现金账本对账**：
   - 抽贵州茅台（`600519.SH`）、伊利/双汇等高股息股与一只 10 送转大比例股（如 2020–2025 年典型送转标的）及一只配股标的，对比 `vibe.corp_action_ex_day` 与 Tushare 官方 `dividend` 的 `record_date/ex_date/pay_date/cash_div_tax`：`(ts_code, ex_date)` 覆盖率 100%，每股现金误差 < 1e-6，送转 `ratio` 误差 < 1e-6。
   - **BaoStock 每 10 股 vs 每股单位断言**：全表 `cash_div_tax > 200` 的行数必须为 0（A 股历史最高每股分红茅台特别分红也未超 30 元/股，`>200` 几乎必然是每 10 股单位漏除以 10），`cash_div_tax` 中位数落在合理区间（0.05–2 元/股）。
   - 跑一个 3 标的迷你 `cash_execution` 回测（现金分红 + 送转 + 除息），人工核对除息日应收金额与 `pay_date` 到账现金余额完全相等（会计恒等式：`初始现金 + 累计股息到账 - 净买入支出 = 期末现金 + 应收红利`）。
3. **K2 PIT 无前视单测（必须构造合成重述用例）**：
   - 往测试库插入同一 `(ts_code='000001.SZ', end_date='2024-12-31')` 两行版本：`f_ann_date='2025-03-15'` 时 `n_income=10e9`，修订版 `f_ann_date='2025-08-25'` 时 `n_income=12e9`。
   - 用 `enrich_price_frames_with_fundamentals` 在日线 `2025-03-14`（应为空/前一期）、`2025-03-15` 至 `2025-08-24`（必须严格等于 `10e9`）、`2025-08-25` 之后（必须等于 `12e9`）逐日断言，证明**不存在提前泄露未来重述值**。
   - 再构造 `2024-12-31`（`f_ann_date='2025-04-25'`）与 `2025-03-31`（`f_ann_date='2025-04-30'`）两个真实不同公告日版本，验证 `2025-04-25` 到 `2025-04-29` 期间面板可见的是年报 `end_date='20241231'`（对比 QS 法定截止日方案下这 4 个交易日完全看不到年报的严重缺陷）。
4. **K1/K3 raw 与 QS qfq 交叉一致性**：随机抽 200 只股票全历史，取固定锚点日 `anchor`（如回测起始交易日），用 `qfq_close(d; anchor) = raw_close(d) × back_adj_factor(d) / back_adj_factor(anchor)` 与 QS `stock_daily_qfq.close`（将其按回测起点比值归一到同一锚点后比较收益率序列） 在除锚点平移外的日收益序列相对差 < 1e-4（或相对跳变日数占比 < 0.1% 并列出差异原因，如现金分红税率/除权精度差异）；确认 `daily_raw` 中 `tradestatus=1` 且非停牌行 `volume > 0`、`high >= max(open,close) >= low` 违反行数为 0。
5. **K4 幸存者偏差测试**：以 2015-06-12 为截面日，`vibe.sec_master` 在市股票数应显著多于 2026 年股票池（实测参考 BaoStock 2015-06-01 全市场含指数 3,404 行中股票 2,736 只 vs 现今 5,200+ 只），且包含已知后来退市的股票代码。

---

### 12.7 更新后的实施顺序与 Issue #1 子票建议（替换原 W8 的笼统决策票）

**实施顺序（先打通主链路，再并行补关键域）**：
- **第 1 批（原方案阶段 1 MVP，不变）**：W1（QS 只读角色 `vibe_qstock_ro`）→ W2/W3（qstock qfq DataLoader + 契约护栏测试）。
- **第 2 批（PG 自建补表基础设施 + 主数据分钟级落地）**：
  - W8a（基础设施）：建 `schema vibe`、角色 `vibe_owner`/`vibe_ingest` 最小权限、版本化迁移工具、`vibe.sync_run`/`vibe.sync_state`、`agent/src/data_ingest/` 骨架与 BaoStock 超时/分页护栏。
  - W8b（K4 主数据 + K5 三市场交易日历，Tushare 2000 积分）：`sec_master`（按 `stock_basic` doc_id=25 全 17 字段建模，L/D/P/G/UN 5 状态含沪深北及退市股，顶层 `fields` + 50 次/分限速）+ `sec_name_history`（`namechange` 3 次分页生成半开 ST 区间）+ `index_member_pit` + **`vibe.trade_calendar`（`is_open_a`/`is_open_hk`/`is_open_us` 三列，`trade_cal` 10 年段 + `hk_tradecal` 4 年段防 2,000 行截断 + `us_tradecal` 10 年段配 3.1s 限速防 6,000 行截断与 20 次/分限频，铺满 1990-01-01..2027-12-31 共 13,879 行）**，分钟级以内完成（约 **40–60 秒**），提供历史在市/标准 A 股股票池 SQL 与三市场交易日 SQL 查询。
- **第 3 批（K1 + K3 真实成交/估值账本 + 北交所低成本并入，Tushare + 本地缓存）**：
  - W8c（K1 公司行为 + 复权因子 + 日线 raw + K3 估值）：建表 + 本地 #413 缓存导入 + 2022 至今 Tushare 全市场（含 `.BJ`）增量 + 北交所按 `ts_code` 补 raw 全历史；交付 `Action` JSON 导出/DuckDB `local:` 桥（零侵入 `cash_execution`）、`valuation_loader.py` 的 PG 优先读取分支，以及统一视图 `vibe.daily_qfq`（沪深读 QS、北交所现算）。
- **第 4 批（K2 严格 PIT 财务，绑定 Tushare token 配置）**：
  - W8d（K2 财务 PIT）：4 张 append-only 版本表 + `PgFundamentalProvider`（实现 `_query_pit_cut`/`describe_table`）+ `fundamental_provider` config 开关与已知键登记 + 合成重述无前视单测。
  - W8e（可选原生增强）：`paper_replay.py` / `runner.py` 放开 `source='qstock'` 原生 raw + `corporate_actions` 自动注入 + PIT ST 5% 涨跌幅规则接入（依赖 W8c 稳定运行一个观察期）。
- 原方案 **W8（笼统的「缺口域补源决策」票）作废并由上述 W8a–W8e 替代**（决策已在本文档 §12 做出，只剩工程实施票）。建 GitHub 子票时仍遵守 Issue #1 的 `Plan, don't do` 流程，由用户确认后再用 `gh issue create --parent 1` 发布。

---

### 12.8 用户已拍板的决策记录与剩余执行确认（2026-12-30 更新）

**已拍板生效（本文 §12–§13 已按此定稿更新）**：
0. ✅ **60 分钟线（用户第 3 条）**：`20260101` 至今窗口接入 QS `stock_minute60_qfq`（只建视图 `vibe.minute60_qfq` 不复制），实现「DB 完整日优先 + 缺口（票、日）粒度动态回退 + 同日日线复权比缩放对齐 qfq + bar_open 标签统一」，完整设计见 §12.3 K6。待用户确认事项：正式环境 `QSTOCK_PG_DSN` 指向的生产实例（本机 5432 快照当前 60m 表为 0 行、日线停在 20261223）；在线回退只走官方源（首选 BaoStock 官方 `frequency=60, adjustflag=3` 严格在 QS 租约互斥下执行；Tushare `stk_mins` 1 次/分钟限频仅作默认关闭的 ≤3 票应急），**明确剔除东财/新浪/腾讯等非官方网页接口**（TPS 低、封 IP 率高，依据 QS 研究文档）。
  - **2026-12-30 16:22 用户补充**：真正补全了 `20260101` 至今 A 股 60m 线的库在**远端**，用户明早会取一份它的备份恢复到本地后继续研究验证（届时需只读核对恢复库的端口/库名、`stock_minute60_qfq` 行数与日期覆盖、索引、K6.3 完整日命中率及 `adjustment_status` 分布，再确定正式 `QSTOCK_PG_DSN`）。
  - **2026-12-31 09:22 恢复完成**：备份已恢复为独立库 **`"qstock_prod-main"`（本机 5432 端口）**，manifest 40 表行数 100% 核对一致；本机原 `qstock_prod` 未动并已先备份到 `DBbackup/qstock_prod-local-backup-20261231-091909.dump`。K6 已按该真实库实测修订为 **`stock_minute60_raw` × 日线比例换算视图**（DB 日命中率 99.9992%，仅 2 只 12 月下旬新股共 10 个（票、日）需回退），详见 K6.1–K6.3。（注：在线回退源已按用户随后指示剔除东财等网页源，改用 BaoStock 官方源。）
- **第 5c 问拍板记录（2026-12-30）**：用户指出 QS 申万 Excel 行业分类有延迟（实测 `updated_at=2026-12-11 16:40:48`、最大 `effective_date=2026-10-14`），指定直接从 Tushare `index_member_all`（doc 335）取申万行业分类（含 PIT）。实测 2000 积分 `is_new=Y` 一次拉 5,896 行（含 366 只 BJ）、`is_new=N` 一次拉 2,198 行（`out_date` 全非空），最新 `in_date=20261225`，`(ts_code,in_date)` 零重复；`index_classify` L1/L2/L3（31/134/346）全可用。定稿：新建 `vibe.sw_industry_member` 与 `vibe.sw_industry_dict` 物理表，视图 `vibe.sw_industry_class`/`sw_industry_meta` 改指这两张表，Vibe `industry_loader` 加预取 `membership` 注入参数并默认 PG 本地优先。
- **第 5b 问拍板与勘误记录（2026-12-30）**：用户指出 `market_snapshot` 本质是看盘实时快照、`market_boards` 是申万官网申万一级/二级指数行情，并提出板块估值用 Tushare `index_dailybasic`（doc 327）。经 API 实测核实：`index_dailybasic` 字段更丰富（含 `pe_ttm`/股本/两种换手率，比申万多 `pe_ttm`、少 `dividend_yield`），但**只含 37 个宽基指数、不含申万 801 系**（`801010.SI` 实测返回 0 行），且市值单位为**元**、股本单位为**股**（与 `daily_basic` 万元/万股差 10,000 倍），单次上限 **3,000 行**；Tushare `sw_daily` 在 2000 积分下无权限（40203）。定稿：宽基建物理表 `vibe.index_valuation_daily`（`index_dailybasic`），申万 L1/L2 估值只读视图 `vibe.sw_board_valuation` 零复制映射 `public.sw_board_valuation`，历史缺口由 **QS 侧**走申万官网 `index_analysis_report` 接口按**季度窗口 + `page_size=2000` + 间隔 ≥1.5s**回补（实测上游单页可返回 ≥50,000 行，QS 之前 1000 行上限只是客户端 `_PAGE_SIZE=50×_MAX_PAGES=20` 的客户端护栏；官网连续大页抓取约 18 次后出现 15s 超时，故须保守节流，不写 `public` 表从 Vibe 侧写）。
- **第 5a 问拍板记录（2026-12-30）**：财务三表主源确认自建 K2 四表（Tushare 2000 积分，真实 `f_ann_date` + 多版本 `content_hash` 保留），吸收 QS `FinancialStatementIndex` 的 `report_type='1'`、`f_ann_date` 门控与 TTM 公式；QS PG 里已下载的 fuyao 三表**不进回测**；用户随后明确拍板**「选 A」**，放弃过渡桥方案，不建 `qs_fin_*_quasi` 视图；`vibe.fin_report_disclosure` 小表仅作为 K2 自身的每日增量预筛与披露日对拍表保留。巨潮 `getPrbookInfo` 实测已失效（500），不作为依赖。
1. ✅ **Tushare token 可使用**：授权复用 QS `.env` 中的 `TUSHARE_TOKEN`（2000 积分）做 Vibe 补表采集。工程落地上采用环境变量/本地非入库配置注入（绝不写进代码仓库；可选在本地 Vibe 私有 `.env` 写一份供定时调度进程独立读取，不改 QS `.env`）。
2. ✅ **库/schema 与统一数据源原则**：放在 `qstock_prod` 库，**单一 schema `vibe`，不按市场分 schema**；目标是**建立自己的统一全市场数据源**——**不重复存 QS 已有的数据、相关数据放在一起**。落地形态即 §12.2 定稿：`vibe.*` 下「QS 已有数据只建视图零拷贝 + 缺口域物理表补全」，对外只暴露 `vibe.*` 一套统一代码/日期/单位接口。
3. ✅ **北交所低成本并入**：北交所主数据、ST/改名史、raw 日线、复权因子、估值、分红送转全部纳入；北交所 qfq 在 `vibe.daily_qfq` 视图里现算不物化。
4. ✅ **证券主数据适配 Tushare `stock_basic`（官方 doc_id=25）**：`vibe.sec_master` **1:1 保留 Tushare 全部 17 个字段名与含义**（另加 `source/updated_at` 审计列），采集 `L/D/P/G/UN` 全部 5 种 `list_status`（含沪深北退市股），仅适配 PG 类型与日期格式（`'YYYYMMDD'` → `DATE`），不私造与 Tushare 不一致的主表结构。BaoStock 降级为「无 token 时的免费备选源」，不再默认首选。

**剩余唯一待确认项（确认后即可建子票、在 `qstock_prod` 执行 DDL 并启动回填）**：
- 是否现在就在 `qstock_prod` 执行 §13 迁移（创建角色 `vibe_owner`/`vibe_ingest` 与 `schema vibe` 及其表/视图，密码本地随机生成只写 Vibe 私有配置、不打印不入 git），并授权按 **W8a（基建+迁移）→ W8b（主数据/ST + 三市场交易日历，约 1 分钟内）→ W8c（K1/K3 含北交所约 1–1.5 小时）→ W8d（K2 财报后台 3–4 小时）** 的顺序跑首次回填、同时在 Issue #1 下发布 W1–W3 与 W8a–W8e 子票？（可指定只做其中几步，或继续等其余缺口域意见一起定稿后再动手。）

---

## 13. 附录：可直接评审的 PostgreSQL DDL 草稿（**未执行**）

> 以下 SQL 是供评审与后续迁移工具使用的草稿。**当前未在 `qstock_prod` 或任何数据库执行。** 执行顺序：先由超户手动跑 `000_bootstrap_roles.sql`（设置安全密码），再由 owner/迁移器跑 `001_init_vibe_schema.sql`。后续改动只追加 `002_*.sql`，不改已执行文件（`migrations.py` 会校验 sha256）。

### 13.1 `000_bootstrap_roles.sql`（超户一次性执行；密码占位符必须替换）

```sql
-- 由 postgres 超户在目标库（推荐 qstock_prod）手动执行（psql -v ON_ERROR_STOP=1 -f 000_bootstrap_roles.sql）
-- 全部角色创建幂等（可重复执行，已存在则只 ALTER 不改密码）。
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vibe_owner') THEN
        CREATE ROLE vibe_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vibe_ingest') THEN
        CREATE ROLE vibe_ingest LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
          PASSWORD 'REPLACE_WITH_STRONG_SECRET';
    END IF;
END $$;
ALTER ROLE vibe_ingest SET search_path = vibe, pg_catalog;
-- 绝不在数据库级改 qstock_prod 的默认 search_path，避免影响 QS 自身 DDL。
-- vibe_owner 保持 NOLOGIN（最小攻击面）：跑 §13 迁移时用超户 `psql -c 'SET ROLE vibe_owner'` 执行，或靠 vibe_ingest `SET ROLE vibe_owner`（见下）。

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vibe_qstock_ro') THEN
        CREATE ROLE vibe_qstock_ro LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
          PASSWORD 'REPLACE_WITH_RO_SECRET';
    END IF;
END $$;
ALTER ROLE vibe_qstock_ro SET default_transaction_read_only = on;

GRANT vibe_owner TO vibe_ingest WITH INHERIT FALSE;  -- 可选：仅迁移部署时 SET ROLE 用；若迁移由超户执行则不需要

-- vibe_owner 需要连接库与在 public 做 SELECT 对账（不给 public 写权限）
GRANT CONNECT ON DATABASE qstock_prod TO vibe_owner, vibe_ingest, vibe_qstock_ro;

-- schema 创建（超户执行后属主为 vibe_owner）
CREATE SCHEMA IF NOT EXISTS vibe AUTHORIZATION vibe_owner;
REVOKE ALL ON SCHEMA vibe FROM PUBLIC;
GRANT USAGE ON SCHEMA vibe TO vibe_ingest, vibe_qstock_ro;

-- 确保默认权限：未来 vibe_owner 创建的表，ingest 与 ro 自动获得预期权限（防漏授权）
ALTER DEFAULT PRIVILEGES FOR ROLE vibe_owner IN SCHEMA vibe
  GRANT SELECT ON TABLES TO vibe_qstock_ro;

-- QS public 只读授权（由拥有 public 表的超户执行；严格白名单，绝不 GRANT ALL TABLES）
-- 同时授给 vibe_owner（它是统一视图的属主：PG 默认 security definer 视图以属主权限读底层表，
-- 这样消费方只需 vibe.* 权限就能查统一视图，无需直接授 public 权限）
GRANT SELECT ON public.stock_daily_qfq, public.stock_weekly_qfq, public.stock_list,
               public.index_daily, public.collection_log,
               public.income_statement, public.balance_sheet, public.cash_flow_statement,
               public.sw_board_valuation
  TO vibe_owner, vibe_qstock_ro;
-- 同步侧对账也需要只读 public（同样只读，绝无写权限）
GRANT SELECT ON public.stock_daily_qfq, public.index_daily TO vibe_ingest;
-- 60 分钟线视图底表（QS 033/034 迁移可能尚未执行，存在才授权；补跑 QS 033 后重跑本脚本即可，幂等）
DO $$
BEGIN
    IF to_regclass('public.stock_minute60_raw') IS NOT NULL THEN
        EXECUTE 'GRANT SELECT ON public.stock_minute60_raw TO vibe_owner, vibe_qstock_ro';
    END IF;
END $$;
```

> 注：上面 `public` 白名单比原 §5 的 8 张表略多列了周线/申万/财报三表只读——那是因为 §6.1/§6.5/§6.7 的只读增强与申万 opt-in 也用得上；如果希望最严最小化，可只保留 `stock_daily_qfq, index_daily, stock_list, collection_log, sw_industry_class, sw_industry_meta`（`stock_weekly_qfq` 由日线聚合、QS 三表仅展示增强需要，按拍板裁剪）。`vibe_ingest` 在 `vibe` schema 内的表权限统一在 `001` 末尾按表精确 GRANT（版本表只给 `SELECT, INSERT`，账本表才给写权限），不走默认全权授权。

### 13.2 `001_init_vibe_schema.sql`（在 `vibe` schema 下建全部补表与账本）

```sql
-- 以超户 `psql -c 'SET ROLE vibe_owner'` 执行（或迁移程序用 vibe_ingest 连接后 `SET ROLE vibe_owner`；vibe_owner 为 NOLOGIN 不直接登录）
BEGIN;

CREATE TABLE IF NOT EXISTS vibe.schema_migrations (
    version     VARCHAR(32) PRIMARY KEY,
    filename    TEXT NOT NULL,
    sha256      CHAR(64) NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 同步账本与断点水位
CREATE TABLE IF NOT EXISTS vibe.sync_run (
    run_id       UUID PRIMARY KEY,
    dataset      VARCHAR(40) NOT NULL,
    mode         VARCHAR(16) NOT NULL,
    source       VARCHAR(16) NOT NULL,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at  TIMESTAMPTZ,
    status       VARCHAR(16) NOT NULL CHECK (status IN ('running','success','failed','partial')),
    rows_written BIGINT NOT NULL DEFAULT 0,
    error        TEXT,
    stats        JSONB
);
CREATE INDEX IF NOT EXISTS idx_sync_run_dataset_status
    ON vibe.sync_run (dataset, status, started_at DESC);

CREATE TABLE IF NOT EXISTS vibe.sync_state (
    dataset      VARCHAR(40) NOT NULL,
    scope_key    VARCHAR(32) NOT NULL,
    cursor_date  DATE,
    rows_written BIGINT NOT NULL DEFAULT 0,
    last_run_id  UUID,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (dataset, scope_key)
);

-- ================= K4 无幸存者偏差证券主数据 =================
-- 严格适配 Tushare stock_basic 官方 doc_id=25 全部 17 个输出字段（列名与含义 1:1 一致）+ 2 个本地审计列
CREATE TABLE IF NOT EXISTS vibe.sec_master (
    -- Tushare 默认返回的 10 列
    ts_code      VARCHAR(12) PRIMARY KEY,          -- TS代码，如 '600519.SH' / '920001.BJ'
    symbol       VARCHAR(10) NOT NULL,             -- 股票代码（标准6位如 '600519'；特殊退市码如 'T600018'）
    name         VARCHAR(64) NOT NULL,             -- 股票简称（当前值；历史ST/改名见 sec_name_history）
    area         VARCHAR(32),                      -- 地域
    industry     VARCHAR(64),                      -- 所属行业（Tushare静态标签，非PIT！行业中性化请用申万/ index_member_all）
    cnspell      VARCHAR(32),                      -- 拼音缩写
    market       VARCHAR(16),                      -- 市场类型：主板/创业板/科创板/北交所（特殊D行可NULL，不用死枚举）
    list_date    DATE,                             -- 上市日期（由 'YYYYMMDD' 转 DATE；UN未上市可NULL）
    act_name     VARCHAR(128),                     -- 实控人名称（当前值，非PIT）
    act_ent_type VARCHAR(64),                      -- 实控人企业性质（当前值，非PIT）
    -- Tushare 需在顶层 fields 显式请求的 7 列
    fullname     VARCHAR(128),                     -- 股票全称
    enname       VARCHAR(256),                     -- 英文全称
    exchange     VARCHAR(8),                       -- 交易所代码：SSE / SZSE / BSE
    curr_type    VARCHAR(8),                       -- 交易货币：CNY
    list_status  VARCHAR(4) NOT NULL,              -- L上市 D退市 G过会未交易 P暂停上市 UN未上市（'UN'占2字符，必须VARCHAR(4)）
    delist_date  DATE,                             -- 退市日期（未退市为 NULL）
    is_hs        VARCHAR(4),                       -- 沪深港通标的：N否 / H沪股通 / S深股通（当前快照，非PIT）
    -- 本地审计列
    source       VARCHAR(16) NOT NULL DEFAULT 'tushare',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sec_master_symbol ON vibe.sec_master (symbol);
CREATE INDEX IF NOT EXISTS idx_sec_master_list_date ON vibe.sec_master (list_date, delist_date);
CREATE INDEX IF NOT EXISTS idx_sec_master_exchange_status ON vibe.sec_master (exchange, list_status);
COMMENT ON TABLE vibe.sec_master IS 'A股证券主数据，适配Tushare stock_basic(doc_id=25)全17字段(含沪深北与退市股)。历史在市截面请用 list_date/delist_date 区间过滤，勿用当前 list_status；industry/is_hs 为当前快照非PIT。';
COMMENT ON COLUMN vibe.sec_master.list_status IS 'Tushare当前上市状态(L/D/G/P/UN)，为当前快照；历史回测在市判断一律用 list_date/delist_date';

CREATE TABLE IF NOT EXISTS vibe.sec_name_history (
    ts_code    VARCHAR(10) NOT NULL REFERENCES vibe.sec_master(ts_code),
    start_date DATE NOT NULL,
    end_date   DATE,                               -- NULL=至今有效；区间一律 [start_date, end_date)
    name       TEXT NOT NULL,
    is_st      SMALLINT NOT NULL DEFAULT 0 CHECK (is_st IN (0,1)),
    source     VARCHAR(16) NOT NULL,
    PRIMARY KEY (ts_code, start_date)
);
COMMENT ON TABLE vibe.sec_name_history IS '历史简称与ST状态区间，左闭右开 [start_date, end_date)；is_st 优先由 daily_raw.is_st 日度翻转切分';

CREATE TABLE IF NOT EXISTS vibe.index_member_pit (
    index_code VARCHAR(10) NOT NULL,               -- 如 '000300.SH'
    ts_code    VARCHAR(10) NOT NULL,
    in_date    DATE NOT NULL,
    out_date   DATE,                               -- NULL=当前在册；[in_date, out_date)
    source     VARCHAR(16) NOT NULL,
    PRIMARY KEY (index_code, ts_code, in_date)
);
CREATE INDEX IF NOT EXISTS idx_index_member_pit_lookup
    ON vibe.index_member_pit (index_code, in_date, out_date);

-- ================= K5 全市场交易日历（A/HK/US，每年 365/366 行） =================
CREATE TABLE IF NOT EXISTS vibe.trade_calendar (
    cal_date   DATE NOT NULL PRIMARY KEY,
    is_open_a  SMALLINT NOT NULL DEFAULT 0 CHECK (is_open_a IN (0, 1)),
    is_open_hk SMALLINT NOT NULL DEFAULT 0 CHECK (is_open_hk IN (0, 1)),
    is_open_us SMALLINT NOT NULL DEFAULT 0 CHECK (is_open_us IN (0, 1)),
    source     VARCHAR(24) NOT NULL DEFAULT 'tushare',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE vibe.trade_calendar IS '全市场交易日历：每年完整 365/366 自然日；半日市 is_open=1（代表当日开市，收盘时刻另查 exchange_calendars）';
COMMENT ON COLUMN vibe.trade_calendar.is_open_a IS 'A股是否开市（Tushare trade_cal exchange=SSE，沪深北休市一致）';
COMMENT ON COLUMN vibe.trade_calendar.is_open_hk IS '港股是否开市（Tushare hk_tradecal，半日市也是1，仅全天休市为0）';
COMMENT ON COLUMN vibe.trade_calendar.is_open_us IS '美股是否开市（Tushare us_tradecal，半日市也是1，仅全天休市为0）';

-- ================= K1 公司行为、复权因子与历史未复权日线 =================
CREATE TABLE IF NOT EXISTS vibe.corp_action_obs (
    obs_id          BIGSERIAL PRIMARY KEY,
    ts_code         VARCHAR(10) NOT NULL,
    end_date        DATE,                          -- 分红所属报告期
    ann_date        DATE,                          -- 预案公告日
    impl_ann_date   DATE,                          -- 实施公告日
    record_date     DATE,                          -- 股权登记日
    ex_date         DATE,                          -- 除权除息日（预案阶段为 NULL）
    pay_date        DATE,                          -- 现金红利发放日
    div_listdate    DATE,                          -- 送转股上市日
    div_proc        VARCHAR(16) NOT NULL DEFAULT '实施', -- 流程阶段(预案/股东大会通过/实施)；视图只取实施
    cash_div_tax    DOUBLE PRECISION CHECK (cash_div_tax IS NULL OR cash_div_tax >= 0),  -- 每股税前现金(元)
    cash_div_net    DOUBLE PRECISION CHECK (cash_div_net IS NULL OR cash_div_net >= 0),  -- 纯数值税后(元)
    cash_div_net_raw TEXT,                         -- 原文（兼容 BaoStock '27.7884或30.876'）
    stk_div         DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (stk_div >= 0),   -- 每股送红股
    stk_bo          DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (stk_bo >= 0),    -- 每股转增股本(Tushare stk_bo_rate)
    rights_ratio    DOUBLE PRECISION CHECK (rights_ratio IS NULL OR rights_ratio >= 0), -- 每股配股比例(Tushare stk_co_rate，不自动进Action.ratio!)
    rights_price    DOUBLE PRECISION,
    source          VARCHAR(16) NOT NULL,
    content_hash    CHAR(64) NOT NULL,
    ingested_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    raw             JSONB NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_corp_action_obs
    ON vibe.corp_action_obs (
        source, ts_code,
        COALESCE(end_date, DATE '1900-01-01'),
        COALESCE(ann_date, DATE '1900-01-01'),
        COALESCE(ex_date, DATE '1900-01-01'),
        content_hash
    );
CREATE INDEX IF NOT EXISTS idx_corp_action_obs_ts_ex
    ON vibe.corp_action_obs (ts_code, ex_date) WHERE ex_date IS NOT NULL;
COMMENT ON TABLE vibe.corp_action_obs IS '公司行为append-only披露观察表：含预案(ex_date NULL)与实施行；amount单位均为每股元';

-- 视图：每个 (ts_code, ex_date) 恰好一行，直接映射 Vibe Action(symbol, day, ratio, cash, pay_date)
CREATE OR REPLACE VIEW vibe.corp_action_ex_day AS
SELECT DISTINCT ON (ts_code, ex_date)
    ts_code,
    ex_date,
    (1.0 + COALESCE(stk_div, 0) + COALESCE(stk_bo, 0)) AS ratio,
    COALESCE(cash_div_tax, 0.0)                        AS cash,
    pay_date,
    record_date,
    (rights_ratio IS NOT NULL AND rights_ratio > 0)   AS has_rights_issue
FROM vibe.corp_action_obs
WHERE ex_date IS NOT NULL
  AND div_proc = '实施'
ORDER BY ts_code, ex_date,
         COALESCE(impl_ann_date, ann_date, ex_date) DESC,
         obs_id DESC;

CREATE TABLE IF NOT EXISTS vibe.adj_factor (
    ts_code        VARCHAR(10) NOT NULL,
    trade_date     DATE NOT NULL,
    fore_adj_factor DOUBLE PRECISION,
    back_adj_factor DOUBLE PRECISION NOT NULL CHECK (back_adj_factor > 0),
    source         VARCHAR(16) NOT NULL,
    ingested_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (ts_code, trade_date)
);
COMMENT ON TABLE vibe.adj_factor IS '精确日度复权因子：back_adj_factor用于任意固定锚点自算可复现qfq；同一序列内固定单一source';

CREATE TABLE IF NOT EXISTS vibe.daily_raw (
    trade_date  DATE NOT NULL,
    ts_code     VARCHAR(10) NOT NULL,
    open        DOUBLE PRECISION NOT NULL,
    high        DOUBLE PRECISION NOT NULL,
    low         DOUBLE PRECISION NOT NULL,
    close       DOUBLE PRECISION NOT NULL,
    pre_close   DOUBLE PRECISION,                  -- 下划线命名，对齐Vibe引擎pre_close
    volume      BIGINT NOT NULL DEFAULT 0 CHECK (volume >= 0),  -- 股（停牌填0）
    amount_yuan DOUBLE PRECISION,                               -- 元（非万元）
    turn        DOUBLE PRECISION,                               -- 换手率 %
    tradestatus SMALLINT NOT NULL DEFAULT 1 CHECK (tradestatus IN (0,1)),
    is_st       SMALLINT CHECK (is_st IN (0,1)),                -- PIT 日度 ST 标签
    source      VARCHAR(16) NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (trade_date, ts_code),
    CHECK (high >= GREATEST(open, close) - 1e-6 AND low <= LEAST(open, close) + 1e-6)
);
CREATE INDEX IF NOT EXISTS idx_daily_raw_code_date ON vibe.daily_raw (ts_code, trade_date);
CREATE INDEX IF NOT EXISTS idx_daily_raw_is_st ON vibe.daily_raw (trade_date, ts_code) WHERE is_st = 1;
COMMENT ON TABLE vibe.daily_raw IS '历史未复权日线：价格=元/股、volume=股、amount_yuan=元；is_st/tradestatus提供PIT ST与停牌状态';

-- ================= K3 历史日频个股估值与市值 =================
CREATE TABLE IF NOT EXISTS vibe.stock_valuation_daily (
    trade_date    DATE NOT NULL,
    ts_code       VARCHAR(10) NOT NULL,
    pe            DOUBLE PRECISION,          -- 静态市盈率
    pe_ttm        DOUBLE PRECISION,
    pb            DOUBLE PRECISION,
    ps_ttm        DOUBLE PRECISION,
    dv_ttm        DOUBLE PRECISION,          -- 股息率TTM（% 数值）
    total_mv_wan  DOUBLE PRECISION,          -- 总市值（万元，列名标明_wan）
    circ_mv_wan   DOUBLE PRECISION,          -- 流通市值（万元）
    total_share_wan DOUBLE PRECISION,        -- 总股本（万股）
    float_share_wan DOUBLE PRECISION,        -- 流通股本（万股）
    turnover_rate DOUBLE PRECISION,          -- 换手率（%）
    source        VARCHAR(16) NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (trade_date, ts_code)
);
CREATE INDEX IF NOT EXISTS idx_stock_val_code_date
    ON vibe.stock_valuation_daily (ts_code, trade_date);
COMMENT ON TABLE vibe.stock_valuation_daily IS '历史日频个股估值：对齐Vibe VALUATION_FIELDS五字段；市值列单位万元(后缀_wan)';

-- ================= K2 严格 PIT 财务版本表（append-only） =================
-- K2 / 5a 辅助小表：真实首披露日映射（来自 Tushare disclosure_date，31 期约 15.4 万行，~15 秒同步完）
-- 供 K2 每日增量预筛与 K2 库内 f_ann_date 对拍校验使用。
CREATE TABLE IF NOT EXISTS vibe.fin_report_disclosure (
    ts_code VARCHAR(10) NOT NULL,
    report_period VARCHAR(8) NOT NULL CHECK (length(report_period) = 8),
    end_date DATE GENERATED ALWAYS AS (make_date(substring(report_period from 1 for 4)::int, substring(report_period from 5 for 2)::int, substring(report_period from 7 for 2)::int)) STORED,
    pre_date DATE,
    actual_date DATE,
    source VARCHAR(16) NOT NULL DEFAULT 'tushare',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (ts_code, report_period)
);
CREATE INDEX IF NOT EXISTS idx_fin_report_disclosure_actual ON vibe.fin_report_disclosure (actual_date);

CREATE TABLE IF NOT EXISTS vibe.fin_income (
    obs_id BIGSERIAL PRIMARY KEY,
    ts_code VARCHAR(10) NOT NULL,
    end_date DATE NOT NULL,
    ann_date DATE NOT NULL,
    f_ann_date DATE,
    report_type VARCHAR(8) NOT NULL DEFAULT '1',
    comp_type VARCHAR(4),
    update_flag VARCHAR(2),
    total_revenue DOUBLE PRECISION, revenue DOUBLE PRECISION,
    operate_profit DOUBLE PRECISION, n_income DOUBLE PRECISION,
    n_income_attr_p DOUBLE PRECISION, total_profit DOUBLE PRECISION,
    income_tax DOUBLE PRECISION, basic_eps DOUBLE PRECISION, diluted_eps DOUBLE PRECISION,
    content_hash CHAR(64) NOT NULL, source VARCHAR(16) NOT NULL DEFAULT 'tushare',
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(), raw JSONB NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_fin_income_vintage
    ON vibe.fin_income (ts_code, end_date, report_type, COALESCE(f_ann_date, ann_date), content_hash);
CREATE INDEX IF NOT EXISTS idx_fin_income_pit ON vibe.fin_income (ts_code, end_date, COALESCE(f_ann_date, ann_date));

CREATE TABLE IF NOT EXISTS vibe.fin_balance (
    obs_id BIGSERIAL PRIMARY KEY,
    ts_code VARCHAR(10) NOT NULL,
    end_date DATE NOT NULL,
    ann_date DATE NOT NULL,
    f_ann_date DATE,
    report_type VARCHAR(8) NOT NULL DEFAULT '1',
    comp_type VARCHAR(4),
    update_flag VARCHAR(2),
    total_assets DOUBLE PRECISION, total_liab DOUBLE PRECISION,
    total_hldr_eqy_exc_min_int DOUBLE PRECISION, money_cap DOUBLE PRECISION,
    inventories DOUBLE PRECISION, accounts_receiv DOUBLE PRECISION,
    total_cur_assets DOUBLE PRECISION, total_cur_liab DOUBLE PRECISION,
    content_hash CHAR(64) NOT NULL, source VARCHAR(16) NOT NULL DEFAULT 'tushare',
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(), raw JSONB NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_fin_balance_vintage
    ON vibe.fin_balance (ts_code, end_date, report_type, COALESCE(f_ann_date, ann_date), content_hash);
CREATE INDEX IF NOT EXISTS idx_fin_balance_pit ON vibe.fin_balance (ts_code, end_date, COALESCE(f_ann_date, ann_date));

CREATE TABLE IF NOT EXISTS vibe.fin_cashflow (
    obs_id BIGSERIAL PRIMARY KEY,
    ts_code VARCHAR(10) NOT NULL,
    end_date DATE NOT NULL,
    ann_date DATE NOT NULL,
    f_ann_date DATE,
    report_type VARCHAR(8) NOT NULL DEFAULT '1',
    comp_type VARCHAR(4),
    update_flag VARCHAR(2),
    net_profit DOUBLE PRECISION, n_cashflow_act DOUBLE PRECISION,
    c_cash_equ_end_period DOUBLE PRECISION, c_pay_acq_const_fiolta DOUBLE PRECISION,
    content_hash CHAR(64) NOT NULL, source VARCHAR(16) NOT NULL DEFAULT 'tushare',
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(), raw JSONB NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_fin_cashflow_vintage
    ON vibe.fin_cashflow (ts_code, end_date, report_type, COALESCE(f_ann_date, ann_date), content_hash);
CREATE INDEX IF NOT EXISTS idx_fin_cashflow_pit ON vibe.fin_cashflow (ts_code, end_date, COALESCE(f_ann_date, ann_date));

CREATE TABLE IF NOT EXISTS vibe.fin_indicator (
    obs_id BIGSERIAL PRIMARY KEY,
    ts_code VARCHAR(10) NOT NULL,
    end_date DATE NOT NULL,
    ann_date DATE NOT NULL,
    f_ann_date DATE,                               -- 保留，但按 _SCHEMAS 默认 point_in_time_column='ann_date'
    report_type VARCHAR(8) NOT NULL DEFAULT '1',
    comp_type VARCHAR(4),
    update_flag VARCHAR(2),
    eps DOUBLE PRECISION, grossprofit_margin DOUBLE PRECISION,
    netprofit_margin DOUBLE PRECISION, roe DOUBLE PRECISION,
    debt_to_assets DOUBLE PRECISION, roe_dt DOUBLE PRECISION,
    profit_dedt DOUBLE PRECISION, bps DOUBLE PRECISION,
    ocfps DOUBLE PRECISION, q_roe DOUBLE PRECISION,
    content_hash CHAR(64) NOT NULL, source VARCHAR(16) NOT NULL DEFAULT 'tushare',
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(), raw JSONB NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_fin_indicator_vintage
    ON vibe.fin_indicator (ts_code, end_date, report_type, COALESCE(ann_date), content_hash);
CREATE INDEX IF NOT EXISTS idx_fin_indicator_pit ON vibe.fin_indicator (ts_code, end_date, ann_date);
COMMENT ON TABLE vibe.fin_indicator IS '财务指标版本表（金额单位元，利润率/负债率为%数值，与Tushare fina_indicator一致）；append-only';

-- ================= 统一全市场只读视图（零复制映射 QS public + 北交所现算并入） =================
-- 契约：ts_code 统一带后缀；trade_date 保留 'YYYYMMDD' 文本供 WHERE 索引下推，另给 trade_date_iso DATE；
-- pre_close 下划线对齐 Vibe 引擎；amount_yuan 统一为元（QS 原 amount 为万元 ×10000）。

CREATE OR REPLACE VIEW vibe.daily_qfq AS
WITH bj_latest_factor AS (
    SELECT DISTINCT ON (ts_code) ts_code, back_adj_factor AS anchor_factor
    FROM vibe.adj_factor
    WHERE ts_code LIKE '%.BJ'
    ORDER BY ts_code, trade_date DESC
)
SELECT CASE WHEN s.stock_code LIKE '6%' THEN s.stock_code || '.SH'
            ELSE s.stock_code || '.SZ' END AS ts_code,
       s.stock_code,   -- 6位裸码：大表过滤务必用此列 + trade_date 下推索引
       s.trade_date,
       to_date(s.trade_date, 'YYYYMMDD') AS trade_date_iso,
       s.open, s.high, s.low, s.close,
       s.preclose AS pre_close,
       s.volume,
       s.amount * 10000.0 AS amount_yuan,
       s.turnover_rate, s.tradestatus, s.is_st,
       'qs_qfq'::text AS qfq_source
FROM public.stock_daily_qfq s
UNION ALL
SELECT r.ts_code,
       left(r.ts_code, 6) AS stock_code,
       to_char(r.trade_date, 'YYYYMMDD') AS trade_date,
       r.trade_date AS trade_date_iso,
       r.open * f.back_adj_factor / lf.anchor_factor,
       r.high * f.back_adj_factor / lf.anchor_factor,
       r.low * f.back_adj_factor / lf.anchor_factor,
       r.close * f.back_adj_factor / lf.anchor_factor,
       r.pre_close * f.back_adj_factor / lf.anchor_factor,
       r.volume,
       r.amount_yuan,
       r.turn,
       r.tradestatus,
       r.is_st,
       'local_factor_qfq'::text AS qfq_source
FROM vibe.daily_raw r
JOIN vibe.sec_master m ON m.ts_code = r.ts_code AND m.exchange = 'BSE'
JOIN vibe.adj_factor f ON f.ts_code = r.ts_code AND f.trade_date = r.trade_date
JOIN bj_latest_factor lf ON lf.ts_code = r.ts_code;
COMMENT ON VIEW vibe.daily_qfq IS '统一全A前复权日线视图：沪深零拷贝映射QS stock_daily_qfq，北交所用daily_raw×adj_factor现算；日期过滤请用trade_date文本列以走索引';

CREATE OR REPLACE VIEW vibe.weekly_qfq AS
SELECT CASE WHEN s.stock_code LIKE '6%' THEN s.stock_code || '.SH'
            ELSE s.stock_code || '.SZ' END AS ts_code,
       s.stock_code,
       s.trade_date,
       to_date(s.trade_date, 'YYYYMMDD') AS trade_date_iso,
       s.open, s.high, s.low, s.close,
       s.preclose AS pre_close,
       s.volume,
       s.amount * 10000.0 AS amount_yuan,
       s.turnover_rate, s.tradestatus, s.is_st
FROM public.stock_weekly_qfq s;

CREATE OR REPLACE VIEW vibe.index_daily AS
SELECT s.index_code, s.trade_date,
       to_date(s.trade_date, 'YYYYMMDD') AS trade_date_iso,
       s.open, s.high, s.low, s.close, s.volume, s.amount,
       s.amplitude, s.change_percent, s.change_amount
FROM public.index_daily s;

-- 注：vibe.trade_calendar 已由视图升级为物理表（见上方 K5 物理表段），供 SQL 统一查询 A/HK/US 三市场日历。

-- K6：60 分钟前复权线统一只读视图（QS 已有 stock_minute60_qfq 零复制；存在才建，保证 QS 未跑 033 时迁移不炸）
-- 查询铁律：必须带原生 stock_code 条件（WHERE stock_code = ANY(...) AND trade_date BETWEEN 'YYYYMMDD' ...）命中 PK！
DO $$
BEGIN
    IF to_regclass('public.stock_minute60_raw') IS NOT NULL
       AND to_regclass('public.stock_daily_qfq') IS NOT NULL THEN
        EXECUTE $ddl$
CREATE OR REPLACE VIEW vibe.minute60_qfq AS
SELECT m.stock_code,  -- 原生 6 位裸码第一列，供 loader 索引下推
       CASE WHEN m.stock_code LIKE '6%' THEN m.stock_code || '.SH'
            WHEN m.stock_code LIKE '4%' OR m.stock_code LIKE '8%' OR m.stock_code LIKE '92%'
              THEN m.stock_code || '.BJ'
            ELSE m.stock_code || '.SZ' END AS ts_code,
       m.trade_date,  -- 原生 'YYYYMMDD' 文本，直接对应 PK
       to_date(m.trade_date, 'YYYYMMDD') AS trade_date_iso,
       m.bar_time,    -- 17 位原串，如 '20260601103000000'
       substring(m.bar_time from 9 for 2) || ':' || substring(m.bar_time from 11 for 2) AS bar_end_hhmm,
       (m.open  * (d.close::double precision / NULLIF(l.close, 0)))::double precision AS open,
       (m.high  * (d.close::double precision / NULLIF(l.close, 0)))::double precision AS high,
       (m.low   * (d.close::double precision / NULLIF(l.close, 0)))::double precision AS low,
       (m.close * (d.close::double precision / NULLIF(l.close, 0)))::double precision AS close,
       m.volume,      -- 原始股数，不随价格缩放
       m.amount * 10000.0 AS amount_yuan,  -- 万元 → 元
       (d.close::double precision / NULLIF(l.close, 0)) AS scale_factor,
       'daily_anchor_qfq'::text AS price_basis
FROM public.stock_minute60_raw m
JOIN public.stock_daily_qfq d
  ON d.stock_code = m.stock_code AND d.trade_date = m.trade_date
JOIN public.stock_minute60_raw l
  ON l.stock_code = m.stock_code AND l.trade_date = m.trade_date
 AND l.bar_time = m.trade_date || '150000000'
WHERE m.close > 0 AND l.close > 0;
$ddl$;
        EXECUTE 'GRANT SELECT ON vibe.minute60_qfq TO vibe_qstock_ro';
    END IF;
END $$;

-- ================= K8 / 5c 申万行业 PIT 成分与目录（源：Tushare index_member_all / index_classify） =================
CREATE TABLE IF NOT EXISTS vibe.sw_industry_member (
    ts_code     VARCHAR(10) NOT NULL,            -- '600519.SH' / '920001.BJ' 直接对齐 Vibe
    in_date     DATE NOT NULL,                    -- 纳入日期（含）
    out_date    DATE,                             -- 剔除日期（不含，半开区间右端；NULL 表示当前有效）
    l1_code     VARCHAR(12) NOT NULL,             -- '801010.SI'
    l1_name     VARCHAR(32) NOT NULL,
    l2_code     VARCHAR(12) NOT NULL,
    l2_name     VARCHAR(32) NOT NULL,
    l3_code     VARCHAR(12) NOT NULL,
    l3_name     VARCHAR(32) NOT NULL,
    name        VARCHAR(32),                      -- 成分股简称（上游快照）
    is_new      CHAR(1) NOT NULL CHECK (is_new IN ('Y', 'N')),
    source      VARCHAR(16) NOT NULL DEFAULT 'tushare',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (ts_code, in_date),               -- 实测全量 8,094 行零重复
    CONSTRAINT chk_sw_member_out CHECK (out_date IS NULL OR out_date >= in_date)
);
CREATE INDEX IF NOT EXISTS idx_sw_member_l1_pit ON vibe.sw_industry_member (l1_code, in_date, out_date);
CREATE INDEX IF NOT EXISTS idx_sw_member_pit_window ON vibe.sw_industry_member (in_date, out_date);
COMMENT ON TABLE vibe.sw_industry_member IS '申万SW2021行业PIT成分区间[Tushare index_member_all]：Y/N合并整表事务快照替换；规则in_date<=d<out_date';

CREATE TABLE IF NOT EXISTS vibe.sw_industry_dict (
    src           VARCHAR(16) NOT NULL DEFAULT 'SW2021',
    level         VARCHAR(4)  NOT NULL CHECK (level IN ('L1', 'L2', 'L3')),
    index_code    VARCHAR(12) NOT NULL,            -- '801010.SI'
    industry_name VARCHAR(32) NOT NULL,
    industry_code VARCHAR(12) NOT NULL,            -- 申万官方分类编码 '110000'
    is_pub        CHAR(1),
    parent_code   VARCHAR(12),                    -- 父级 index_code（L1 为 '0'）
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (src, level, index_code)
);
COMMENT ON TABLE vibe.sw_industry_dict IS '申万SW2021行业目录字典[Tushare index_classify]：L1/L2/L3三级共511个行业';

CREATE OR REPLACE VIEW vibe.sw_industry_class AS
SELECT m.ts_code,
       substring(m.ts_code from 1 for 6) AS stock_code,
       m.l3_code,
       m.l3_name,
       m.l1_code,
       m.l1_name,
       m.l2_code,
       m.l2_name,
       m.in_date,
       m.out_date,
       substring(m.l3_code from 1 for 6) AS board_code,   -- 兼容旧视图列名：L3 裸码
       m.in_date AS effective_date                         -- 兼容旧视图列名：即纳入日期
FROM vibe.sw_industry_member m;

CREATE OR REPLACE VIEW vibe.sw_industry_meta AS
SELECT d.index_code,
       d.industry_name AS name,
       CASE d.level WHEN 'L1' THEN 1 WHEN 'L2' THEN 2 ELSE 3 END AS level_num,
       d.level,
       d.industry_code,
       d.parent_code,
       d.src
FROM vibe.sw_industry_dict d;

GRANT SELECT, INSERT, UPDATE, DELETE ON vibe.sw_industry_member, vibe.sw_industry_dict TO vibe_ingest;

CREATE OR REPLACE VIEW vibe.stock_master AS
SELECT m.ts_code,
       -- 标准 6 位数字裸码（与 QS stock_code 一致）；非标准特殊码如 'T600018' 输出 NULL，天然被回测池排除
       CASE WHEN m.symbol ~ '^[0-9]{6}$' THEN m.symbol END AS stock_code,
       m.symbol, m.name, m.area, m.industry, m.cnspell, m.market, m.list_date,
       m.act_name, m.act_ent_type, m.fullname, m.enname, m.exchange, m.curr_type,
       m.list_status, m.delist_date, m.is_hs, m.source, m.updated_at,
       ql.stock_name AS qs_stock_name,
       (ql.stock_code IS NOT NULL) AS in_qs_stock_list
FROM vibe.sec_master m
LEFT JOIN public.stock_list ql ON ql.stock_code = m.symbol;

CREATE OR REPLACE VIEW vibe.qs_collection_log AS
SELECT c.trade_date, c.section, c.status, c.source, c.rows, c.error_kind, c.started_at, c.finished_at
FROM public.collection_log c;

-- ================= 最小权限 GRANT（写角色对财务表只有 SELECT, INSERT！） =================
GRANT SELECT, INSERT ON vibe.fin_income, vibe.fin_balance, vibe.fin_cashflow, vibe.fin_indicator TO vibe_ingest;
GRANT USAGE, SELECT ON SEQUENCE vibe.fin_income_obs_id_seq, vibe.fin_balance_obs_id_seq,
             vibe.fin_cashflow_obs_id_seq, vibe.fin_indicator_obs_id_seq,
             vibe.corp_action_obs_obs_id_seq TO vibe_ingest;

GRANT SELECT, INSERT ON vibe.corp_action_obs TO vibe_ingest;
-- adj_factor/daily_raw/stock_valuation_daily 允许同键增量 upsert；但财务版本表绝不给 UPDATE
GRANT SELECT, INSERT, UPDATE ON vibe.adj_factor, vibe.daily_raw, vibe.stock_valuation_daily TO vibe_ingest;
GRANT SELECT, INSERT, UPDATE ON vibe.sec_master, vibe.sec_name_history, vibe.index_member_pit, vibe.trade_calendar TO vibe_ingest;
GRANT SELECT, INSERT, UPDATE ON vibe.sync_state TO vibe_ingest;
GRANT SELECT, INSERT, UPDATE ON vibe.sync_run TO vibe_ingest;
GRANT SELECT ON vibe.corp_action_ex_day, vibe.schema_migrations TO vibe_ingest;

-- 同步角色也可读全部 vibe 表用于对账与校验（含财务表）
GRANT SELECT ON ALL TABLES IN SCHEMA vibe TO vibe_ingest;
-- 只读角色统一只读全部 vibe 业务表/视图（schema_migrations/sync_run 亦只读可读水位）
GRANT SELECT ON ALL TABLES IN SCHEMA vibe TO vibe_qstock_ro;

-- ================= K7 / 5b 宽基指数日频估值（Tushare index_dailybasic，doc_id=327） =================
-- 注意单位：total_mv/float_mv 为「元」、total_share/float_share/free_share 为「股」（与个股 daily_basic 万元/万股差 10000 倍）
CREATE TABLE IF NOT EXISTS vibe.index_valuation_daily (
    ts_code          VARCHAR(16) NOT NULL,        -- 如 '000300.SH'；亦含 4 个 '.CSI' 尾缀代码，勿限定后缀
    trade_date       DATE NOT NULL,
    pe               DOUBLE PRECISION,            -- 静态市盈率（倍）
    pe_ttm           DOUBLE PRECISION,            -- 滚动市盈率（倍）
    pb               DOUBLE PRECISION,            -- 市净率（倍）
    total_mv         DOUBLE PRECISION,            -- 总市值【元】
    float_mv         DOUBLE PRECISION,            -- 流通市值【元】
    total_mv_wanyuan DOUBLE PRECISION GENERATED ALWAYS AS (total_mv / 10000.0) STORED,   -- 总市值【万元】对齐 daily_basic
    float_mv_wanyuan DOUBLE PRECISION GENERATED ALWAYS AS (float_mv / 10000.0) STORED,   -- 流通市值【万元】对齐 daily_basic
    total_share      DOUBLE PRECISION,            -- 总股本【股】
    float_share      DOUBLE PRECISION,            -- 流通股本【股】
    free_share       DOUBLE PRECISION,            -- 自由流通股本【股】
    turnover_rate    DOUBLE PRECISION,            -- 换手率【%】
    turnover_rate_f  DOUBLE PRECISION,            -- 自由流通换手率【%】
    source           VARCHAR(16) NOT NULL DEFAULT 'tushare',
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (trade_date, ts_code)
);
CREATE INDEX IF NOT EXISTS idx_index_val_code_date ON vibe.index_valuation_daily (ts_code, trade_date);
COMMENT ON TABLE vibe.index_valuation_daily IS '宽基/大盘指数日频估值(37个)：Tushare index_dailybasic；原市值列单位元、股本列单位股，*_wanyuan列为万元生成列';
GRANT SELECT, INSERT, UPDATE ON vibe.index_valuation_daily TO vibe_ingest;

-- ================= K7 / 5b 申万板块估值只读视图（零复制直读 QS sw_board_valuation） =================
CREATE OR REPLACE VIEW vibe.sw_board_valuation AS
SELECT s.trade_date,
       make_date(substring(s.trade_date from 1 for 4)::int, substring(s.trade_date from 5 for 2)::int, substring(s.trade_date from 7 for 2)::int) AS trade_date_iso,
       s.board_code,
       (s.board_code || '.SI') AS ts_code,
       s.board_name,
       s.level,
       s.close_index,
       s.turnover_rate,
       s.pe_ratio,
       s.pb_ratio,
       s.dividend_yield,
       s.float_cap,          -- 单位：万元（QS 落库时已从亿元×10000）
       s.created_at
FROM public.sw_board_valuation s;
COMMENT ON VIEW vibe.sw_board_valuation IS '申万L1/L2指数估值只读视图：直读public.sw_board_valuation零复制；含股息率dividend_yield；用board_code查询走索引';
GRANT SELECT ON vibe.sw_board_valuation TO vibe_qstock_ro;

COMMIT;

GRANT SELECT, INSERT, UPDATE, DELETE ON vibe.fin_report_disclosure TO vibe_ingest;
GRANT SELECT ON vibe.fin_report_disclosure TO vibe_qstock_ro;

```

> **DDL 细节自检说明**：
> - `vibe_ingest` 虽在最后 `GRANT SELECT ON ALL TABLES`（含版本表 SELECT），但前面的 `GRANT SELECT, INSERT ON vibe.fin_*` **没有授 UPDATE/DELETE**，而 PostgreSQL 后加的宽权限若包含写权限会叠加——这里 `ALL TABLES` 那行只写了 `GRANT SELECT`（只读），所以叠加后财务表依然**只有 SELECT + INSERT，没有 UPDATE/DELETE**。为避免后续维护者误改，正式落地时建议把最后一行 `GRANT SELECT ON ALL TABLES` 显式写成只授 `SELECT` 的非财务表清单，或用 SQL 审查测试断言 `has_table_privilege('vibe_ingest', 'vibe.fin_income', 'UPDATE') == false`（§12.6 第 1 条已包含此断言）。
> - `corp_action_obs` 上 `GRANT SELECT, INSERT ON vibe.corp_action_obs` 正确（append-only 观察表连 UPDATE 也不需要）；序列权限已单独 `GRANT USAGE, SELECT ON SEQUENCE`（BIGSERIAL 插入必须有序列 USAGE 权限，新手写 GRANT 最常漏这一点导致同步报 `permission denied for sequence`）。
> - 迁移执行器建表后需保证表属主是 `vibe_owner`（用 `SET ROLE vibe_owner` 连接执行迁移，或超户执行后显式 `ALTER TABLE ... OWNER TO vibe_owner`），否则 `ALTER DEFAULT PRIVILEGES FOR ROLE vibe_owner` 不会对由其他角色创建的表生效。

---

> **§13 DDL 真库演练记录（2026-12-30 已在本地 Postgres 18.7 验证）**：
> 在一次性临时数据库 `vibe_ddl_verify_tmp`（带同名 `public` 桩表，不在 `qstock_prod` 执行任何 DDL）中实测：① 角色 bootstrap（b0）与 `SET ROLE vibe_owner` 迁移 SQL（b1）**连续执行 2 次全部成功（幂等）**；② 共生成 **14 张表 + 1 个视图**（含 `schema_migrations`）；③ `vibe_ingest` 连接后可通过默认 `search_path=vibe` 直接 INSERT `corp_action_obs` 并 `SET ROLE vibe_owner`；④ `corp_action_ex_day` 正确只返回 `div_proc='实施'` 行（同股同日 `预案` 行被屏蔽）；⑤ `vibe_qstock_ro` 即使会话执行 `SET default_transaction_read_only=off` 后能对全部 15 个对象 SELECT，但 INSERT/UPDATE/DELETE/CREATE/DROP 全部被权限拒绝（证明真边界是 ACL 而非 GUC）；⑥ 三个角色全部 `super=false / createrole=false / createdb=false`。测试结束后临时库、临时角色、`postgres` 库临时 schema 已全部清理（残留计数均为 0）。本次演练中顺手修正了 b0 角色创建非幂等问题与 b1 注释里的 `NOLOGIN` 执行方式说明。

*文档结束。研究阶段全程只读，未修改 QS 仓库任何文件，未对 `qstock_prod` 执行任何写入或 DDL（含 §12–§13 新增的 PG 补表设计）。Vibe 侧仅维护本研究文档（首次提交于 commit `15737123`，缺口域拆解补充于 `cea01452`，Tushare 2000 积分实测、本地 #413 缓存复用、统一划分 `schema vibe` 与证券主数据适配 `stock_basic` doc_id=25 更新见后续提交）。*

> **2026-12-30 二次定稿临时库重测记录（PG 18，未触碰 `qstock_prod`）**：按用户拍板加入 8 个统一只读视图并调整 `public` 授权后，在临时库（`public` 按真实表列类型建桩）完整执行 b0 + b1（连跑两次验证幂等）通过：
> - 规模：**14 张物理表 + 9 张视图**；`b1` 重复执行无报错（幂等）。
> - 统一视图权限解耦验证：显式 `REVOKE SELECT ON public.stock_daily_qfq, public.sw_industry_class FROM vibe_qstock_ro` 后，非超户 `vibe_qstock_ro`（`default_transaction_read_only=on`）依然能正常 SELECT 全部 9 张视图——证明消费方只需 `vibe.*` 权限即可读统一视图，无需直接授 QS `public` 权限（视图以属主 `vibe_owner` 权限读底层 `public`）。强关 GUC 后写 `sec_master` 仍被 ACL `permission denied` 拒绝。
> - 北交所与沪深合并正确性：`daily_qfq` 视图同时返回 QS 沪深 qfq（`preclose→pre_close`、`amount(万元)→amount_yuan=amount×10000`、`qfq_source='qs_qfq'`）与本地现算北交所 qfq（`daily_raw.close×factor/最新factor` 精确验证，`qfq_source='local_factor_qfq'`）。
> - **EXPLAIN 抓到并修复的真坑**：视图直接 `WHERE ts_code='600519.SH'` 因 `ts_code` 为 `CASE` 表达式列无法下推，底层 `stock_daily_qfq` 走 `Seq Scan`；改用视图同时暴露的原生 `stock_code` 裸码列 `WHERE stock_code = ANY(ARRAY['600519']) AND trade_date >= '20240101'` 后，`EXPLAIN` 确认 QS 分支走 **`Index Scan` + `Index Cond: (stock_code = ANY (...) AND trade_date >= ...)`**。已把该铁律写入 §12.2 契约。
> - `vibe_ingest`：默认 `search_path=vibe, pg_catalog`；对 `fin_income` 只能 INSERT、UPDATE 被 ACL 拒绝；`SET ROLE vibe_owner` 迁移权限正常。演练后临时库与三个临时角色全部清理（`pg_roles` 残留计数 0），`qstock_prod` 零改动。

> **2026-12-30 三次临时库演练记录（PG 18，`sec_master` 适配 `stock_basic` doc_id=25 后，未触碰 `qstock_prod`）**：在全新临时库按 `public` 桩表完整执行 b0 + b1（连跑两次幂等通过），实测：
> - `sec_master` 17 个 Tushare 原字段 + 2 审计列建表成功；同时写入 `'L'`（贵州茅台、北交所 `'920001.BJ'`）、`'D'`（`T600018.SH` 其 `market=NULL`）、`'UN'`（未上市股 `list_date=NULL`）全部正常，证明 `list_status VARCHAR(4)`、`market` 可 NULL、`list_date` 可 NULL 的必要性。
> - `vibe.stock_master` 视图：`600519.SH`/`920001.BJ` 输出 6 位 `stock_code`，`T600018.SH` 输出 `stock_code=NULL`；标准码 3 个，再叠加 `list_date <= d` 条件后精确剩 2 个（自动排除 `UN` 股）。
> - `vibe_ingest` 以新列写入与 `SET ROLE vibe_owner` 迁移正常，`vibe_qstock_ro` 写 `sec_master` 仍被 ACL 拒绝，`EXPLAIN` 确认 `daily_qfq` QS 分支仍走联合索引扫描。演练后临时库与三个角色全部清理（残留为 0）。

> **2026-12-30 四次临时库演练记录（PG 18，`vibe.trade_calendar` 升级为物理表后，未触碰 `qstock_prod`）**：在全新临时库完整执行 b0 + b1（连跑两次幂等通过）并用 Tushare 真实拉取的缓存日历数据验证：
> - 规模变为 **15 张物理表 + 8 张视图**（`pg_class` 实测 `r=15, v=8`）；`trade_calendar` 已从视图清单移除（早期两次记录中的「9 张视图 / trade_calendar 视图」为历史版本记录，保留备查）。
> - 以 `vibe_ingest` 角色用 `ON CONFLICT (cal_date) DO UPDATE` 灌入 1990-01-01..2027-12-31 真实数据共 **13,879 行**；SQL 按年分组校验每一年行数均严格等于当年自然日数（365/366），不达标年份数为 **0**；`CHECK (is_open_* IN (0,1))` 对非法值 `2` 正确拒绝。
> - 抽查跨市场特殊日正确：`2023-09-01`（港股台风停市，A=1/HK=0/US=1）、`2024-02-09`（除夕港股半日市，A=0/HK=1/US=1）、`2024-07-03`（美股半日市，A=1/HK=1/US=1）、`2024-07-04`（美国国庆，A=1/HK=1/US=0）、`2024-12-25`（圣诞节港股美股休市，A=1/HK=0/US=0）；2027 年 A 股开市日 **243** 天。
> - `vibe_qstock_ro` 可正常读取 `vibe.trade_calendar` 及三市场交叉查询（如 A/HK 同时开市天数）；演练结束后临时库与三个临时角色全部清理（残留均为 0）。

---

## 附：60 分钟线（K6）DDL 与时间映射真库演练记录（非 `qstock_prod`，临时库演练后已彻底清理）

- 在临时库分两个场景真跑 §13 的 `b0` 与 `b1`（连续跑两遍验证幂等）：
  1. **底表不存在场景**：临时库无 `public.stock_minute60_qfq` 时，`b0` 与 `b1` 均干净成功，`to_regclass('vibe.minute60_qfq')` 正确为 NULL 不建视图，迁移不报错。
  2. **底表存在场景（直接执行 QS 仓库真实 `033_minute_weekly_qfq_tables.sql` + `034_minute60_qfq_upstream_origin.sql`）**：底表 21 列全部对齐，`vibe.minute60_qfq` 视图正常创建；插入 1 个完整 4 bar 日（10:30/11:30/14:00/15:00）和 1 个残缺 2 bar 日（仅 10:30/11:30），K6.3 分组判定 SQL 精确区分 `count=4, times='103000,113000,140000,150000'` 与 `count=2`；`amount_yuan = amount*10000` 换算正确；`EXPLAIN` 确认走索引扫描（非 Seq Scan）。
  3. **权限验证**：撤掉 `vibe_qstock_ro` 对 `public.stock_minute60_qfq` 的直读权限后，仍能正常通过 `vibe.minute60_qfq` 视图读取；`vibe_qstock_ro` 尝试向视图 `INSERT` 被 `InsufficientPrivilege` 拒绝。
  4. **`label_intraday_bars` 映射验证**：`10:30/11:30/14:00/15:00`（bar_end）经显式 `.as_unit('ns')` 输入后精确转换为 `Asia/Shanghai` 时区的 `09:30 / 10:30 / 13:00 / 14:00`（bar_open），并验证发现未指定 `.as_unit('ns')` 时 `us` 精度索引被当成纳秒变成 1970 年的真实坑（已写入 K6.5 代码护栏）。
  5. 演练结束后临时库、`vibe_k6*` 临时角色残留均为 **0**；`qstock_prod` 与 QS 仓库源码零改动。

---

### §13 DDL 演练补充记录（2026-12-30 第 5a 问，临时库，未触碰 `qstock_prod`）

- 在两个隔离临时库（分别带完整列与空表桩的 `public.income_statement`，外加 `balance_sheet`/`cash_flow_statement` 表桩）跑 `b0` + `b1`（`b1` 连跑两遍验证幂等）均通过，临时库与临时角色清理后残留计数为 **0**。
- 本次演练抓到并修复了一个真实 PG 语法限制：`to_date(text,'YYYYMMDD')` 和 `text::date`（`date_in`）在 PG 中 `provolatile='s'`（STABLE，依赖 `DateStyle` GUC），**不能用于 `GENERATED ALWAYS ... STORED` 生成列**（报 `generation expression is not immutable`）；已改用 IMMUTABLE 函数 `make_date(...)` 生成 `end_date`。
- 首轮验证通过项（当时含过渡视图，用户拍板选 A 后已删除过渡视图 DDL）：`fin_report_disclosure` 幂等 upsert 与生成 `end_date` 正确；`ts_code` 直通列谓词在 `EXPLAIN` 中走索引扫描；只读角色 ACL 拒绝写入。

### §13 DDL 演练补充记录（选 A 定稿后，临时库）

- 删除 `vibe.qs_fin_income_quasi` 过渡桥视图后重新跑 `b0` + `b1`（两遍幂等）：迁移通过，`fin_report_disclosure` 表正常创建并保留（供 K2 自身预筛/对拍），`to_regclass('vibe.qs_fin_income_quasi') IS NULL` 确认过渡视图不再创建；临时库与临时角色清理后 0 残留。

#### 5b 估值 K7 DDL 临时库演练记录（2026-12-30，非 `qstock_prod`）

- 新增 `public.sw_board_valuation` 与真实列结构的 STUB 表并灌入 QS 真实样本行（`801010` 农林牧渔 `pe_ratio=86.57, pb_ratio=2.42, dividend_yield=1.1`），更新后的 `b0` + `b1`（两遍幂等）全部通过。
- 核对 `public.sw_board_valuation` 现有索引（只读查 `pg_indexes`）：已有 `(trade_date, board_code)` 唯一索引、`(trade_date)` 索引和 **`(board_code)` 单列索引 `idx_sw_board_valuation_code`** → 视图用裸码 `WHERE board_code='801010'` 过滤有现成索引可用，无需 QS 加索引。
- `vibe.index_valuation_daily` 插入实测 Tushare `000001.SH` 2025-06-30 行（`total_mv=66,481,760,457,704` 元），生成列 `total_mv_wanyuan` 正确算出 `6,648,176,045.7704` 万元；`WHERE ts_code=... AND trade_date >= ...` 关闭 Seq Scan 下走索引；`vibe_ingest` 可 INSERT/UPDATE，`vibe_qstock_ro` 写入被 ACL 拒绝。
- 撤掉只读角色对 `public.sw_board_valuation` 底表的直接 SELECT 权限后，通过 `vibe.sw_board_valuation` 视图仍正常读出（`ts_code='801010.SI'`、`trade_date_iso` 正确）；临时数据库与角色清理后残留为 0。

#### 5c 行业分类 K8 DDL 临时库演练记录（2026-12-30，非 `qstock_prod`）

- 更新后的 `b0` + `b1` 在临时库连跑两遍（幂等）通过，**临时库里故意不创建 `public.sw_industry_class` 与 `public.sw_industry_meta` 表**，验证新视图对 QS 旧行业表实现 100% 零依赖（b0 中也已移除对这两张表的 SELECT 授权）。
- 模拟 `vibe_ingest` 单事务快照替换（`DELETE` + `INSERT`）：写入沪深 `'000001.SZ'`（银行）与北交所 `'920001.BJ'`（电子/面板）样本，关闭 Seq Scan 下 `WHERE ts_code=...` 走索引；只读角色 `vibe_qstock_ro` 通过视图 `vibe.sw_industry_class` 读出 `('920001.BJ', '920001', '850831', '电子')`，通过 `vibe.sw_industry_meta` 读出层级名映射；只读角色尝试 `DELETE` 被 ACL 拒绝。演练后临时库与角色清理残留为 0。

#### K6 在真实恢复的 `qstock_prod-main` 上的核验与临时克隆库演练记录（2026-12-31 上午）

1. **本地 `qstock_prod` 先备份**：备份文件 `~/Documents/workspace/project_q_stock/DBbackup/qstock_prod-local-backup-20261231-091909.dump`（717MB，sha256 `8b6bb85bfa11358470bf95b002e1000a9bcfe5df49c2e511e7046f6ad03a6858`），原库保持未动。
2. **恢复为新库 `"qstock_prod-main"`**：按用户要求还原到本机新库（库名带连字符，SQL 里写 `"qstock_prod-main"`，DSN `postgresql://localhost:5432/qstock_prod-main`），PG 18.7 与远端一致，恢复耗时约 87 秒，`--no-owner --no-privileges` 完成，manifest 40 张表行数逐一核对 **0 差异**，随后对该新库执行了 `ANALYZE` 保证执行计划统计信息准确。
3. **真库实测驱动 K6 关键修订**：对拍 5M 行分钟数据后发现 `stock_minute60_qfq` 有 772 个（票、日）15:00 收盘与日线 qfq 偏差 >50bp（237 个 >5%，源于上游分钟 qfq 因子滞后）以及 894 根 OHLC<=0 的停牌占位零价 bar；而 `stock_minute60_raw` 0 行 NULL/逻辑异常。因此视图改为 **`stock_minute60_raw` × `scale_d`**。在临时克隆库（从 `qstock_prod-main` 克隆，演练后立即删除，0 残留）里跑 `b1` 两遍幂等通过，视图对 `301158` 2026-06-01 输出 `10:30/11:30/14:00/15:00` 收盘价 `16.73 / 16.62 / 16.50 / 16.47`（与日线 qfq 收盘 `16.47` 精确一致），单票全年查询执行 4.86ms 全走 PK 索引，`000656` 停牌零价日正确返回 0 行。

#### 本机开发库 `qstock_prod` 升级合并记录（2026-12-31 09:50，用户指定后续开发统一用 `qstock_prod`）

- **正式开发库确定**：后续开发 `QSTOCK_PG_DSN` 统一使用本机 **`postgresql://localhost:5432/qstock_prod`**。远端恢复库 `qstock_prod-main` 仅作对照保留。
- **合并方式与安全保障**：合并前已对旧 `qstock_prod` 完成全量备份（`qstock_prod-local-backup-20261231-091909.dump`，SHA256 校验通过）。先用 `pg_dump -s` 把 `qstock_prod-main` 新增的 4 张表（`consensus_forecast`、`index_minute60`、`overseas_daily`、`stock_fund_flow`）原样建到 `qstock_prod`，再对齐唯一差异 CHECK 约束（`stock_minute60_qfq_value_origin` 补 `'upstream_qfq'`，对应 QS 迁移 `034`），然后通过临时 `postgres_fdw`（合并完成后已删除扩展/server/外部表，0 残留）逐表事务合并。
- **逐表合并规则（无本地数据丢失）**：本地自然主键键集原本就是 main 的子集（`local_only=0`），自然主键表用 `ON CONFLICT (主键) DO UPDATE`（含 `IS DISTINCT FROM` 跳过不变行）写入 main 最新行（保证日线 qfq 历史重锚一致，**混锚风险消除**）；带业务 UNIQUE 约束的 `id` 代理键表按业务键 upsert（保留本地已有 `id`、新增行取本地序列新 `id`）；`collection_log` 仅追加 `id > 原本地最大 id` 的新日志；`lhb_stock_detail` 通过 `lhb_basic` 业务键重映射 `lhb_basic_id` 后插入，**外键完整性 0 悬空**；全部 24+ 序列 `setval` 至 `max(id)`。
- **合并后核验**：① `tables`/`columns`/`constraints`/`indexes` 四项 schema 签名与 `qstock_prod-main` **100% 完全一致（45 张 public 表）**；② **43/45 表行数与 `qstock_prod-main` 完全相等**，仅 `auction_opportunity`（本地多保留 537 条本地独有键）与 `sw_board_valuation`（本地多保留 162 条本地独有键）行数比 main 多，无任何本地行丢失；③ 核心表已同步到位：`stock_daily_qfq` **13,178,761** 行至 `20261230`、`stock_minute60_raw`/`stock_minute60_qfq` **各 5,001,696 行**、`index_minute60` 8,352 行、`stock_daily_raw` 94,032 行；④ `ANALYZE` 已跑，查询走索引。

## 14. 已发布的跨仓 Spec 与实施票索引（2026-12-31）

- **QS 侧（先开发这个仓库）**：Spec [#498](https://github.com/daanZao/q_stock_skills/issues/498)（外部只读角色与读契约）→ 子票 Q1 [#500](https://github.com/daanZao/q_stock_skills/issues/500)（无阻塞）；Spec [#499](https://github.com/daanZao/q_stock_skills/issues/499)（申万估值区间回补）→ 子票 Q2 [#501](https://github.com/daanZao/q_stock_skills/issues/501)（无阻塞）→ Q3 [#502](https://github.com/daanZao/q_stock_skills/issues/502)（blocked-by Q2，回补执行票）。
- **Vibe 侧（QS 完成后回来开发）**：
  - Spec [#3](https://github.com/daanZao/Vibe-Trading/issues/3)：V4 [#9](https://github.com/daanZao/Vibe-Trading/issues/9)（日线 loader，无阻塞）→ V5 [#10](https://github.com/daanZao/Vibe-Trading/issues/10)（60m loader）。
  - Spec [#4](https://github.com/daanZao/Vibe-Trading/issues/4)：V1 [#6](https://github.com/daanZao/Vibe-Trading/issues/6)（迁移与同步基座，无阻塞）→ V2 [#7](https://github.com/daanZao/Vibe-Trading/issues/7)（日历）、V3 [#8](https://github.com/daanZao/Vibe-Trading/issues/8)（主数据+ST）、V7 [#12](https://github.com/daanZao/Vibe-Trading/issues/12)（估值）、V8 [#13](https://github.com/daanZao/Vibe-Trading/issues/13)（行业 PIT）、V9（属 Spec #5 见下）；V6 [#11](https://github.com/daanZao/Vibe-Trading/issues/11)（blocked-by V1+V3，raw/因子/公司行为）。
  - Spec [#5](https://github.com/daanZao/Vibe-Trading/issues/5)：V9 [#14](https://github.com/daanZao/Vibe-Trading/issues/14)（blocked-by V1）→ V10 [#15](https://github.com/daanZao/Vibe-Trading/issues/15) → V11 [#16](https://github.com/daanZao/Vibe-Trading/issues/16)（全量财务回填执行，blocked-by V9+V10）。
