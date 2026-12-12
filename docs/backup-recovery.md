# 单机 Compose 备份与恢复

目标：机器重建后，账号、完整聊天记录、人工工单、售后申请和 Agent 暂停点能够一起恢复。工具位于 `ops/recovery.py`，在宿主机运行，只依赖 Python 标准库和 Docker Compose v2。

适用标准 `docker-compose.yml`、一个 app、一个 MySQL，以及当前 `data` / `vector_store` 挂载。自定义到挂载之外的 SQLite、外部数据库、额外写入进程和多机部署不在本工具范围内。没有在线备份或零停机承诺。

## 1. 备份包含什么

| 内容 | 备份方式 |
|---|---|
| MySQL 里的完整聊天原文、消息确认记录和工作记忆 | MySQL 容器内 mysqldump，同一数据库全表导出 |
| `data` 中的账户、工单幂等、售后与 checkpoint 库 | SQLite backup API，合并已提交 WAL 页，备份文件转为独立数据库并检查完整性 |
| `vector_store` 的 FAISS 索引和元数据 | 停写后复制 |
| 知识库原文件 | 从实际 app 容器复制，避免误用宿主机尚未部署的文档 |
| 完整性与版本记录 | manifest：文件大小/SHA-256、时间、Git commit、实际 app 镜像 ID、数据库布局 |

**不包含** `.env`、JWT/模型/数据库密钥、Docker 镜像本体或 Redis 热缓存。密钥须单独保管；实际 app 镜像也须保留或通过 `docker image save` 留存。恢复检查要求同一镜像，不能把旧数据直接交给任意新版代码。

备份包含用户数据、聊天内容和密码哈希，应存放在受限目录并由部署方加密、异地保管。校验和用于发现损坏，不是来源签名；只恢复自己保管的可信备份。

## 2. 创建备份

在正在使用的仓库根目录执行，备份目录必须尚不存在，并位于 checkout 之外。下面是 PowerShell 示例：

```powershell
$backup = 'D:\private-backups\aod-20261212-01'
python -m ops.recovery backup --destination $backup
python -m ops.recovery verify --source $backup
```

若启动时指定了 Compose 项目名，备份也传入同一个 `--project-name`。脚本明确使用该目录的 `docker-compose.yml`，不自动读取额外 override 文件；使用自定义覆盖部署时，应先另行设计、演练对应流程。

执行顺序：

1. 校验实际 app 挂载与数据库位置，记录当前运行的 app/frontend。
2. 停止这些接流量服务，等待正常关闭，保留 MySQL/Redis；此窗口禁止其他脚本、管理员 SQL 或外部进程写入业务库及知识文件。
3. 导出 MySQL、SQLite、索引和实际知识文件，在临时目录写清单、核对文件及 SQLite 完整性。
4. 全部通过才把临时目录重命名为最终备份目录；失败不发布半成品。
5. 无论备份成功还是失败，都尝试 `start` 原先运行的服务，沿用原镜像；不启动原先已停止的服务。

完成后检查 `docker compose ps` 和 `/health`。`start` 成功不保证业务已就绪，仍应登录做一次读取；恢复服务失败时命令会返回非零，已发布的备份可能仍存在，先运行 verify 判断。脚本不会重试建单或修改已有数据。

## 3. 恢复到新项目

恢复工具只接受**另一份 checkout + 另一个 Compose 项目 + 空 MySQL 库 + 空 data/vector_store + 尚未创建的 Redis**。不提供覆盖运行中数据库、自动删表或原地回滚。中断后留下的部分恢复目标不能直接重试，应检查原因后准备另一个空目标。

```powershell
$backup = 'D:\private-backups\aod-20261212-01'
$meta = Get-Content "$backup\manifest.json" -Raw | ConvertFrom-Json
$target = 'D:\recovery\agents-on-duty'
$project = 'aod-restore-20261212'

git clone https://github.com/Keviniscool-boy/agents-on-duty.git $target
git -C $target checkout --detach $meta.commit
# 在 target 另行配置 .env：数据库名/SQLite 路径与原部署一致。
# 凭据从独立保管处恢复；不要从聊天、备份报告复制真实密钥。

# 若在另一台机器上，先 docker image load --input <保管的镜像文件>
docker image tag $meta.app_image "${project}-app"

# 此时只创建 MySQL，不创建 app/frontend/redis。
docker compose --project-directory $target -p $project up -d mysql
# 等待 mysql healthy，再从当前工具所在 checkout 执行：
python -m ops.recovery restore --project-directory $target --project-name $project --source $backup

# 恢复完成仍不自动开放流量。先启动后端与全新热缓存。
docker compose --project-directory $target -p $project up -d --no-build redis app
```

工具在写入目标前检查备份文件、SQLite 完整性、Git commit、实际镜像、数据库名/路径、知识文件与空目标。知识文件须与备份中的已部署文件逐字节相同；跨系统换行变化也会拒绝，应先核对该差异。它不会用旧政策悄悄覆盖改过的 checkout。

原环境还在运行时，为恢复环境选择独立端口：只在新 checkout 修改 app 端口和前端 `VITE_API_URL`，同时设置新的 `FRONTEND_PORT`；保持持久化挂载与镜像不变。否则两个项目默认争用 8000/8080。不要通过停止旧项目来掩盖端口冲突。

后端数据验收通过后再构建/启动前端并切换流量：

```powershell
docker compose --project-directory $target -p $project build frontend
docker compose --project-directory $target -p $project up -d --no-build frontend
```

`/health` 200 仅表示端点可访问；`unknown` 不是知识检索已就绪。恢复的旧索引不能代替当前 embedding 服务探测。聊天模型凭据无效时，问候、人工工单等确定性路径可能可用，真实模型问答仍会失败。

## 4. 每次恢复必须核对的业务结果

- 原普通用户、客服能登录，角色保持；普通用户不能读取他人会话或工作台。
- 完整会话原文和已确认轮次一起存在；用原消息编号重试不会重复保存或重复建单。
- 人工工单编号、负责人、对话和状态保留，客服可以继续回复、结单，用户能看到结果。
- 待审核退款与同一用户/会话的 checkpoint 同时存在，暂停点仍为 human_review；审批后能继续执行，用户能看到状态。
- 知识文件、索引与元数据一起恢复，来源及片段数量符合预期；外部模型/embedding 可用性另测。

本次真实隔离演练证据见 [产品验收记录·第九项](product-fix-validation.md)。没有测出恢复耗时目标、最大可接受数据丢失窗口或大数据规模指标；备份频率、保留周期和定期演练应由实际部署要求决定。
