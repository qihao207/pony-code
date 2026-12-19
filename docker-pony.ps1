# pony — Docker 版全局命令 (PowerShell)
# 复制到 PATH 中的某个目录后即可在任意目录使用
#
# 用法:
#   pony                          # 交互模式
#   pony "跑一下测试"             # 一行命令
#   pony --resume                 # 恢复会话

$RateLimit = if ($env:PONY_API_RATE_LIMIT) { $env:PONY_API_RATE_LIMIT } else { "off" }
$EnvArgs = @(
    "-e", "ANTHROPIC_API_KEY",
    "-e", "ANTHROPIC_BASE_URL",
    "-e", "DEEPSEEK_API_KEY",
    "-e", "DEEPSEEK_BASE_URL",
    "-e", "OPENAI_API_KEY",
    "-e", "OPENAI_BASE_URL",
    "-e", "PONY_PROVIDER",
    "-e", "PONY_MODEL",
    "-e", "PONY_API_RATE_LIMIT=$RateLimit"
)

# Mount user skills read-only when the host directory exists.
$SkillArgs = @()
$UserSkillsDir = Join-Path $env:USERPROFILE '.pony-code\skills'
if (Test-Path -LiteralPath $UserSkillsDir -PathType Container) {
    $SkillArgs = @('-v', "${UserSkillsDir}:/home/coder/.pony-code/skills:ro")
}

$TtyArgs = if (-not [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected) { @("-it") } else { @("-i") }

docker run $TtyArgs --rm `
  --read-only --cap-drop ALL --security-opt no-new-privileges `
  --cpus 4 --memory 4g --memory-swap 4g --pids-limit 512 `
  --tmpfs /tmp:rw,nosuid,nodev,size=256m,mode=1777 `
  -v "${pwd}:/home/coder/workspace" `
  -v "$env:USERPROFILE/.config/pony-code:/home/coder/.config/pony-code" `
  $SkillArgs `
  $EnvArgs `
  pony-code:latest @args
