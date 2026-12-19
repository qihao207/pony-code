# Pony Code

**English** | [简体中文](README.zh-CN.md)

Pony Code is a Python terminal coding agent. It can read and edit files in a workspace, search code, run sandboxed shell commands, and work with DeepSeek, OpenAI-compatible APIs, or Anthropic models.

![Pony Code terminal interface](assets/pony-code-terminal.png)

Source: [github.com/qihao207/pony-code](https://github.com/qihao207/pony-code). The workspace path and session ID in the screenshot have been hidden.

## Requirements

- Python 3.12 or newer. The Docker option requires a working Docker installation.
- A model API key. You do not need a key for `--help` or local tests.
- On Windows, local `run_shell` requires Docker and the project's `pony-code:latest` image. Use `--no-shell` if Docker is unavailable. On Linux/WSL2, shell isolation requires Landlock and seccomp; the tool refuses to run if the environment does not support them. On macOS, use `--no-shell`.

## Quick start

Get the source:

```bash
git clone https://github.com/qihao207/pony-code.git
cd pony-code
```

From the source directory on macOS, Linux, or WSL2:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
pony --help
export DEEPSEEK_API_KEY="your API key"
pony --workspace .
```

On Windows PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\pony.exe --help
$env:DEEPSEEK_API_KEY = "your API key"
.\.venv\Scripts\pony.exe --workspace .
```

After installation, start Pony Code in any project directory:

```bash
pony --workspace .
pony --workspace . "Review this project"
```

The first command starts an interactive session; the second runs a single task. In PowerShell, if the virtual environment is not activated, run `.\.venv\Scripts\pony.exe --workspace D:\path\to\project` from the source directory. To change projects, use `pony --workspace PATH` at launch or `/cd PATH` in an interactive session. For example, `/cd "D:\path\to\project"`. Enter `/cd` alone to see the current workspace.

### Other model providers

DeepSeek reads `DEEPSEEK_API_KEY` by default. For an OpenAI-compatible API, set `PONY_PROVIDER=openai`, `OPENAI_API_KEY`, `OPENAI_BASE_URL`, and `PONY_MODEL`. For Anthropic, set `PONY_PROVIDER=anthropic`, `ANTHROPIC_API_KEY`, and `PONY_MODEL`. You can also copy [.env.example](.env.example) to `.env` and fill in the values; `.env` is ignored by Git. Use a model name and endpoint supported by your provider.

Set `PONY_API_RATE_LIMIT=off` to disable Pony Code's local API rate limiter. The example environment file and Docker commands below already set it to `off`. Your provider's own quotas and rate limits still apply.

## Docker

Build the image from the source directory:

```bash
docker build -t pony-code:latest .
```

On macOS, Linux, or WSL2, mount the **project you want Pony Code to work on** as its workspace:

```bash
cd /path/to/your/project
export DEEPSEEK_API_KEY="your API key"
docker run -it --rm -v "$PWD:/home/coder/workspace" -e DEEPSEEK_API_KEY -e PONY_API_RATE_LIMIT=off pony-code:latest
docker run -it --rm -v "$PWD:/home/coder/workspace" -e DEEPSEEK_API_KEY -e PONY_API_RATE_LIMIT=off pony-code:latest "Check the tests"
```

On Windows PowerShell:

```powershell
Set-Location D:\path\to\your-project
$env:DEEPSEEK_API_KEY = "your API key"
docker run -it --rm -v "${PWD}:/home/coder/workspace" -e DEEPSEEK_API_KEY -e PONY_API_RATE_LIMIT=off pony-code:latest
docker run -it --rm -v "${PWD}:/home/coder/workspace" -e DEEPSEEK_API_KEY -e PONY_API_RATE_LIMIT=off pony-code:latest "Check the tests"
```

The source directory also includes [docker-pony.sh](docker-pony.sh), [docker-pony.ps1](docker-pony.ps1), and [docker-compose.yml](docker-compose.yml). The wrapper scripts use `pony-code:latest` and forward configured DeepSeek, OpenAI, and Anthropic environment variables. Edit the image tag in the scripts if you use another tag. The container runs as a non-root user, and the agent can modify the mounted workspace. Without an interactive terminal, `ask` mode cannot approve shell or write operations. For automation in a trusted workspace, use `--mode auto`; high-risk commands still require approval and will be denied when approval is unavailable.

## Options and commands

Run `pony --help` for the full CLI reference. Common options:

| Option | Purpose |
| --- | --- |
| `--workspace PATH` | Select the workspace |
| `--provider deepseek\|openai\|anthropic` | Select the model provider |
| `--model MODEL` | Set the model name |
| `--api-base URL` | Set the API endpoint |
| `--mode plan\|ask\|auto` | Select the permission mode; default is `ask` |
| `--resume` | Resume a session |
| `--offline` | Disable web tools |
| `--no-shell` | Disable `run_shell` and `git_diff` |
| `--no-intent` | Skip intent preplanning |
| `--no-subagents` | Disable subagents and skill tools |
| `--thinking` | Enable thinking and retain reasoning content for OpenAI-compatible APIs |
| `--max-rounds N` | Ask review tasks to finish after N rounds; warn other tasks after N rounds and stop them after 5N rounds |

Interactive commands include `/cd`, `/resume`, `/perm`, `/tools`, `/cost`, `/cancel`, and `/exit`.

## Permissions and sandboxing

File tools are restricted to the workspace and reject path traversal and unsafe links. Shell commands run in a separate sandbox: Landlock and seccomp on Linux/WSL2, or a disposable Docker container on Windows. If the required isolation is unavailable, the shell tool fails instead of running an unrestricted host shell. `plan` mode blocks source writes and shell commands; `ask` mode requests confirmation for writes and some commands; `auto` mode still requires one-time confirmation for high-risk commands and outbound transfers. See the [workspace sandbox documentation](docs/WORKSPACE_SANDBOX.md).

The workspace is the agent's actual writable scope. Before running a task, check that `--workspace` points to the intended project and review the proposed changes.

## Tests

From the source directory:

```bash
python -m pip install -e . pytest
python -m pytest tests test_fix_verify.py -q
```

Some sandbox tests require specific OS capabilities or Docker and skip when those requirements are unavailable. You can also run `python -m pytest test_all.py -q` and `python -m pytest tests/integration/test_project_workflow.py -q`. The test counts from these two historical test files do not represent the full suite.

## License

Pony Code is available under the [MIT License](LICENSE). Run the tests above before contributing; CI runs them on pushes and pull requests. Historical benchmark results will be published after reproducible run records and model configurations are assembled.
