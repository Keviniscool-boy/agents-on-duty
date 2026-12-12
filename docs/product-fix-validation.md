# 产品改进逐步验证记录

## 第一步 短期聊天记忆使用部署 Redis 地址

日期：2026-12-13。

问题：API通过`ShortTermMemory()`构造短期记忆，但构造器写死`localhost:6379`，没有读取Compose注入的`REDIS_URL`。Docker内该地址指向后端容器自身，导致短期消息退回MySQL。

修改：显式构造参数优先，其次读取`REDIS_URL`，未配置时保留本机默认地址。消息双写、TTL与读取回退逻辑沿用现有行为。

验证：

- 修改前运行`python -m pytest test_short_term_config.py -q`，Compose地址场景失败，实际调用localhost；另外两项配置场景通过。
- 修改后三项配置回归通过，断言真实客户端工厂收到的地址、Redis写消息及TTL、MySQL收到消息副本、Redis命中时不读取MySQL。
- 运行`python -m pytest test_short_term_config.py test_fallback_resilience.py test_mysql_fallback.py test_working_memory.py -q`，执行完成、无失败；真实MySQL往返用例因宿主机测试连接不可用而跳过一项。存在已有langchain-community弃用告警。
- Docker启动后确认后端镜像包含修复。容器内以唯一`verify-redis-*`会话调用真实短期记忆接口：Redis与MySQL分别保存两条消息，Redis TTL在1到1800秒之间；新建Redis地址不可达的记忆实例，成功从真实MySQL读取同两条消息。
- 验证结束删除该测试会话在Redis和MySQL中的记录，并断言清理完成。没有修改已有会话。
- `git diff --check`通过。

范围：本步验证存储配置及消息双写/回退，不构成整站验收；没有验证真实模型回答质量或其余产品改进。

下一步：以同一LangGraph线程连续多轮调用，验证历史消息重复追加风险，再决定消息ID及历史组装修复方式。

## 第二步 避免每轮历史重复追加到检查点

问题：API每轮从消息存储重新构造历史消息，而图的messages使用add_messages合并。重建消息没有原消息ID，因此第二轮起会将旧消息重复追加到持久化状态。

修改：通过RemoveMessage/REMOVE_ALL_MESSAGES在新回合替换图中的消息列表，再加入本次读取的历史与当前消息。会话归属和待审核/待恢复检查仍先执行；人工审核恢复使用原有Command路径。

验证：

- 修改前新增图级回归，在第二轮复现重复历史。
- 使用真实AsyncSqliteSaver、真实API历史组装和实际Supervisor图，验证同线程12轮对话的消息内容与顺序精确等于最近历史加当前消息，超过20条消息窗口后不保留已淘汰历史。
- 另一个场景每轮关闭SQLite连接并重新构建图，再从相同checkpoint恢复，连续12轮通过。
- 两场景均使用临时SQLite和假模型，不写用户业务数据，不调用模型服务。
- `python -m pytest test_chat_context_history.py test_human_in_the_loop.py test_handoff_tickets.py test_compliance_loop.py -q`全部通过。
- `git diff --check`通过。

范围：本步消除新回合重复拼接，并在下一个正常新回合重建消息；尚未增加原文分页、摘要或token预算，也未完成失败消息先行持久化。
