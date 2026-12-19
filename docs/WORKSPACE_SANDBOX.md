# 工作区路径与代码执行沙箱

## 文件工具边界

workspace_paths.relative_name 统一验证相对路径，跨平台拒绝绝对路径、Windows驱动器相对路径、UNC/设备路径、ADS流、..穿越、控制字符、保留设备名与尾随空格/点。
resolve_workspace 拒绝符号链接、Windows reparse/junction及硬链接；文件写工具不允许修改.git/.sessions内部数据。
读写不只依赖提前resolve：Linux逐级打开目录fd并用O_NOFOLLOW打开文件；Windows持有禁止共享写/删除的目录句柄，OPEN_REPARSE_POINT打开文件，再验证真实句柄路径和文件类型，验证前不截断文件。
搜索使用逐文件的受控读取；Glob与列目录过滤不安全链接。技能正文/参考资料、继承的CLAUDE.md和输出归档也使用受控读取/写入。
背景记忆提取的读取工具由系统根目录改为明确的memory_dir。显式配置的技能和记忆目录，以及继承CLAUDE.md的上级目录，是各自有界的受信任来源，不代表模型可任意读工作区外路径。

## Shell不是单纯设置cwd

所有Shell通过独立Linux启动器执行；无法建立隔离时失败，不回退到裸Shell。
Linux要求Landlock ABI>=6和seccomp，支持x86_64/ARM64；workspace与独立临时目录可写，指定运行库及少量系统配置只读，其他文件操作默认拒绝。限制由内核检查，子进程继承，变量/脚本不能绕过。
Seccomp拒绝新网络/Unix socket、ptrace、跨进程内存读取、pidfd_getfd、io_uring、挂载/namespace变更及进程组脱离；Landlock scoped signal阻止向Harness发送信号。
启动器用-I启动、源码在ShellTool导入时固定为内存快照并复制到工作区外临时目录，避免任务中篡改下一轮启动器。Linux的初始Python运行时必须位于工作区外；工作区不得包含系统临时目录，执行前拒绝已有硬链接文件。
环境只传最小启动所需字段；进入沙箱后清空重建，不继承API密钥或宿主Git全局配置。

Windows依赖已有Docker Linux镜像，默认pony-code:latest，可用PONY_EXECUTION_IMAGE指定。--pull never，镜像缺失不自动联网拉取。
每次命令独立容器：仅挂workspace和只读启动器；无Docker socket、API密钥和额外用户目录挂载；非root、只读根、cap-drop ALL、no-new-privileges、network none、2 CPU/1GB内存/128 PID、128MB私有tmpfs。
Windows命令现在使用/bin/sh及相对路径，不支持cmd.exe/PowerShell语法或宿主Python.exe路径。Git读工具也在只读工作区沙箱中执行，并关闭external diff/textconv/fsmonitor；safe.directory只信任当前挂载目录。
Git行为使用项目本地配置，不继承宿主全局autocrlf等设置。项目依赖需预装进镜像或离线安装到工作区，不支持在线pip/npm/git push或启动网络服务。Harness自己的LLM API请求不受命令子进程的网络过滤影响。

## 生命周期与资源边界

取消回调终止受管理进程组；Windows同时移除当前随机命名执行容器。禁止setsid/setpgid使命令不能脱离受管理组。
短超时直接停止并返回TOOL_TIMEOUT；正常命令默认30秒，15秒后可能转后台，但启动器仍执行总时限；显式后台默认最多600秒，指定timeout可缩短，最大600秒。
worker超时终止自己的命令组。宿主被强杀时无法执行Docker清理回调，容器可能存活到硬时限后退出，不宣称立即清理。
Docker包装脚本另为整个Harness配置4CPU/4GB/512PID、只读根与256MB临时目录。直接Linux运行的每次命令没有独立cgroup CPU/内存配额，应通过容器配置上限。
沙箱授予的是工作区访问，不是整个工作区免于恶意修改；挂载工作区仍真实可写。Shell对工作区的写入不会遵循编辑工具租约。信任宿主内核、运行时及Harness安装，不保证抵抗内核漏洞或已控制宿主的攻击者。

## 验证

python -m pytest tests test_fix_verify.py -q
python scripts/test_workspace_sandbox_windows.py
Linux测试脚本scripts/test_workspace_sandbox_linux.py在Docker中挂载当前源码运行，使用真实Landlock/seccomp；报告位于benchmark_runs/sandbox-path-check。
Windows真实验证工作区执行、API密钥隔离、取消移除容器；Linux真实验证17项，含外部读写、间接脚本、变量、符号链接、只读执行、继承、网络/Unix socket、父进程信号、脱离进程组、超时和后代取消。
原Native Windows Job对象测试使用测试专用启动计划保留进程生命周期验证，不能将其当作Docker宿主强杀后的即时清理证明。

## 启动

本地Windows必须Docker已启动且Linux执行镜像存在；运行python main.py --workspace指定项目即可。
容器方式需要从改后的源码重建实际使用的镜像标签并新建容器，旧容器仅重启不会更新/app源码。示例：docker build -t pony-code:latest .；使用其他标签时设置 PONY_EXECUTION_IMAGE 为该标签。
