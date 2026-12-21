# 算法层（omniroute_algo）设计

- 状态：**S1 + S2 + S3 + S4 + S5 + S6 + S7 已落地**（2026-12-04），S7 为前端展示收尾。
- 位置：**算法仓 `algorithm/src/omniroute_algo/`**（纯 Python，无 IO）；后端只做 IO，通过可编辑安装 import。
- 关联：`ARCHITECTURE.md` §2/§7、`输入输出数据结构文档.md` §3.3、`99-历史归档/changelog/2026-12/`。

## 1. 为什么自建

`algorithm/` 仓现同时含两份东西：

| 来源 | 位置 | 定位 |
|---|---|---|
| 旧黑盒内核（zhaonan/jiuyu `0df3526`，2026-12-02 并入） | `algorithm/src/solverbox/` | 保留为**可选引擎**；MILP/CP-SAT 成熟，但无软时间窗惩罚、无公路兜底、无备选、时间口径与本项目不一致 |
| **自建算法层（本设计）** | `algorithm/src/omniroute_algo/` | 承接需求：硬船期 + 内销软窗惩罚 + 约束/目标/容量/兜底/备选的**可读、可改、可单测**实现 |

决策（Q1.1a）：算法层放**算法仓**，不放后端（原 `backend/src/omniroute/algo/` 已删除）。算法层禁止 import 数据库 / HTTP / ORM / `api.py`，只接收纯数据（dataclass / dict），因此后端与算法服务都能复用。

## 2. 分层

```
algorithm/src/omniroute_algo/
  models.py       成本拆分 / 惩罚规则与命中（领域实体）        已建
  cost.py         成本与软时间窗惩罚（纯函数，默认 100 元/h）  已建
  entities.py     Order / Route / Segment 领域实体（S1）        已建
  timewindow.py   时间口径唯一出口：发运 / 截止，硬窗 vs 软窗  已建
  policy.py       策略三层覆盖（全局 → 计划 → 请求）（S1）     已建
  constraints.py  Constraint 抽象 + 校验器（S2）                已建
  reasons.py      未安排原因码与中文文案（S2）                  已建
  objective.py    目标 / 成本函数（真实成本 + 软窗惩罚）（S3）   已建
  capacity.py     ResourceCapacity / CapacityLedger：资源×日容量与容量修复 S4
  fallback.py     公路兜底 + 风险告警 + 每单最多 2 个可行备选（S5）  已建
  engine.py       两阶段 HARD_FILTER → SOFT_SCORE → 容量修复 → 公路兜底（S6） 已建
```

- **一份约束定义**（Q1.4）：`constraints.Constraint` 同时被校验器和求解插件消费，杜绝「页面校验说不行、求解器却选它」。
- **船期 = 硬约束插件**：`HardDeadline`，`policy.enforce_deadline=True` 时才加入。
- **内销惩罚 = DB 驱动软插件**（Q3.1）：两级读表——全局 `JY_GOV_PENALTY_*` + 计划 `JY_SIM_PLAN_PENALTY_*`（C，2026-12-07）——都读成 `PenaltyRule`，由 `cost.py` 计算，永远只加附加字段。
  匹配口径：**层级（计划 > 全局 > 策略默认值）→ 具体度（品类 > 线路 > 方式）→ `PRIORITY` → `ID`**（`cost.match_rule`）；两级都没配时回落策略层默认值（无覆盖即 100 元/小时）。
  生效区间 `EFFECTIVE_FROM/TO` 按**日闭区间**过滤（空=不限）；**维护方式与 SQL 示例见 `PENALTY-MAINTENANCE.md`**（免前端）。
- 后端 IO：`backend/src/omniroute/penalty.py` 读库装配（`load_global_rules` / `load_plan_rules` / `load_rules` / `default_rule` / `check_rules`），`worker.run_once` 求解后带 `plan_id` + 策略上下文调用标注。

## 3. S1 交付：时间模型 + 策略

### 时间口径单点拥有

历史上后端与 solverbox 各有一套口径，必须收敛到 `timewindow.py`：

| 口径 | 旧实现 | 本模块 |
|---|---|---|
| 发运时刻 | 后端 `effective_start_time`：可发运时间；**晚于 16:00 加 12 小时** | `effective_dispatch` |
| 截止时刻 | 后端 `smil_leaving_time`；solverbox 另有 `carrier_cutoff`(T-2/T-7) / `none` | `resolve_deadline` |
| 硬 / 软 | 后端 `enforce_deadline`；solverbox 只有硬截止 | `TimeWindow.hard` |

> **注意**：solverbox `Order.earliest_dispatch = available_time + 1 天 @00:00` 与本项目口径不一致，**以本模块为准**。

### 策略覆盖（Q1.1b，A 已落地读表）

`resolve_policy(env, 全局层, 计划层, 请求层)`，后者覆盖前者，缺省键不误清空：

1. **环境变量** `OMNIROUTE_*`——代码级默认 / 应急兜底（算法层 `algo_solver._env_layer`）
2. **全局层** `JY_GOV_SOLVER_POLICY`（治理层**读表**）→ 后端注入 `context["policy_global"]`
3. **计划层** `JY_SIM_PLAN_SOLVER_POLICY`（计划专有）→ 后端注入 `context["policy"]`
4. **请求层**（本次求解 overlay）

IO 全在后端：`backend/src/omniroute/solver_policy.py` 读两张表并翻译成算法层的层 dict，`service.enqueue`
在 `OMNIROUTE_SOLVER=algo` 时快照进任务 `constraints`；两表**至多一条 `ACTIVE=1`**（全局一条、计划各一条），
DTO 列 NULL = 本层不设置、沿用上一层。建表 `python -m omniroute.solver_policy --init`（幂等）。
**表缺失 / 无生效行 / 连库失败一律降级为 `{}`**，绝不因策略表缺失拖垮求解。

覆盖字段：`allowed_modes` / `enforce_deadline` / `max_cost_per_order` / `deadline_mode` / `late_cutoff_hour` /
`late_shift_hours` / `late_rule`（可整条给，也可逐字段 `late_rate` / `late_type` / `late_cap` /
`late_formula` / `late_priority`）/ `objective`（= `objective_mode`）/ `weights`（子结构按键合并）/
`objective_priority` / `road_daily_default` / `fallback_mode` / `alternatives_limit`。
请求层 `allowed_modes` / `enforce_deadline` 始终以本次请求为准；`max_cost_per_order` 仅请求**显式给过**
（含显式 null=清上限）时才覆盖计划级。非法枚举（未知方式 / 未知截止口径 / 未知兜底方式）直接 `ValueError`，不静默吞。

## 4. S2 交付：约束抽象与校验

- `Candidate` = 订单 + 路由 + 时间窗 + 预计到达，`on_time` 由时间窗判定。
- 已实现约束：`AllowedModes`、`MaxCost`、`HardDeadline`（软窗不加入）、`RouteBlock`、`LegBlock`（按每段实际占用时间判定命中）。
- `constraints_from_policy(policy, blocks)` 把策略 + 后端 `ConstraintService.snapshot()` 的禁运块装配成**同一份**约束列表。
- `validate()` 收集全部命中（完整留痕），`first_violation()` 短路（求解淘汰）。
- **统一校验入口（E，2026-12-08）**：后端 `POST /plans/validateConstraints` 复用这份约束——`AlgoSolver.preview` 与 `solve` 共用 `_prepare` 与 `constraints_from_policy`，先跑一次纯内存求解给出「求解器会怎么判」，再逐候选给出淘汰原因；只读、不落库、不入队，页面校验与求解零口径差。
- 原因码 `reasons`：`DEADLINE_INFEASIBLE`（时效赶不上）与 `CAPACITY_INFEASIBLE`（运力不够）分开；无解兜底仍如实记录原因（Q2.2）。

## 5. S3 交付：目标函数与成本函数

- `Score`：一条候选的评分明细（`real_cost` / `penalty_cost` / `total_cost` / `otd_days` / `late_hours`）。
- `CostFunction`：真实成本取路由成本，惩罚取软窗超期（默认 100 元/小时），软窗下「便宜但严重晚到」会被压下去。
- `Objective`（`objective_mode`，仅后台调整，Q3.2）：
  - `min_real_cost`：只压真实成本，惩罚仅展示；
  - `min_total_cost`（默认）：压综合成本（真实 + 惩罚）；硬船期下惩罚恒为 0，等价于真实成本，行为与旧基线一致；
  - `min_otd`：压时效；
  - `min_weighted`：`Weights(real_cost, penalty, otd)` 加权求和；
  - `lexicographic`：按 `objective_priority` 逐项比，项名前缀 `-` 表示「越大越优」。
- **确定性**：排序键以「缺价标记（缺价永远最后）」开头、以 `rcd` 结尾，同分不漂移。
- 策略键：`objective`（= `objective_mode`）/ `weights`（子结构**按键合并**，未给的沿用上层）/ `objective_priority`。

> 硬船期照旧在 `constraints` 层淘汰；本模块只在**可行候选之间**排序。落库的 `total_cost` 语义不变，`Score` 只是算法内部排序依据。

## 6. S4 交付：资源容量与容量修复

- `ResourceCapacity`：`limit` 单位 **台/日**，`None` = 无限；后端在 IO 层把 `CAPACITY = VALUE × PER_UNIT` 算好。
- 资源键（与后端 IO 同口径）：`line:{rcd}:{tpl}` / `point:{节点}` / `city-road:{城市}`。
- 占用：逐段按**实际占用日**计——段开始日计线路与起点节点，段结束日计终点节点；公路段再按出发城市计 `city-road:` 日桶；同键同日自动累加。
- `CapacityLedger`：`{(资源键, ISO 日期): 台数}` 台账；未登记键的默认规则——`city-road:*` 取 `road_daily_default`（Q2.4 默认 **400**），**其余 = 无限**。
- 产能行的 `start_date` / `end_date` 为**闭区间**生效期；查询时带日期（`limit_of(key, day)` / `capacity_of(key, day)`），区间外的登记视为**无限**（`source=OUT_OF_RANGE`），避免过期/未来产能把单卡死；不传日期则只看登记。
- `allocate(candidate_groups, objective, cost_fn, ledger)`：贪心容量修复——逐单按目标择优、跳过超容候选、选中即占用；**确定性**（组内按 `objective.rank`，组间按传入顺序）。
- 所有候选都超容时**不硬塞**（避免假占用污染台账），记 `CAPACITY_INFEASIBLE` 并保留命中明细，交给 S5 / `engine` 做「必须运走」的公路兜底（Q2.2）。
- 策略键：`road_daily_default`（显式 `None` = 不限）。

## 7. S5 交付：公路兜底 + 备选

- `OrderPlan`：一单的最终安排（正选 / 兜底 / 未安排 + 风险 + 备选）。
- `road_fallback(group, fallback_mode="R")`：**最快公路**（按 `otd → 成本 → rcd`）；无公路候选返回 `None`。
- 原因分流：`CAPACITY_INFEASIBLE`（跑不下）与 `DEADLINE_INFEASIBLE`（赶不上）分开；方式/成本等其它原因取首条命中。
- `RiskWarning`：`RISK_CAPACITY` / `RISK_DEADLINE` / `RISK_MODE_OVERRIDE` / `RISK_LINE_BLOCKED` / `RISK_FALLBACK`，随决策回传前端提示。
- `alternatives_for(feasible, chosen, limit=2)`：只在**可行**候选里取（排除正选），给真实成本 / 惩罚 / 综合成本 / 时效 / 预计到达；**不算资源占用**（Q2.3）。
- `plan(...)`：S2 约束筛可行 → S4 容量修复 → 未安排走兜底 + 告警 → 已安排附最多 2 备选；兜底会记台账以便 `overflows()` 暴露超容。
- 策略键：`fallback_mode`（默认 `R`）/ `alternatives_limit`（默认 2）。

## 8. S6 + S7 交付：引擎装配与前端展示

- `engine.build_candidates(order, routes, policy)`：按策略时间窗把 (订单, 路由) 组装成候选；
  `hard` 由 `enforce_deadline` 决定，截止口径由 `time_rules` 决定，发运时刻含 16:00 顺延。
- `engine.solve(order_routes, policy, blocks, ledger)`：纯装配总装——候选 → 约束筛可行 →
  容量修复 → 兜底/备选（即 `fallback.plan` 的两阶段）。输出 `[OrderPlan]`，顺序 = 输入顺序（确定性）。
- **后端适配器 `backend/src/omniroute/algo_solver.py`（AlgoSolver）**：
  - 复用 `RouteIndex` 做订单→候选匹配（与报告同口径），dict → 实体 → 引擎 → Team decision；
  - 处理航次订正（`CANCEL` / `new_smil`）、缺可发运时间；
  - 既有 decision 字段同名同义；新增 `is_fallback` / `risk_warnings` / `alternatives` /
    `fallback_reason_code` 为可选附加字段；
  - 策略四层：全局 env `OMNIROUTE_*` → 全局表 `context.policy_global` → 计划表 `context.policy` → 请求参数；
    全局/计划表由 `solver_policy.load_layers` 读 `JY_GOV_SOLVER_POLICY` / `JY_SIM_PLAN_SOLVER_POLICY`，
    `service.enqueue` 在 `algo` 模式快照注入（缺省键不误清空，请求只覆盖显式给过的单台上限）。
  - 产能注入：`context["capacities"]`（后端 `capacity.build_report().items`）存在时建台账，否则线路/节点默认无限、出发城市公路默认 400。
    **生产链路已接入（2026-12-04，B）**：`service.enqueue` 在 `OMNIROUTE_SOLVER=algo` 时调用
    `PlanService._capacity_items()`——只读 `JY_BASE_LINE_CAPACITY` / `JY_BASE_POINT_CAPACITY`
    → 治理层 `apply_capacity_overlay` 人工订正 → `build_report(version="auto")` 选生效行，把
    `items` 快照进任务 `constraints["capacities"]`。分段降级：拉取失败 = 空（回落默认）、订正叠加失败 =
    保留来源行、构建失败 = 空；快照随任务落库，排队期间主数据变化不影响本次。baseline / remote 不注入该键。
- 开关：`OMNIROUTE_SOLVER=algo`（`remote_solver.build_solver`，**默认**）；`baseline` 为回退旧口径，`remote` 走外部服务。
- `worker` 新增附加汇总字段 `summary.solver_backend`（`BaselineSolver` / `AlgoSolver` / `RemoteSolver`），便于区分产出。

### S7 前端展示

- 后端 `service._lean_decision` 放行 `is_fallback` / `fallback_reason_code`，并按白名单投影
  `risk_warnings`（`type/target/detail`）与 `alternatives`（`rcd/trans_mode/real_cost/penalty_cost/total_cost/otd_days/eta/on_time`）。
- `solver.summarize` 增附加字段 `fallback_order_count`；`total_cost` 仍为真实成本。
- `PlanDetailPage`：明细弹窗展示「兜底安排」（原因码）、风险告警列表、备选方案表（真实/惩罚/综合/时长/到达/时效）；
  明细行加「兜底」标签；统计卡在惩罚小字旁增加兜底单数。
- `format.js`：`reasonNames` 补齐 `DEADLINE_INFEASIBLE` / `CAPACITY_INFEASIBLE` / `MODE_EXCLUDED` / `OVER_COST` /
  `MISSING_SCHEDULE` 等；新增 `riskNames` / `riskName`。

## 9. 与旧内核的边界

- 只**复用概念**（`Order/Route/Dataset`、容量闸、约束原语），**不 import `solverbox`**，避免时间口径与目标口径被旧实现绑架。
- `solverbox` 仍可作 `OMNIROUTE_SOLVER=remote` 的可选外部引擎；自建层已由 `engine.py` 接管 `algo`，且自 **F（2026-12-07）** 起 `algo` 为默认，`baseline` 保留作回退。
- `vrp_solver.py`（配送 CVRP）与主干选线无关，**不动**。

## 10. 后端如何用

```powershell
# 后端 venv 内安装算法层（可编辑）
backend\.venv\Scripts\python.exe -m pip install -e algorithm --no-deps
```

```python
from omniroute_algo.cost import annotate_decisions
from omniroute_algo.models import PenaltyRule
```

后端契约红线不变：`total_cost` 仍是**真实成本**字符串；`real_cost` / `penalty_cost` / `penalty_hours` / `total_cost_with_penalty` 均为新增附加字段，老 run / 老读取侧不受影响。

## 11. 单测

```
# 算法层（纯函数，无 IO、不连库）
python -m unittest discover -s algorithm/tests -t algorithm -v      # 82 例

# 后端（汇总口径 + 适配器 + 两级惩罚 + 策略读表）
python -m unittest discover -s backend/tests -t backend -p "test_penalty_cost.py"   # 3 例
python -m unittest discover -s backend/tests -t backend -p "test_penalty_plan.py"   # 24 例（C 两级合并 / 层级覆盖 / 生效区间 / 展示与体检）
python -m unittest discover -s backend/tests -t backend -p "test_algo_solver.py"    # 16 例（含默认 algo / solver_label）
python -m unittest discover -s backend/tests -t backend -p "test_capacity.py"       # 22 例纯函数（含 B 的产能快照注入）
python -m unittest discover -s backend/tests -t backend -p "test_solver_policy.py"  # 15 例（A 读表 / 四层覆盖 / 降级）
python -m unittest discover -s backend/tests -t backend -p "test_validation.py"     # 10 例（E 统一校验：预检与求解同口径）

# 真库端到端（需 Oracle OMNI；策略/惩罚计划表先 `--init`）
python -m unittest tests.test_real_db_policy -v      # F：注入 policy_global/policy/capacities + summary.solver=algo
python -m unittest tests.test_real_db_penalty -v     # C：计划级惩罚规则 → 软窗晚到按计划费率标注
python -m unittest tests.test_real_db_validation -v  # E：validateConstraints 只读预检，不出任务
```

## 12. 后续分期

| 阶段 | 内容 | 状态 |
|---|---|---|
| S7 | 前端成本拆分 + 备选 / 兜底原因 / 风险告警展示 + 原因码补全 | 已完成 |
| B | 产能接入生产链路：`service.enqueue` 注入真实产能快照 + 台账尊重生效区间 | 已完成（2026-12-04） |
| A | 全局 `JY_GOV_SOLVER_POLICY` / 计划 `JY_SIM_PLAN_SOLVER_POLICY` 读表 → 四层覆盖 | 已完成（2026-12-04） |
| C | 两级软时间窗惩罚：全局 `JY_GOV_PENALTY_*` + 计划 `JY_SIM_PLAN_PENALTY_*`，层级（计划 > 全局 > 默认）匹配 + 策略默认值兜底 | 已完成（2026-12-07） |
| P1 | 惩罚成本后台维护闭环：生效区间按日过滤 + `--list` 明细 + `--check` 体检 + `PENALTY-MAINTENANCE.md` 维护手册（免前端） | 已完成（2026-12-08） |
| E | 后端统一校验入口：`POST /plans/validateConstraints` 复用同一份 `Constraint`，预检与求解同口径（只读不落库） | 已完成（2026-12-08） |
| F | 默认求解器切 `algo`（`baseline` 可回退）+ `summary.solver` 记录真实后端 + 真库回归 | 已完成（2026-12-07） |

## 13. 迁移记录（2026-12-04）

- 新增 `algorithm/pyproject.toml`（`omniroute-algo`，`dependencies=[]`；`kernel` extra 收 `solverbox` 依赖）。
- 新建 `algorithm/src/omniroute_algo/`（本设计）与 `algorithm/tests/`。
- S3 增补 `objective.py`（`Objective` / `CostFunction` / `Score` / `rank` / `best`）与 `models.Weights` / `OBJECTIVE_MODES` / `SCORE_TERMS`；`Route` 增 `cost_missing`。
- S4 增补 `capacity.py`（`ResourceCapacity` / `CapacityLedger` / `allocate`）；`Order` 增 `quantity`；策略增 `road_daily_default`。
- S5 增补 `fallback.py`（`plan` / `road_fallback` / `alternatives_for` / `RiskWarning` / `OrderPlan` / `Alternative`）；策略增 `fallback_mode` / `alternatives_limit`。
- S6 增补 `engine.py`（`build_candidates` / `solve`）；后端新增 `algo_solver.py`（`AlgoSolver`），`build_solver` 增 `algo` 分支；`worker` 增 `summary.solver_backend`。
- S7 后端 `service._lean_decision` 放行兜底/风险/备选字段，`solver.summarize` 增 `fallback_order_count`；前端 `PlanDetailPage` 展示兜底/风险/备选，`format.js` 补原因码与 `riskName`。
- **B（产能接入）**：算法层 `capacity.ResourceCapacity` 增 `applies_on(day)`，`CapacityLedger.limit_of/capacity_of` 接受日期、区间外按无限处理；后端 `remote_solver` 抽出 `solver_mode()`（`build_solver` 共用），`service.enqueue` 在 `algo` 模式下把 `_capacity_items()` 快照写进 `constraints["capacities"]`。
- **A（策略读表）**：新增 `docs/20-知识资产库/db/omni_gov_solver_policy.ddl.sql`（全局 `JY_GOV_SOLVER_POLICY`，至多一条生效）与 `omni_sim_plan.ddl.sql` 末尾的计划表 `JY_SIM_PLAN_SOLVER_POLICY`（每计划至多一条）；后端新增 `solver_policy.py`（`load_global` / `load_plan` / `load_layers` / `layer_from_row`，缺失降级 `{}` + CLI `--init` / `--list`）；`algo_solver._resolve_policy` 扩到四层 `env → policy_global → policy → 请求`，计划级 `max_cost_per_order` 在请求未显式给过时透传；`service.enqueue` 在 `algo` 模式注入两层。新增 `backend/tests/test_solver_policy.py`（15 例）。
- **F（默认切 algo + 真库回归，2026-12-07）**：`remote_solver.solver_mode()` 默认由 `baseline` 改 `algo`（`baseline` 仍可显式回退）；`worker` 用 `solver_label()` 把 `summary.solver` 记为真实后端（历史运行仍是 `engine`，`solver_backend` 保留类名）；新增 `backend/tests/test_real_db_policy.py` 真库跑通「入队注入 policy_global/policy/capacities → worker 求解 → `summary.solver=algo`」。两张策略表已在 `OMNI` 建好（`python -m omniroute.solver_policy --init`）。
- **C（两级软时间窗惩罚，2026-12-07）**：`omni_sim_plan.ddl.sql` 末尾新增计划级 `JY_SIM_PLAN_PENALTY_POLICY` / `_RULE` / `_STEP`（与 `JY_GOV_PENALTY_*` 同构，序列名取 `PEN` 以压进 30 字节标识符限制）；算法层 `models.PenaltyRule` 增 `layer` 字段、`cost.match_rule` 匹配键改为 **层级 → 具体度 → 优先级 → ID**（计划层命中即覆盖全局）；后端 `penalty.py` 增 `load_global_rules` / `load_plan_rules` / `load_rules(db, plan_id)` / `default_rule(policy)`，`worker` 求解后带 `plan_id` + 策略上下文标注（差异化规则优先，无命中回落策略层默认值，修正「评分用计划费率、标注仍用 100」的口径不一致）。新增 `backend/tests/test_penalty_plan.py`（14 例）与 `tests/test_real_db_penalty.py`（真库 1 例）。三张表已在 `OMNI` 建好（`python -m omniroute.penalty --init`）。
- **P1（惩罚成本后台维护，2026-12-08）**：`penalty.py` 读表按 `EFFECTIVE_FROM/TO` 做**日闭区间**过滤（`as_of` 默认今天，空=不限）；`--list` 改为逐条明细（`format_rule`），新增 `--check` 规则体检（`check_rules`：缺 RATE / 阶梯倒挂·重叠 / 公式未登记 / 负值）与 `--as-of`；新增后台维护手册 `docs/20-知识资产库/PENALTY-MAINTENANCE.md`（免前端，含全局 + 计划两级 SQL 示例、换版/回滚、核对）。`test_penalty_plan.py` 扩到 24 例。
- **E（后端统一校验入口，2026-12-08）**：`algo_solver.AlgoSolver` 抽出 `_prepare`（策略四层 → 候选匹配 → 航次订正 → 预设），`solve` 与新增 `preview` 共用，`preview` 再按同一份 `constraints_from_policy` 逐候选留痕；后端 `service.precheck` 以与 `enqueue` 同源的**只读装配**（候选路由 + 治理/计划级订正 + 产能/策略快照）调用它，新端点 `POST /api/v1/plans/validateConstraints`（`ValidateRequest`：parameters / order_codes / limit）返回每单预测状态、可行性、逐候选命中与原因分布，不落库、不出任务。新增 `backend/tests/test_validation.py`（10 例）与 `tests/test_real_db_validation.py`（真库 3 例）。
- 后端 `penalty.py` 改 import `omniroute_algo.*`。
- **删除** `backend/src/omniroute/algo/`（旧落点）与其中的纯函数单测（迁到 `algorithm/tests/test_cost.py`）；后端仅保留 `summarize` 汇总测试。
