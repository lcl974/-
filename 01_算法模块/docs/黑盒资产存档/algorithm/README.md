# 算法服务（独立进程）

本目录放算法服务的**运行产物**与启动配置。源码不在本仓。

## 目录

```
algorithm/
├── solverbox_entry.exe           Windows 主程序      ← Release 附件
├── solverbox_entry.dist/         Windows 运行时依赖  ← Release 附件
│   或（Linux）
├── solverbox_entry               Linux 可执行文件    ← Release 附件
├── solverbox_entry.dist/         Linux 运行时依赖    ← Release 附件
├── Dockerfile                    容器构建（Linux 版）
└── config.toml                   服务配置（可选，环境变量优先）
```

## 启动方式

**Windows**：回上级目录双击 `start-algorithm.bat`
**Docker**：由上级目录 `docker-compose.yml` 构建启动

直接运行也可以（环境变量需自行设置）：

```powershell
$env:SOLVERBOX_PORT="8801"
$env:SOLVERBOX_HOME=".\runtime"
.\solverbox_entry.exe
```

## 配置优先级

```
环境变量  >  config.toml  >  内置默认值
```

常用环境变量：

| 变量 | 说明 | 默认 |
|---|---|---|
| `SOLVERBOX_PORT` | 监听端口 | 8801 |
| `SOLVERBOX_HOME` | 运行时目录（台账、日志） | ./runtime |
| `SOLVERBOX_ORACLE_DSN` | Oracle 连接串 `用户:密码@主机:端口/服务名` | 空（不连库） |
| `SOLVERBOX_ORACLE_LIB_DIR` | Instant Client 目录 | 空（thin 模式） |
| `SOLVERBOX_ORACLE_SCHEMA` | 表/序列 schema | OMNI |
| `SOLVERBOX_MAX_CONCURRENT_TASKS` | 并发求解数 | 3 |

## 端口与访问

- 只监听 `0.0.0.0:8801`，**建议仅内网可达**
- 无鉴权，依赖网络隔离；如需公网暴露请前置反向代理 + 认证

## 数据目录

`SOLVERBOX_HOME` 下会生成：
```
runtime/
├── ledger.db     任务台账（本地 SQLite，记录每次求解的输入指纹与结果摘要）
└── *.log         运行日志
```

台账可随时删除（会丢历史记录，不影响服务功能）。

## 健康检查

```bash
curl http://127.0.0.1:8801/v1/health
# {"status":"ok","ledger":"ok","oracle":"ok"}
```

`oracle` 字段：配置了 DSN 且连接正常才是 `ok`；未配置时为 `skip`；
连接失败会自愈重试（首次探测失败会丢弃连接重建一次）。

## 产物获取

二进制体积约 180 MB（Windows）/ 类似（Linux），不进 Git。
见上级目录 [dist/README.md](../dist/README.md)。
