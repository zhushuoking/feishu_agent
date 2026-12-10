# 飞书任务 Agent Docker 使用教程

本教程适用于这个项目在 Windows Docker Desktop 上的 Demo 部署。平时在 PowerShell 里启动、更新和查看服务，在 Docker Desktop 的 **Containers** 页面查看运行状态。

**改完本地代码后，需要重新构建镜像并让 Compose 用新镜像启动两个容器。** 当前 Dockerfile 在构建时把代码复制到镜像的 `/app`，Compose 挂载的是任务数据目录 `/data`。保存本地代码后，容器继续运行上一次构建进镜像的代码。重新创建容器时，Compose 会继续挂载已有的数据卷。 [Dockerfile](../Dockerfile) · [Compose 配置](../compose.yaml) · [Compose 更新行为](https://docs.docker.com/reference/cli/docker/compose/up/)

## 一、先认识这个项目的四个部分

| 你看到的东西 | 在本项目里是什么 | 在哪里看 |
| --- | --- | --- |
| 本地代码 | `main.py`、`worker.py`、`docx_watch.py` 等项目文件 | Windows 项目目录 |
| 镜像 | `feishu-task-agent:demo`，包含 Python、依赖和构建时的代码 | Docker Desktop → **Images** |
| 容器 | `agent` 接飞书消息和卡片回调，`worker` 跑提醒和自动文档识别 | Docker Desktop → **Containers → feishu-task-demo** |
| 数据卷 | `feishu-task-demo_task_data`，保存 `/data/task_agent.db` | Docker Desktop → **Volumes** |

任务、待确认候选、`/auto` 开关和文档识别进度都在 Docker 数据卷里。项目根目录的 `task_agent.db` 是原 Windows 部署使用的库。Docker 试用的配置文件是 `.local/demo.env`，根目录的 `.env` 供原 Windows 启动脚本使用。 [Docker 数据卷](https://docs.docker.com/engine/storage/volumes/)

## 二、本地改代码后怎么更新 Docker

打开 PowerShell，切到项目目录。换电脑或移动项目后，把路径换成实际位置。

```powershell
cd D:\work\work\feishu-task-agent
```

保存代码后运行下面这一组。构建读取当前工作区的代码，已保存且被 `.dockerignore` 放行的改动可以直接打进镜像。

```powershell
docker compose config --quiet
if ($LASTEXITCODE -ne 0) { throw 'Compose 配置检查失败' }

docker compose build agent
if ($LASTEXITCODE -ne 0) { throw '镜像构建失败，请先检查构建日志' }

docker compose up -d --no-build --pull never
if ($LASTEXITCODE -ne 0) { throw '容器启动失败，请检查服务日志' }

docker compose ps
```

`build agent` 会构建两个服务共用的 `feishu-task-agent:demo` 镜像。`up` 会用新镜像重建需要更新的容器。`ps` 中应该看到 `agent` 和 `worker` 都是 `Up`，再查看启动日志并验证你刚改的功能。 [Compose 构建](https://docs.docker.com/reference/cli/docker/compose/build/) · [Compose 启动](https://docs.docker.com/reference/cli/docker/compose/up/)

```powershell
docker compose logs --tail 80 agent worker
```

| 这次改了什么 | 要执行什么 |
| --- | --- |
| `main.py`、`worker.py`、`docx_watch.py` 等代码 | `docker compose build agent`，再运行 `docker compose up -d --no-build --pull never` |
| `requirements.txt`、`Dockerfile` 或构建配置 | 同样先构建，再运行 `up`。依赖层是否重装由构建缓存决定 |
| `.local/demo.env` 中的密钥、群范围或自动文档配置 | `docker compose config --quiet` 后运行 `docker compose up -d --no-build --pull never` |
| 容器进程需要用当前版本重启 | `docker compose restart agent worker` |
| 只是查任务、看日志 | 使用下面的查看命令即可 |

`restart` 会继续使用容器创建时的镜像和环境变量。改完配置后用 `up` 才会应用新的环境变量。`up` 之后如果需要按当前镜像和配置强制重建两个容器，可使用 `docker compose up -d --no-build --pull never --force-recreate`。 [Compose restart](https://docs.docker.com/reference/cli/docker/compose/restart/) · [Compose up](https://docs.docker.com/reference/cli/docker/compose/up/)

当前 `.dockerignore` 只放行根目录 Python 文件、依赖清单、`config/` 的 JSON 和 `scripts/` 的 Python 文件。若把运行代码移进一个新的子目录，需要同步调整放行规则。 [项目构建排除规则](../.dockerignore)

## 三、日常怎么启动、暂停和查看

打开 Docker Desktop，等左下角显示 **Engine running**。PowerShell 中运行 `docker version`，看到 `Server` 部分，说明终端已连到引擎。接下来在项目目录执行各条命令。

| 想做什么 | PowerShell 命令 |
| --- | --- |
| 看两个服务是否在运行 | `docker compose ps -a` |
| 暂停整个 Demo | `docker compose stop` |
| 恢复已经创建、后来暂停的容器 | `docker compose start` |
| 按本地已构建镜像创建或恢复服务 | `docker compose up -d --no-build --pull never` |
| 跟随两个服务的日志 | `docker compose logs -f --tail 80 agent worker` |
| 只看保存文档和定时提醒 | `docker compose logs --tail 80 worker` |
| 看飞书消息接入和卡片回调 | `docker compose logs --tail 80 agent` |

`logs -f` 持续显示新日志，按 `Ctrl+C` 可以退出日志查看。`stop` 保留容器和数据，`start` 可以继续运行。`down` 移除容器和 Compose 网络，数据卷默认保留，随后用 `up` 重新创建容器。**`down -v` 会删除这个项目的任务数据卷。** [Compose down](https://docs.docker.com/reference/cli/docker/compose/down/)

### 在飞书里确认服务可用

- 在当前授权试用群发一条测试派活消息，或让群经理用 `/auto status` 检查开关。群消息和卡片回调由 `agent` 处理。
- 在已配置自动识别的文档里写一条新的正文 `@` 任务并保存。Worker 默认约每分钟查一次已保存版本，给配置的接收人私聊确认卡。查看 `worker` 日志中的 `[DOCX]` 和发送结果。 [文档自动识别配置](../README.md#保存文档后自动发确认卡)

### 用 PowerShell 看 Demo 任务

```powershell
docker compose exec -T agent python show_db.py --tasks --limit 50
docker compose exec -T agent python show_db.py --candidates --limit 50
docker compose exec -T agent python show_db.py --outbox --failed
```

三条命令分别查看正式任务、待确认候选和发送失败的通知。取消、提交和验收可以在飞书任务卡上完成，操作会按现有流程记录状态和发送通知。

## 四、第一次在一台电脑上启动

1. 安装并打开 Docker Desktop。在 PowerShell 中运行 `docker version` 和 `docker compose version`，确认引擎和 Compose 可用。
2. 拿到项目当前版本，目录内应有 `Dockerfile`、`compose.yaml` 和 `.dockerignore`。首次启动会从 Docker Hub 获取 Python 基础镜像，并从包源安装依赖。
3. 迁移现有 Demo 时，把原电脑的 `.local/demo.env` 放到相同相对路径。全新试用可以按下面的命令从模板建配置。
4. 准备好配置后，执行第二节的 `config`、`build`、`up` 和 `ps`。迁移旧任务时，在 `build` 之后先执行第六节的恢复命令，再运行 `up`。

```powershell
if (-not (Test-Path -LiteralPath .\.local\demo.env)) {
    New-Item -ItemType Directory -Force .\.local | Out-Null
    Copy-Item -LiteralPath .\.env.example -Destination .\.local\demo.env
}
notepad .\.local\demo.env
```

全新配置至少填飞书应用 ID、密钥、`MODEL_BASE_URL`、`MODEL_API_KEY`、`MODEL_NAME` 和 `FEISHU_ALLOWED_CHAT_IDS`。试用群经理填到 `FEISHU_CHAT_MANAGER_BINDINGS`。沿用之前 Demo 范围时，将 `CALENDAR_SYNC_ENABLED`、`FEISHU_NATIVE_TASK_ENABLED`、`WEEKLY_REPORT_ENABLED`、`MEETING_ENABLED` 设为 `0`。自动文档识别的配置可参考上一节的链接。`.local/demo.env` 含密钥和可能的私有文档地址，单独保管。

同一个飞书应用切换到新电脑时，先停止旧电脑的实例，再启动新电脑的 `agent`。飞书长连接由容器主动连接飞书。 [飞书长连接说明](https://open.feishu.cn/document/server-side-sdk/python--sdk/handle-events) · [飞书接入配置](../README.md#1-准备飞书自建应用)

## 五、备份任务数据和回退镜像

### 备份 SQLite 数据库

在 `agent` 容器运行时执行。第一条 Docker 命令使用 SQLite 备份接口生成一致的快照，第二条 Docker 命令把快照复制到 Windows。快照包含任务、候选、消息去重和文档识别进度。 [SQLite 备份接口](https://www.sqlite.org/backup.html)

```powershell
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
New-Item -ItemType Directory -Force .\.local\backups | Out-Null
docker compose exec -T agent python -c "import sqlite3; src=sqlite3.connect('file:/data/task_agent.db?mode=ro', uri=True); dst=sqlite3.connect('/tmp/task-agent-backup.db'); src.backup(dst); assert dst.execute('PRAGMA quick_check').fetchone()[0] == 'ok'; dst.close(); src.close()"
if ($LASTEXITCODE -ne 0) { throw '生成数据库备份失败' }
docker compose cp agent:/tmp/task-agent-backup.db ".\.local\backups\task-agent-$stamp.db"
```

如果新版本会改数据库结构，升级前先备份。准备迁移时，在旧实例暂停后再取最后一份快照，操作见下一节。

### 回退到上一次镜像

如果要保留正在运行的版本，先给镜像打一个回退标签，再按第二节构建新镜像。以下命令适合当前 `demo` 镜像就是准备保留的版本时运行。

```powershell
docker image tag feishu-task-agent:demo feishu-task-agent:rollback
```

若新版本有问题，且数据库结构仍与旧版代码兼容，可重新把备份镜像标记为 `demo`，再启动。

```powershell
docker image tag feishu-task-agent:rollback feishu-task-agent:demo
docker compose up -d --no-build --pull never
docker compose ps
```

镜像回退只更换程序版本。出现数据库兼容问题时，需要一起处理数据库快照和升级后新增的任务。

## 六、迁移到另一台 Windows 电脑

旧电脑保留三份材料。带上项目当前代码、`.local/demo.env`，再导出 Docker 数据库。用同一应用正式切换时，在旧电脑的项目目录暂停两项服务，再用一次性容器导出最后一份快照。

```powershell
docker compose stop
if ($LASTEXITCODE -ne 0) { throw '暂停旧服务失败' }
$backupDir = (New-Item -ItemType Directory ".\migration-$(Get-Date -Format yyyyMMdd-HHmmss-fff)").FullName
docker compose run --rm --no-deps -T --volume "${backupDir}:/transfer" agent python -c "import sqlite3; src=sqlite3.connect('file:/data/task_agent.db?mode=ro', uri=True); dst=sqlite3.connect('/transfer/task_agent.db'); src.backup(dst); assert dst.execute('PRAGMA quick_check').fetchone()[0] == 'ok'; dst.close(); src.close()"
```

新电脑上放好项目和 `.local/demo.env`，把导出的数据库放到项目下的 `migration\task_agent.db`。打开 Docker Desktop，进入项目，先构建，再把数据库恢复到数据卷。

```powershell
docker compose config --quiet
if ($LASTEXITCODE -ne 0) { throw 'Compose 配置检查失败' }
docker compose build agent
if ($LASTEXITCODE -ne 0) { throw '镜像构建失败' }

$restoreDir = (Resolve-Path -LiteralPath .\migration).Path
docker compose run --rm --no-deps -T --volume "${restoreDir}:/transfer:ro" agent python -c "import shutil; src=open('/transfer/task_agent.db','rb'); dst=open('/data/task_agent.db','xb'); shutil.copyfileobj(src,dst); dst.close(); src.close()"
if ($LASTEXITCODE -ne 0) { throw '数据库恢复失败，请先检查目标数据卷' }

docker compose up -d --no-build --pull never
docker compose ps
docker compose exec -T agent python show_db.py --tasks
```

恢复命令只创建新文件。如果出现 `FileExistsError`，目标卷已经有库，先核对里面的数据。确认新电脑能查到任务后，到试用群检查 `/auto status`，并用一条测试任务验证消息接入。 [Compose 一次性容器](https://docs.docker.com/reference/cli/docker/compose/run/) · [数据卷迁移](https://docs.docker.com/engine/storage/volumes/#back-up-restore-or-migrate-data-volumes)

## 七、常见问题怎么查

| 现象 | 先查什么 |
| --- | --- |
| `docker version` 只有 `Client`，或终端报找不到 Docker 管道 | 打开 Docker Desktop，等引擎运行后重试 |
| `no configuration file provided` | `Get-Location` 看当前目录，再用 `Get-ChildItem compose.yaml` 确认在项目目录 |
| `env file` 找不到 | 检查 `.local/demo.env` 在项目目录内，迁移时把它单独复制过来 |
| 修改代码后还是旧逻辑 | 核对文件已保存并被 `.dockerignore` 放行，再完整执行一次 `build` 和 `up` |
| 改了配置却还是旧群或旧文档 | 编辑 `.local/demo.env`，再用 `up` 应用配置 |
| 服务显示 `Exited` 或 `Restarting` | `docker compose ps -a` 查服务名，再用 `docker compose logs --tail 100 agent worker` 找第一条启动错误 |
| 容器 `Up`，飞书没响应 | 确认测试群在授权名单中，查看 `agent` 日志并检查飞书长连接。自动文档识别同时查 `worker` 日志、文档权限和收卡人 |
| 查任务时看到另一份数据或空库 | 在项目目录用 `docker compose exec -T agent python show_db.py --tasks` 查 Docker 库，再核对 Compose 项目是否仍叫 `feishu-task-demo` |
| Docker Hub 拉基础镜像失败 | 先运行 `docker pull python:3.11-slim`，拉取成功后重新运行 `docker compose build agent` |

当前 Demo 曾执行的变更、实际验证结果和回切到 Windows 的方法，见 [Docker Demo 部署记录](Docker-Demo部署记录.md)。
