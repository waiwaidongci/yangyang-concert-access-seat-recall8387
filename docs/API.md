# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 电梯路线

| 动作 | 用途 |
| --- | --- |
| `publish-elevator-plan` | 按演出发布不可变的电梯方案（班次名额、各座区路线） |
| `elevator-plan` | 读取生效方案及每个班次的剩余轮椅名额 |
| `elevator-plan-history` | 列出方案版本历史 |
| `validate-access-leg` | 标记某个班次已验票（可只指定一段，或全部未验票班次） |

发布方案时校验：班次到达晚于出发；换乘间隔足够赶上下一班；路线终点在开场前到达。版本和生效日期只能前进，同一版本内容不可改写。

`find-accessible-seats` 的每个结果在 `elevator` 字段给出推荐路线（`route`、`legs`、`transfers`、`arrival_buffer`），`elevator_plan` 给出方案版本。没有方案时不推路线，保持原有行为。占位 `hold-access-seats` 会把路线写进回执的 `result.reservation.route`，并在同一事务里占用各班次的轮椅名额；任一段名额不足则整单以 `409 route_capacity` 失败。

`release-access-hold` 仍撤销连座，同时只把未验票班次的名额退回；已验票班次保持占用。同一回执重复撤销不会重复退回。
