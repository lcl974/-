"""solverbox.service —— 黑盒算法服务的网关层（P1 2026-11-24）。

分层（规范第三节）：算法层 = solverbox.solvers（P0 已提包，可编译保护）；
本包 = 网关层（HTTP API / 任务台账 / 档位路由 / 数据适配 / 结果序列化）。

对外契约红线（规范第四节）：
· 接口/日志/错误/审计一律用档位名 fast/standard/optimal/auto，不出现内部编号；
· meta.solve_status 只写 optimal/feasible/timeout/infeasible；
· 错误只给错误码 + 人话，不给堆栈。
"""
