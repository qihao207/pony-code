"""Enable character-aware UTF-8 erase in Linux canonical terminal input."""
from contextlib import contextmanager
import sys


@contextmanager
def utf8_terminal_input():
    if not sys.platform.startswith("linux") or not sys.stdin.isatty():
        yield
        return
    import termios
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    # Linux uapi asm-generic/termbits.h: Python builds may not export IUTF8.
    utf8_flag = getattr(termios, "IUTF8", 0x4000)
    changed = bool(original[3] & termios.ICANON) and not (original[0] & utf8_flag)
    if changed:
        attributes = list(original)
        attributes[0] |= utf8_flag
        # Do not flush queued/pasted input when enabling correct erase.
        termios.tcsetattr(fd, termios.TCSANOW, attributes)
    try:
        yield
    finally:
        if changed:
            termios.tcsetattr(fd, termios.TCSANOW, original)
