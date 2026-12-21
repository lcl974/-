# 物流网络规划 · TEAM 算法底座（开发主线仓）

TEAM 版的核心开发仓：**算法内核 + 文档 + 测试**。业务后端与前端在另外两个子仓。

> 判断本仓内容新旧，看「最后提交」，不看文件名——`docs/黑盒资产存档/` 里的
> 黑盒时代壳文件仅为追溯保留（见文末）。

## 三个仓

| 仓 | 内容 | 服务 |
|---|---|---|
| **本仓** `omni-route/algorithm` | 源码包 `src/solverbox`（九域内核）与 `src/omniroute_algo`（途策自建算法层）、`docs/`、`tests/` | 8801 算法服务（solverbox） |
| `omni-route/backend` | 业务后端 `src/omniroute`（计划编制/求解编排/运能台账） | 8765 |
| `omni-route/frontend` | 业务前端（Vue：计划列表/编制/详情/台账页） | 5173 |

- **分支口径**：`source` = 开发主线（日常提交进这）；`main` = 发版线（要让同事拿到新版时合入/快进）。
- 子仓目录摆放：backend、frontend 两个仓放进本仓 `team\` 目录下。

## 最近做到哪

- **2026-12-11 两条开发线合流**：同事的 `optimize` 线（`src/omniroute_algo` 自建算法层）已并入
  `main` / `source`，本仓 `src/` 下两个算法包并存（见下节）；v1.3 标签从此在 `main` 的历史里。
  拉到这一版之后，backend 环境要补一步「装算法层」——见 `docs/TEAM版快速上手_20261205.md` 第二节。
- `docs/TEAM版快速上手_20261205.md` —— **同事拉代码后从零到首跑的操作手册**（源码路线）。
- `docs/求解选项对齐V2与点线表运力闸_实现说明_20261205.md` —— 12-05 全天三波工作的权威记录：
  求解选项全景（优化目标/规则数组/铁路优先+整列台数/档位标准一标准二）、点表线表运力闸
  （城市+站台发运 / 站台收车 / 线路）全部参与计算、运能设定面板进求解流程（每行可选）、
  运能台账人工订正进计算链、铁路优先 INFEASIBLE 人话透出。
- 更早的演进见 `docs/` 按日期命名的各篇。

## 源码包（src/）

`src/` 下是两个互相独立的纯 Python 包，都不含数据库 / HTTP / IO；backend 用环境变量
`OMNIROUTE_SOLVER` 选由谁来算。

| 包 | 来源 | 内容 | backend 里的接入方式 |
|---|---|---|---|
| `src/solverbox/` | zhaonan/jiuyu 内核（提交 `0df3526` 起，12-05 起在本仓持续演进） | 贪心 / 网络流 / MILP / CP-SAT 求解器，约束原语与点线表容量闸 | 经 8801 算法服务；`OMNIROUTE_SOLVER=remote`。逐算法说明见 `docs/求解器与算法档案_20261207.md` |
| `src/omniroute_algo/` | 途策自建（2026-12-04 起） | **算法层分层设计**：领域实体 / 时间窗 / 策略三层覆盖 / 约束抽象与校验 / 成本与软时间窗惩罚 / 资源容量 / 公路兜底与备选 / 两阶段引擎 | backend 进程内调用；`OMNIROUTE_SOLVER=algo`（不设时的默认值）。分层、口径与分期（S1–S7）见平台仓 `docs/20-知识资产库/ALGO-LAYER.md` |

- `omniroute_algo` 以 `pyproject.toml`（`omniroute-algo`，无运行期依赖）打包。**backend 环境必须装一次
  可编辑安装**（worker 启动就会 import 它，与选哪种求解器无关）：

  ```powershell
  pip install -e <本仓根目录> --no-deps
  ```

  backend 的 `scripts/setup.ps1` / `setup.sh` 在同级 `../algorithm` 找得到本仓时会自动装；
  目录摆放不同（比如本仓在 backend 的上两级）就设 `OMNIROUTE_ALGO_PATH` 指过来。
- 单测：`pytest tests` 两套一起跑；`omniroute_algo` 单独跑用 `python -m unittest discover -s tests -t .`。
- solverbox 对外的 8801 接口契约如有变更，会升 `version` 字段并在本仓同步文档。

## 本地跑起来

完整源码路线（三仓 clone → .env → 三个服务 → 页面首跑）见
**`docs/TEAM版快速上手_20261205.md`**。最短记忆：8801 = algorithm 仓起 `solverbox.service.main`；
8765+worker = backend 仓 `scripts\run-services.cmd`；5173 = frontend 仓 Vite dev。

## docs/黑盒资产存档/

「算法独立版」黑盒交付时代的壳文件（启动脚本、部署编排、手册、示例报文、归档报告）
存档于此，仅供追溯，**不再是现役入口**。现役配置模板仍是根目录 `.env.example`。
