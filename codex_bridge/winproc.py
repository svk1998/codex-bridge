"""Start a process tree inside a Windows Job Object so it can be killed as a whole.

The process is created suspended, assigned to a job created with
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, and only then resumed. That closes the gap
in which npm's codex.cmd shim (cmd.exe) could start node.exe before the job
assignment. Every process it starts afterwards is in the job too, so
TerminateJobObject ends Codex and every shell it started, and if the server
dies Windows closes the job handle and kills the tree.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import subprocess
from ctypes import wintypes

log = logging.getLogger("codex_bridge.winproc")

CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000

JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")

_kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
_kernel32.SetInformationJobObject.restype = wintypes.BOOL
_kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
_kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
_kernel32.TerminateJobObject.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL
_ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
_ntdll.NtResumeProcess.restype = ctypes.c_long


def _create_kill_on_close_job() -> int:
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not _kernel32.SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                             ctypes.byref(info), ctypes.sizeof(info)):
        err = ctypes.get_last_error()
        _kernel32.CloseHandle(job)
        raise ctypes.WinError(err)
    return job


class JobProcess:
    """An asyncio subprocess plus the Job Object that holds its whole tree."""

    def __init__(self, proc: asyncio.subprocess.Process, job: int | None):
        self.proc = proc
        self.job = job

    @property
    def pid(self) -> int:
        return self.proc.pid

    def kill(self) -> None:
        """End the process and every descendant. Safe to call more than once."""
        if self.job:
            if _kernel32.TerminateJobObject(self.job, 1):
                return
            log.warning("TerminateJobObject failed (error %s); using taskkill", ctypes.get_last_error())
        subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)

    def close(self) -> None:
        """Release the job handle; anything still running in the job is killed."""
        if self.job:
            _kernel32.CloseHandle(self.job)
            self.job = None


async def start(args: list[str], *, cwd: str, env: dict[str, str] | None = None,
                limit: int = 2 ** 16) -> JobProcess:
    """Start `args` with stdin/stdout/stderr pipes, inside a kill-on-close job."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        limit=limit,
        creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW | CREATE_SUSPENDED,
    )
    popen = proc._transport.get_extra_info("subprocess")  # owns the process handle
    handle = int(popen._handle)
    job = None
    try:
        job = _create_kill_on_close_job()
        if not _kernel32.AssignProcessToJobObject(job, handle):
            log.warning("AssignProcessToJobObject failed (error %s); falling back to taskkill",
                        ctypes.get_last_error())
            _kernel32.CloseHandle(job)
            job = None
    except OSError as e:
        log.warning("could not create a Job Object (%s); falling back to taskkill", e)
        job = None
    finally:
        _ntdll.NtResumeProcess(handle)
    return JobProcess(proc, job)
