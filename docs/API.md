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

## 试排联程动作

| 动作 | 输入 | 结果 |
| --- | --- | --- |
| `enroll-trial` | `trial`、`passengers`（最多 2000 人） | 每位旅客的固定分组与两组人数 |
| `trial-group` | `trial`、`passenger` | 该旅客的分组；首次查询时分配 |
| `record-outcomes` | `outcomes`（逐人回访，最多 500 条） | 接收、重复、过时或被更正的回访 |
| `record-punctuality` | `sailings`（到岛船次准点人数，最多 200 条） | 每个船次的准点名额 |
| `trial-report` | `trial` | 按船次准点人数、两组回访覆盖率与最不利分配下的比较 |

`find-journeys` 可附加 `trial` 与 `passenger`：已试排旅客按其固定分组排序（返程沿用首次分组），
组外新客仅在直达组在最不利分配下仍占优时优先推直达，随后补充 `group` 与 `ordering` 字段。
