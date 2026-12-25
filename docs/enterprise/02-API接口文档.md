# 02 · API 接口文档

Base URL：`http://<host>:8000` · 所有业务接口要求登录（见 §0） · 错误统一 `{"detail": ...}`

## 0. 认证

| 方式 | 说明 |
|---|---|
| httpOnly Cookie | 登录后自动下发 `agent_token`（SameSite=Strict，生产环境 Secure） |
| Bearer | `Authorization: Bearer <JWT>`，供脚本/评测使用 |

- 令牌携带 `jti`，登出即吊销（Cookie 与 Bearer 同时存在时两者都吊销）。
- 角色实时读库：改角色/封禁立即生效，不等 token 过期。
- 登录限流：同 IP+用户名 60 秒窗口内最多 5 次，超限 429。

## 1. 认证接口

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST | `/api/auth/register` | 无 | 用户名≥3 字符、密码≥6 位；201 返回 token+用户 |
| POST | `/api/auth/login` | 无 | 200 返回 token+用户；401 用户名或密码错误；429 限流 |
| POST | `/api/auth/logout` | 可选 | 吊销 Bearer/Cookie 携带的令牌并清 Cookie |
| GET | `/api/auth/me` | 登录 | 当前用户（含实时角色） |

## 2. 聊天

### POST /api/chat（同步）· 登录
```json
// 请求
{ "message": "查询我的订单", "session_id": "可选，缺省新建", "message_id": "可选的客户端UUID" }
// 200
{
  "response": "…最终答复…",
  "session_id": "…",
  "message_id": "…本轮消息编号…",
  "intent": "ticket_handler",
  "current_agent": "ticket_handler",
  "compliance_passed": true,
  "compliance_reason": "",
  "awaiting_human": false,
  "knowledge_decision": "",
  "handoff_required": false,
  "order_cards": [ { "order_id": "…", "status": "delivered", "amount_cents": 29900, "product": "…", "delivered_at": "…" } ],
  "trace_id": "…"
}
```
- `knowledge_sources`：本轮实际送入问答的检索来源中，仍出现在已通过检查的最终文本里的完整来源字符串，最多 3 条。拦截、暂停、改写后移除的来源不下发；不是模型自由生成的来源，也不证明每个断言均受文档支持。随消息确认记录保存，可通过重放和历史元数据恢复；旧回复可为空。
- `order_cards`：仅当本轮调用了订单工具，携带**工具返回的结构化结果**；无结构化数据时为空数组（前端保持纯文本，不从自然语言猜金额）。
- 新版网页提交 `message_id`：1–64 位字母、数字、下划线或连字符，同会话内标识一条消息。重试必须保持 `session_id`、`message_id` 和原文一致；同编号不同内容返回 409。消息先入 MySQL 再执行 Agent，完成后保存回复供重复请求直接返回。
- 未传 `message_id` 或显式传 `null` 时，服务端生成编号，同样先保存原文再执行 Agent。同步响应及 SSE 的 `session` / `final` 事件返回编号；聊天处理的 HTTP 错误响应头返回 `X-Message-Id`、`X-Session-Id`，跨域调用可读取这些头。鉴权/请求格式校验发生在聊天处理前，不保证提供重试编号。
- 收到编号后可沿用原文及两个 ID 重试；若连接在获得服务端生成编号前断开，重新省略编号提交会被视为新消息。需要可靠重试的调用方应在首次发送前同时生成并保留两个 ID。
- `message` 限 1–16000 字符，越界返回 422。必要模型输入无法放入预算时返回 413，原消息保留为可重试状态。
- 错误：403 会话归属冲突；409 等待人工审核 / 轮次占用 / 消息编号内容冲突；503 消息存储暂不可用或尚未确认入库；500 明确报"Agent 处理失败，请稍后重试"（不伪装成功）。
- 会话轮次占用的 409 带整数秒 `Retry-After`，同步聊天、SSE 建流前及工作台 prepare 一致；跨域可读取该响应头。它表示当前租约剩余时间，正在执行的请求可能提前释放，不是必须等待的处理时长或自动重发指令。重试保持原编号和原文。

### POST /api/chat/stream（SSE，推荐）· 登录
事件流（`data: {JSON}\n\n`）：

| event | 载荷 | 说明 |
|---|---|---|
| session | `{"session_id","message_id"}` | 建立会话，返回本轮重试编号 |
| status | `{"node","message"}` | 节点级阶段（中文，如"正在查询知识库"） |
| final | ChatResponse 全量 | 最终答复（含 order_cards / trace_id） |
| error | `{"message"}` | 处理失败/超时；**客户端保留用户输入并提供重试** |

模型预算超限时发送 `error`，带 `code=context_budget_exceeded`，不发送 `final`。最终结果或终止错误发出前释放会话轮锁；提前断开也完成状态与锁清理。

请求字段与同步端点一致。整体 120s 服务端兜底超时；前端另有连接期 20s / 流期静默 90s 看门狗。流建立前的校验或入库错误保留 HTTP 错误码；流建立后以 `error` 事件报告。连接结束却未收到完整 `final` 时，客户端也必须视为尚未确认回复，沿用原消息编号重试。

### GET /api/history/{session_id} · 登录
最近会话消息 + 售后通知按时间合并；仅会话归属人可读（403）。新版用户消息附带 `message_id` 和 `status`（`pending` / `failed` / `completed`），刷新后可据此提供重试入口；`pending` 表示尚未确认完成，不能据此断言执行失败。

### GET /api/sessions · 登录
当前用户会话列表（含首条消息截断标题）。

### GET /api/history/{session_id}/messages · 登录

新版网页使用的完整原文分页接口，与模型最近消息窗口独立。仅会话归属人可读。

- `limit`：每页 1–100 条，默认 30；`before`：上一页返回的 `next_cursor`，首次省略。
- 返回 `{"session_id":"…","messages":[…],"has_more":true,"next_cursor":"…"}`。每页按时间正序显示，向前翻页直到 `has_more=false`、`next_cursor=null`。
- 消息携带稳定 `history_id`；新客户端的用户消息还携带 `message_id/status`，助手消息恢复保存的订单卡片等 `meta`。人工补充信息通知与完成后的审核通知一起分页。
- 两种存储按 UTC 时间、来源、记录 ID 排序；新消息不会挤动旧页。游标绑定用户与会话，用于翻页，不充当授权凭据；不承诺跨页冻结快照。
- 错误：403 非本人；400 游标无效或属于其他会话；422 参数越界；503 任一历史存储不可用。503 时不以缓存或部分结果冒充完整历史。
- 旧 `/api/history/{session_id}` 仍保留最近消息合并行为；模型先读取最多最近 20 条历史，再加入当前消息，并按输入预算移除完整旧轮次。会话 checkpoint 中近期业务编号可作为非授权的参考提示；仍须校验归属和重新查询实时业务数据。

## 3. 订单与售后

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/api/orders` | 登录 | 本人演示订单（每账号自动配 2 单：已签收/已取消） |
| GET | `/api/orders/{id}` | 登录 | 单笔订单；404 不存在或非本人 |
| GET | `/api/refunds` | 登录 | 本人退款申请列表 |
| POST | `/api/refunds` | 登录 | 提交退款；Header `Idempotency-Key` 必填；409 重复/冲突；404 订单不存在 |
| POST | `/api/refunds/{id}/cancel` | 登录 | 撤回（若有关联暂停线程则触发恢复，`resume_pending` 表示恢复待重试） |
| POST | `/api/refunds/{id}/information` | 登录 | 客服要求补充信息时提交（工单 processing 状态） |

退款状态机：`pending_review → approved / rejected / completed / cancelled`；
同一订单仅允许一笔活跃申请（部分唯一索引强制）。

## 4. 工单（转人工闭环）

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/api/tickets` | 登录 | **仅本人的**工单；`?limit≤100&offset≥0`；稳定排序（创建时间倒序）；返回 `{"tickets":[...], "total":n}` |
| GET | `/api/workbench/tickets` | agent/admin | 工作台队列，最多 200 条；`?status=` 过滤 |
| GET | `/api/tickets/page` | 登录 | 本人工单游标分页，新版网页使用 |
| GET | `/api/workbench/tickets/page` | agent/admin | 队列游标分页；状态与负责人过滤 |
| POST | `/api/workbench/tickets/{id}/claim` | agent/admin | 原子认领；并发只有一名客服成功，同一负责人重复认领幂等 |
| POST | `/api/workbench/tickets/{id}/release` | 负责人/admin | 释放回待认领；管理员可释放他人的工单，不隐式抢单 |
| POST | `/api/workbench/tickets/{id}/status` | agent/admin | `processing` 等价认领；`resolved` 仅当前负责人可执行，已解决不可重新认领 |

工单字段：`ticket_id / title / description / status(pending|processing|resolved|…) / category / priority / user_id / username / session_id / created_at / handled_by / handled_by_id / updated_at`。

新增 `assigned_to_id / assigned_to / claimed_at` 表示当前负责人；`handled_by` 表示最近状态操作人，不代表释放后的负责人。旧版处理中工单沿用原 `handled_by_id`，缺少原负责人时允许认领补齐。

状态流转：待处理 → 认领后处理中 → 已解决；处理中可释放回待处理。非负责人操作、未认领结单、已结单回复返回 409，不存在返回 404。状态与认领/释放/结单记录在 SQLite 同一事务提交；回复的负责人检查与插入消息也在同一写事务。管理员回复与结单同样须先认领。

### 工单对话（转人工闭环的沟通通道）

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/api/tickets/{id}` | 登录（工单归属人） | 工单详情 + 最近 100 条对话（403 非本人 / 404 不存在） |
| POST | `/api/tickets/{id}/messages` | 登录（工单归属人） | 未结单时用户追问/补充，`{content}` 1-2000 字；已解决返回 409 |
| GET | `/api/workbench/tickets/{id}/messages` | agent/admin | 返回最新 `ticket`、最近 100 条 `messages` 与最近 100 条 `actions`，各记录按发生顺序返回 |
| POST | `/api/workbench/tickets/{id}/messages` | 当前负责人 | 处理中才可回复；用户在"我的工单"可见；权限由后端事务校验 |

消息字段：`id / ticket_id / sender_role(user|agent) / sender_name / content / created_at`；有客户端编号的消息另带 `message_id`，旧消息没有此字段。

处理记录字段：`id / action(claim|release|resolve) / operator_id / operator / previous_owner_id / created_at`，仅工作台可读。已解决工单双方只读；继续求助需新会话转人工。不承诺多机共享 SQLite 或自动派单。

### 新版队列与对话分页

- 两个队列 `/page` 接口均接受 `limit`（默认 30，1–100）和 `before`（上页返回的 `next_cursor`，首次省略）。返回 `{tickets, has_more, next_cursor}`，按创建时间与内部键倒序；无需一次取出全部工单。旧接口保留原上限。
- 工作台支持 `status=pending|processing|resolved`（空为全部）及 `assignment=all|mine|unassigned`。`mine` 始终使用认证客服身份；旧版 `created` 状态在新接口归为 `pending`。
- 队列游标绑定用户、客服与筛选条件；切换条件需重新读取第一页。游标不是授权凭据，每页独立鉴权；不是冻结快照，状态或负责人变化后刷新可见。
- `GET /api/tickets/{id}/messages/page` 仅工单归属人；`GET /api/workbench/tickets/{id}/messages/page` 限 agent/admin。返回 `{ticket, messages, has_more, next_cursor}`，工作台另含最近 100 条 `actions`。
- 对话 `limit` 默认 30，1–100。首次返回最新一页，按消息行号正序显示；`before`（正整数）向前读旧消息；`after`（非负整数）从该行号之后向后补取，`after=0` 可从空对话开始。两者互斥，有后续页时沿 `next_cursor` 继续直到 `has_more=false`。
- 新网页仅在对话可见时每 5 秒轮询，失败退避至最多 30 秒；每次读取 15 秒超时，恢复后跨页补齐。打开旧页保留阅读位置；列表新增或过滤变化须刷新队列。此处没有后台通知或离线消息推送。
- 客服工作台另在页面可见时每 15 秒读取当前筛选的队列最新一页，比较工单编号、状态、负责人、更新时间和分页边界，有变化只提示用户主动更新列表；失败按 30/60 秒退避，每次读取仍限 15 秒。该检查复用原分页接口与鉴权，不是全队列变更流，最新页之外的旧单变化未必触发提示。

### 工单处理记录分页（agent/admin）

`GET /api/workbench/tickets/{ticket_id}/actions/page?limit=30&before=…` 返回 `{actions, has_more, next_cursor}`。每条含 `id/action/operator_id/operator/previous_owner_id/created_at`；不为普通用户开放，即使是工单本人也返回 403，不存在的工单返回 404，存储故障返回 503。

- 默认最新 30 条，单页最多 100 条，页内按行号从早到晚。`before` 读取更早记录，`after` 从已连续取得的最大行号之后补取新记录（首次补齐可用 0）；二者互斥。游标与时间戳无关，相同时间也不会折叠。
- `next_cursor` 只在 `has_more=true` 时提供。请求持续带同一工单路径；条件始终绑定该工单，其他工单的行号不会读出其内容。这里的数字游标是位置，不是授权凭据。
- 新网页独立维护已加载处理记录；读取失败保留记录和旧页游标，手动刷新/重试仍从原位置继续。单次新记录同步最多 10 页，每页 100 条，未追平时显示继续同步入口。打开对话发现工单更新时间变化时触发同步，也可主动刷新；不是后台通知。
- 工作台对话分页可传 `include_actions=false` 省去旧的 `actions` 副本，新网页已使用。默认仍为 true，保留旧客户端最近 100 条副本的行为；旧非分页接口也不变。退款操作记录不属于本端点。
- 错误：400 无效/不匹配游标、同时传 before/after；403 非本人或角色不足；404 工单不存在；422 参数越界；503 存储暂不可用。读取失败保留已加载对话，不以空列表冒充成功。

### 回复确认与重试

两个回复 POST 均可提交 `{content, message_id}`。编号为 1–64 位字母、数字、下划线或连字符，新网页为每次新回复生成稳定编号；重试必须保留编号和原文。

- 去重范围为工单、发送角色、认证发送者 ID 与消息编号。编号绑定记录和消息在同一事务保存；并发重试只写一条。同编号改原文返回 409。
- 回复已经保存、但客户端没收到确认时，重试返回原消息；即使随后工单已释放或解决，也只重放已存结果，不产生新回复。新的回复仍执行负责人及结单状态校验。
- 写入或确认失败返回 503；新网页 15 秒确认超时后保留原文，提供手动“重试此回复”，不自动重新发送。轮询读到匹配的已存消息也能消除重试提示。
- 省略编号的旧客户端不具备消息级去重；网页待确认原文只保存在当前页面，关闭或刷新页面后不能保证找回尚未保存的回复。

确定性转人工：聊天中发送"转人工 / 人工客服 / 找人工 / 转接人工"等表达 → 系统直接建单
（不经模型），答复含工单号与当前状态；同会话重试返回原单（幂等）。

### 同页人工接续与用户侧进度（PR #38–#41）

转人工后用户留在原聊天页：显示工单号与等待 / 接待 / 结束状态，可直接留言并接收客服回复；「我的工单」入口保留。已解决工单只读，并提示在新会话转人工。

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/api/sessions/{session_id}/handoff` | 登录（会话归属人） | 返回 `{ticket}`，即本人该会话的人工服务状态；会话不属于当前用户时 403；状态存储不可用 503。响应 `Cache-Control: no-store` |
| GET | `/api/tickets/updates?ticket_id=…&ticket_id=…` | 登录 | 1-100 个工单编号，只返回当前用户自己的工单：状态、负责人和最新客服回复预览；未知与他人编号不返回，不接受客户端指定用户；数量不符 422，编号无效 400，存储不可用 503 |
| GET | `/api/refunds/updates?refund_id=…&refund_id=…` | 登录 | 1-100 个申请编号（单个 1-128 字），只返回本人申请的审核状态、客服追问与会话恢复状态；未知与他人编号不返回；编号无效 400，数量不符 422，存储不可用 503 |

- 人工服务进行中，后端拒绝该会话新的 AI 轮次并返回 409；已保存的原轮次仍可重放。
- 页面可见时每 15 秒按已加载编号分批同步，整轮期限 15 秒；失败保留原内容并退避到 30 / 60 秒，隐藏或离开时取消。新工单、新申请的发现仍需主动刷新；没有离线通知和未读计数。

## 5. 知识服务

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST | `/api/knowledge/search` | 登录 | `{query, top_k≤?, min_score}`；命中带 source/content/score；**降级态 503** `knowledge_unavailable` |
| GET | `/api/knowledge/status` | 登录 | 检索服务状态 |

## 6. 运维接口（agent/admin，普通用户 403）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/tools` | MCP 工具清单 |
| POST | `/api/tools/call` | 直调白名单工具；`user_id/session_id/idempotency_key` 服务端注入，正文伪造无效 |
| GET | `/api/metrics` | Agent 指标汇总（进程内存态，重启归零） |

## 7. 工作台（agent/admin）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/workbench/refunds` | 退款审核队列 |
| GET | `/api/workbench/refunds/{id}` | 详情：申请+订单+审计+暂停线程交接单+会话历史+操作记录 |
| POST | `/api/workbench/refunds/{id}/decision` | `approve / reject / need_info`（need_info 必填 note）→ 触发图恢复 |
| POST | `/api/workbench/refunds/{id}/resume` | 手动重试恢复（租约过期/失败后） |
| POST | `/api/workbench/refunds/{id}/prepare` | 重建"建单后、暂停前"崩溃检查点的人工审核暂停 |
| GET | `/api/workbench/refunds/page` | 退款队列游标分页（PR #41）：默认 30 条、上限 100 条；`status` 筛选，`query` 按完整退款号 / 订单号 / 用户 ID 精确搜索，`before` 为游标。游标绑定筛选条件；列表与变更摘要来自同一读取快照，带 `revision` |
| GET | `/api/workbench/refunds/updates` | 只返回队列变更摘要 `revision`（PR #40），不读取队列行；`Cache-Control: no-store`，存储失败 503 |
| GET | `/api/workbench/refunds/{id}/context/page` | 按页读取该申请关联的原始会话（PR #41）：先核对关联会话归属，默认 20 条、最多 100 条；关联会话无效 409，游标无效 400 |
| GET | `/api/workbench/tickets/{id}/context/page` | 同上，读取人工工单关联的原始会话（PR #41） |

- 详情的 `handoff_event.retry_after` 为恢复事件或会话保护的剩余秒数，取二者较大值；已完成事件为 0，不暴露内部租约 token。
- decision 返回 `resumed`、`resume_pending`、`resume_retry_after`；resume 返回 `resumed`、`pending`，租约忙碌时另带 `retry_after`。审批保存与会话恢复是两个结果，pending 不表示审批失败；没有待恢复事件时也不能将 `resumed=false,pending=false` 解读为恢复成功。
- 新版 decision 携带 `expected_revision`（取自申请详情的 `review_revision`）：其他客服已审核、客户补充材料或撤回时返回 409，不产生第二条决定。不带版本的旧请求继续兼容原状态检查。

## 8. 管理端（admin）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/admin/overview` | 退款状态分布、待处理/失败工单、账号分布 |
| GET | `/api/admin/users` | 账号列表（`role` 过滤、分页） |
| POST | `/api/admin/users/role` | 授予/变更角色（user/agent/admin）；不能移除最后一名管理员（409） |
| GET | `/api/admin/refunds` | 全量退款（分页/状态过滤） |
| GET | `/api/admin/runs` · `/api/admin/runs/{trace_id}` | 运行记录与单次 trace 明细 |
| GET | `/api/admin/audit` | 审计事件（`kind=role/compliance/node/tool/model/business`） |

## 9. 健康检查

GET `/health`（无鉴权）→ `{"status":"healthy|degraded|unknown","version":"1.0.0","knowledge_base":{...}}`

## 10. 错误码约定

| 码 | 语义 |
|---|---|
| 401 | 未登录 / 令牌过期或已吊销（前端广播 auth-expired 引导重登） |
| 403 | 已登录但越权（角色不符 / 会话不属于当前用户） |
| 404 | 资源不存在或非本人（不区分泄露存在性） |
| 409 | 状态冲突（重复提交 / 会话占用 / 等待人工审核 / 最后管理员） |
| 429 | 登录限流 |
| 500 | 明确的失败文案 + trace_id 可查；**绝不把失败包装成 200** |
| 503 | 依赖暂不可用（系统初始化中 / 知识库降级 / 恢复流程暂不可用） |


### 知识状态的评测信息

`GET /api/knowledge/status` 仍要求登录，除 `status/documents` 外返回 `corpus_fingerprint`、`configuration_fingerprint` 及模型/embedding 别名。语料指纹来自服务端实际已加载的片段、来源、元数据与生效日期；配置指纹包含模型、兼容基础地址、embedding 身份及输入/输出窗口配置。API 密钥不参与指纹，不返回基础地址或政策正文。

指纹用于拒绝不一致的对比，不是向量索引就绪证明或跨请求冻结快照；`unknown` 仍表示 embedding 尚未探测。评测前后读取指纹，变化时本批结果无效。

`status` 为 `degraded` 时另带 `error`：最近一次 Embedding 失败的 `{type, http_status, code}`，例如 `{"type": "ValueError", "http_status": 401, "code": "InvalidApiKey"}`。只有异常类型、整数状态和短错误码，不含密钥、服务地址或异常原文；之后的请求成功后该字段消失。`error` 不参与配置指纹。
