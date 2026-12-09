# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| POST | /v1/completions/pending | impression_id、item_id，可选 request_key，登记待确认完成约定 |
| POST | /v1/completions/decide | request_key、decision(completed/rejected)，重试只生效一次 |
| GET | /v1/handover | 可选 old_generation、new_generation，默认取当前发布与其父代，返回精确升降与排课建议 |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。

## 完成约定与交班判定

完成率保留分子分母，用交叉相乘做精确比较，浮点 `rate` 仅用于展示；因此展示小数相同的两个版本
（如 1999/2000 与 2000/2001）也能报准升降，不会误报持平。

`/v1/completions/pending` 在曝光回执上登记待确认约定，并绑定推荐发生的 `generation`。学员稍后
调用 `/v1/completions/decide` 确认时，即使系统已发布更新代次，完成回执仍写入约定绑定的旧代次，
归回推荐当时的版本。约定在确认前不计入完成率分母；`decide` 与 `pending` 都按幂等键去重，
重复请求回放原结果且只产生一次审计事件。

`/v1/handover` 返回 `verdict`(higher/lower/flat/unknown)、`exact_difference`、待确认数量和
`scheduling` 建议：占优明确且待确认结果无法翻转时 `select`；待确认可能翻转或打破持平时 `hold`；
精确持平或回执不足时 `select_either`。存在待确认约定时附 `flip_preview`，给出全部确认后的预案。
该接口为只读短事务，支持交班时多人并发查询。
