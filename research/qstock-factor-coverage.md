# qstock_prod 对因子研究字段的覆盖度与数据质量（Issue #21 调研报告）

- 所属地图：[Map：在 Vibe-Trading 因子研究中使用 qstock 数据](https://github.com/daanZao/Vibe-Trading/issues/19)
- 调研票据：[Issue #21](https://github.com/daanZao/Vibe-Trading/issues/21)（`wayfinder:research`）
- 实测时间：**2027-01-02**（北京时间）。
- 数据访问纪律：全部查询以 `psycopg2` 会话 `readonly=True, autocommit=True` 并加 `options='-c default_transaction_read_only=on -c statement_timeout=...'` 执行**纯只读 SELECT**；未做任何写库、DDL、采集或回填；DSN 与 token 不写入本文。Tushare 仅做 1 次小样本只读核对调用。
- 代码基线：`qstock_loader.py` 行号对应工作树 `7d8138a2`（PR #24 合入 `qmain` 的 merge commit；该文件相对 `origin/main` `8bda1b7c` 无差异）。注意分支拓扑：**PR #17 合入 `main`（`8bda1b7c`）；PR #24 的 base 分支是 `qmain` 而非 `main`**（`7d8138a2` 仅存在于 `origin/qmain`），PR #24 相对 `main` 的改动仅是把 `qstock` 加入 `registry.py` 的 A 股 `auto` 链（`registry.py:177-188`）。

---

## 1. 库与 Schema 总览（实测时点 2027-01-02）

- 本机 `qstock_prod` 已在 **2026-12-31 09:50** 合并了远端 main 生产备份（依据 `research/qstock-prod-integration-plan.md` 在 `research/vibe-persistence-inventory` 分支 `0ebc4c47` 的合并记录）。因此**比 2026-12-30 旧调研快照更新**，本文以当前真库实测为准。
- Schema：只有 `public`（以及系统 schema），**不存在 `vibe` schema**。
- `public` 下 14 张 base table：`stock_daily_qfq`, `stock_daily_raw`, `stock_weekly_qfq`, `stock_minute60_raw`, `stock_minute60_qfq`, `index_daily`, `index_minute60`, `stock_list`, `sw_industry_class`, `sw_industry_meta`, `sw_board_valuation`, `qfq_backfill_commit`, `collection_log`（以及视图/对象合计约 45 个 relation；视图不计入 base table）。
- **不存在 `vibe` 补表**（`vibe.trade_calendar`、`sec_master`、`stock_valuation_daily`、`sw_industry_member`、`index_member_pit`、财务 PIT 四表、`adj_factor` 等全部未建）。对应 Vibe 实施票 [#6](https://github.com/daanZao/Vibe-Trading/issues/6)–[#8](https://github.com/daanZao/Vibe-Trading/issues/8)、[#11](https://github.com/daanZao/Vibe-Trading/issues/11)–[#16](https://github.com/daanZao/Vibe-Trading/issues/16) 全部 **OPEN 未实施**，本仓库内也无相应 SQL 迁移或同步脚本。
- 特别核实 **指数成分表票缝缺口**：Map #1 方案 §12.2 / §12.3 K4 曾设计物理表 `vibe.index_member_pit`（来源 Tushare `index_weight` 月末快照或 BaoStock），但发布的实施票 [#8](https://github.com/daanZao/Vibe-Trading/issues/8) 范围只含 `sec_master` 与 `sec_name_history`（及其查询函数），**已发布的 #6–#16 中没有建 `vibe.index_member_pit` 的票**。此外实施票头部均注明用户拍板顺序：先完成 `q_stock_skills` 仓 Q1–Q3，再回来做 Vibe V1–V11。

## 2. 逐表覆盖度与字段核对

### 2.1 `public.stock_daily_qfq`（日线前复权主表）

实测聚合结果：

| 指标 | 实测值（2027-01-02） | 对比 12-30 旧快照 |
|---|---|---|
| 行数 | **13,178,761** | 旧 13,152,637（+26,124 行） |
| 股票数（6 位裸码 `stock_code`） | **5,228** | 沪深 A 股，不含 `.BJ` |
| `trade_date` 范围 | **`20120104`–`20261230`**（text `'YYYYMMDD'`） | 旧上界 `20261223` |
| 每日行数（最近几日） | 20261224: 5224；20261225: 5225；20261228: 5225；20261229: 5225；20261230: 5225 | 水位稳定 |
| `adjustflag IS DISTINCT FROM 2` 行 / 股票 | **6,759 行 / 58 只** | 58 只票未变 |
| `adjustment_status IS NOT NULL`（pending） | **0 行 / 0 只** | **旧快照有 9 只 pending，现已被 12-30 重锚消除** |
| `qfq_anchor_date IS NULL` 行 / 股票 | **63,090 行 / 58 只**（恰好等于 58 只非 flag=2 票的全部行） | 旧 62,800 行（+290 行为这 58 只新追加的交易日） |
| `tradestatus = 0`（停牌）行 | **309,565 行**（全表占比约 2.35%） | — |

**列清单与类型**（information_schema 实测）：`stock_code(text), trade_date(text), open/high/low/close(numeric(30,10) → Python Decimal), preclose(numeric), volume(bigint, 原始股数), amount(float8, 万元原始成交额), adjustflag(smallint), turnover_rate(float8, 百分数值如 0.791=0.791%), tradestatus(smallint), change_percent(float8), is_st(smallint, 增量行大量 NULL，不可用于 ST 过滤), source(text), value_origin(text), qfq_anchor_date(text), adjustment_status(text), created_at, updated_at`。

**复权与锚点特性（实测）**：
- 价格已是**原生乘性前复权价**（BaoStock `foreAdjustFactor` 口径）；`preclose` **也是 qfq 尺度**（非除权日 ≈ 上一行 qfq `close`）。
- **窗口内锚值唯一性（2024-01-01～2026-12-30 实测）**：剔除 58 只 NULL 锚股票后，其余 **5,170 只非空锚股票在该 3 年窗口内全部只有 1 个 distinct `qfq_anchor_date`**。
  - 锚值分布（`20261201` 之后的样本窗口）：`'20261201'` 覆盖 5,032 只票（110,691 行），少数近期除权票锚推进到 `'20261211'/'20261218'/'20261224'` 等各自最新事件日（各 6–43 只不等），另有 58 只 NULL 锚（1,276 行）。
  - **锚值含义**：`qfq_anchor_date` 是该票最后一次批次重锚的锚日期，**日常追加新交易日不会推进它**；而发生新除权时 QS 会把该股 `trade_date < ex_date` 的全部历史 OHLC/preclose 原地乘以新乘子并把锚推进到新日期。
  - 对缓存的意义：单看 `max(qfq_anchor_date)` 不能发现**日度尾段追加**，单看 `max(trade_date)` 也不能发现**历史重锚**——缓存失效键若要精确，必须同时绑定「各票锚签名 + 数据水位/行数（或内容校验和）」。
- **价格连续性实测（2024-01-01～2026-12-30）**：
  - 5,170 只非空锚票共 **3,670,321 行**相邻比较，`|preclose/prev_close - 1| > 2bp` 断点**总共只有 3 处**（>10bp 也是 3 处）。
  - 58 只 NULL 锚票在 `adjustflag=2` 行上的同项检查也只有 **2 处**断点（其污染源是窗口内混入的 `adjustflag=3` 行，而非全部历史都坏）。
  - **结论**：当前 `qstock_loader` 的**窗口级质量门禁**（请求窗口内 `adjustflag==2` + `preclose` 2bp 连续性，前看 45 天 lookback）对正常沪深300股票的通过率约 **99.9%**，不会像 QS commit 大窗口规则那样把干净子窗口整票拒绝。但**因子截面面板剔除这几只票**仍需显式披露，避免静默改变截面构成。

**停牌行形态（重要）**：
- 全表 `tradestatus=0` 不都是「`volume=NULL` 且无行」：历史上有 `volume=NULL` 也有 `volume=0`，还有极个别异常值；qstock loader 已统一把 `tradestatus==0` 行的 `volume` 强制写 `0.0`（`qstock_loader.py:512-519`）。
- 抽样 `trade_date='20261229'` 的停牌行（`000656`, `000679`, `000826`, `600180`, `603213`）：`open=high=low=close=preclose`（如 `000656` 平价 `0.41`），`volume=NULL, amount=NULL`。
- **与 Tushare 对照实测**：`000656.SZ` 在 `20261225–20261230` 期间处于停牌，qstock 每天都有平价 OHLC bar（`volume=0, amount=NULL`）；用同一 token 调 Tushare `pro.daily(ts_code='000656.SZ', start_date='20261225', end_date='20261230')` 返回 **EMPTY**（停牌日完全无行）。这证实了**因子面板若直接透传 qstock 行，停牌日 `close` 非空（Tushare 面板中为 NaN）**，会改变截面样本和 bench 前向收益的缺失传播。

### 2.2 `public.index_daily` 与可用指数

实测 `GROUP BY index_code`（9 个代码，全表合计至 `20261230`）：

| `index_code` | 含义（代码规则） | `min(trade_date)` | `max(trade_date)` | 行数 |
|---|---|---|---|---|
| `000001` | 上证指数 | 19901219 | 20261230 | 8,786 |
| `000016` | 上证50 | 20040102 | 20261230 | 5,585 |
| **`000300`** | **沪深300（csi300 默认基准）** | **20050104** | **20261230** | **5,342** |
| `000680` | 科创综指类 | 20191231 | 20261230 | 1,697 |
| `000688` | 科创50 | 20200102 | 20261230 | 1,696 |
| `000852` | 中证1000 | 20050104 | 20261230 | 5,342 |
| `000905` | 中证500 | 20050104 | 20261230 | 5,342 |
| `399001` | 深证成指 | 19910403 | 20261230 | 8,750 |
| `399006` | 创业板指 | 20100601 | 20261230 | 4,027 |

- 列：`open/high/low/close(real)`, `volume(bigint)`, `amount(float8)`, `amplitude`, `change_percent`, `change_amount`, `turnover_rate` 等。
- `qstock_loader` 已支持 A 股指数代码分流（`000xxx.SH / 399xxx.SZ / 899xxx.BJ` 正则，查 `index_daily`，输出 `volume/100` 并标 `attrs['adjustment']='raw'`）。`000300.SH` 基准可直接由 qstock 提供（输出 volume 经 loader 也除了 100，与个股手口径一致，但指数成交量单位本身以源为准）。

### 2.3 申万行业表（`sw_industry_class` / `sw_industry_meta`）

- 实测：`sw_industry_class` **12,929 行**，覆盖 **5,934** 个 `stock_code`；最大 `effective_date` 仍为 **`2026-10-14`**，`updated_at` 停在 **`2026-12-11 16:40:48`**；`sw_industry_meta` **796 行**（含 level 1/2/3，L1 38 个码中含 SW2014/SW2021 混合旧码）。
- 结构缺陷：`board_code` 全是 L3 三级码，L1/L2 只能靠截位近似派生；**无 `out_date`**；同一股票 L1 跨版本切换不产生新 `effective_date` 行，历史截面会混多个 SW 版本的 L1 分类。
- 与 Map #1 K8 决策一致：该表**不宜**作为因子研究 `sector` 的默认来源。Map #1 已拍板用 Tushare `index_member_all`（`is_new=Y` 5,896 行含 366 只北交所；`is_new=N` 2,198 行 `out_date` 全非空；最新 `in_date='20261225'`、`out_date='20261214'`）自建 `vibe.sw_industry_member` + `sw_industry_dict`（实施票 [#13](https://github.com/daanZao/Vibe-Trading/issues/13)，未建），不再读 QS 这张表。
- 而 Vibe 现有 `industry_loader` / `attach_cn_sector` **在线调 Tushare `index_member_all` 已经实现完整 PIT `in_date<=d<out_date` 与 0.9 覆盖率门禁**，当前直接可用，只依赖 `TUSHARE_TOKEN` 与网络可用性。

### 2.4 因子研究所需但 qstock 缺失的数据

| 数据域 | `qstock_prod` 现状（实测） | 现有可用替代 |
|---|---|---|
| 沪深300 PIT 成分 `index_weight` | **无表**；`stock_list` 仅有现存上市股快照（无进出日期，有幸存者偏差）；`vibe.index_member_pit` 既未建表也未列入 #8 实施票 | Tushare `pro.index_weight(index_code='399300.SZ')`（现有 `csi300.py` 路径，token 已配置且 2000 积分可用）；BaoStock `query_hs300_stocks` 可作免费备选但当前 `csi300` 未接 |
| 个股日频估值 `daily_basic`（`val:pe/pe_ttm/pb/ps_ttm/dv_ttm`） | **无个股日频估值表**；`sw_board_valuation` 是申万板块级估值（且历史深度不足）；看盘快照类数据非日频历史、禁止 ffill | 现有 `valuation_loader`：Tushare `daily_basic` 主链 + BaoStock（`pe_ttm/pb/ps_ttm`）回退；未来 [#12](https://github.com/daanZao/Vibe-Trading/issues/12) `vibe.stock_valuation_daily` 建表后可本地优先 |
| 未复权日线 `stock_daily_raw` 与历史复权因子 `adj_factor` | `stock_daily_raw` 仅 **`20261207`–`20261230`**（94,032 行，约 18 个交易日），无法覆盖 2012 年以来的历史窗口；无可用 `adj_factor` 表（旧 `stock_adjust_factor` 表为 0 行/视图不存在） | 若只需 `amount`（现金成交额，千元）和 qfq OHLC，qstock 本身已够；不需要 raw 或 `adj_factor`。**但若想算真 qfq VWAP 或把 `volume` 调成复权量，则必须额外引入 Tushare `adj_factor`** |
| 历史公司行为 / ST 状态 | `stock_qfq_event` 仅百余条近期除权事件且无现金分红金额/pay_date；`is_st` 列增量行几乎全 NULL | 因子面板本身不直接用公司行为事件表（qfq 已吸收跳空）；ST 过滤如需要走 #8 计划中的 `vibe.sec_name_history`（未建）或 Tushare |

## 3. 现有 qstock loader 输出能力与单位缺口

代码：`agent/backtest/loaders/qstock_loader.py`。

- **连接与安全**：`psycopg2.pool.ThreadedConnectionPool`，强制 `default_transaction_read_only=on` + `statement_timeout`（默认 `QSTOCK_STATEMENT_TIMEOUT_MS=5000`），借连接时 `set_session(readonly=True, autocommit=True)`（`:171-217`）。只读 `QSTOCK_PG_DSN`（`EnvConfig.data.qstock_pg_dsn` → `os.environ`）。
  - 注意 dotenv 加载顺序为 `~/.vibe-trading/.env` → `<AGENT_DIR>/.env` → `<cwd>/.env`，`override=False`（`agent/src/providers/settings.py:30, 149-163`）。DSN 若只配在另一个 checkout 的 `agent/.env` 里，在新 worktree 中跑测试/任务不会自动读到，需显式 export 或写入当前候选路径。
- **1D 输出列**：`open, high, low, close, volume`（`volume` = 原始股 `/100` 手，停牌强制 `0.0`）；`fields` 显式请求时额外保留 `pre_close`、`turnover_rate`、`amount`（`amount` 由万元 ×10 转**千元**，`attrs['amount_unit']='k_cny'`）。
- **attrs**：`adjustment='split_dividend'`, `price_basis='qfq'`, `volume_basis='unadjusted_shares_in_lots'`, `volume_unit='lots'`。**`qfq_anchor_date` 未写入 attrs**（仅出现在内部 SQL 里）。
- **质量门禁与拒票反馈**：`_quality_gate` 返回字符串原因（`mixed_adjustflag_in_window`, `preclose_continuity_break`, `outside_qfq_universe`, `no_valid_rows` 等），记录进 `loader.fetch_errors[code]`；DB 连接/超时异常向上抛（不伪装成全体缺票）。
- **需要扩展才能满足因子面板的部分**：
  - 把 `qfq_anchor_date`（以及建议的 `data_as_of` / 停牌标志信息）透出到 `frame.attrs`（或在面板适配层查询时读取），供缓存键、锚点披露和停牌日 `NaN` 掩码使用。
  - **不需要**扩展 loader 去复权 `volume`（缺乏精确因子来源且回测引擎约定未复权手）；`vwap` 应在因子面板层按复权尺度生成（OHLC4 近似）并披露。
  - 回测共享 loader 保持停牌行非空 `close` 不动（回测撮合依赖平价 bar + `volume<=0` 拦成交）；「停牌行各字段置 `NaN` 对齐 Tushare 截面」应在**因子面板适配层**完成。

## 4. 缺口汇总与可行替代方案速查

1. **行情 OHLC + `amount`（千元现金）+ 基准指数 `000300`**：qstock 完全可覆盖，质量门禁实测在 2024–2026 通过率约 99.9%，基准水位至 `20261230`（较最近已收盘 XSHG session `2026-12-31` 滞后 1 个交易日，在默认尾部容忍 ≤2 session 内）。
2. **真 qfq `vwap` / 复权 `volume`**：仅靠 `stock_daily_qfq` 无法精确获得。可行替代：(a) `vwap=(O+H+L+C)/4`（qfq 尺度，与 `sp500` 做法一致）+ 显式 `vwap_approximation`；(b) 额外拉 Tushare `adj_factor` 缩放 `volume` 恢复真 VWAP（引入对 Tushare 因子表的依赖，但无需 `daily` 价格）；(c) 不提供 `vwap` 让相关 alpha `SkipAlpha`。由决策票 #22 选择。
3. **PIT 成分**：继续 Tushare `pro.index_weight`（本地 PG 无表且无票建 `index_member_pit`）；若沿用现有 30 只硬编码降级须显著标 `degraded`。
4. **估值 `val:*`**：继续 `valuation_loader`（Tushare `daily_basic` → BaoStock）；未来 #12 落地后可切本地 PG 优先。
5. **申万行业 `sector`**：继续 `industry_loader`（Tushare `index_member_all` PIT），不读 QS `sw_industry_class`；未来 #13 落地后切本地 PG membership 注入。
