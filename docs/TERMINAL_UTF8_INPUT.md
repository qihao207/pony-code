# Docker/Linux中文退格修复

现象：正常输入中文、按退格删除、再输入后，出现输入编码异常。
根因：Linux canonical终端未启用IUTF8时，VERASE可能只删除UTF-8字符的最后一个字节，剩余字节被Python解码为孤立代理字符。
此前的Unicode校验正确拦截了损坏输入，但没有解决终端删除造成的损坏。

现在readline在显示ASK提示符之前启用Linux IUTF8，使退格按完整UTF-8字符处理。
使用TCSANOW，不清空粘贴缓冲；返回或异常后恢复原终端属性。
Windows及非TTY输入不改终端属性。不可恢复的真实损坏输入仍拒绝，不使用errors=ignore/replace吞掉用户约束。

实现：src/utils/terminal_input.py、src/terminal.py。

验证：
- 完整回归336 passed，30 subtests passed。
- 在无网络、只读源码挂载的临时Linux容器中，以真实PTY测试5个案例：中文退格、连续删除重输、约束文字、中英文混合及emoji。
- 修复开启时5例输入均准确；关闭修复并关闭IUTF8时5例均复现InvalidUserInput。
- 脚本：scripts/test_terminal_utf8_pty.py；--baseline用于对照。

Docker需要重新构建实际使用的镜像并创建新容器。
如果启动命令用pony:local，就构建pony:local；使用pony则构建pony。只重启旧容器不会更新/app源码。
本次测试通过挂载当前源码验证输入修复，未重建或修改用户原有运行容器。
