# Windows 组员快速上手

在 PowerShell 克隆交接分支并准备 Python 3.12：

```powershell
git clone --branch feat/task-agent-phase2-handoff https://github.com/zhushuoking/feishu_agent.git
cd feishu_agent
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:PYTHON_DOTENV_DISABLED = "1"
.\.venv\Scripts\python.exe -m pytest -q tests
Remove-Item Env:PYTHON_DOTENV_DISABLED
```

用 `Copy-Item .env.example .env` 生成本地配置。填独立测试飞书应用、允许的测试群、模型凭证及独立 SQLite 路径。个人日历由各成员自行授权。表格需验证字段和权限。共享仓库不提供生产凭证或业务库。

联调前确认同一个飞书 App 只有一个长连接消费者，避免 Mac 与 Windows 同时运行 Agent。分别开终端运行 `cmd /c run.bat` 和 `cmd /c worker.bat`，或者使用虚拟环境 Python 分别运行 main.py、worker.py。Windows 启动、编码、时区、SDK 长连接和本机 SQLite 迁移仍待实机验证；Mac 专用脚本不作为 Windows 入口。

先读《项目阶段总结与团队交接》和 README。重点验收多人回写、日历和写表幂等与迁移。会议闭环和工作台成员隔离尚未完成。业务判重只读运行，确认卡接入仍是设计。
