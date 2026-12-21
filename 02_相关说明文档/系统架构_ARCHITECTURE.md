# 技术架构

- 状态：**已对齐当前代码（2026-12-15，单库 Oracle + RPC 静态路径 + 自建算法层）**。历史的"七个微服务"设想见 `99-历史归档/HANDOFF.md`，本文只讲现在这套。
- 规模（2026-12-15 实测，**变动快，只当量级看**）：
  - 后端 `omniroute-backend/src/omniroute/` **56 个模块 / 25,417 行**；
  - 算法层 `algorithm/src/omniroute_algo/` **28 个模块 / 9,322 行**（纯 Python、无 IO，后端可编辑安装复用）；
  - 前端 `omniroute-frontend/src/` **77 个文件 / 21,303 行**（20 页 + 31 组件）；
  - 库对象 **41 表 + 2 视图** —— **正本是 [`DATA_MODEL.md`](DATA_MODEL.md)**，本文不复述表结构；
  - 接口 **138 路径 / 138 操作** —— **正本是 [`../30-机器索引/openapi.json`](../30-机器索引/openapi.json)**，业务口径见 [`API.md`](API.md)；
  - 测试用「会话快照 + 退出还原」隔离，**不建 `JY_TST_*` 影子表**；清洗层 `JY_CLN_` 已于 2026-11-27 并入治理层 `JY_GOV_`。

## 1. 形态选择

| 方案 | 结果 |
|---|---|
| 一次拆成多服务 + Redis + PostgreSQL | 落地与调试成本远高于 Demo 的收益，未采用 |
| **模块化单体 + 独立 worker + 适配器接口隔离** | **当前基线**：一个进程能跑通闭环，可测、可交付；求解进程独立，便于以后单独服务化 |

结论：先把"业务规则集中在一层、求解边界可替换、数据源可适配"做扎实，等上生产再按模块拆，不提前建空服务。

```mermaid
flowchart LR
  UI[Vue3 前端 :5173] -->|/api/v1 Vite 代理| API[FastAPI :8765]
  API --> SVC[service / scenarios / constraints]
  API --> GOV[gov / plan_sim / order_routes<br/>四层配置]
  API --> AUTH[identity / users<br/>CTower 免登]
  SVC --> DB[(Oracle · OMNI schema · JY_BASE_* / JY_GOV_* / JY_SIM_*)]
  GOV --> DB
  W[独立 worker] --> DB
  W --> SOLVE[algo_solver 默认<br/>solver / remote / local 可切]
  SOLVE -.editable install.-> ALGO[algorithm 仓 omniroute_algo<br/>纯 Python 无 IO]
  API --> AUD[audit 硬约束独立复算]
  API --> ANA[analytics 在途分析]
  API --> OMNI[omni.py / capacity.py / omni_orders.py<br/>omni_price.py 只读适配器]
  OMNI -.SELECT.-> EXT[(OMNI.JY_BASE_ROUTE_INFO<br/>JY_ROUTE_INFO / JY_VIEW_ROUTE<br/>JY_VIEW_ORDER / JY_BASE_LINE/POINT_CAPACITY)]
  API -.未来.-> IDTMS[IDTMS 只读适配器]
```

## 2. 后端模块责任（按职责分组，行数为 2026-12-17 实测）

后端 `src/omniroute/` 共 **56 个模块**（另加 1 个 `__init__.py`），下按职责归组。组内按行数降序。

| 组 | 模块 | 行数 | 责任 |
|---|---|---|---|
| 入口 | `api.py` | 2,361 | HTTP 路由、参数校验、信封、分页、错误映射、`request_id`；RPC 静态路径（一路径一动作） |
| 契约 | `schemas.py` | 939 | Pydantic 模型；`Literal` 收紧枚举；跨字段用 `model_validator` |
| 编排 | `service.py` | 1,562 | 计划快照、任务入队、结果读取、确认事务、清理级联 |
| 治理层 | `gov.py` | 1,050 | `JY_GOV_` 船期 / 线路维护（人在上游口径上改，既非推演假设也非基础资料） |
| 治理层 | `audit.py` | 725 | 硬约束**独立复算**——把求解器当黑盒逐条重算并比对（H1… 反向监督闸） |
| 治理层 | `flat.py` | 151 | 共用枚举字典 + 解析小工具（`_split_sql` / `_load_env`）。**原镜像职责已退役**：`JY_GOV_DECISION_FLAT` 随 `JY_BASE_DECISION` 拆列于 2026-12-17 下线，`--init/--apply` 已删 |
| 拆列适配 | `decision_cols.py` | 940 | `JY_BASE_DECISION` 的 71 个字段列 + 5 张子表的**唯一口径**（DDL 列 / INSERT / 回拼原 `PAYLOAD` 同形 dict / 级联删） |
| 拆列适配 | `plan_order_cols.py` | 174 | `JY_BASE_PLAN_ORDER` 的 22 列口径（同上；原 `SNAPSHOT` 拆列；另带 `load_orders` / `load_one` 两个读法，探针共用） |
| 拆列适配 | `screened_cols.py` | 152 | `JY_SIM_RUN_SCREENED` 的 30 列口径（10 固定列 + 20 个订单快照列；原 `SNAPSHOT` 拆列） |
| 拆列适配 | `route_cols.py` | 292 | `JY_BASE_ROUTE` 的 31 列 + `JY_BASE_ROUTE_SEGMENT` 的 19 列口径 |
| 拆列适配 | `order_cols.py` | 163 | `JY_BASE_ORDER` 的 23 列口径 |
| 治理层 | `comments.py` | 108 | 执行 OMNI 库内 `COMMENT ON` 注释脚本 + 体检（幂等） |
| 鉴权 | `identity.py` | 289 | 前端导航 / 权限形状的静态来源（不依赖库、不依赖登录态） |
| 鉴权 | `users.py` | 257 | CTower 用户影子 + 临时不透明令牌；库内只存 SHA-256，8h 滑动过期 |
| 业务 | `scenarios.py` | 1,677 | 推演两种锚点（PLAN / PERIOD）、基准选定、对比、时间轴、助手入口 |
| 业务 | `plan_sim.py` | 721 | 计划级配置 `JY_SIM_PLAN_*`——仅本计划专有的路由 / 船期 / 禁运 |
| 业务 | `orders.py` | 609 | 订单增删改查、需求组、队列卡口径 |
| 业务 | `order_routes.py` | 553 | 订单指定路由 `JY_SIM_ORDER_ROUTE`——把某单钉到某条 RCD，含 PIN / PREFER 与批量事务 |
| 业务 | `constraints.py` | 350 | 禁运 ROUTE / LEG 判定、船期顺延 / 提前 / 取消、OTD 反推影响窗口 |
| 业务 | `assistant.py` | 226 | 规则式自然语言解析（**不接大模型**），听不懂回模板 |
| 业务 | `sourcing.py` | 214 | 订单来源通道（BASE_PLAN / UNASSIGNED / OTHER_SCENARIO / PERIOD）与池子口径 |
| 业务 | `history.py` | 198 | 历史真值——把"订单实际怎么走"还原成可与计划结果对比的形状 |
| 业务 | `t2.py` | 74 | T+2 主口径覆盖率三个口径（公式与 V2 `constraints` 同源，勿擅改） |
| 业务 | `omni_import.py` | 227 | OMNI → 业务表导入（网页可触发的后台任务） |
| 业务 | `omni_orders.py` | 270 | 订单视图映射与对账（`JY_VIEW_ORDER` → 本地形状） |
| 业务 | `omni_price.py` | 259 | 路由价格簿：`JY_ROUTE_INFO` 成本 / OTD 按层级匹配到 `JY_VIEW_ROUTE` 各段 |
| 源适配 | `omni.py` | 698 | OMNI 只读适配，路由主数据落库 / 查询 |
| 源适配 | `omni_sync.py` | 196 | OMNI 源同步 CLI 落库 |
| 源适配 | `goms.py` | 283 | 读 GOMS 两张只读源表：航次聚合（`SAILING_CODE`）+ 在途节点（N002/N003/N004/N006） |
| 源适配 | `capacity.py` | 583 | 线路 / 节点产能：`CAPACITY=VALUE×PER_UNIT` 重算比对，无乘数时 `capacity_source=STORED` |
| 求解 | `solver.py` | 599 | 逐单候选评估基线，输出安排 / 未安排与原因；不宣称全局最优 |
| 求解 | `algo_solver.py` | 442 | 把后端 dict 快照适配到算法仓 `omniroute_algo`（S6），**默认模式** |
| 求解 | `remote_solver.py` | 872 | 把求解委托给外部远程服务；回写走 api 模式 + 本地转换 |
| 求解 | `solver_policy.py` | 198 | 求解策略读表：全局 `JY_GOV_SOLVER_POLICY` + 计划 `JY_SIM_PLAN_SOLVER_POLICY` |
| 求解 | `penalty.py` | 359 | 软时间窗惩罚读表：全局 `JY_GOV_PENALTY_*` + 计划 `JY_SIM_PLAN_PENALTY_*` |
| 求解 | `local_solver.py` | 90 | LocalSolver：三档（fast / standard / …）全部搬进 backend 进程内 |
| 执行 | `worker.py` | 563 | 轮询 tasks、租约、崩溃重领、退避重试 |
| 执行 | `instance.py` | 83 | 实例标识 `OWNER`——API 与 worker 共用，多套部署互不相认，零人工配置 |
| 分析 | `analytics.py` | 489 | 在途指标、热度、趋势、RCD 流量；**事实源 = `JY_GOMS_VEHICLE_TRACKING`**，TTL 缓存 45s |
| 地图 | `railgeo.py` | 457 | 铁路几何三级优先（OSM 真实轨道 → 站间示意），只读缓存 |
| 地图 | `geometry_store.py` | 250 | 路由几何折线落库 `JY_BASE_ROUTE_GEOMETRY`（与磁盘 JSON 缓存互补） |
| 地图 | `roadgeo.py` | 214 | 道路折线：后端代取驾车路径，结果落磁盘缓存 |
| 数据 | `database_oracle.py` | 940 | Oracle 11g 适配层：让既有 sqlite3 风格 SQL 跑在 Oracle 上 |
| 数据 | `sources.py` | 207 | 业务源接口（本地表 / Excel / OMNI） |
| 数据 | `dbconfig.py` | 144 | `config/database.toml` 加载；优先级 环境变量 > 配置文件 > 代码默认 |
| 数据 | `xlsx.py` | 145 | Excel 解析与导出 |
| 数据 | `quality.py` | 128 | 路由主数据体检（只报事实，不改数据） |
| 数据 | `database.py` | 51 | 连接 / 事务 / WAL、建表、`_migrate()` 补列 |
| 数据 | `imports.py` / `seed.py` | 45 / 34 | 导入预览、样例导入 |
| 工具 | `config.py` | 182 | 配置装配（`JY_*` 环境变量 → 运行参数） |
| 工具 | `cache.py` / `omni_order_cache.py` | 108 / 104 | 进程内 TTL 只读快照缓存（OMNI 对账 / 产能 / 订单视图），不缓存写入结果 |
| 工具 | `template.py` / `common.py` | 76 / 58 | 导出模板、金额时间等公共函数 |

每行行数为 `wc -l` 实测；模块数与头部"规模"一节的 56（另加 `__init__.py`）一致。

分层纪律：**Controller 不写 SQL、Service 不拼 HTTP、Solver 不碰数据库**。生产库 SQL 只允许出现在适配器里。

分层纪律：**Controller 不写 SQL、Service 不拼 HTTP、Solver 不碰数据库**。生产库 SQL 只允许出现在适配器里。

**算法层（2026-12-04 起）**：自建算法层落在**算法仓** `algorithm/src/omniroute_algo/`（纯 Python、无 IO、可单测），后端通过可编辑安装复用；后端 `penalty.py` 只做两级惩罚表（全局 `JY_GOV_PENALTY_*` + 计划 `JY_SIM_PLAN_PENALTY_*`）的读取装配（C，2026-12-07：计划层覆盖全局、策略默认值兜底）。S1–S7 已落地：`omniroute_algo/engine.py` 已接管求解（`OMNIROUTE_SOLVER=algo`，**默认**；设 `baseline` 回退旧口径，`remote` 走外部服务）。**产能已接入生产链路（B）**：`service.enqueue` 在 `algo` 模式下把线路/节点产能快照注入 `constraints["capacities"]`，算法层按「资源 × 日」计占用并做容量修复。**策略已改为读表（A）**：后端 `solver_policy.py` 读 `JY_GOV_SOLVER_POLICY` / `JY_SIM_PLAN_SOLVER_POLICY`，入队时注入 `constraints["policy_global"]` / `constraints["policy"]`，算法层按 `env → 全局 → 计划 → 请求` 合并。**默认切 algo（F，2026-12-07）**：`solver_mode()` 不设环境变量时返回 `algo`；`summary.solver` 记录真实后端（历史运行仍为 `engine`）。分层与分期见 `ALGO-LAYER.md`。

## 3. 两条业务主线在架构里的位置

| 主线 | 入口 | 关键路径 |
|---|---|---|
| 计划闭环 | `/plans/new` → solve → confirm | `api` → `service.enqueue` → `tasks` → `worker` → `algo_solver`（默认，`OMNIROUTE_SOLVER=algo`）→ `runs/decisions` → `service.confirm`（事务占 `allocations`） |
| 沙盘推演 | `/plans/:id`（PLAN）或 `/sandbox/period`（PERIOD） | `scenarios.create_*` → 建影子计划（`origin='SIM'`）→ **复用同一条**求解链路 → `scenarios.compare` 现算基准 vs 推演 |

两种锚点**只在"基准从哪来"上不同**，其余（影子计划、假设 params、对比呈现、禁止确认）完全共用：

- `PLAN`：基准 = `baseline_run_id` 那一条 run。
- `PERIOD`：基准 = 一段历史窗口内各计划当时运行的集合，创建时按订单号去重后**固化 `run_ids`**（`scenario_periods`），之后计划重算不漂移。

## 4. 一致性与运维设计

- 数据库是任务与计划状态的**唯一事实源**；worker 在事务外计算，提交时校验租约 token 与状态。
- 确认在同一事务内校验 `revision` / 当前 run / 已安排结果 / `allocations` 唯一键，任一冲突整体回滚。
- 结果快照保存 route/segment 内容，**主数据后续变化不改历史方案**。
- 配置**四层**（详见 [`API.md`](API.md) §「配置四层与订单指定路由」）：①源（`JY_VIEW_ROUTE` / `JY_ROUTE_INFO` / `JY_GOMS_*`）→ ②治理层（`JY_GOV_*`，`gov.py`）→ ③计划级（`JY_SIM_PLAN_*`，`plan_sim.py`）→ ④订单级指定路由（`JY_SIM_ORDER_ROUTE`，`order_routes.py`）。读优先级 ③ → ② → ①；④ 与前三层正交，先收窄候选再交给 ③②①。配置改动只 bump `config_revision`，计划只提示"配置已变更"，**绝不自动重算**；推演假设不写全局配置表。
- 金额 `Decimal`、时间 `+08:00`、请求参数与订单快照分开存、结果保留 `run_id` 可追溯。
- 进程形态：`start.ps1` 拉起 api + worker + vite 三个进程，日志在 `runtime/*.log`，`processes.json` 记 PID。**这套进程挂在启动它的终端/会话下**，会话结束会被带走（见 `NEXT-SESSION.md` §3）。

## 5. 前端架构要点

- Vue3 `<script setup>` + 哈希路由（路由表内联在 `main.js`），无状态管理库，页面自持数据。
- `utils/request.js` 是 axios 封装且**已解包信封**：业务代码拿到的是 `repData` 本体，不要写 `.repData`。
- 图表全部自研 SVG（`DonutChart`、`TransitTrendChart`、排行条、预警条），不引第三方图表库；地图 `RouteMap` / `TransitMap` 双渲染（高德 JSAPI 2.0 + 无 Key 降级示意）。
- 视觉令牌在 `styles.css`（`html[data-theme=dark]` 反转），页面用 `<style scoped>` 覆盖。

## 6. IDTMS 接入准备（未实施）

- 当前 `LocalBusinessSource` 实现 `BusinessSource`；生产阶段新增 `IDTMSBusinessSource`：独立只读连接池、参数化 SQL、查询超时、批量读取、字段映射、快照冻结。
- 已读过 IDTMS 知识库与 portal 代码，保留 API→Service→来源/持久化 的职责划分、参数绑定、审计与响应信封；Java 的 Mapper/签名不照搬。
- 字段与枚举映射见归档的 `IDTMS_MAPPING.md`（2026-12-15 随 `knowledge-base/` 移出项目根至 `../backups/knowledge-base-20261104/`；其中 10 条 `[pending]` 未证实，别照抄）。

## 7. 演进与限制

- 持久化是**单库 Oracle（OMNI schema）**，SQLite 已于 2026-11-17 移除（见 `01-产品经理工作台/需求/REQ-20261116-003`）。多机 worker 需要的是任务队列与连接池，不再是「换数据库」。
- 库侧已知短板（2026-11-17 更新）：~~时间精度与时区~~ **已修**——微秒经 `setinputsizes` 显式 TIMESTAMP 绑定保留，读出口统一补 `+08:00`（`database_oracle.py` 的 `to_iso`/`_coerce_binds`）；剩余：`JY_BASE_ROUTE_INFO` 仍 0 行导致路由成本多为本地继承；列改 `TIMESTAMP WITH TIME ZONE`（A2）记为中期项。
- 身份（REQ-20261124-001）：段 1（2026-11-25）拆掉本地账号/角色/菜单/会话 6 表；段 2（2026-12-03）补 CTower 免登 + 不透明临时令牌（`JY_BASE_USER` / `JY_BASE_USER_SESSION`，库里只存 SHA-256，8 小时滑动过期），中间件一处拦截、白名单（健康检查/免登换令牌/地图 Key/调试身份），停用/踢人下一请求即生效；计划与推演按 `OWNER_ID` 做「公共 / 私有」两级归属。测试环境可开调试身份（`OMNIROUTE_DEV_LOGIN` + `VITE_DEV_LOGIN`），`OMNIROUTE_ENV=prod` 强制关闭。默认只绑 `127.0.0.1`。**仍缺组织级数据权限与网关**，上生产前要补。
- 求解是逐单候选选择，**不证明全局最优**；`decisions.payload.evaluations` 才是"为什么没安排"的依据。
- 上生产 5 步与门槛清单见 `PROJECT-BRIEF.md` 12.2。
