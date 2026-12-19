from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from src.utils import terminal_input as module


@pytest.mark.parametrize("fail", [False, True])
def test_linux_utf8_erase_enabled_before_read_and_restored(fail, monkeypatch):
    monkeypatch.setattr(module.sys,"platform","linux")
    monkeypatch.setattr(module.sys,"stdin",Mock(isatty=lambda:True,fileno=lambda:7))
    original=[0,0,0,2,0,0,[b"\x7f"]]
    calls=[]
    termios=SimpleNamespace(ICANON=2,TCSANOW=0,tcgetattr=lambda fd:original,
                            tcsetattr=lambda fd,when,attrs:calls.append((fd,when,attrs)))
    with patch.dict("sys.modules",{"termios":termios}):
        if fail:
            with pytest.raises(EOFError):
                with module.utf8_terminal_input():
                    assert calls[0][2][0]&0x4000
                    raise EOFError()
        else:
            with module.utf8_terminal_input():
                assert calls[0][2][0]&0x4000
                assert calls[0][2][1:]==original[1:]
    assert len(calls)==2 and calls[-1][2]==original and original[0]==0


@pytest.mark.parametrize("platform,isatty",[("win32",True),("linux",False)])
def test_non_linux_or_pipe_does_not_touch_terminal(platform,isatty,monkeypatch):
    monkeypatch.setattr(module.sys,"platform",platform)
    monkeypatch.setattr(module.sys,"stdin",Mock(isatty=lambda:isatty))
    with patch.dict("sys.modules",{"termios":None}):
        with module.utf8_terminal_input():pass
