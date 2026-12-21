# 部署说明 · Docker

> 适用：Linux / Windows（Docker Desktop）环境，容器化部署两个独立服务。

## 一、前置条件

| 项 | 要求 |
|---|---|
| Docker | 24.0+（含 compose v2 插件） |
| 内存 | 建议 8 GB 以上 |
| 架构 | linux/amd64 |
| 数据库 | Oracle（业务系统需要；需容器能访问到数据库） |

## 二、目录结构

```
算法独立版/
├── algorithm/
│   ├── Dockerfile
│   ├── solverbox_entry.dist/    解压 algo-linux-v1.1.tar.gz 得到（主程序 + 全部依赖）
│   └── config.toml
├── team/                        业务系统源码（从 GitLab 对应仓 clone）
│   ├── backend/
│   └── frontend/
├── dist/
│   ├── algo-linux-v1.1.tar.gz   ← Linux 用这个（132MB）
│   └── algo-windows-v1.1.tar.gz ← Windows 用那个（119MB）
├── .env
└── docker-compose.yml
```

> **注意**：Docker 部署用的是 **Linux 包**（`dist/algo-linux-v1.1.tar.gz`）。
> Windows 包是另一个编译产物，只在"不装 Docker、原生跑 exe"时才用。
> 两个包都用 Git LFS 托管在本仓 `dist/` 下，clone 时自动下载（需装 git-lfs）。
> 详细步骤与 MD5 见 [dist/README.md](../dist/README.md)。

```bash
# 解压 Linux 包到 algorithm/ 目录
tar xzf dist/algo-linux-v1.1.tar.gz -C algorithm/
chmod +x algorithm/solverbox_entry.dist/solverbox_entry.bin
chmod +x algorithm/solverbox_entry.dist/pulp/solverdir/cbc/linux/i64/cbc
```

## 三、配置

复制 `.env.example` 为 `.env`：

```ini
# ── 算法服务 ──
SOLVERBOX_PORT=8801
SOLVERBOX_ORACLE_DSN=用户名:密码@主机:1521/服务名
SOLVERBOX_ORACLE_LIB_DIR=/opt/oracle/instantclient
SOLVERBOX_ORACLE_SCHEMA=OMNI

# ── 业务系统 ──
OMNIROUTE_REMOTE_TIER=standard
OMNIROUTE_OMNI_DSN=同上
```

容器内 `OMNIROUTE_REMOTE_URL` 已经在 compose 里写死为 `http://algorithm:8801`
（用服务名互访，不要改成 127.0.0.1）。

> Oracle Instant Client：镜像构建时已内置 **19.19 客户端**（见下节说明）。
> 如果目标库是 19c 及以上，可以用更小的 thin 镜像（构建参数 `--build-arg USE_THIN=1`，需自行改 Dockerfile）。

### 关于 Oracle 11g（重要）

Oracle 11g **不支持 python-oracledb 的 thin 模式**（会报 `DPY-3010`），必须用 thick 模式，
也就是镜像里要有 Oracle Instant Client 的 `libclntsh.so`。

本交付的 `team/backend` 镜像已经处理好了，包含两件事：

1. **内置 Instant Client 19.19**（构建时从 Oracle 官网直链下载，解压到 `/opt/oracle/instantclient_19_19`，
   并通过 `OMNIROUTE_OMNI_LIB_DIR` 环境变量指向它）
2. **解决 libaio 命名差异**：Debian 13(trixie) 把 `libaio1` 改名 `libaio1t64`、库文件叫 `libaio.so.1t64`，
   而 Instant Client 只认 `libaio.so.1` —— Dockerfile 里建了软链接
   `libaio.so.1 → libaio.so.1t64`，否则会报「缺系统库 libaio.so.1」

> 这两个问题都是实测踩出来的（2026-11-25，Debian trixie 基础镜像）。
> 如果自行改基础镜像，请同时验证这两点。

### 关于业务表（首次部署必读）

业务系统需要 25 张表（DDL：`team/backend/config/oracle_schema.sql`），首次部署时**由 DBA 执行一次**。

表分两类：

| 类别 | 表 | 缺失后果 |
|---|---|---|
| **核心**（10 张） | PLAN / PLAN_ORDER / TASK / RUN / DECISION / ORDER / ROUTE / ALLOCATION / CONFIG_STATE / SCHEMA_VERSION | **拒绝启动**（求解主链路跑不了） |
| **附属**（15 张） | 账号权限（ACCOUNT / ROLE / MENU / SESSION 等）、场景推演（SCENARIO*）、审计、导入、几何、航次变更 | 默认也拒绝启动；可降级放行 |

**只想跑「建计划 → 求解 → 落结果」主链路、暂时不需要登录和场景推演时**，
在 `.env` 里设：

```ini
OMNIROUTE_ALLOW_MISSING_TABLES=true
```

启动日志会打印一行 WARNING 列出缺失的附属表，服务正常提供求解能力。
**核心表缺失时无论这个开关怎么设都会拒绝启动。**

> 注意：设为 true 后，登录/权限相关接口不可用（因为账号表没有），
> 如果业务系统需要登录，必须先补表。

## 四、启动

```bash
# 1. 拿到 / 放好两个目录（algorithm 二进制 + team 源码）
# 2. 配好 .env
# 3. 起服务
docker compose up -d

# 看状态
docker compose ps
docker compose logs -f algorithm
```

### 只想启动算法服务（默认）

`docker-compose.yml` 只包含算法服务一个容器，拉下来配好 `.env` 就能用：

```bash
docker compose up -d
curl http://127.0.0.1:8801/v1/health
```

### 要连业务系统一起起（完整链路）

业务系统（Team 三仓）**不在本仓**。需要先把它们克隆到 `team/` 目录下：

```bash
mkdir -p team
git clone <backend 仓地址>  team/backend
git clone <frontend 仓地址> team/frontend

docker compose -f docker-compose.full.yml up -d
```

`docker-compose.full.yml` 会起四个容器：算法、业务后端、**求解 worker**、业务前端。

⚠️ 注意 **worker 是必需的**：业务后端只负责把求解任务入队，真正计算由 worker 进程消费。
缺了它，点"求解"会永远停在 QUEUED。


启动顺序已由 `depends_on: condition: service_healthy` 保证：
业务后端会等算法服务健康检查通过才启动。

## 五、验证

```bash
# 算法服务
curl http://localhost:8801/v1/health
# {"status":"ok","ledger":"ok","oracle":"ok"}

curl http://localhost:8801/v1/capabilities

# 业务系统
curl http://localhost:8765/health

# 页面
浏览器 http://localhost:5173
```

## 六、停止与升级

```bash
docker compose down            # 停止（保留数据卷）
docker compose pull && docker compose up -d   # 升级

# 只重启算法服务（不影响业务系统在线）
docker compose restart algorithm
```

算法服务无状态，可随时重启。业务系统重启时如果有正在跑的任务，
约 5 分钟后租约到期会自动回收重试。

## 六、端口与防火墙（Linux）

### 容器内 vs 宿主机

- **容器内**：算法服务监听 `0.0.0.0:8801`（Dockerfile 已设置 `SOLVERBOX_HOST=0.0.0.0`，这是必须的）
- **宿主机**：由 `docker-compose.yml` 的端口映射决定对外暴露哪些端口
- **外层**：宿主机防火墙 / 云安全组决定谁能访问这些端口

### Linux 上同样要开端口

Linux 不弹窗，但会**安静地拒绝**，表现和 Windows Server 一模一样（本机通、外面不通）。

```bash
# CentOS / RHEL / Rocky (firewalld)
sudo firewall-cmd --permanent --add-port=8801/tcp
sudo firewall-cmd --permanent --add-port=8765/tcp
sudo firewall-cmd --permanent --add-port=5173/tcp
sudo firewall-cmd --reload
firewall-cmd --list-ports

# Ubuntu / Debian (ufw)
sudo ufw allow 8801/tcp
sudo ufw allow 8765/tcp
sudo ufw allow 5173/tcp
sudo ufw status
```

**云服务器**（阿里云/腾讯云/AWS 等）通常还有**安全组**，要在控制台额外放行，
只开防火墙是不够的。

### 只给内网用时（推荐）

如果算法服务只给同机的业务系统调用，`docker-compose.yml` 里可以改成：

```yaml
ports:
  - "127.0.0.1:8801:8801"     # 只绑定宿主机回环，外部访问不到
```

这样连防火墙都不用配，最省事也最安全。

### 验证

```bash
# 看宿主机监听的地址：0.0.0.0 = 全部网卡；127.0.0.1 = 仅本机
ss -lntp | grep 8801

# 从另一台机器测
curl http://<宿主机IP>:8801/v1/health
```

## 七、常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `algorithm` 容器不断重启 | 二进制架构不对（拿了 Windows exe）或缺少依赖库 | `docker compose logs algorithm` 看报错；确认用的是 linux 版 |
| health `oracle: error` | 容器内解析不到数据库主机 | 用 `docker exec -it <容器> ping <db-host>` 验证；Windows/Mac 上数据库若在宿主机，用 `host.docker.internal` |
| 业务后端起不来，日志等 algorithm | 算法健康检查没过 | 先单独 `docker compose logs algorithm` 排查 |
| 前端页面打开是空白 | 构建时 API 地址写错 | 检查前端构建参数里的后端地址（默认走同源代理） |
| 内存占用高 | 大批量求解 | 见「算法服务能力说明」的规模建议；容器已限 4 GB，超了会被 OOM kill |

## 八、资源建议

| 单量 | 建议内存 | 典型耗时（standard） |
|---|---|---|
| 1 万 | 1 GB | 6~9 秒 |
| 10 万 | 2 GB | 30~60 秒 |
| 50 万 | 4 GB（接近上限） | 约 50 秒（建议分批） |

`docker-compose.yml` 里已设 `mem_limit: 4g`，如经常跑 50 万单建议提高到 8 GB 或改分批。

## 九、安全建议

- 算法服务**只对内网暴露**：compose 里默认只把 8801 映射到宿主机内网，
  不建议直接暴露到公网（如必须，前面加反向代理 + 鉴权）
- `.env` 含数据库口令，权限设为 600，不要进 Git
- 服务无状态、无本地持久化，容器可以随时重建
