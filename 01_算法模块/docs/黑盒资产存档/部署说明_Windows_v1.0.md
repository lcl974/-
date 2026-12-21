# 部署说明 · Windows

> 适用：Windows 10 / 11 64 位，单机部署，两个服务各自独立进程。

## 一、前置条件

| 项 | 要求 |
|---|---|
| 操作系统 | Windows 10 / 11 64 位 |
| 内存 | 建议 8 GB 以上（1 万单求解峰值约 600 MB） |
| 数据库 | Oracle（业务系统需要；算法服务只在写库模式下才用） |
| 端口 | 8801（算法服务）、8765（业务后端）、5173（前端）必须空闲 |

## 二、目录结构

拿到交付包后应当是这样一个目录：

```
算法独立版/
├── algorithm/                          算法服务
│   ├── solverbox_entry.dist/           解压 algo-windows-v1.1.tar.gz 得到
│   │   └── solverbox_entry.exe         主程序（在 .dist 目录内）
│   └── config.toml                     服务配置（由 .env 生成，见下）
├── dist/
│   ├── algo-windows-v1.1.tar.gz        ← Windows 用这个（119MB）
│   └── algo-linux-v1.1.tar.gz          ← Linux 用那个（132MB）
├── team/                               业务系统（从 GitLab 对应仓 clone）
│   ├── backend/
│   └── frontend/
├── .env                                本项目唯一配置入口（从 .env.example 复制）
├── start-algorithm.bat                 起算法服务
├── start-team.bat                      起业务系统
└── start-all.bat                       一键起两个（推荐）
```

> **注意**：Windows 部署用的是 **Windows 包**（`dist/algo-windows-v1.1.tar.gz`）。
> 包内是完整的 `solverbox_entry.dist/` 目录（主程序 + 全部依赖，806 个文件），
> **不要只拿 exe**，缺依赖会报 DLL 找不到。
> 两个包都用 Git LFS 托管在本仓 `dist/` 下，clone 时自动下载（需装 git-lfs）。
> 详细步骤与 MD5 见 [dist/README.md](../dist/README.md)。

```powershell
# 解压（Win10/11 自带 tar；或用 7-Zip / Bandizip 右键解压）
tar -xzf dist\algo-windows-v1.1.tar.gz -C algorithm\
```

## 三、配置

把 `.env.example` 复制为 `.env`，按实际环境填写：

```ini
# ── 算法服务 ──
SOLVERBOX_PORT=8801
SOLVERBOX_HOME=./algorithm/runtime

# Oracle（仅 result_target.mode=oracle 时需要）
SOLVERBOX_ORACLE_DSN=用户名:密码@主机:1521/服务名
SOLVERBOX_ORACLE_LIB_DIR=C:\oracle\instantclient_19_32
SOLVERBOX_ORACLE_SCHEMA=OMNI

# ── 业务系统 ──
OMNIROUTE_SOLVER=remote
OMNIROUTE_REMOTE_URL=http://127.0.0.1:8801
OMNIROUTE_REMOTE_TIER=standard
OMNIROUTE_OMNI_DSN=同上
```

> `.env` 里有账号密码，**不要提交到 Git**（已列入 .gitignore）。

## 四、启动

### 方式一：一键（推荐）

双击 `start-all.bat`。它会：
1. 启动算法服务（8801）
2. 轮询 `/v1/health` 直到返回 `ok`
3. 启动业务系统（8765 + 5173）
4. 自动打开浏览器

### 方式二：分别启动

```
双击 start-algorithm.bat     → 等窗口显示 "health ok"
双击 start-team.bat          → 等窗口显示 "Uvicorn running"
```

顺序必须是**先算法、后业务**；业务系统启动时不会等到算法就绪，
但第一次点求解如果算法没起来，会报连接失败（不致命，重试即可）。

## 五、验证

```powershell
# 1. 算法服务健康
curl http://127.0.0.1:8801/v1/health
# 期望：{"status":"ok","ledger":"ok","oracle":"ok"}   （未配 Oracle 时 oracle 为 "skip"）

# 2. 能力清单
curl http://127.0.0.1:8801/v1/capabilities
# 期望：三档 profiles（fast / standard / optimal）

# 3. 业务系统
curl http://127.0.0.1:8765/health
# 期望：HTTP 200

# 4. 页面
浏览器打开 http://localhost:5173
```

然后建一个计划、选几单、点求解，能出结果就说明整链路通了。

## 六、端口与防火墙

### 默认行为（同机部署，推荐）

算法服务默认 **只监听 `127.0.0.1:8801`**，即只有本机能访问：
- ✅ 不触发 Windows 防火墙弹窗
- ✅ 不会无意中把算法服务暴露到局域网
- ✅ 业务系统（同机）通过 `http://127.0.0.1:8801` 正常调用

**如果算法服务和业务系统装在同一台机器上，这一节你什么都不用做。**

### 需要别的机器访问时（跨机部署）

两种情况必须显式处理，**否则外部连不上**：

**① 让算法服务监听全部网卡**

在 `.env` 里设：
```ini
SOLVERBOX_HOST=0.0.0.0
```
（业务系统那边把 `OMNIROUTE_REMOTE_URL` 改成 `http://<这台机器的IP>:8801`）

**② 打开 Windows 防火墙端口**

双击 `添加防火墙规则_Windows.bat`（**右键 → 以管理员身份运行**），
会为 8801 / 8765 / 5173 添加入站允许规则。只需跑一次。

### ⚠️ Windows Server 部署必读

**Windows Server 上防火墙弹窗根本不会出现**（无交互桌面），
所以你**必须手动跑一次防火墙规则脚本**，否则：

```
本机 curl 127.0.0.1:8801  → 通      ← 看起来一切正常
别的机器访问                → 连不上  ← 实际不可用
日志里                      → 什么错都没有
```

这是最难排查的故障类型。**部署到服务器时，先跑防火墙脚本，再启动服务。**

### 验证端口是否对外可达

```powershell
# 本机看监听地址：127.0.0.1 = 仅本机；0.0.0.0 = 全部网卡
netstat -ano | findstr :8801

# 从另一台机器测
curl http://<这台机器IP>:8801/v1/health
```

## 七、停止

```
双击 stop-all.bat
（或直接关掉两个黑窗口）
```

算法服务无状态，随时可以强杀；业务系统的求解任务如果正在跑，强杀会留下
`RUNNING` 状态的任务，下次启动后约 5 分钟租约到期会自动回收。

## 七、常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `start-algorithm.bat` 一闪就退 | `.env` 没配 或 8801 被占用 | 在 cmd 里手动运行看报错；`netstat -ano \| findstr 8801` 查占用 |
| health 返回 `oracle: error` | Oracle 连接失败（VPN 断开/DNS/账号） | 先用 sqlplus 验证 DSN；确认 VPN 已连 |
| 点求解报「连接算法服务失败」 | 算法服务没起 或 端口不对 | 确认 8801 在监听；核对 `OMNIROUTE_REMOTE_URL` |
| 求解很慢（>30 秒） | 用的是对方内置贪心算法，不是本服务 | 确认 `OMNIROUTE_SOLVER=remote` 已生效（看后端日志"求解器：RemoteSolver"） |
| 页面打不开 | 前端只监听 IPv6 或端口被占 | 用 `http://localhost:5173`（不用 127.0.0.1）；查 5173 占用 |
| 结果里大量「未安排·无可用路线」 | 订单缺少出发城市等必填字段 | 见「结果字段说明 · 未安排原因」；根因是上游数据不全 |

## 八、性能参考

单机、1 万单、`standard` 档：

| 阶段 | 耗时 |
|---|---|
| 读取计划快照 | 2~3 秒（CLOB JSON 逐条解析） |
| 求解 | 2~5 秒 |
| 写入结果 | 约 1 秒 |
| **后端合计** | **约 6~9 秒** |
| 页面显示（含轮询+渲染） | 再加 3~5 秒 |

50 万单需要约 2.5 GB 内存、50 秒左右，建议分批或走写库模式。
