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
| 2. 交易日历 | 历史已发生交易日可推导（`index_daily` 000001，8,781 行 0 周末行），无未来日历表（`ipo_calendar` 0 行） | 本地 `exchange_calendars` XSHG 做法定/未来日历 + PG `index_daily('000001')` 做历史对账与水位 | `calendars.json` 加 `a_share: XSHG` + loader/新鲜度 helper | 启用 |
| 3. 行情（日线 qfq） | 可满足（13,152,637 行、5,227 只沪深股，20120104–20261223；乘性前复权；有窗口质量门禁条件） | 直连只读 PG 原生 loader（`qstock_loader.py`），不缓存镜像 | `backtest`、`get_market_data`、HTTP `/data/bars`（可选小缓存走 `history_data`） | 显式 `source='qstock'` 启用；不进 `auto` 链 |
| 4. 公司行为 | **不具备**（`stock_qfq_event` 仅 81 个重锚乘子、无分红金额/送转比/pay_date，且仅覆盖 20261207 后；raw 仅 13 个交易日） | **不接 qstock_prod**，保留 Vibe 现有 Yahoo/config/Tushare 公司行为与复权链 | 不改 `paper/corporate.py`；`backtest` 用 qfq 序列隐式吸收除权跳空且禁止重复计股息 | 保持现状 |
| 5a. 财务三表（含 PIT） | **严格 PIT 不具备**（无 `f_ann_date`、`report_date_ms` 失真、`ON CONFLICT DO UPDATE` 销毁重述前值）；部分字段可作非 PIT 快照展示 | 回测 `enrich` **不接**（保留 Tushare）；LLM `get_financial_statements` 可接本地快照展示 | 新增 `_fetch_qstock_statement`（仿 `_fetch_cvm_statement` 本地优先、失败回退 Eastmoney） | 回测保持 Tushare；LLM 工具本地优先 + 显式非 PIT 标签 |
| 5b. 估值 | **历史日频个股估值不具备**（`market_snapshot` 仅 4 个交易日截面且无 ps/dv，禁止回补；`sw_board_valuation` 为板块级） | **不接**，保留 `valuation_loader.py` Tushare `daily_basic` + BaoStock 回退 | 不改 `load_valuation_panel` 默认路径；禁止对 4 天截面 ffill | 保持现状 |
| 5c. 申万行业分类（含 PIT） | 可接 as-of 近似（`sw_industry_class` 12,929 行含 L3 生效日期史，无 `out_date`；多版本名称混合） | 可选 `provider='qstock'` 区间映射（next `effective_date` 为隐含右开边界） | `industry_loader`（新增 `provider` 参数，避免与 `src='SW2021'` 混淆）+ `attach_cn_sector` 显式回退 | 默认 `'tushare'`，opt-in |

### 为什么不选另外两条路线（用数据说话）

- **不选方案 B（自建版本化 SQLite 全量镜像，`br_data` 式）**：
  - 成本与体量：初装 DB 外推约 **4.0–4.5 GiB**、规划磁盘 ≥8 GiB、一期+二期估算 **15–18 人日**；源行情表 PG 整表 `pg_total_relation_size` 约 3.02 GiB（1,315 万行）。
  - 独有的两个收益（离线可读、按 `run_id` pin 逐字节复现）当前并不迫切：本机 `qstock_prod` 本身就是一台**采集停滞的本地库**（无 launchd 任务、`collection_log` 停在 2026-12-24 10:53、行情停在 `20261223`），镜像它只会复制停滞快照。
  - 合规与状态机风险：用 upsert-only 永久累积 `stock_daily_raw`（源刻意冻结在 20261207 起、ADR 0021 规定为内部事实）和 `market_snapshot`（`realtime_section_no_backfill`）突破了 QS 源侧保留策略，需上游许可确认；3 份评审发现双时态分批提交、`sync_stock_state` 未版本化、`14 日 overlap` 漏检 >14 天前 `replace_daily_qfq_rows` 改写等工程缺陷。仅当未来业务明确提出「离线/跨日固定快照审计回测」刚需时另立 research 票评估。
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

- **实测事实**：`market_snapshot` 22,331 行，仅 **4 个交易日**（`20261211/20261217/20261218/20261221`，12/11 后跳过 12/14–16），每日约 5,583 行；`pe_ratio` 在 tencent 源下是 **pe_ttm** 口径（`tencent_adapter.py:19,655`），约 **30.9%** 行 `pe_ratio<0`（亏损股负市盈率），`pb_ratio` 出现口径异常跳变（600519 在 20261217→18 价格仅 +0.29% 而 PB 从 6.97 跳到 7.92，+13.6%）；`market_cap/float_cap` 单位万元；无 `ps_ttm`、`dv_ttm`、静态 `pe`。字典规定 `realtime_section_no_backfill` 拒绝历史回补（`dictionary.md:203`）。`sw_board_valuation` 是 **板块级**（L1/L2 共 162 个板块 × 4 天），不是个股估值。
- **Vibe 接口**：`valuation_loader.py:38` `VALUATION_FIELDS=('pe','pe_ttm','pb','ps_ttm','dv_ttm')`，`load_valuation_panel`（`:219-321`）在线调 Tushare `daily_basic` + BaoStock 回退，对齐 index **不 ffill**。
- **决策**：
  - **不改 `valuation_loader.py` 默认路径**，不接 `val:*` 回测面板；保留 Tushare/BaoStock。
  - **严禁**把 4 天截面 ffill/bfill 成历史日频估值（严重未来函数）。也不在本票里额外发明截面展示接口（避免范围蔓延）；未来若用户要「最新截面 PE/PB 旁证」，另开小工具需求。

---

### 6.7 域 5c：申万行业分类（Industry Classification，含 PIT）——**可选 `provider='qstock'` 区间映射，默认 Tushare**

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

*文档结束。研究阶段全程只读，未修改 QS 仓库任何文件，未对 `qstock_prod` 执行任何写入/DDL，Vibe 侧仅新增本文件，未 git commit。*
