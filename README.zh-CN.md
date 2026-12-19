# Pony Code

[English](README.md) | **简体中文**

Pony Code 是一个 Python 终端编程 Agent。它能读取和编辑工作区文件、检索代码、运行受限 Shell 命令，并通过 DeepSeek、OpenAI 兼容接口或 Anthropic 模型完成任务。

![Pony Code 终端界面](assets/pony-code-terminal.png)

源码仓库：[github.com/qihao207/pony-code](https://github.com/qihao207/pony-code)。截图中的工作区路径与会话编号已隐藏。

## 环境要求

- Python 3.12 或更新版本；Docker 方式需要可运行的 Docker。
- 一个可用的模型 API key。运行 `--help` 和本地测试不需要 key。
- Windows 本地运行 `run_shell` 时需要 Docker 和本项目的 `pony-code:latest` 镜像；没有 Docker 可用 `--no-shell` 启动。Linux/WSL2 的 Shell 隔离依赖 Landlock 与 seccomp，环境不支持时该工具会拒绝执行。macOS 请使用 `--no-shell`。

## 快速开始

先获取源码：

```bash
git clone https://github.com/qihao207/pony-code.git
cd pony-code
```

在源码目录中，macOS / Linux / WSL2：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
pony --help
export DEEPSEEK_API_KEY="你的 API key"
pony --workspace .
```

Windows PowerShell：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\pony.exe --help
$env:DEEPSEEK_API_KEY = "你的 API key"
.\.venv\Scripts\pony.exe --workspace .
```

安装后可从任意项目目录启动：

```bash
pony --workspace .
pony --workspace . "帮我检查这个项目"
```

PowerShell 未激活虚拟环境时，可在源码目录用 `.\.venv\Scripts\pony.exe --workspace D:\path\to\project`。第一条命令进入交互会话，第二条执行单次任务。切换到其他代码库时使用 `pony --workspace 路径`，或在交互会话输入 `/cd 路径`。例如 `/cd "D:\path\to\project"`；单独输入 `/cd` 查看当前工作目录。

### 使用其他模型接口

DeepSeek 默认读取 `DEEPSEEK_API_KEY`。OpenAI 兼容接口可设置 `PONY_PROVIDER=openai`、`OPENAI_API_KEY`、`OPENAI_BASE_URL` 和 `PONY_MODEL`；Anthropic 可设置 `PONY_PROVIDER=anthropic`、`ANTHROPIC_API_KEY` 和 `PONY_MODEL`。也可复制 [.env.example](.env.example) 为 `.env` 后填写；`.env` 已被 Git 忽略。模型名称和地址以你的服务商实际支持的值为准。

默认的本地 API 限流配置可用 `PONY_API_RATE_LIMIT=off` 关闭；示例环境文件和下方 Docker 命令已设置为 `off`。服务商自身的配额与限流仍然生效。

## Docker 启动

先在源码目录构建镜像：

```bash
docker build -t pony-code:latest .
```

macOS / Linux / WSL2 中，把**目标代码库目录**挂载为工作区：

```bash
cd /path/to/your/project
export DEEPSEEK_API_KEY="你的 API key"
docker run -it --rm -v "$PWD:/home/coder/workspace" -e DEEPSEEK_API_KEY -e PONY_API_RATE_LIMIT=off pony-code:latest
docker run -it --rm -v "$PWD:/home/coder/workspace" -e DEEPSEEK_API_KEY -e PONY_API_RATE_LIMIT=off pony-code:latest "检查测试"
```

Windows PowerShell：

```powershell
Set-Location D:\path\to\your-project
$env:DEEPSEEK_API_KEY = "你的 API key"
docker run -it --rm -v "${PWD}:/home/coder/workspace" -e DEEPSEEK_API_KEY -e PONY_API_RATE_LIMIT=off pony-code:latest
docker run -it --rm -v "${PWD}:/home/coder/workspace" -e DEEPSEEK_API_KEY -e PONY_API_RATE_LIMIT=off pony-code:latest "检查测试"
```

源码目录还提供 [docker-pony.sh](docker-pony.sh)、[docker-pony.ps1](docker-pony.ps1) 和 [docker-compose.yml](docker-compose.yml)。包装脚本使用 `pony-code:latest`，传递 DeepSeek、OpenAI 和 Anthropic 所需的已设置环境变量。使用其他镜像标签时先修改脚本中的标签。Docker 容器以非 root 用户运行；挂载的目标工作区可以被 Agent 修改。无交互终端时，`ask` 模式无法审批 Shell 或写入操作；自动化任务可在可信工作区使用 `--mode auto`，高风险命令仍会因无法审批而被拒绝。

## 常用选项和命令

`pony --help` 给出完整参数。常用选项如下：

| 选项 | 用途 |
| --- | --- |
| `--workspace PATH` | 指定工作区 |
| `--provider deepseek\|openai\|anthropic` | 选择模型接口 |
| `--model MODEL` | 指定模型名 |
| `--api-base URL` | 指定接口地址 |
| `--mode plan\|ask\|auto` | 选择权限模式，默认 `ask` |
| `--resume` | 恢复会话 |
| `--offline` | 禁用网页工具 |
| `--no-shell` | 禁用 `run_shell` 和 `git_diff` 工具 |
| `--no-intent` | 跳过意图预规划 |
| `--no-subagents` | 禁用子 Agent 与 Skill 工具 |
| `--thinking` | 在 OpenAI 兼容接口启用思考并保留推理内容 |
| `--max-rounds N` | 审查任务到 N 轮要求收尾；其他任务到 N 轮提醒，5N 轮强制停止 |

交互会话支持 `/cd`、`/resume`、`/perm`、`/tools`、`/cost`、`/cancel` 和 `/exit` 等命令。

## 权限与沙箱

文件工具限制在工作区内，并拒绝路径穿越及不安全链接。Shell 命令也通过独立沙箱执行：Linux/WSL2 使用 Landlock 和 seccomp；Windows 使用一次性 Docker 容器。无法建立所需隔离时 Shell 工具会失败，不会回退到宿主机的裸 Shell。`plan` 模式禁止源码写入及 Shell；`ask` 模式会对写入和部分命令征求确认；`auto` 模式仍对高危命令和对外传输要求单次确认。详情见 [工作区沙箱说明](docs/WORKSPACE_SANDBOX.md)。

工作区是 Agent 的实际可写范围。执行前请确认 `--workspace` 指向正确项目，并审查 Agent 提议的修改。

## 测试

在源码目录中安装开发测试工具后运行：

```bash
python -m pip install -e . pytest
python -m pytest tests test_fix_verify.py -q
```

其中部分沙箱测试需要特定操作系统能力或 Docker，缺少条件时会跳过。另可运行 `python -m pytest test_all.py -q` 和 `python -m pytest tests/integration/test_project_workflow.py -q`。不要用这两个历史测试文件的用例数代表完整测试套件。

## 开源许可

本项目采用 [MIT 许可证](LICENSE)。提交代码前请运行上面的测试命令；CI 会在推送和拉取请求时运行测试。过往基准测试成绩将在可复现的运行记录与模型配置整理后发布。
