"""Read-only UTF-8/GBK compatibility; never replace damaged bytes silently."""
from pathlib import Path
import pytest
from src.agent.loop import Engine  # Initialize existing package imports first.
from src.tools.file_tools import ReadFile


@pytest.mark.parametrize("encoding,text",[("utf-8","中文与emoji😀"),("gbk","中文源码：你好"),("ascii","print(1)")])
def test_supported_text_preserves_source(tmp_path,encoding,text):
    p=tmp_path/"sample.py";data=(text+"\r\n").encode(encoding);p.write_bytes(data)
    result=ReadFile(tmp_path).execute(path="sample.py")
    assert not result.is_error and result.content==text+"\n"
    assert p.read_bytes()==data


def test_gbk_line_paging_and_bounds(tmp_path):
    p=tmp_path/"a.txt";p.write_bytes("第一行\r\n第二行\r第三行\n".encode("gbk"))
    tool=ReadFile(tmp_path)
    assert tool.execute(path="a.txt",start_line=2,end_line=3).content=="     2 | 第二行\n     3 | 第三行"
    assert tool.execute(path="a.txt",start_line=4).is_error


def test_empty_file(tmp_path):
    (tmp_path/"empty").write_bytes(b"")
    result=ReadFile(tmp_path).execute(path="empty")
    assert not result.is_error and result.content==""


def test_invalid_in_both_encodings_is_not_silently_replaced(tmp_path):
    (tmp_path/"bad").write_bytes(b"\xff")
    result=ReadFile(tmp_path).execute(path="bad")
    assert result.is_error and "UTF-8或GBK" in result.content
    assert (tmp_path/"bad").read_bytes()==b"\xff"


def test_full_read_uses_one_disk_snapshot(tmp_path,monkeypatch):
    import src.tools.file_tools as file_tools
    p=tmp_path/"a";p.write_bytes("中文".encode("gbk"));original=file_tools.read_workspace_bytes;calls=[]
    def read(path,root):
        calls.append(path)
        return original(path,root)
    monkeypatch.setattr(file_tools,"read_workspace_bytes",read)
    assert ReadFile(tmp_path).execute(path="a").content=="中文"
    assert calls==[p]


def test_path_protection_and_missing_file_remain(tmp_path):
    tool=ReadFile(tmp_path)
    assert tool.execute(path="../outside.txt").is_error
    assert tool.execute(path="missing.txt").is_error
