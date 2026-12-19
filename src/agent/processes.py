"""Process-tree ownership for Shell tools (including background commands)."""
import os
import signal
import subprocess
import threading
from src.agent.cancellation import CancellationToken, current_token, start_background


class WindowsJob:
    """A kill-on-close Job Object; descendants inherit membership."""
    def __init__(self, proc):
        import ctypes
        from ctypes import wintypes as w
        class BasicLimits(ctypes.Structure):
            _fields_ = [("ProcessTime", ctypes.c_longlong), ("JobTime", ctypes.c_longlong),
                        ("LimitFlags", w.DWORD), ("MinWorkingSet", ctypes.c_size_t),
                        ("MaxWorkingSet", ctypes.c_size_t), ("ActiveProcesses", w.DWORD),
                        ("Affinity", ctypes.c_size_t), ("Priority", w.DWORD), ("Scheduling", w.DWORD)]
        class IO(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in
                        ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes", "OtherBytes")]
        class Limits(ctypes.Structure):
            _fields_ = [("Basic", BasicLimits), ("IO", IO),
                        ("ProcessMemory", ctypes.c_size_t), ("JobMemory", ctypes.c_size_t),
                        ("PeakProcessMemory", ctypes.c_size_t), ("PeakJobMemory", ctypes.c_size_t)]
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
        api.CreateJobObjectW.restype = w.HANDLE
        api.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        api.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        api.CloseHandle.argtypes = [w.HANDLE]
        self.api, self.lock = api, threading.Lock()
        self.handle = api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = Limits()
            limits.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not api.AssignProcessToJobObject(self.handle, int(proc._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            self.close()
            raise

    def close(self):
        with self.lock:
            if self.handle:
                self.api.CloseHandle(self.handle)
                self.handle = None


def managed_popen(*args, **kwargs):
    if os.name != "nt":
        return subprocess.Popen(*args, **kwargs)
    # Start suspended so no descendant can escape before assignment to the job.
    kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x4
    proc = subprocess.Popen(*args, **kwargs)
    try:
        proc._agent_job = WindowsJob(proc)
        import ctypes
        from ctypes import wintypes
        resume = ctypes.WinDLL("ntdll").NtResumeProcess
        resume.argtypes = [wintypes.HANDLE]
        resume.restype = ctypes.c_long
        if resume(int(proc._handle)) != 0:
            raise OSError("Unable to resume owned Shell process")
        return proc
    except BaseException:
        job = getattr(proc, "_agent_job", None)
        if job:
            job.close()
        proc.kill()
        proc.wait()
        raise


def process_options():
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def kill_tree(proc):
    job = getattr(proc, "_agent_job", None)
    if job is not None:
        job.close()
    elif os.name == "nt":
        if proc.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=5,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


def own_process(proc):
    token = current_token() or CancellationToken()
    lock = threading.Lock()
    def stop():
        with lock:
            kill_tree(proc)
    remove = token.register(stop)
    # Retain token until process cleanup, including direct tool consumers.
    def release():
        try:
            job = getattr(proc, "_agent_job", None)
            if job:
                job.close()
            elif os.name != "nt":
                kill_tree(proc)  # Reap descendants even if their shell exited first.
        finally:
            remove()
            if not token.has_resources:
                token.detach()
    return stop, release


def reap_background(proc, release, cleanup=lambda: None):
    def reap():
        try:
            proc.wait()
        finally:
            cleanup()
            release()
    start_background(reap, name=f"shell-{proc.pid}")
