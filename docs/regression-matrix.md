# 故障与回归矩阵

从阶段五（PR #12）的回归范围起：**可观测性 + 故障恢复 + 回归评测**，之后按阶段七（PR #15）和阶段八（PR #16–#42）在文末追加。本矩阵把路线图要求的场景映射到具体用例，避免“跑过测试”却无法解释失败原因。

## 故障场景

| 场景 | 覆盖方式 | 用例 |
|---|---|---|
| MCP 超时 | 单元测试（重试后降级本地工具） | `test_stage5.py::test_mcp_timeout_falls_back_to_local_tool` |
| MCP 幂等/降级 | 单元测试 | `test_mcp_resilience.py::test_local_ticket_create_is_idempotent`、`test_mcp_and_local_tools_share_idempotency_store` |
| LLM 非法 JSON | 单元测试（合规检查拒答） | `test_stage5.py::test_compliance_invalid_json_is_rejected` |
| Redis 不可用 | 单元测试（进程内兜底） | `test_idempotency_and_limits.py::test_working_memory_fallback_without_redis`、`test_mysql_fallback.py::test_working_memory_degrades_to_in_process_when_all_backends_down` |
| 审批后重启 | 单元测试（持久化 checkpoint 恢复） | `test_human_in_the_loop.py::test_restart_recovery_resumes_from_persistent_checkpoint`、`test_pending_outbox_survives_restart_and_resumes_once` |
| 恢复失败重试 | 单元测试 | `test_human_in_the_loop.py::test_resume_failure_is_retryable_and_notification_is_not_duplicated`、`test_checkpoint_completed_before_notice_can_be_retried` |
| 重复提交 | 单元测试（幂等键） | `test_policy_mvp.py::test_quality_after_seven_days_and_idempotent_replay`、`test_idempotency_and_limits.py::test_ticket_semantic_idempotency` |

## 回归场景

| 场景 | 覆盖方式 | 用例/套件 |
|---|---|---|
| 正常问答/退款 | pytest + RAG 评测 | `test_after_sales.py`、`test_policy_mvp.py`、`evaluation/run_rag_eval.py` |
| 越权访问 | pytest | `test_admin_audit.py::test_admin_routes_require_admin`、`test_human_in_the_loop.py::test_foreign_legacy_session_cannot_be_read_or_approved` |
| 拒答 | pytest + RAG 评测 | `test_stage4.py::test_knowledge_rag_refuses_without_results`、`rag_cases.jsonl` 的 `expected_action=refuse` |
| 转人工 | pytest + RAG 评测 | `test_stage4.py::test_knowledge_rag_refuses_without_results`（`handoff_required`）、`rag_cases.jsonl` 的 `expected_action=handoff` |
| 恢复 | pytest | 见上表“审批后重启/恢复失败重试” |
| 幂等 | pytest | 见上表“重复提交” |

## 可观测性

| 内容 | 实现 |
|---|---|
| 请求级 trace ID | `tracing/request_context.py`：每个 HTTP 请求生成/透传 `X-Trace-Id`，写入 `ChatResponse.trace_id` |
| 节点耗时 | `trace_agent_call` 写入 `admin_events.duration_ms` |
| 模型调用次数/耗时/错误 | `tracing/llm.py` 的 `TracedChatModel` 写入 `admin_events(kind=model)` 与 `AgentMetrics.model_calls` |
| 工具调用/失败/降级 | `ticket_handler` 写入 `admin_events(kind=tool)`，含 `retries/error` |
| 错误与降级原因 | 节点异常类名、工具 `error_type`、存储 `storage_degradation` 计数 |

## 阶段七补充场景（2026-11-04，feat/product-fix）

| 场景 | 覆盖方式 | 用例 |
|---|---|---|
| 运维接口越权（普通用户直调工具/指标） | 单元测试（权限矩阵） | `test_permission_matrix.py`（401/403/agent/admin 全矩阵） |
| 登出后令牌残留（Bearer/Cookie 双通道） | 单元测试 | `test_permission_matrix.py::test_logout_revokes_bearer_token`、`test_logout_with_both_cookie_and_bearer_revokes_both` |
| 转人工误路由/漏路由 | 单元测试（确定性词表） | `test_handoff_tickets.py::test_explicit_handoff_routes_deterministically`、`test_non_handoff_messages_do_not_route_to_handoff` |
| 转人工重复建单（重试/降级） | 单元测试（会话内幂等） | `test_handoff_tickets.py::test_handoff_is_idempotent_within_session` |
| 工单跨用户泄漏 | 单元测试 | `test_handoff_tickets.py::test_user_tickets_isolated_across_users`、`test_user_sees_status_after_agent_update` |
| 合规 LLM 超时/异常 | 单元 + 图级测试（降级为规则结果） | `test_compliance_resilience.py::test_llm_timeout_degrades_to_rule_result`、`test_compliance_timeout_flows_through_whole_graph` |
| 固定话术误耗合规模型 | 图级测试（零 LLM 调用） | `test_compliance_loop.py::test_fixed_fallback_skips_compliance_llm` |
| 聊天 XSS 注入 | 前端 node --test（先转义后白名单渲染） | `frontend/src/markdown.test.js` |
| 后端挂起导致前端永久等待 | 浏览器实测（docker pause）+ 看门狗逻辑 | 连接期 20s / 流期静默 90s 中止并提示重试 |
| 订单结构化数据缺失时编造 | 单元测试（仅透传可信工具结果） | `test_handoff_tickets.py::test_finalize_chat_extracts_order_cards` |
| Agent 失败后原文丢失 / 重试重复写入 | 双端点 API 测试 + 真实 MySQL 事务回滚测试 | `test_chat_delivery.py`、`test_chat_turn_store.py` |
| 后端重启后重试重复执行已完成节点 | 真实 AsyncSqliteSaver 重建图，覆盖同步与 SSE | `test_chat_delivery.py::test_retry_after_graph_restart_resumes_without_repeating_business_node` |
| SSE 提前结束却被视为成功 | 前端流协议测试 | `frontend/src/chatDelivery.test.js` |

## 阶段八补充场景（2026-12-13，PR #16–#42）

每一步的修改、证据与边界见 [持续验收记录](product-fix-validation.md)；下表只列出场景对应的回归用例。

| 场景 | 覆盖方式 | 用例 |
|---|---|---|
| 短期记忆未使用部署的 Redis 地址 | 配置回归（客户端工厂收到的地址、双写与回退） | `test_short_term_config.py::test_short_term_uses_configured_redis_and_persists_messages` |
| 历史每轮重复追加到检查点 | 图级测试（真实 AsyncSqliteSaver，12 轮） | `test_chat_context_history.py::test_chat_history_replaces_checkpoint_messages`、`test_chat_context_history.py::test_model_window_stays_bounded_when_many_human_notices_exist` |
| 失败消息丢失、同编号重试重复办理 | 存储、API 与图级测试（真实 MySQL 事务回滚，同步与 SSE） | `test_chat_turn_store.py::test_accept_rolls_back_both_turn_and_user_on_partial_failure`、`test_chat_turn_store.py::test_accept_complete_and_replay_do_not_duplicate_messages`、`test_chat_delivery.py::test_context_budget_failure_is_explicit_and_original_message_remains_retryable` |
| 合规检查之后又被模型改写 | 图级与 API 测试 | `test_final_response_compliance.py::test_composition_precedes_review_and_no_model_runs_after_review`、`test_final_response_compliance.py::test_api_never_appends_unreviewed_evidence` |
| 固定 20 条历史撑爆模型窗口 | 预算回归（裁剪完整旧轮次，不截断工具往返） | `test_model_context.py::test_budget_trims_complete_old_turns_and_keeps_current_and_instructions`、`test_model_context.py::test_current_tool_round_trip_is_never_cut_to_fit` |
| 长会话只显示最近消息 | 分页回归（真实 MySQL 原文与人工通知） | `test_history_pagination.py::test_user_can_page_through_more_than_twenty_original_messages`、`test_history_pagination.py::test_new_arrivals_do_not_shift_existing_pages` |
| 订单查询依赖模型、往返超时 | 图级与 HTTP 测试（替身拒绝任何模型调用） | `test_order_reads.py::test_own_order_list_is_returned_without_asking_for_an_order_number`、`test_order_reads.py::test_complete_graph_returns_order_data_even_when_model_is_unavailable` |
| 知识改写或重排超时、异常 | 替身模型 + 真实图 | `test_knowledge_reliability.py::test_optional_stage_falls_back_without_losing_original_query_or_candidates`、`test_knowledge_reliability.py::test_both_auxiliary_failures_still_generate_once_from_actual_search_results` |
| 知识降级时评测仍发送聊天请求 | 评测器回归（模拟状态与聊天接口） | `test_rag_evaluation_preflight.py::test_known_degraded_knowledge_skips_all_planned_chat_requests`、`test_rag_evaluation_preflight.py::test_blocked_run_reports_why_the_knowledge_base_is_degraded` |
| 降级原因泄露密钥、地址或异常原文 | 日志与输出断言 | `test_embedding_degradation.py::test_embedding_failure_is_classified_without_provider_message`、`test_knowledge_env_check.py::test_cli_failure_exits_one_and_output_hides_key_and_endpoint` |
| OpenAI 兼容 Embedding 依赖外网分词文件、失败读数误导 | 构造回归（分词编码取不到时仍以原文请求，同步与异步） | `test_embedding_provider.py::test_openai_compatible_client_sends_text_without_tokenizer`、`test_embedding_provider.py::test_openai_compatible_query_path_needs_no_tokenizer` |
| Embedding 与聊天模型不是同一家服务 | 配置回归（优先级、地址与密钥来源、空白视为未配置、预检识别独立密钥） | `test_embedding_provider.py::test_separate_embedding_service_wins_over_dashscope`、`test_embedding_provider.py::test_embedding_key_alone_keeps_chat_address`、`test_embedding_provider.py::test_blank_embedding_settings_keep_dashscope`、`test_knowledge_env_check.py::test_separate_embedding_key_alone_is_a_credential` |
| 知识库答不了时只有部分问题建议转人工 | 单元测试（拒答一律带转人工建议） | `test_stage4.py::test_refusal_always_suggests_handoff` |
| 走业务路径的问题被计为知识回答失败，或混入知识比例与耗时 | 评测器回归（分流判定、分开统计、固定集构成） | `test_knowledge_reliability.py::test_business_cases_check_routing_and_stay_out_of_knowledge_metrics`、`test_knowledge_reliability.py::test_case_expectations_accept_business_and_reject_unknown_actions` |
| 同步存储调用阻塞事件循环 | 真实锁等待与并发回归 | `test_async_storage.py::test_short_term_mysql_does_not_block_other_coroutines`、`test_auth_audit_async.py::test_health_responds_while_auth_store_is_waiting` |
| 一条 SQL 等待拖住其他会话 | 真实 MySQL 回归（锁等待、满池） | `test_mysql_pool.py::test_waiting_sql_does_not_hold_up_another_session`、`test_mysql_pool.py::test_full_pool_rejects_within_wait_budget_and_recovers` |
| 依赖已接通但不回应 | 真实 socket 超时回归 | `test_storage_timeouts.py::test_silent_dependency_returns_to_fallback_within_deadline` |
| 取消后会话锁与租约未释放 | 取消回归（原生、重复与 AnyIO 取消） | `test_handoff_cancellation.py::test_cancelled_resume_drains_worker_and_releases_its_guards`、`test_handoff_cancellation.py::test_busy_resume_does_not_release_someone_elses_outbox_lease` |
| 检查点打开或关闭途中取消 | 真实 SQLite 回归 | `test_checkpoint_lifecycle.py::test_cancelled_checkpoint_drains_owned_operation_and_closes_connection` |
| 启动失败跳过资源清理 | 生命周期回归（含真实 MCP 子进程） | `test_service_lifecycle.py::test_lifespan_releases_acquired_resources_even_when_a_later_step_fails` |
| 备份不完整、恢复覆盖已有数据 | 真实文件回归 | `test_recovery.py::test_verify_rejects_invalid_bundle_before_restore`、`test_recovery.py::test_restore_refuses_unsafe_target_without_import` |
| 进程强杀后重试无反馈 | 租约剩余时间回归 | `test_recovery_feedback.py::test_session_retry_delay_tracks_existing_lease_without_releasing_it` |
| 两名客服同时认领同一工单 | 真实并发回归 | `test_ticket_ownership.py::test_two_staff_claim_same_ticket_only_one_wins`、`test_ticket_ownership.py::test_claim_is_idempotent_and_other_staff_cannot_reply_resolve_or_release` |
| 工单队列与对话超过旧上限 | 分页回归（跨单隔离、断线补齐） | `test_ticket_pagination.py::test_queue_pages_cover_more_than_two_hundred_tickets_and_survive_new_arrival`、`test_ticket_pagination.py::test_message_pages_cover_older_and_catch_up_newer_without_cross_ticket_leaks` |
| 处理记录被截断为最近 100 条 | 事务与分页回归 | `test_ticket_action_history.py::test_full_history_survives_the_legacy_cap_and_new_actions_between_pages` |
| 同页人工接续、双客服抢单 | 存储与 HTTP 回归 | `test_conversation_handoff.py::test_session_handoff_survives_reload_and_exposes_staff_progress`、`test_conversation_handoff.py::test_two_staff_cannot_both_claim_or_reply_as_owner` |
| 退款队列变更不可见、变更后覆盖列表 | 变更标记回归 | `test_refund_queue.py::test_queue_revision_detects_new_requests_and_old_customer_updates`、`test_refund_queue.py::test_workbench_change_check_is_role_protected_small_and_reports_storage_failures` |
| 用户侧进度接口越权或无界读取 | 归属与参数上限回归 | `test_customer_ticket_updates.py::test_updates_api_requires_identity_and_never_returns_foreign_tickets_or_replies`、`test_refund_updates.py::test_refund_updates_api_hides_foreign_ids_and_rejects_unbounded_reads` |
| Windows 上租约测试间歇失败 | 同一时钟刻度内两次认领得到相同时间戳 | `test_human_in_the_loop.py::test_expired_leases_cannot_release_or_complete_new_claim` |
| 前端断线、迟到响应与草稿丢失 | 前端 node --test | `frontend/src/chatDelivery.test.js`、`ticketDelivery.test.js`、`historyPages.test.js`、`customerTickets.test.js`、`refundProgress.test.js`、`refundQueue.test.js`、`recoveryFeedback.test.js` |
| 真实浏览器与容器重建 | CI `reception` job（浏览器 13 项 + 服务 13 项） | 见 [接待验收手册](reception-reliability.md) |

## 版本化评测

- 套件版本：`evaluation/suite.py::SUITE_VERSION`（当前 `2026.11-stage5`）。
- 清单：`evaluation/manifest.json`（套件、case 文件、场景、回归矩阵路径）。
- 报告：`evaluation/run_stage5_suite.py` 写出 `evaluation/results/stage5-latest.json`，包含运行环境、模型/embedding 配置、样本规模、逐条结果与失败案例。
- 前后对照：`evaluation/compare.py` 仅在 `suite_version` + `model`/`embedding_model`/`embedding_provider` 一致时输出 delta。新版知识评测报告还要求评测完整、前后环境一致、配置指纹与数据集 / 语料指纹相同；不完整的报告不能参与比较。
