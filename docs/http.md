# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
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

## 到柜询问分拨（/v1/dispatch）

一张单代表一次到柜询问；同一张单因信号差在多台柜机上重发仍沿用原单号，不另开新单。
拒收率的分母只数实际到柜询问单，扫码重试只追加 `dispatch_scans` 记录。写动作必须带
`Idempotency-Key`，同账号同键同内容重放读回首答，不会产生第二张单、第二次拒收或第二条审计。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| POST | /v1/dispatch/inquiries | ticket_no、barrel_serial、terminal_id、可选 shift_id；同号重发只记扫码 |
| POST | /v1/dispatch/rejections | ticket_no、可选 shift_id；拒收补登，同记录重试不新增拒收 |
| POST | /v1/dispatch/suspensions | terminal_id、reason、可选 shift_id；停收生效后不再派往该柜机（需 edit） |
| POST | /v1/dispatch/reroutes | ticket_no、destination、confirmed_by=cabinet/teller；沿用原单号，不另算询问 |
| GET | /v1/dispatch/tickets | ticket_no；同号查询，答复新去向是否已确认及旧纸单可办事项 paper_can |
| GET | /v1/dispatch/stats | 可选 shift_id；当班实际到柜询问数、拒收数与拒收率（含停收后分段） |
| GET | /v1/dispatch/audit | after；分拨写操作审计（需 audit 权限） |

停收后到达的询问被劝离（status=closed、inquiry_counted=false），答复的 guidance 不会再把司机
导向已停收柜机，而是给出仍有空位的备选回收点。柜机当场确认与柜员核纸单确认的改去向都沿用原单号。
`stats.after_suspension` 以停收边界划分：停收后零张新单、零次新增拒收；迟到拒收补登在停收前已开的
旧单上，把整班拒收率从 50% 推到 100%，但不计入停收后分段。

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。

## 变更发布

导入采用按记录单调递增的序列号。同序列重放只允许内容完全相同。撤回使用 withdrawn=true。
把一页的 ceiling 和返回的 after 带到下一页，可以稳定遍历一次相同的草稿输入区间。

线上返回 generation、revision 和 snapshot，可复核实际使用的发布、策略和文档快照。
预览在同一事务上读取草稿输入和策略。发布可以比较 expected_high_water、expected_checksum 或 expected_preview_checksum。
同时指定 examples 和 require_match=true 时，发布要求每条业务样例命中预期首条结果。
发生写竞争时，先读当前发布，再由操作人决定是否重新提交。

回滚使用目标历史版本的成员范围，在里面使用现行记录和现行策略。已撤回的数据继续保持撤回。

可观察查询把命中结果挂到当时的 generation。回执只接受实际曝光的条目及同一身份，重复事件计一次。

如果导入草稿或回滚后的在线成员范围与输入不一致，业务操作返回版本冲突。发布员明确发布后，业务操作才会继续。
