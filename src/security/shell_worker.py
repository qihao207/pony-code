"""Standalone Linux launcher: enforce Landlock before executing any user command."""
import ctypes
import os
from pathlib import Path
import platform
import sys
import subprocess
import signal
import time


def restrict_filesystem(workspace, scratch, read_only=False):
    if sys.platform != "linux" or platform.machine().lower() not in {"x86_64","amd64","aarch64","arm64"}:
        raise RuntimeError("Supported Linux Landlock backend required")
    libc=ctypes.CDLL(None,use_errno=True)
    libc.syscall.restype=ctypes.c_long
    def call(number,*args):
        result=libc.syscall(ctypes.c_long(number),*args)
        if result<0:raise OSError(ctypes.get_errno(),os.strerror(ctypes.get_errno()))
        return result
    abi=call(444,ctypes.c_void_p(),ctypes.c_size_t(0),ctypes.c_uint(1))
    if abi<6:raise RuntimeError("Landlock ABI >= 6 required for file and signal isolation")
    class Ruleset(ctypes.Structure):
        _fields_=[("handled_access_fs",ctypes.c_uint64),("handled_access_net",ctypes.c_uint64),("scoped",ctypes.c_uint64)]
    class Beneath(ctypes.Structure):
        _pack_=1
        _fields_=[("allowed_access",ctypes.c_uint64),("parent_fd",ctypes.c_int32)]
    handled=(1<<15)-1
    attr=Ruleset(handled,0,3)
    fd=call(444,ctypes.byref(attr),ctypes.c_size_t(ctypes.sizeof(attr)),ctypes.c_uint(0))
    read=(1<<0)|(1<<2)|(1<<3)
    # Device creation is never granted, even inside the workspace.
    writable=handled & ~((1<<6)|(1<<11))
    def allow(path,rights):
        path=Path(path)
        if not path.exists():return
        target=os.open(path,os.O_PATH|os.O_CLOEXEC)
        try:
            if not path.is_dir():rights &= (1<<0)|(1<<1)|(1<<2)|(1<<14)
            rule=Beneath(rights,target)
            call(445,ctypes.c_int(fd),ctypes.c_uint(1),ctypes.byref(rule),ctypes.c_uint(0))
        finally:os.close(target)
    try:
        workspace=Path(workspace).resolve(strict=True)
        scratch=Path(scratch).resolve(strict=True)
        if workspace==Path("/") or workspace==Path.home():
            raise RuntimeError("Workspace must not be filesystem root or user home")
        allow(workspace,read if read_only else writable);allow(scratch,writable)
        prefix=Path(sys.base_prefix).resolve()
        if prefix==Path("/"):raise RuntimeError("Unsafe runtime root")
        for path in ("/bin","/lib","/lib64","/usr/bin","/usr/lib","/usr/lib64","/usr/share",
                     prefix/"bin",prefix/"lib",prefix/"lib64",prefix/"share"):
            allow(path,read)
        for path in ("/etc/ssl/certs","/etc/ssl/openssl.cnf","/etc/hosts","/etc/resolv.conf","/etc/nsswitch.conf","/etc/passwd","/etc/ld.so.cache"):
            allow(path,read)
        allow("/dev/null",(1<<1)|(1<<2))
        for path in ("/dev/urandom","/dev/random","/proc/cpuinfo","/proc/meminfo"):
            allow(path,1<<2)
        if libc.prctl(38,1,0,0,0)!=0:
            raise OSError(ctypes.get_errno(),"no_new_privs failed")
        call(446,ctypes.c_int(fd),ctypes.c_uint(0))
    finally:os.close(fd)



def restrict_network():
    """Deny new sockets, including Unix sockets such as Docker's control socket."""
    machine=platform.machine().lower()
    if machine in {"x86_64","amd64"}:
        arch,denied=0xC000003E,[41,101,310,311,312,304,321,165,272,308,425,438,109,112]
    elif machine in {"aarch64","arm64"}:
        arch,denied=0xC00000B7,[198,117,270,271,272,265,280,40,97,268,425,438,154,157]
    else:raise RuntimeError("Unsupported seccomp architecture")
    class Filter(ctypes.Structure):
        _fields_=[("code",ctypes.c_ushort),("jt",ctypes.c_ubyte),("jf",ctypes.c_ubyte),("k",ctypes.c_uint32)]
    class Program(ctypes.Structure):
        _fields_=[("len",ctypes.c_ushort),("filter",ctypes.POINTER(Filter))]
    instructions=[(0x20,0,0,4),(0x15,1,0,arch),(0x06,0,0,0x80000000),
                  (0x20,0,0,0),(0x45,0,1,0x40000000),(0x06,0,0,0x80000000)]
    for number in denied:instructions.extend([(0x15,0,1,number),(0x06,0,0,0x50001)])
    instructions.append((0x06,0,0,0x7FFF0000))
    filters=(Filter*len(instructions))(*(Filter(*values) for values in instructions))
    program=Program(len(instructions),filters)
    libc=ctypes.CDLL(None,use_errno=True)
    if libc.prctl(22,2,ctypes.byref(program),0,0)!=0:
        raise OSError(ctypes.get_errno(),"Cannot install network seccomp filter")


def main():
    workspace,scratch,command=sys.argv[1:4]
    timeout=min(float(sys.argv[4]),600) if len(sys.argv)>4 else 600
    read_only=len(sys.argv)>5 and sys.argv[5]=="read-only"
    try:
        restrict_filesystem(workspace,scratch,read_only)
        restrict_network()
        os.chdir(workspace)
        os.environ.clear()
        os.environ.update(PATH="/usr/local/bin:/usr/bin:/bin",HOME=scratch,TMPDIR=scratch,
                          LANG="C.UTF-8",LC_ALL="C.UTF-8",PYTHONUTF8="1",PYTHONIOENCODING="utf-8",GIT_OPTIONAL_LOCKS="0",GIT_CONFIG_NOSYSTEM="1")
        proc=subprocess.Popen(["/bin/sh","-c",command])
        try:
            deadline=time.monotonic()+timeout
            while proc.poll() is None:
                if time.monotonic()>=deadline:
                    print("SANDBOX_TIMEOUT: execution deadline exceeded",file=sys.stderr,flush=True)
                    # All command descendants remain in this managed group.
                    os.killpg(os.getpgrp(),signal.SIGKILL)
                    return 124
                time.sleep(0.05)
            return proc.returncode
        finally:
            if proc.poll() is None:proc.kill()
            proc.wait()
            # The owner reaps this group; Docker also reaps PID-1 descendants.
    except Exception as exc:
        print(f"SANDBOX_UNAVAILABLE: {exc}",file=sys.stderr)
        return 125


if __name__=="__main__":sys.exit(main())
