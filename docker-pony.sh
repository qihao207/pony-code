#!/bin/bash
# pony — Docker 版全局命令
# 复制到 /usr/local/bin/pony 后即可在任意目录使用
#
# 用法:
#   pony                          # 交互模式
#   pony "跑一下测试"              # 一行命令
#   pony --resume                 # 恢复会话
#   pony --provider anthropic     # 用 Claude

# 挂载当前目录为 workspace，透传已设置的 API 环境变量
if [ -t 0 ] && [ -t 1 ]; then
  tty_args=(-it)
else
  tty_args=(-i)
fi
exec docker run "${tty_args[@]}" --rm \
  -v "$(pwd):/home/coder/workspace" \
  -v "$HOME/.config/pony-code:/home/coder/.config/pony-code" \
  -e ANTHROPIC_API_KEY \
  -e ANTHROPIC_BASE_URL \
  -e DEEPSEEK_API_KEY \
  -e DEEPSEEK_BASE_URL \
  -e OPENAI_API_KEY \
  -e OPENAI_BASE_URL \
  -e PONY_PROVIDER \
  -e PONY_MODEL \
  -e PONY_API_RATE_LIMIT="${PONY_API_RATE_LIMIT:-off}" \
  pony-code:latest "$@"
