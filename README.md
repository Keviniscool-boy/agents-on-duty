<div align="center">

# Agents on Duty

_一个能转人工、继续处理售后申请的 LangGraph 客服 Agent_

[![Python](https://img.shields.io/badge/python-3.12%2B-blue)](https://www.python.org)
[![LangGraph](https://img.shields.io/badge/LangGraph-orchestration-77C5A3)](https://langchain-ai.github.io/langgraph/)
[![React](https://img.shields.io/badge/react-19-61dafb)](https://react.dev)
[![Docker](https://img.shields.io/badge/docker-compose-2496ED)](https://docs.docker.com/compose/)

[快速开始](#-快速开始) · [看运行过程](#-一条消息如何流转) · [架构](#-系统架构) · [设计决策](#-设计决策-faq) · [测试](#-测试)

**简体中文** | [English](README.en.md)

</div>

---

## 📖 项目介绍

Agents on Duty 是一个可运行的客服 Agent 学习项目。它可以回答知识库问题、查询演示订单并受理退款申请；遇到需要人工判断的售后请求时，流程会暂停，交给客服审核，再根据审核结果继续处理。

用户可以查看订单和申请状态；客服可以在工作台查看交接信息、要求补充资料、批准或拒绝申请。项目适合想了解 Agent 编排、人工接管和故障恢复的开发者。

> **演示边界：**订单和退款使用模拟数据，审核通过不代表已执行退款；知识库、合规规则和权限机制仍需要完善，不可直接用于生产。

> [!TIP]
> **想深挖这个项目？** 完整版介绍在 [docs/project-intro.zh.md](docs/project-intro.zh.md)：
> 一条消息的 8 步完整旅程（带代码位置）· 技术选型对照表 · **面试官视角的 22 个问题与答题要点** · 三分钟开场话术。
> 可以从问题跳到相应代码，核查设计取舍。

## 🎯 已实现的能力

- **订单与售后** —— 聊天查询本人的演示订单并显示订单卡片，支持提交或撤回退款申请，自动看到审核结果和补充信息要求；更新失败保留记录，已成功的操作不会因刷新失败误报。
- **人工客服工作台** —— 转人工后留在原聊天页收发回复，刷新可恢复；客服可查看原始会话、认领、交接和结单。退款支持分页筛选，过期审核被拒绝并保留草稿。
- **暂停与恢复** —— 聊天中的退款申请进入人工审核；决定落库后恢复对应流程，恢复失败可在工作台重试。
- **管理员工作区** —— 管理账号角色，按状态查看退款工单，查看 Agent 运行明细（节点 / 工具 / 失败 / 降级）与审计日志（角色 / 合规 / 售后操作），并统计待处理与失败工单。
- **知识库问答** —— 售后/会员/物流等政策按版本、生效日期和发布状态管理；向量+关键词混合检索并展示来源片段，检索不到或置信度不足时拒答并建议转人工。
- **Pi 知识助手实验** —— 独立实验目录用 Pi Agent 通过稳定知识 API/MCP 做多来源检索与引用；业务工作流仍由 LangGraph 控制，暂不扩大使用范围。

- **业务编排与合规** —— Supervisor 分流请求，回答和知识库引用先组装，再经过规则和模型检查；通过后直接发送，未通过时重写或使用固定安全提示。问候等固定话术只走规则检查。
- **工具与故障处理** —— MCP 调用失败时可使用本地备用工具；对话与工作上下文支持存储降级。
- **备份与恢复** —— 单机 Compose 支持停写备份、完整性校验和新环境恢复；账号、聊天、工单与待审批流程一起保留。[操作手册](docs/backup-recovery.md)
- **身份与可观测性** —— 账号、角色和会话归属校验；每个请求带 `X-Trace-Id`，记录节点/工具/模型调用、错误与降级原因；SSE 展示处理进度，运维面板展示 Agent 指标与审计。
- **测试与回归** —— 版本化评测套件，以及断线重试、人工接待、容器重建和并发接单验收；CI 含独立隔离服务测试。[复跑故障验收](docs/reception-reliability.md)

## 🚀 快速开始

> [!TIP]
> 需要 Docker、一个 OpenAI 兼容的聊天模型，以及一个 embedding 服务——配置 `DASHSCOPE_API_KEY` 走阿里云原生接口，或走任何 OpenAI 兼容接口（默认复用 `OPENAI_BASE_URL`，可用 `EMBEDDING_BASE_URL` / `EMBEDDING_API_KEY` 单独指定）。首次启动会为 `knowledge_base/` 中的政策文档生成向量索引。

Embedding 服务故障时，知识库问答会提示暂不可用。启动时索引更新失败会保留原索引但暂停知识检索；服务恢复后需重启以重试建库。`/health` 展示最近一次观察到的知识库状态，并非对所有依赖的实时探测。

```bash
# 1. 配置环境变量
git clone https://github.com/Keviniscool-boy/agents-on-duty.git
cd agents-on-duty
cp .env.example .env
#    编辑 .env，至少填写：
#    OPENAI_API_KEY / OPENAI_BASE_URL / MODEL_NAME
#    EMBEDDING 服务凭据（DASHSCOPE_API_KEY，或 EMBEDDING_BASE_URL / EMBEDDING_API_KEY）、
#    MYSQL_PASSWORD、JWT_SECRET_KEY
#    若 8080 已被占用，把 FRONTEND_PORT 改成 8081

# 2. 一键启动
docker compose up --build -d

# 3. 浏览器打开 http://localhost:8080（或设置的 FRONTEND_PORT）
#    注册账号后开始对话或查看演示订单
```

### 体验人工接管

1. 注册并登录账号，打开「订单售后」查看演示订单。
2. 在终端执行 `docker compose exec app python -m auth.bootstrap_admin <用户名>`，再刷新页面，即可使用客服工作台。
3. 在聊天中申请退款会进入退款审核队列；发送「转人工 / 找人工 / 转接人工客服」等表达会**确定性**创建人工工单（不经过模型判断，秒级返回工单号）。客服在「客服工作台 → 人工工单」认领后回复、标记解决；用户留在原聊天页留言并查看回复，刷新后恢复当前会话；「订单售后 → 我的工单」仍可查看。已解决工单只读，继续求助请在新会话转人工。

### 角色与权限

| 接口 | 未认证 | 普通用户 | 客服(agent) | 管理员(admin) |
|---|---|---|---|---|
| 聊天 / 订单 / 售后 / 我的工单 (`/api/tickets`) | 401 | ✅（仅本人数据） | ✅ | ✅ |
| 工作台队列与处理 (`/api/workbench/*`) | 401 | 403 | ✅ | ✅ |
| 运维接口 (`/api/tools`、`/api/tools/call`、`/api/metrics`) | 401 | 403 | ✅ | ✅ |
| 管理员接口 (`/api/admin/*`) | 401 | 403 | 403 | ✅ |

前端按角色隐藏无权入口（如普通用户看不到「运维面板」），但后端角色校验是真正的防线；回归测试见 `test_permission_matrix.py`。工单归属认证身份，用户只能查询自己的工单。

聊天中创建的申请会暂停 Agent 流程；售后页面直接创建的申请没有关联聊天线程。两者均为演示，不会产生真实退款。角色设置与故障恢复说明见 [售后业务说明](docs/after-sales.md)。

管理员工作区中的角色变更和售后操作记录与业务写入保持事务一致；Agent 运行记录为尽力写入的元数据，仅覆盖启用后的执行，不包含聊天正文，合规命中只记录固定代码（如 `pii`、`forbidden_term`）而不落库原文。当前使用单机 SQLite，不能替代生产环境的完整审计系统。

## 🛠️ 后续方向

路线图阶段一至八均已合并。知识问答已有首轮真实基线（单次 36 题：通过 27、失败 9，失败已逐条归因，见 [知识问答评测](docs/knowledge-evaluation.md)）。后续重点：

- 按归因处理基线暴露的问题——确定性分流误伤政策问题、改写与重排的等待上限、拒答是否附带转人工，再用相同题目重复 3 次取稳定结果，然后运行 Pi 与 LangGraph RAG 的对比，并补充断言级的引用/结论对应验证；
- 知识库发布与权限管理；明确真实业务系统的接入边界，以及单机或多实例的部署目标，再决定改造；
- 保持 Pi 只作为知识问答实验，退款、审批、权限、幂等和审计继续由 LangGraph + FastAPI 负责。

具体计划见 [优化路线图](docs/optimization-roadmap.md)。

## 🔎 一条消息如何流转

试试这三个问题，观察界面显示的 Agent 节点：

| 你问 | 谁来接 | 你会看到 |
|---|---|---|
| 「商品签收后几天内可以退货？」 | 📚 知识库 RAG | FAISS 检索 → 合规通过 |
| 「查询我的订单」 | 🎫 业务办理 | MCP 工具调用 → 合规检查 |
| 「写一段小说」 | 💬 兜底应答 | 进入兜底节点 |

订单和退款申请使用按账户隔离的演示数据。询问「查询我的订单」可获取演示订单号；符合演示规则的订单可提交退款申请，申请仅进入待审核状态，不会执行真实退款。

演示规则：普通商品无理由退货须在签收后 7 天内申请；质量问题不套用该期限，进入人工审核。商品分类、时间或申请类型无法确认时也转人工。同一订单的待审核申请会防止重复创建；撤回后可以重新申请。接口与恢复细节见 [售后业务说明](docs/after-sales.md)。

<details>
<summary><b>不用 Docker，手动部署</b></summary>

```bash
# 后端（Python 3.12+，需要本机 MySQL 与 Redis）
pip install -r requirements-dev.txt
uvicorn api.main:app --port 8000

# 前端
cd frontend && npm install && npm run dev   # http://localhost:5173
```

环境变量名见 [`.env.example`](.env.example)。本机还需启动 MySQL；Redis 不可达时可降级，但会增加访问 MySQL 的压力。
</details>

## 🏗️ 系统架构

```mermaid
flowchart TD
    U["用户消息"] --> S{"supervisor_route<br/>意图路由"}
    S -->|"知识库问题"| K["knowledge_rag<br/>FAISS 检索问答"]
    S -->|"订单 / 工单"| T["ticket_handler<br/>MCP 工具调用"]
    S -->|"无关 / 危险"| F["fallback<br/>兜底应答"]
    K --> SYN["synthesize<br/>组装回答与引用"]
    T -->|"一般业务"| SYN
    T -->|"退款申请"| H["human_review<br/>等待人工审核"]
    H --> SYN
    F --> SYN
    SYN --> C{"compliance_checker<br/>检查完整待发文本"}
    C -->|"✓ 通过"| E(["END"])
    C -->|"✗ 不合规，重试 < 2 次"| R["rewrite<br/>带违规原因重写"]
    R --> C
    C -->|"重试耗尽 / 人工决定被拦截"| B["固定安全提示"]
    B --> E

    style R fill:#fdf6e7,stroke:#92600a
    style C fill:#eef3f8,stroke:#2f5d8a
```

## 🧠 三层记忆与降级

> [!NOTE]
> 对话、工作上下文和知识库是三种不同的记忆。下表也列出与它们配合的持久化数据。

| 数据 | 第一选择 | 兜底 | 寿命 |
|---|---|---|---|
| 模型最近消息窗口 | Redis（30 min TTL） | MySQL → 进程内 | 最近 20 条历史消息 |
| 用户翻阅完整历史 | MySQL 原文 + SQLite 人工通知 | 读取失败明确报错，可重试 | 持久化，按游标分页 |
| 路由 / 合规上下文 | Redis（24 h TTL） | MySQL → 进程内 | 会话级 |
| 用户账户、会话归属 | SQLite | — | 永久 |
| LangGraph 断点 | AsyncSqliteSaver | 启动失败 | 持久化不可用时拒绝启动 |
| 工单幂等记录 | SQLite | — | 永久 |
| 演示订单 / 退款申请 | SQLite | — | 按账户隔离；持久化演示数据 |

- MySQL 是兜底数据源 → **硬依赖**，启动自检失败直接拒绝启动
- Redis 是热缓存 → 运行中不可达时尝试 MySQL，再退进程内；内存兜底不跨进程或重启
- 所有落 MySQL 的上下文都带 `user_id` / `session_id`，可审计
- 新版网页先保存消息再执行 Agent；失败后可从历史会话重试，已保存的回复直接返回，不重复执行。消息未确认入库时会明确报错。
- 长会话支持“加载更早消息”，保留阅读位置、订单卡片与失败消息重试入口；翻阅历史不会扩大模型上下文。
- 模型调用按配置的输入预算裁剪旧轮次，保留当前问题与完整工具结果；近期订单等编号可跨窗口引用，金额和状态重新查询。必要信息超限时明确提示缩小问题或转人工，不修改已保存原文。

#### 并发与多副本（A6/A7，已支持）

- **MySQL 路径原子合并**：上下文更新经 `merge_working_context` 在事务 + `SELECT ... FOR UPDATE` 行锁内完成，多 worker 并发写同一会话的不同字段不丢更新（含 gap-lock 死锁退避重试，`storage/mysql_store.py`）。
- **进程内副本仍按进程隔离**：它只是读取回退链的最后一环，一致性以 Redis/MySQL 层为准。
- **部署建议**：多 worker 部署配置 Redis 以共享缓存与登录限流计数；当前 compose 默认单 worker。项目按单机单实例设计和验收，SQLite 中的账号、工单和断点不跨实例共享；什么时候需要重新评估见 [部署拓扑：单机与多实例](docs/deployment-topology.md)。
- 登录限流的 Redis 计数与进程内兜底计数互不相通，Redis 恢复后进程内计数视为清零。

## 🗂️ 项目结构

```
agents/          5 个 Agent + rewrite 重写节点
api/             FastAPI：同步 chat、SSE 流式、JWT 鉴权、工具与指标
memory/          short_term（对话）/ working_memory（路由状态）/ long_term（FAISS）
storage/         MySQL 兜底存储层
mcp_client/      MCP 客户端：重试 + 本地降级
mcp_tools/       MCP Server：订单、退款申请和工单等演示工具
tools/           本地备用工具 + 工单幂等存储
auth/            JWT + SQLite 用户库
tracing/         OpenTelemetry + Agent 指标
frontend/        React + Vite：会话管理、实时进度、轨迹标签、运维面板
evaluation/      8 个端到端评测脚本 + locust 压测
```

## ❓ 设计决策 FAQ

<details open>
<summary><b>工单幂等键为什么用内容指纹，而不是请求 ID？</b></summary>
<br>
请求 ID 每次工具调用都变——防得住网络重试，防不住"用户再说一遍"。内容指纹让重复提交直接返回原单号，对客服场景这本来就是更好的体验。代价是同内容工单只收一次，这是有意取舍。
<br><br><code>agents/ticket_handler.py → build_idempotency_key</code>
</details>

<details>
<summary><b>为什么 MySQL 是启动硬依赖，Redis 却允许挂？</b></summary>
<br>
启动时 `self_check` 要求 MySQL 可用。运行中 Redis 读写失败会尝试 MySQL；若 MySQL 此时也失败，部分上下文暂存在进程内，重启后会丢失。新版网页的消息提交要求 MySQL 确认入库，未确认时返回 503，不执行 Agent。
<br><br><code>storage/mysql_store.py → self_check</code>
</details>

<details>
<summary><b>LangGraph 的 checkpointer 为什么必须用 AsyncSqliteSaver？</b></summary>
<br>
一个真实的坑：所有 API 走 <code>ainvoke</code>/<code>astream</code>，同步的 SqliteSaver 不支持 async 方法——图能编译，第一次聊天就 <code>NotImplementedError</code>。教训：<b>图能 compile ≠ 能跑</b>，切 checkpointer 后必须用图级测试真正执行（见 <code>test_compliance_loop.py</code>）。
</details>

<details>
<summary><b>演示订单数据存在哪里？</b></summary>
<br>
当前使用按账户隔离的 SQLite 演示订单和退款申请，不连接真实订单或支付系统。接入真实系统时需要以外部业务系统为事实源；需要的能力、状态映射、幂等与失败处理约定见 [真实业务系统接入边界](docs/real-system-boundary.md)，目前没有选定任何一家接口。
</details>

<details>
<summary><b>流式为什么选 SSE 而不是 WebSocket？</b></summary>
<br>
客服对话以服务端单向推送为主。SSE 基于普通 HTTP、自动重连，而 <code>graph.astream(stream_mode="updates")</code> 天然就是事件生成器，两者严丝合缝。
</details>

<details>
<summary><b>合规检查为什么"规则先行，LLM 补充"？</b></summary>
<br>
正则检查可在本地快速识别常见 PII 和固定敏感词；命中时短路 LLM 审查。它可能误伤普通长数字，也无法覆盖所有表达，规则未命中时再交给 LLM 做语义检查。
<br><br><code>agents/compliance_checker.py → full_check</code>
</details>

## ✅ 测试

```bash
pip install -r requirements-dev.txt
DASHSCOPE_API_KEY=dummy-key-for-ci python -m pytest -q
```

自动化测试覆盖退款规则与幂等、人工接管与恢复、权限隔离、合规回路和知识库降级。图级测试使用假模型，不调用真实 LLM 或执行真实退款。

知识问答可按固定政策问题重复评测，核对本轮实际来源、回答正文和失败率；改写或重排不可用时继续使用原问题和原检索顺序。运行前先用 `python -m evaluation.check_knowledge_env` 确认 Embedding 凭据可用。评测方法见 [知识问答验收](docs/knowledge-evaluation.md)。

| 关注点 | 主要测试文件 |
|---|---|
| 退款规则、账户隔离、幂等 | `test_after_sales.py` |
| 人工接管、恢复、权限、并发 | `test_human_in_the_loop.py` |
| 知识库 Embedding 降级 | `test_embedding_degradation.py` |
| 合规检查与重写 | `test_compliance_loop.py` |
| 运维接口权限矩阵、登出吊销 | `test_permission_matrix.py` |
| 确定性转人工、工单闭环、跨用户隔离 | `test_handoff_tickets.py` |
| 同页人工接续、上下文分页、抢单与审批冲突 | `test_conversation_handoff.py`、`test_refund_queue.py` |
| 客服并发认领、释放交接、负责人回复与结单 | `test_ticket_ownership.py` |
| 合规超时/异常降级、固定话术跳过 | `test_compliance_resilience.py` |

> [!NOTE]
> MySQL 不可达时，依赖真实 MySQL 的用例会显式跳过；CI 使用独立 MySQL 服务运行这些用例。运行聊天和首次建索引需要有效的模型服务配置。

<details>
<summary><b>端到端评测</b></summary>

`evaluation/` 下 8 个脚本对着运行中的服务实测：路由准确率、RAG 质量、合规拦截、
MCP 弹性、记忆一致性、鉴权安全，以及 locust 压测。用法见各脚本头部注释。
</details>

## 🛠️ 技术栈

| 层 | 技术 |
|---|---|
| 编排 | LangGraph · LangChain |
| 服务 | FastAPI · Uvicorn · SSE |
| 工具协议 | MCP (Model Context Protocol) |
| 存储 | MySQL 8 · Redis · SQLite · FAISS |
| 前端 | React 19 · Vite · 原生 SSE |
| 可观测 | OpenTelemetry · 自研 Agent 指标 |
| 质量 | Pytest · GitHub Actions · Locust |
| 部署 | Docker Compose · Nginx |

## 📈 真实评测记录

开发过程中对每个子系统做过参数化调优并留有[完整评测日报](docs/test-record.md)（2026-09-11），关键数字：

| 子系统 | 调优动作 | 调优前 | 调优后 |
|---|---|---|---|
| 意图路由 | 新增 `fallback` 意图，兜底条件写入路由提示词 | 66.67%（8/12） | **100%**（12/12），均延迟 24.59s/条 |
| RAG 检索 | 检索阈值 0.6 → 0.55；RAG 来源传入合规检查；补高置信度本地路由 | — | 命中率 **92%**，回答正确率 **80%**（25 样本） |
| 合规检查 | 补 PII/承诺类规则；RAG 上下文传入 LLM 审查 | — | 规则 **6/6**，API 链路 **8/8** |
| MCP 工具链 | 修复评测脚本导入路径 | — | **7/7**（验证协议与调用链，非数据准确性） |
| 三层记忆 | — | — | **7/7**。注意：当时只验证了降级与恢复过程"不崩溃"，未断言故障期数据在恢复后仍可见、Redis 也不会自动回切——这两点（数据可见性/回切）直到 2026-10-26 修复后才由回归用例真正覆盖 |
| 鉴权与会话 | 注册/重复注册/错误凭证/跨用户会话隔离 | — | **9/9** |

> [!NOTE]
> 这些是**开发期自建样本集**上的结果，样本量小（12–25 条），用于验证设计方向而非声称生产级准确率——评测脚本与样本集在 [evaluation/](evaluation/) 可复跑。订单数据为 mock，MCP 结果代表链路正确而非业务数据准确。

## 📄 License

[MIT](LICENSE) © 2026
