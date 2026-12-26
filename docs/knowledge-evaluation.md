# 知识问答验收

目的：先确认回答是否来自本轮政策、失败是否被如实统计，再决定是否调整检索与重排。当前固定 36 个问题，涵盖普通/特殊商品、质量问题、会员先行退款、缺失政策及人工协助边界。政策均为仓库的模拟政策，不能当真实企业规则。

## 当前状态（2026-12-25 复核）

**真实质量基线仍未取得，阻塞点是 Embedding 凭据。**评测集、预检、报告与对照工具已入库并有回归测试；取得有效凭据后按下文执行即可，不需要先改检索策略。跑出基线后应更新本节，而不是保留旧结论。

已就绪：

- 固定集 36 题：31 题应答、3 题拒答、2 题转人工，覆盖现有 7 份政策的全部 `doc_id`。
- 评测器先读知识状态与环境指纹，已知降级时不发题；运行中出现知识降级、401 / 403 / 429 即停止；未执行题次单独统计，不完整报告退出码为 1。
- 对照工具拒绝比较配置或语料不一致的报告；Pi 对比脚本读取同一批题目和同一套政策。

阻塞点（复核时对每个端点只发 1 个极小请求，未输出密钥或地址）：

| 检查 | 结果 |
|---|---|
| 部署配置的 DashScope key 与 `EMBEDDING_MODEL` | HTTP 401 `InvalidApiKey`；2026-12-13 与 12-25 两次结果相同（12-25 为宿主机预检） |
| 同一配置在本机容器内读取（2026-12-26） | `SSLError`，`http_status` 为空：本机 Docker Desktop 配置的本地代理没有运行，请求未到达 DashScope，不是凭据读数 |
| 该 key 的格式 | 与 DashScope 常见的 `sk-` 加 32 位十六进制不符，可能是其他服务的 key |
| DashScope 国际站端点 | 本机 DNS 无法解析，无法判断是否地域不匹配 |
| 备用路径：聊天模型所在的 OpenAI 兼容服务 | `/models` 共 18 个模型，没有 embedding 模型 |
| 聊天模型（`gpt-6-luna`） | 单次探测 HTTP 200，约 5.8 秒，可用于评测 |

Embedding 服务的配置方式（写入部署环境，`.env` 不入库；完整说明见 [部署手册](enterprise/04-部署与运维手册.md)）：

- **OpenAI 兼容的 embedding 服务**（可与聊天模型不是同一家）：设置 `EMBEDDING_BASE_URL`、`EMBEDDING_API_KEY` 与 `EMBEDDING_MODEL`。应用以原文调用 `/embeddings`，服务商不必支持 token 数组，应用也不需要另外联网下载分词文件。
- **阿里云百炼（DashScope）**：设置 `DASHSCOPE_API_KEY` 与 `EMBEDDING_MODEL`，未单独配置上一项时生效。
- 两者都未配置时复用聊天的 `OPENAI_BASE_URL` / `OPENAI_API_KEY`。

更换 embedding 服务后模型名也变了，启动时会检测到身份变化并重建索引；只换了地址而模型名不变时，需要手动删除 `vector_store/`。

## 运行

1. 预检 Embedding 凭据。它用应用自己的客户端发 1 个极小请求，不启动服务，也不输出密钥或地址：

   ```bash
   python -m evaluation.check_knowledge_env
   ```

   只有 `"ok": true` 且带 `dimensions` 才继续；`http_status` / `provider_code`（如 401 / `InvalidApiKey`）、`credential_missing` 或超时都表示凭据仍不可用。更换过 embedding 模型或提供商后，服务启动时会检测到身份变化并重建索引；没有重建时删除 `vector_store/` 再启动。

   预检在宿主机上运行并沿用本机代理设置。本机配置了系统代理时，请求可能超时或返回 502，可设置 `NO_PROXY` 排除 embedding 服务地址后重试。容器内的服务走 Docker Desktop 自己的代理设置，不读取宿主机的系统代理开关，两者的网络路径可能不同，宿主机预检通过不代表容器能连上服务商。两者不一致时，在仓库根目录用应用镜像在容器网络里再跑一次（`evaluation/` 不随镜像发布，需挂载）：

   ```bash
   docker run --rm --env-file .env -v "$PWD/evaluation:/app/evaluation:ro" <应用镜像> python -m evaluation.check_knowledge_env
   ```

   2026-12-26 在本机实测：宿主机预检读到服务商的 401；容器内读到 `SSLError`，原因是本机 Docker Desktop 配置的本地代理没有运行，容器内的明文请求返回 500、TLS 握手被切断。这类读数说明请求没有离开本机，与凭据无关。
2. 启动服务，确认模型支持 Chat Completions 和当前参数，`GET /api/knowledge/status` 的 `status` 为 `ready` 或 `unknown`、`documents` 大于 0（当前政策为 22 个片段）。
3. 使用专门的测试账号登录，取登录接口返回的短期 `access_token`，放入当前进程环境变量；不要写进仓库、报告或截图。
4. 在仓库根执行（PowerShell）：

```powershell
$env:EVALUATION_API_URL = "http://localhost:8000"
$env:EVALUATION_BEARER_TOKEN = "<测试账号的短期令牌>"
python -m evaluation.run_rag_eval --repeat 3
Remove-Item Env:EVALUATION_BEARER_TOKEN
```

默认每题 1 次，可用 `--repeat 1..100`、`--cases <jsonl>`、`--output <json>`。评测会调用真实模型、写入测试账号的独立会话并保留其历史；不会创建用户或自动删除数据。请先确认模型配额，在专门测试环境运行。默认报告为 `evaluation/results/rag-results.json`，该目录不入库。

评测先读取目标服务的知识状态和环境指纹。已知降级、空库、状态结构不完整或缺少指纹时，不发送聊天请求；状态 `unknown` 但已有文档时允许开始，它并不表示 Embedding 已主动探测成功。运行中首次返回知识降级，或聊天接口返回 401 / 403 / 429，停止后续题目；正常的政策拒答不会触发停止。不会自动重试或绕过限流。

状态为 `degraded` 时，`/api/knowledge/status` 带 `error`：最近一次 Embedding 失败的异常类型、`http_status` 和服务商错误码（例如 401 与 `InvalidApiKey`），应用日志记录同样的三项。其中不含密钥、服务地址或异常原文；之后的请求成功后该字段消失。

判读 `error`：带有 `http_status`（如 401、403）说明请求已到达服务商，应检查密钥、模型名或权限；`http_status` 为空且类型为 `SSLError`、`APIConnectionError`、`APITimeoutError` 等，说明请求没有到达服务商，应在服务所在的网络里检查出口（代理、DNS、连通性），换密钥没有用。

旧脚本自动在本机 SQLite 建用户，可能拿本地令牌去访问另一套服务；新版必须显式提供目标服务测试账号的令牌。

## 取得基线的顺序

1. 先每题 1 次跑完整 36 题。一道知识题通常经过改写、重排、正文 3 次模型调用，路由与合规没有被规则短路时再加 2 次，合规重写还会增加；先确认耗时和费用可接受，再用 `--repeat 3` 取稳定结果。
2. 先看 `evaluation_complete` 与 `blocked_reason`，再看 `unavailable_or_invalid` 和 `failures`。逐条归因：检索没命中（`source_match` 为假）、命中但答错（`keyword_match` 为假）、应拒答却作答或相反（`action_match` 为假）、超时或服务错误。
3. 只有同一类失败重复出现时，才针对它调整阈值、重排或提示词；调整后用相同题目、重复次数和配置重跑，再用 `compare.py` 对照。配置或语料指纹不同时对照会被拒绝。
4. LangGraph 基线完整后，再按 [Pi 知识助手实验](pi-knowledge-agent.md) 运行 `pi_comparison.py`。

## 看什么

| 结果 | 含义 |
|---|---|
| planned_samples / attempted_samples / skipped_samples | 计划题次、实际尝试发送的题次、因阻塞未执行的题次；跳过项有原因及 `elapsed_ms: null` |
| evaluation_complete / blocked_reason | 是否完整执行并通过结束状态/环境校验，以及固定阻塞原因；不完整评测退出码为 1，即使 failed 为 0 |
| knowledge_error | 因知识降级被阻塞时，状态接口返回的最近一次 Embedding 失败原因（类型 / HTTP 状态 / 错误码）；没有降级时为 null |
| valid_responses / unavailable_or_invalid | 有效回复和 HTTP 错误、格式不符、合规拦截或知识降级分别计数 |
| source_match_percent | 本轮已审核保留来源是否符合样例的预期政策，负例应无来源 |
| action_match_percent | 本轮 answer/refuse/人工协助建议是否符合样例 |
| keyword_match_percent | **回答正文**是否包含固定词；不计算末尾附上的参考原文 |
| citation_scope_percent | 回复提及的 POL 编号是否都在本轮保留来源中，来源全文是否出现 |
| p50_ms / p95_ms | 有效回复的端到端耗时；失败耗时逐条保留，不混入成功分位数 |

`failed`、`failures` 和 `unavailable_or_invalid` 只统计已尝试的题次，跳过项单独统计。没有有效回复时质量比例和分位数为 `null`，不是 100% 通过；部分执行的比例只属于已获得的有效回复，不能当完整基线。每条记录保留会话/trace、HTTP 状态和失败类型；请求/异常详情和令牌不写入报告。任一条失败、跳过、结束状态不可用或环境指纹变化，退出码为 1。

这组指标是词面、动作与来源回归，**不是断言级事实正确率**。正文中的否定、条件遗漏、错误承诺仍需人工核对；只有 1 个样本的 p95 不代表稳定服务指标。报告不排除预热样本，也不计算提供商真实计费。

## 来源与环境

- 只读本轮 `/api/chat` 的 `knowledge_sources`：来源来自检索上下文，且仍出现在已审核的最终文本里。不会另调检索接口替本轮答案补“正确来源”。这不是原始 retriever 的 recall@k。
- 合规改写删除引用后，来源也会删除；拦截或人工审批暂停时为空。原消息/回复重试不追加新引用。
- 开始和结束读取 `/api/knowledge/status` 的语料/配置指纹；语料是服务端实际加载的片段及日期，不是运行评测的机器上的文件。原始 URL、API 密钥和政策正文不随指纹返回。
- 用同一套问题、相同重复次数和相同实际服务配置保存 baseline/candidate，再运行 `python -m evaluation.compare baseline.json candidate.json`。知识库、模型配置或样本数不同，会拒绝输出可比差值。当前指纹不是跨请求事务快照，也不能识别同一模型别名背后供应商的静默升级。
- 新报告版本为 `2026.12-rag-reviewed-v3`；不完整报告不能参与比较，也不能与旧 v2 报告直接比较。修复凭据或环境后重新运行整套，不能把分次剩余题目拼成同一轮质量基线。

## 辅助调用失败

知识 Agent 保留既有流程：改写 → 混合检索 → 重排 → 回答。改写与重排各最多等待 3 秒；超时/异常分别使用原问题、原检索顺序，取消会被记录为 cancelled 并计入模型失败率。输入预算不足不走这类回退，仍明确失败。检索或正文回答失败沿用现有失败语义，未用固定“成功”话术替代正文。

这限制的是两个辅助调用的等待时间，不承诺整个问答 6 秒完成。它也没有证明移除改写/重排能保持真实问答质量；真实供应商基线完成前保留现有默认策略。
