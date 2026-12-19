"""Workspace-relative names and no-follow file IO shared by all file tools."""
import io
import os
from pathlib import Path, PureWindowsPath
import stat

_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1,10)), *(f"LPT{i}" for i in range(1,10))}


def relative_name(value, *, pattern=False):
    if not isinstance(value,str) or not value or any(ord(c)<32 for c in value):
        raise ValueError("Path must be a nonempty string without control characters")
    win=PureWindowsPath(value)
    if Path(value).is_absolute() or win.drive or win.root or ":" in value:
        raise ValueError("Absolute, drive, device and alternate-stream paths are forbidden")
    value=value.replace("\\", "/")
    for part in value.split("/"):
        if part=="..":raise ValueError("Parent traversal is forbidden")
        if part in {"", "."}:continue
        if part.endswith((" ",".")) or part.split(".")[0].upper() in _RESERVED:
            raise ValueError("Ambiguous or reserved path component")
        if not pattern and any(c in part for c in '*?<>|"'):
            raise ValueError("Invalid path component")
    return value


def resolve_workspace(value, root, *, for_write=False):
    name=relative_name(value)
    root=Path(root).resolve(strict=True)
    candidate=root/name
    if for_write and any(part.casefold() in {".git", ".sessions"} for part in Path(name).parts):
        raise ValueError("Agent tools cannot modify Git internals or session state")
    current=root
    for part in Path(name).parts:
        current=current/part
        try:info=current.lstat()
        except FileNotFoundError:continue
        if stat.S_ISLNK(info.st_mode) or getattr(info,"st_file_attributes",0)&0x400:
            raise ValueError("Symbolic links and Windows reparse points are forbidden")
        if stat.S_ISREG(info.st_mode) and info.st_nlink>1:
            raise ValueError("Hard-linked files are forbidden")
    resolved=candidate.resolve()
    if not resolved.is_relative_to(root):raise ValueError("Path escapes workspace")
    return resolved


def _open_file(path, root, *, write=False, exclusive=False):
    root=Path(root).resolve(strict=True)
    path=resolve_workspace(Path(path).relative_to(root).as_posix(),root,for_write=write)
    parts=path.relative_to(root).parts
    if not parts:raise ValueError("Expected a file, not workspace root")
    flags=os.O_RDWR|os.O_CREAT if write else os.O_RDONLY
    if write and exclusive:flags |= os.O_EXCL
    if os.name=="posix":
        # Anchor every component to an open directory; reject link substitution.
        directory=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            for part in parts[:-1]:
                if write:
                    try:os.mkdir(part,dir_fd=directory)
                    except FileExistsError:pass
                child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=directory)
                os.close(directory);directory=child
            fd=os.open(parts[-1],flags|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=directory)
        finally:os.close(directory)
    else:
        import ctypes,msvcrt
        from ctypes import wintypes
        api=ctypes.WinDLL("kernel32",use_last_error=True)
        api.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
        api.CreateFileW.restype=wintypes.HANDLE
        api.CloseHandle.argtypes=[wintypes.HANDLE]
        api.GetFinalPathNameByHandleW.argtypes=[wintypes.HANDLE,wintypes.LPWSTR,wintypes.DWORD,wintypes.DWORD]
        api.GetFinalPathNameByHandleW.restype=wintypes.DWORD
        anchors=[]
        def close_anchors():
            for handle in reversed(anchors):api.CloseHandle(handle)
            anchors.clear()
        def opened_path(handle):
            buf=ctypes.create_unicode_buffer(32768)
            size=api.GetFinalPathNameByHandleW(handle,buf,len(buf),0)
            if not size or size>=len(buf):raise OSError("Cannot validate opened file handle")
            actual=buf.value
            if actual.startswith("\\\\?\\UNC\\"):actual="\\\\"+actual[8:]
            elif actual.startswith("\\\\?\\"):actual=actual[4:]
            return Path(actual)
        def open_handle(target,access,creation,flags):
            # No shared write/delete access: held directory identities cannot be
            # renamed or changed into junctions while the operation is running.
            target_text=str(target)
            if target_text.startswith("\\\\"):
                target_text="\\\\?\\UNC\\"+target_text[2:]
            else:
                target_text="\\\\?\\"+target_text
            handle=api.CreateFileW(target_text,access,1,None,creation,flags,None)
            if handle==ctypes.c_void_p(-1).value:raise ctypes.WinError(ctypes.get_last_error())
            return handle
        fd=None
        try:
            parent=root
            anchors.append(open_handle(parent,0x80,3,0x2200000))
            for part in parts[:-1]:
                parent=parent/part
                if write:
                    try:os.mkdir(parent)
                    except FileExistsError:pass
                handle=open_handle(parent,0x80,3,0x2200000)
                anchors.append(handle)
                checked=opened_path(handle)
                if not checked.is_relative_to(root):raise ValueError("Directory handle escapes workspace")
                resolve_workspace(checked.relative_to(root).as_posix(),root,for_write=write)
            handle=open_handle(path,0xC0000000 if write else 0x80000000,
                               (1 if exclusive else 4) if write else 3,0x200000)
            try:fd=msvcrt.open_osfhandle(handle,os.O_BINARY|(os.O_RDWR if write else os.O_RDONLY))
            except BaseException:api.CloseHandle(handle);raise
            checked=opened_path(msvcrt.get_osfhandle(fd))
            if not checked.is_relative_to(root):raise ValueError("Opened file escapes workspace")
            resolve_workspace(checked.relative_to(root).as_posix(),root,for_write=write)
        except BaseException:
            if fd is not None:os.close(fd)
            close_anchors();raise
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink>1:
            raise ValueError("Only regular, non-hard-linked files are allowed")
        return fd, close_anchors if os.name=="nt" else lambda: None
    except BaseException:
        os.close(fd)
        if os.name=="nt":close_anchors()
        raise


def read_workspace_bytes(path, root):
    fd,cleanup=_open_file(path,root)
    try:
        with os.fdopen(fd,"rb") as file:return file.read()
    finally:cleanup()


def write_workspace_text(path, root, text, *, exclusive=False):
    fd,cleanup=_open_file(path,root,write=True,exclusive=exclusive)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as file:
            os.ftruncate(file.fileno(),0)
            file.write(text)
    finally:cleanup()



def write_workspace_bytes(path, root, data):
    fd,cleanup=_open_file(path,root,write=True)
    try:
        with os.fdopen(fd,"wb") as file:
            os.ftruncate(file.fileno(),0)
            file.write(data)
    finally:cleanup()
