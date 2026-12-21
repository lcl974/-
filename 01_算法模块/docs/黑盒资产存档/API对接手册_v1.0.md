# 物流网络规划算法服务 · API 对接手册

> 版本 v1.0　2026-11-24
> 配套：《算法服务能力说明》《结果字段说明》
> 服务地址示例：`http://<算法服务地址>:<端口>`（部署时确定）

---

## 一、总体约定

| 项 | 约定 |
|---|---|
| 协议 | HTTP/1.1，JSON（UTF-8） |
| 版本 | 路径带 `/v1`，后续升级走 `/v2`，`/v1` 保持兼容 |
| 时间 | ISO 8601，带时区，如 `2026-11-24T14:30:00+08:00` |
| 金额 | 单位：元，两位小数 |
| 标识 | 所有任务有唯一 `task_id`，由服务生成 |
| 幂等 | 相同 `client_request_id` 重复提交，返回第一次的任务，不重复计算 |

---

## 二、五个接口

| # | 方法与路径 | 作用 |
|---|---|---|
| 1 | `POST /v1/runs` | 提交求解任务（异步，立即返回 task_id） |
| 2 | `GET /v1/runs/{task_id}` | 查询状态与结果 |
| 3 | `POST /v1/runs/{task_id}/cancel` | 取消任务 |
| 4 | `GET /v1/capabilities` | 查询能力（档位、目标、约束、限额） |
| 5 | `GET /v1/health` | 健康检查 |

---

## 三、提交任务 `POST /v1/runs`

### 3.1 请求体

```json
{
  "run_name": "11.10-11.14 计划",
  "client_request_id": "jy-20261124-001",

  "data_profile": "json_push",

  "objective": {"type": "min_total_cost"},

  "constraints": {
    "mode_share_min": {"rail": 0.30},
    "forbidden_modes": [],
    "station_open_close": []
  },

  "options": {
    "algorithm": "standard",
    "time_limit_s": 600,
    "gap": 0.005,
    "priority": "normal"
  },

  "orders": [ ... ],
  "routes": [ ... ]
}
```

### 3.2 字段说明

| 字段 | 必填 | 说明 |
|---|---|---|
| `run_name` | ✅ | 运行名称，1~100 字，用于识别 |
| `client_request_id` | ✅ | 调用方自定义请求号，**幂等键**，重复提交不重复计算 |
| `data_profile` | ✅ | 数据来源：`json_push` / `v1_excel` / `v2_oracle` |
| `objective.type` | ✅ | 目标：`min_total_cost` / `min_total_otd` / `min_weighted` |
| `objective.weights` | ⭕ | `min_weighted` 时必填，如 `{"cost":0.7,"otd":0.3}` |
| `constraints` | ⭕ | 业务约束，见第五节 |
| `options.algorithm` | ⭕ | 档位：`fast` / `standard` / `optimal` / `auto`，默认 `standard` |
| `options.time_limit_s` | ⭕ | 超时秒数，1~1800，默认按档位 |
| `options.gap` | ⭕ | 最优性间隙，**仅 `standard` 档有效**，如 0.005 = 0.5%。`optimal` 档没有相对间隙概念，给它传 gap 会返回 400，请用 `time_limit_s` 控制搜索时长 |
| `options.priority` | ⭕ | `normal` / `high`，`high` 可插队 |
| `orders` | ⭕* | `data_profile=json_push` 时必填 |
| `routes` | ⭕* | 同上 |
| `data_source` | ⭕* | `data_profile=v2_oracle` 时必填（取数说明） |
| `dataset_id` | ⭕* | `data_profile=v1_excel` 时必填（先上传得到） |

\* 按 `data_profile` 三选一。

### 3.3 响应（202 Accepted）

```json
{
  "task_id": "run_20261124_ab12",
  "status": "queued",
  "queue_position": 1,
  "estimated_wait_s": 0,
  "submitted_at": "2026-11-24T14:30:00+08:00"
}
```

排队时 `queue_position` 表示前面有几个任务，`estimated_wait_s` 是预计等待秒数。

---

## 四、查询任务 `GET /v1/runs/{task_id}`

### 4.1 运行中

```json
{
  "task_id": "run_20261124_ab12",
  "status": "running",
  "progress": {"stage": "求解中", "percent": 45, "elapsed_s": 12.3}
}
```

### 4.2 已完成

```json
{
  "task_id": "run_20261124_ab12",
  "status": "done",
  "summary": {
    "total_orders": 10864,
    "assigned": 9374,
    "unassigned": 1490,
    "total_cost": 5997137.65,
    "total_units": 26000,
    "rail_share": 0.8258,
    "engine_tier": "standard"
  },
  "result": {
    "decisions": [
      {
        "order_code": "SM1201", "route_id": "RCD-0231", "mode": "rail",
        "cost": 2480.00,
        "planned_depart": "2026-11-11T08:00:00+08:00",
        "planned_arrive": "2026-11-13T20:00:00+08:00",
        "on_time": true, "late_hours": 0
      }
    ],
    "unassigned": [
      {
        "order_code": "SM3391", "reason": "deadline_missed",
        "gap_hours": 5.5, "expedite_needed_pct": 18.3, "rescuable": true
      }
    ],
    "mode_summary": [
      {"mode": "rail", "orders": 3680, "units": 7400, "cost": 9100000.00, "share": 0.34}
    ],
    "infeasible_report": {"by_reason": {"deadline_missed": 1294, "no_route": 196}},
    "pref_report": [
      {"order_code": "SM2001", "preferred": "rail", "chosen": "road", "reason": "rail_capacity"}
    ]
  },
  "meta": {
    "solve_status": "optimal",
    "elapsed_s": 8.7,
    "message": "已完成求解，结果为最优方案"
  }
}
```

> `standard` 与 `optimal` 是两套独立建模，互为交叉验证：同一份数据两者给出的
> **安排数、总成本、未安排订单清单完全一致**；但逐单选到哪条路线可能不同——
> 当存在多条等价最省路线时，两者会各选一条，这是正常现象，不影响成本与可行性。

### 4.3 状态取值

| status | 含义 |
|---|---|
| `queued` | 排队中 |
| `running` | 计算中 |
| `done` | 完成（成功或部分成功，看 summary） |
| `failed` | 失败（看 error） |
| `cancelled` | 已取消 |

### 4.4 结果投递方式

| 方式 | 说明 |
|---|---|
| `api`（默认） | 结果通过本接口返回 |
| `oracle` | 结果直接写入约定表（`JY_BASE_RUN` / `JY_BASE_DECISION` / `JY_BASE_TASK`），本接口只返回摘要和 run_id |

---

## 五、业务约束字段

| 字段 | 格式 | 说明 |
|---|---|---|
| `mode_share_min` | `{"rail": 0.30}` | 各方式占比下限 |
| `forbidden_modes` | `["road"]` | 禁止的运输方式 |
| `station_open_close` | `[{"station":"芦潮港","from":"...","to":"..."}]` | 站台关闭时段 |

暂不支持（收到返回 400）：`required_modes`、`time_policy` —— 二期开放。

---

## 六、取消任务 `POST /v1/runs/{task_id}/cancel`

响应：
```json
{"task_id": "run_20261124_ab12", "status": "cancelled"}
```

| 情况 | HTTP |
|---|---|
| 排队中或计算中 | 200，取消成功 |
| 已完成 / 已取消 | 409，不能取消 |

---

## 七、能力查询 `GET /v1/capabilities`

```json
{
  "version": "1.0",
  "profiles": [
    {"key": "fast", "expected_s": 5, "precision": "approximate"},
    {"key": "standard", "expected_s": 15, "precision": "optimal"},
    {"key": "optimal", "expected_s": 60, "precision": "optimal"}
  ],
  "objectives": ["min_total_cost", "min_total_otd", "min_weighted"],
  "constraints": ["mode_share_min", "forbidden_modes", "station_open_close"],
  "limits": {"max_orders_json_push": 10000, "concurrent_tasks": 3, "max_time_limit_s": 1800}
}
```

调用方应**启动时读一次**，按返回的档位和约束来构造请求，不要硬编码。

---

## 八、健康检查 `GET /v1/health`

```json
{"status": "ok", "ledger": "ok", "version": "1.0", "time": "2026-11-24T14:43:13+08:00"}
```

`ledger` 表示内部任务台账是否可用；非 ok 时任务仍可提交但可能查不到历史。

---

## 九、错误码

| HTTP | error_code | 含义 | 处理建议 |
|---|---|---|---|
| 400 | `INVALID_ARGUMENT` | 参数缺失或格式错 | 看 message 修正 |
| 400 | `UNKNOWN_OBJECTIVE` | 未识别的目标类型 | 用 capabilities 里的值 |
| 400 | `UNKNOWN_TIER` | 未开放的计算档位 | 用 capabilities 里的档位 |
| 400 | `UNSUPPORTED_CONSTRAINT` | 暂不支持的约束 | 去掉该约束（二期开放） |
| 400 | `BAD_MODE_NAME` | 运输方式名不认识 | 用 road / rail / water |
| 404 | `TASK_NOT_FOUND` | 任务不存在 | 检查 task_id |
| 409 | `TASK_NOT_CANCELLABLE` | 任务已完成不能取消 | — |
| 429 | `QUEUE_FULL` | 排队已满 | 稍后重试 |
| 500 | `SOLVER_FAILED` | 计算异常 | 重试；持续失败联系我们 |
| 504 | `TIMEOUT` | 超过 time_limit_s | 加大超时或换档位 |

错误响应格式：
```json
{"error_code": "UNKNOWN_TIER", "message": "未识别的计算档位: 'slow'，可选 fast/standard"}
```

---

## 十、三种数据接入方式

### 10.1 json_push（小批量 / 测试，上限 1 万单）

请求体直接带 `orders` 与 `routes` 数组。

### 10.2 v2_oracle（推荐，大批量）

不传数据，传「取数说明」：

```json
"data_profile": "v2_oracle",
"data_source": {
  "dsn_ref": "omni-prod",
  "orders": {
    "view": "OMNI.JY_VIEW_ORDER",
    "filter": {"date_from": "2026-11-10", "date_to": "2026-11-14"},
    "field_map": {"order_code": "ORDER_CODE", "src_city": "SRC_CITY"}
  },
  "routes": {"view": "OMNI.JY_VIEW_ROUTE", "field_map": {"route_id": "RCD"}},
  "capacity": {"view": "OMNI.JY_BASE_ROUTE_INFO", "optional": true}
}
```

我们按视图和条件自己取数，数据不经过 HTTP。

### 10.3 v1_excel（老的三表流程）

1. `POST /v1/datasets`（multipart，三个文件）→ 返回 `dataset_id`
2. 提交任务时 `"data_profile": "v1_excel", "dataset_id": "<上一步的值>"`

---

## 十一、对接建议（给开发同学）

1. **启动时调 `/v1/capabilities`**，按返回内容构造请求，别硬编码档位和约束
2. **一定要带 `client_request_id`**，网络超时重试时防止重复计算
3. **轮询间隔建议 2 秒**，最长等待 = `time_limit_s` + 60 秒
4. **不要用快速预览的结果做正式方案**（它不保证约束满足）
5. **结果投递选 oracle 模式时**，提交后即可返回，不用阻塞等待，前端刷新即可看到结果

---

## 十二、完整调用示例

```bash
# 1. 看能力
curl http://127.0.0.1:8801/v1/capabilities

# 2. 提交
curl -X POST http://127.0.0.1:8801/v1/runs \
  -H "Content-Type: application/json" \
  -d '{
    "run_name": "测试",
    "client_request_id": "test-001",
    "data_profile": "json_push",
    "objective": {"type": "min_total_cost"},
    "options": {"algorithm": "standard"},
    "orders": [...],
    "routes": [...]
  }'
# → {"task_id":"run_20261124_ab12","status":"queued",...}

# 3. 查结果
curl http://127.0.0.1:8801/v1/runs/run_20261124_ab12

# 4. 取消
curl -X POST http://127.0.0.1:8801/v1/runs/run_20261124_ab12/cancel
```
