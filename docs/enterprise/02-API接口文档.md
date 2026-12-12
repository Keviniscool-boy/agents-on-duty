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
- `order_cards`：仅当本轮调用了订单工具，携带**工具返回的结构化结果**；无结构化数据时为空数组（前端保持纯文本，不从自然语言猜金额）。
- 新版网页提交 `message_id`：1–64 位字母、数字、下划线或连字符，同会话内标识一条消息。重试必须保持 `session_id`、`message_id` 和原文一致；同编号不同内容返回 409。消息先入 MySQL 再执行 Agent，完成后保存回复供重复请求直接返回。
- 旧客户端不传 `message_id` 仍可调用，但保留旧的成功后写历史行为，不享有消息级重试保障。需要可靠重试的调用方应同时生成并传入两个 ID。
- 错误：403 会话归属冲突；409 等待人工审核 / 轮次占用 / 消息编号内容冲突；503 消息存储暂不可用或尚未确认入库；500 明确报"Agent 处理失败，请稍后重试"（不伪装成功）。

### POST /api/chat/stream（SSE，推荐）· 登录
事件流（`data: {JSON}\n\n`）：

| event | 载荷 | 说明 |
|---|---|---|
| session | `{"session_id"}` | 建立会话 |
| status | `{"node","message"}` | 节点级阶段（中文，如"正在查询知识库"） |
| final | ChatResponse 全量 | 最终答复（含 order_cards / trace_id） |
| error | `{"message"}` | 处理失败/超时；**客户端保留用户输入并提供重试** |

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
- 旧 `/api/history/{session_id}` 仍保留最近消息合并行为；模型输入最多读取最近 20 条历史，再加入当前消息。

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

消息字段：`id / sender_role(user|agent) / sender_name / content / created_at`。

处理记录字段：`id / action(claim|release|resolve) / operator_id / operator / previous_owner_id / created_at`，仅工作台可读。已解决工单双方只读；继续求助需新会话转人工。队列规模、对话分页及自动派单仍待单独改进，不承诺多机共享 SQLite。

确定性转人工：聊天中发送"转人工 / 人工客服 / 找人工 / 转接人工"等表达 → 系统直接建单
（不经模型），答复含工单号与当前状态；同会话重试返回原单（幂等）。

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
