# 算法源码（solverbox）

> 本目录是**算法内核源码**，与仓库根目录的黑盒交付包（`main` 分支）配套使用。

## 来源

- 源仓库：九域项目仓库（内部 Gitea）`zhaonan/jiuyu`
- 提交：`0df3526`（2026-12-02）
- 搬运时间：2026-12-04
- 搬运范围：仅 `solverbox/`（算法内核：求解器、VRP 模型、服务适配层、IO 契约）

## 内容

| 文件 | 作用 |
|---|---|
| `solvers.py` / `vrp_solver.py` | 求解主入口与 VRP 模型 |
| `types.py` | 求解输入/输出类型定义 |
| `service/main.py` | 算法服务进程入口 |
| `service/runner.py` | 求解任务调度与执行 |
| `service/adapters*.py` | 外部输入适配（含 Llamasoft） |
| `service/contracts.py` / `serialize.py` | 接口契约与序列化 |
| `service/oracle_io.py` / `callback.py` / `ledger.py` | 数据读写、回调、台账 |

## 与 main 分支的关系

`main` = **黑盒服务交付包**（只给接口契约、部署方式、运行产物，README 明确写"算法实现不在本仓"）。
本分支 `source` = **同一套算法的源码**，用于内部研发、复盘与维护。

**合入 `main` 前需确认对外口径**：若本仓对客户或外部单位可见，源码不应进 `main`。

## 注意

- 本目录含内部算法实现，**不得外发、不得上传公开平台**。
- 依赖与环境见仓库根目录 `algorithm/README.md` 与 `docs/部署说明_*.md`。
