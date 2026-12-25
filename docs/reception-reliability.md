# 接待链路故障恢复验收

这套验收运行真实后端、生产前端、MySQL、Redis 和持久化 SQLite。浏览器仅在网络边界制造断线，不替换业务接口响应或存储。

## 运行

需要 Docker、Python 3.12+、Node.js 22。Windows 默认使用已安装的 Edge；其他平台安装 Playwright Chromium。所有命令在仓库根目录执行，无需配置真实模型凭据。

```bash
npm ci --prefix evaluation/browser --ignore-scripts
# Linux 或未安装 Edge 的环境：
# npm exec --prefix evaluation/browser -- playwright install --with-deps chromium
python evaluation/reception_stack.py start
node evaluation/reception_browser.cjs
docker cp evaluation/reception_fixture.py aod-reception-live:/tmp/reception_fixture.py
docker exec -e PYTHONPATH=/app aod-reception-live python /tmp/reception_fixture.py
docker cp aod-reception-live:/tmp/reception-fixture.json evaluation/results/reception/fixture.json
python evaluation/reception_service.py --allow-recreate-isolated
python evaluation/reception_stack.py stop
```

若使用自行安装的浏览器，可设置 `RECEPTION_BROWSER_PATH` 为其可执行文件路径。CI 在 `evaluation/browser` 中执行 `npx playwright install --with-deps chromium`。

在 Windows 的 Git Bash 里执行上面的 `docker cp` / `docker exec` 之前，先设置 `MSYS_NO_PATHCONV=1`。否则 Git Bash 会把 `/tmp/reception_fixture.py` 和 `PYTHONPATH=/app` 转换成宿主机路径，容器内报 `can't open file`，随后的服务验收因为找不到预置的退款申请而 404。PowerShell 和 Linux 没有这个问题。

服务端验收会强制删除并重建 **`aod-reception-live` 测试容器两次**，保留其测试卷。运行前检查容器标签、网络及数据挂载；显式参数表示同意这项隔离故障演练。

测试使用 `aod-reception-*` 命名、`aod.acceptance=reception` 标签，以及 `aod-reception-check` 网络。页面端口为 `127.0.0.1:19080`，API 为 `127.0.0.1:19000`。脚本不读取 `.env`，不操作日常 Compose 数据。端口或资源名被占用时，先检查归属；不要删除其他资源来腾空间。

`start` 遇到已存在资源会停止，避免复用脏数据。完整验收只在新建环境执行一次；重跑前先 `stop` 再 `start`。`stop` 会先核对所有目标标签，再删除本套测试容器、两个测试卷和测试网络；构建镜像保留供下次复用。任何一步失败后也应执行 `stop`。

## 覆盖内容

- 浏览器 13 项：用户/客服发送成功但确认丢失、请求未抵达服务端、原编号重试、断线保留记录与草稿、重连补齐消息、人工状态失败阻止 AI 误发、历史切换失败隔离及重试、长对话底部跟随/阅读位置/前插分页锚点、页面异常。
- 服务 13 项：容器强制重建后原认证、负责人、人工消息、MySQL 原始历史、待审核申请和真实 LangGraph 中断点保持；审批恢复、再次重建重放不重复审批或通知；完整分页、并发读取与并发接单/回复。
- 合成数据：5,000 张人工工单、1,000 张退款申请、单工单 1,000 条消息，另有浏览器业务数据与一张关联真实中断点的退款申请。
- 并发读取：10/25 并发共 700 次，覆盖健康、工单分页、退款分页、消息分页及更新标记；记录各接口 p50/p95/max，单请求本地验收预算为 5 秒。
- 并发写入：10 张工单，每张两名客服争抢；胜者重复并发提交同一消息编号，核对唯一负责人及唯一消息。

## 证据与边界

`evaluation/results/reception/` 保存浏览器截图、检查清单、数据清单和耗时 JSON；该目录不提交。CI 的独立 `reception` job 上传这些证据，并在结束时清理测试资源。远程 CI 是否通过应查看对应提交的 Checks。

测试账号和密码均为脚本中的隔离假数据。JWT 只在进程内使用，不写入证据。模型地址指向本地不可达端口，不消耗真实供应商额度。

退款中断点通过图的公开状态接口预置，随后真实持久化、重建容器并由认证 API 审批恢复；这不验证模型能否理解退款意图。容量数据仅代表一台机器上的合成数据有界读取，不是生产 SLA、最大容量、多机可用性或真实知识回答质量。页面未发送草稿仍只在内存中，刷新不会保留草稿；本轮断线测试没有承诺刷新后自动重发。
