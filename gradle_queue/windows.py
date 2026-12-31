"""What Windows offers in the place of flock, signals and /proc. Nothing here is used on another system.

    locks        a file that is opened for nobody else; the kernel closes it when its holder dies
    job objects  every process a build starts is in the job of the build, whatever became of its parent
    pausing      NtSuspendProcess and NtResumeProcess; they count, so a process is suspended once
    readings     GetSystemTimes, GlobalMemoryStatusEx, and a clock that stands still while the computer sleeps
"""

import sys
from typing import IO, Dict, List, NamedTuple, Optional, Tuple

if sys.platform == "win32":
    import ctypes
    import msvcrt
    import os
    import subprocess
    import time
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _nt = ctypes.WinDLL("ntdll")
    _shell = ctypes.WinDLL("shell32", use_last_error=True)

    _INVALID = wintypes.HANDLE(-1).value
    _SHARING_VIOLATION, _MORE_DATA = 32, 234
    _GENERIC_READ, _GENERIC_WRITE = 0x80000000, 0x40000000
    _SHARE_ALL = 7
    _OPEN_EXISTING, _OPEN_ALWAYS = 3, 4
    _SYNCHRONIZE, _TERMINATE, _SUSPEND_RESUME, _QUERY_LIMITED = 0x00100000, 0x0001, 0x0800, 0x1000
    _WAIT_TIMEOUT = 258
    _STILL_SMALL = 0xC0000004  # STATUS_INFO_LENGTH_MISMATCH

    # For subprocess.Popen(creationflags=...).
    NO_WINDOW, NEW_GROUP, BREAKAWAY, SUSPENDED = 0x08000000, 0x00000200, 0x01000000, 0x00000004
    # A console of its own that nobody sees, so closing the caller's console does not reach it.
    DETACHED = NO_WINDOW | NEW_GROUP

    _kernel.CreateFileW.restype = wintypes.HANDLE
    _kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                    wintypes.DWORD, wintypes.HANDLE]
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    _kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _kernel.OpenProcess.restype = wintypes.HANDLE
    _kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4
    _kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                   ctypes.POINTER(wintypes.DWORD)]
    _kernel.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel.OpenJobObjectW.restype = wintypes.HANDLE
    _kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _kernel.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                                  ctypes.c_void_p]
    _kernel.GetSystemTimes.argtypes = [ctypes.POINTER(ctypes.c_uint64)] * 3
    _kernel.QueryUnbiasedInterruptTime.argtypes = [ctypes.POINTER(ctypes.c_uint64)]
    _kernel.LocalFree.argtypes = [ctypes.c_void_p]
    _nt.NtSuspendProcess.argtypes = [wintypes.HANDLE]
    _nt.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _nt.NtQuerySystemInformation.argtypes = [ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                             ctypes.POINTER(wintypes.ULONG)]
    _nt.NtQuerySystemInformation.restype = ctypes.c_ulong
    _nt.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                              ctypes.POINTER(wintypes.ULONG)]
    _nt.NtQueryInformationProcess.restype = ctypes.c_ulong
    _shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    _shell.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]

    class RawProc(NamedTuple):
        pid: int
        ppid: int
        # When it was created. With the pid this names one process: a pid is used again.
        start: str
        name: str
        # Every thread of it is suspended.
        stopped: bool

    # Locks

    def open_exclusive(path: str) -> Optional[int]:
        """Open a file that nobody else can open while the returned handle, or a copy of it in a child, is
        open. None: somebody has it."""
        # A virus scanner may look at a new file for a moment.
        for delay in (0.002, 0.005, 0.01, 0):
            handle = _kernel.CreateFileW(path, _GENERIC_READ | _GENERIC_WRITE, 0, None, _OPEN_ALWAYS, 0x80, None)
            if handle != _INVALID:
                return handle
            if ctypes.get_last_error() != _SHARING_VIOLATION:
                raise ctypes.WinError(ctypes.get_last_error())
            time.sleep(delay)
        return None

    def is_open_exclusive(path: str) -> bool:
        handle = _kernel.CreateFileW(path, _GENERIC_READ, _SHARE_ALL, None, _OPEN_EXISTING, 0x80, None)
        if handle == _INVALID:
            return ctypes.get_last_error() == _SHARING_VIOLATION
        _kernel.CloseHandle(handle)
        return False

    def close_handle(handle: int) -> None:
        _kernel.CloseHandle(handle)

    def inheritable(handle: int) -> None:
        """A child that is started with this handle in its list keeps the file open as long as it lives."""
        if not _kernel.SetHandleInformation(handle, 1, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def open_shared(path: str) -> IO[str]:
        """Open for reading without keeping anybody from replacing or deleting the file: the reader may be
        suspended with a paused build."""
        handle = _kernel.CreateFileW(path, _GENERIC_READ, _SHARE_ALL, None, _OPEN_EXISTING, 0x80, None)
        if handle == _INVALID:
            raise ctypes.WinError(ctypes.get_last_error())
        return os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY), encoding="utf-8")

    def replace(new: str, path: str) -> None:
        """os.replace, also while somebody reads the old file: its readers keep it, the name has the new one.
        Where the file system cannot do that, it is os.replace."""
        handle = _kernel.CreateFileW(new, 0x00010000, _SHARE_ALL, None, _OPEN_EXISTING, 0x80, None)  # DELETE
        if handle == _INVALID:
            raise ctypes.WinError(ctypes.get_last_error())
        name = os.path.abspath(path)

        class RenameInformation(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("RootDirectory", wintypes.HANDLE),
                        ("FileNameLength", wintypes.DWORD), ("FileName", ctypes.c_wchar * (len(name) + 1))]

        # Replace if it exists, as POSIX does.
        information = RenameInformation(0x1 | 0x2, None, 2 * len(name), name)
        try:
            done = _kernel.SetFileInformationByHandle(handle, 22, ctypes.byref(information), ctypes.sizeof(information))
            error = ctypes.get_last_error()
        finally:
            _kernel.CloseHandle(handle)
        if done:
            return
        if error in (1, 50, 87):  # not a function of this file system, not supported, not a parameter of it
            os.replace(new, path)
        else:
            raise ctypes.WinError(error)

    # Processes

    class _UnicodeString(ctypes.Structure):
        _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]

    class _ProcessInformation(ctypes.Structure):
        # SYSTEM_PROCESS_INFORMATION. Its threads follow it.
        _fields_ = [("NextEntryOffset", wintypes.ULONG), ("NumberOfThreads", wintypes.ULONG),
                    ("WorkingSetPrivateSize", ctypes.c_int64), ("HardFaultCount", wintypes.ULONG),
                    ("NumberOfThreadsHighWatermark", wintypes.ULONG), ("CycleTime", ctypes.c_uint64),
                    ("CreateTime", ctypes.c_int64), ("UserTime", ctypes.c_int64), ("KernelTime", ctypes.c_int64),
                    ("ImageName", _UnicodeString), ("BasePriority", wintypes.LONG),
                    ("UniqueProcessId", ctypes.c_void_p), ("InheritedFromUniqueProcessId", ctypes.c_void_p),
                    ("HandleCount", wintypes.ULONG), ("SessionId", wintypes.ULONG),
                    ("UniqueProcessKey", ctypes.c_size_t), ("VirtualSizes", ctypes.c_size_t * 2),
                    ("PageFaultCount", wintypes.ULONG), ("Sizes", ctypes.c_size_t * 9),
                    ("Operations", ctypes.c_int64 * 6)]

    class _ThreadInformation(ctypes.Structure):
        _fields_ = [("KernelTime", ctypes.c_int64), ("UserTime", ctypes.c_int64), ("CreateTime", ctypes.c_int64),
                    ("WaitTime", wintypes.ULONG), ("StartAddress", ctypes.c_void_p),
                    ("ClientId", ctypes.c_void_p * 2), ("Priority", wintypes.LONG), ("BasePriority", wintypes.LONG),
                    ("ContextSwitches", wintypes.ULONG), ("ThreadState", wintypes.ULONG),
                    ("WaitReason", wintypes.ULONG)]

    _WAITING = _SUSPENDED = 5

    _table_size = 1 << 19

    def process_table() -> Dict[int, RawProc]:
        """Every living process, by pid."""
        global _table_size
        while True:
            buffer = ctypes.create_string_buffer(_table_size)
            needed = wintypes.ULONG()
            status = _nt.NtQuerySystemInformation(5, buffer, _table_size, ctypes.byref(needed))
            if status == 0:
                break
            if status != _STILL_SMALL:
                raise OSError(f"NtQuerySystemInformation failed: {status:#x}")
            _table_size = max(needed.value, _table_size) + (1 << 16)
        procs, offset = {}, 0
        while True:
            entry = _ProcessInformation.from_buffer(buffer, offset)
            pid = entry.UniqueProcessId or 0
            name = ctypes.wstring_at(entry.ImageName.Buffer, entry.ImageName.Length // 2) if entry.ImageName.Buffer else ""
            if pid:
                threads = (_ThreadInformation * entry.NumberOfThreads).from_buffer(
                    buffer, offset + ctypes.sizeof(_ProcessInformation))
                stopped = bool(threads) and all(t.ThreadState == _WAITING and t.WaitReason == _SUSPENDED for t in threads)
                procs[pid] = RawProc(pid, entry.InheritedFromUniqueProcessId or 0, str(entry.CreateTime), name, stopped)
            if not entry.NextEntryOffset:
                return procs
            offset += entry.NextEntryOffset

    def open_process(pid: int, start: Optional[str] = None, access: int = _SYNCHRONIZE) -> Optional[int]:
        """A handle of the process with this pid, and with `start` only of the one that was created then.
        None: it is gone, or not ours to open."""
        handle = _kernel.OpenProcess(access | _QUERY_LIMITED, False, pid)
        if not handle:
            return None
        if start is not None and _created(handle) != start:
            _kernel.CloseHandle(handle)
            return None
        return handle

    def _created(handle: int) -> str:
        times = [ctypes.c_uint64() for _ in range(4)]
        if not _kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return ""
        return str(times[0].value)

    def is_alive(handle: int) -> bool:
        return _kernel.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT

    def parent_handle() -> Optional[int]:
        """The process that started this one, to see when it is gone. None: it is gone already."""
        table = process_table()
        me = table.get(os.getpid())
        parent = table.get(me.ppid) if me else None
        # A pid is used again: a parent is older than its child.
        if not me or not parent or int(parent.start) > int(me.start):
            return None
        return open_process(parent.pid, parent.start)

    def _with(pid: int, start: str, access: int, call: object) -> bool:
        handle = open_process(pid, start, access)
        if handle is None:
            return False
        try:
            return bool(call(handle))  # type: ignore[operator]
        finally:
            _kernel.CloseHandle(handle)

    def handle_of(process: "subprocess.Popen[bytes]") -> int:
        return int(getattr(process, "_handle"))  # noqa: B009

    def suspend(pid: int, start: str) -> bool:
        """Once per pause: a process that is suspended twice has to be resumed twice."""
        return _with(pid, start, _SUSPEND_RESUME, lambda h: _nt.NtSuspendProcess(h) == 0)

    def resume(pid: int, start: str) -> bool:
        return _with(pid, start, _SUSPEND_RESUME, lambda h: _nt.NtResumeProcess(h) == 0)

    def resume_handle(handle: int) -> None:
        """For a process that was started suspended."""
        _nt.NtResumeProcess(handle)

    def terminate(pid: int, start: str) -> bool:
        return _with(pid, start, _TERMINATE, lambda h: _kernel.TerminateProcess(h, 1))

    def image_path(pid: int) -> str:
        """The file a process runs; empty when it cannot be told."""
        handle = open_process(pid, access=0)
        if handle is None:
            return ""
        try:
            path, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
            return path.value if _kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)) else ""
        finally:
            _kernel.CloseHandle(handle)

    def command_line(pid: int) -> List[str]:
        """The arguments of a process; empty when they cannot be read."""
        handle = open_process(pid, access=0)
        if handle is None:
            return []
        try:
            buffer = ctypes.create_string_buffer(1 << 16)
            if _nt.NtQueryInformationProcess(handle, 60, buffer, len(buffer), None) != 0:  # ProcessCommandLineInformation
                return []
            line = _UnicodeString.from_buffer(buffer)
            text = ctypes.wstring_at(line.Buffer, line.Length // 2) if line.Buffer else ""
        finally:
            _kernel.CloseHandle(handle)
        return split_command_line(text)

    def split_command_line(text: str) -> List[str]:
        if not text.strip():
            return []
        count = ctypes.c_int()
        found = _shell.CommandLineToArgvW(text, ctypes.byref(count))
        if not found:
            return []
        try:
            return [found[i] for i in range(count.value)]
        finally:
            _kernel.LocalFree(found)

    # Job objects

    class _BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [("Basic", _BasicLimits), ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    _KILL_ON_CLOSE, _BREAKAWAY_OK = 0x2000, 0x0800

    def _limit(job: int, flags: int) -> None:
        limits = _ExtendedLimits()
        limits.Basic.LimitFlags = flags
        if not _kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())

    def create_job(name: Optional[str] = None) -> int:
        """A job whose processes the kernel ends when the last handle of the job is closed, which is when its
        creator dies. A process inside may start one outside: the supervisor of a job in a job. Whoever knows
        the name can ask who is in it."""
        job = _kernel.CreateJobObjectW(None, name)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        _limit(job, _KILL_ON_CLOSE | _BREAKAWAY_OK)
        return job

    def open_job(name: str) -> Optional[int]:
        """To ask who is in it. None: there is no such job, so nothing is in it."""
        return _kernel.OpenJobObjectW(0x0004, False, name) or None  # JOB_OBJECT_QUERY

    def keep_alive_on_close(job: int) -> None:
        """What is left in the job, a program that is not to be stopped, outlives the job."""
        _limit(job, _BREAKAWAY_OK)

    def assign(job: int, process_handle: int) -> None:
        if not _kernel.AssignProcessToJobObject(job, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def job_pids(job: int) -> List[int]:
        size = 1024
        while True:
            buffer = (ctypes.c_size_t * (size + 1))()
            if _kernel.QueryInformationJobObject(job, 3, buffer, ctypes.sizeof(buffer), None):
                break
            if ctypes.get_last_error() != _MORE_DATA:
                raise ctypes.WinError(ctypes.get_last_error())
            size *= 4
        # Two 32-bit counts, how many there are and how many are listed, then the pids.
        listed = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_uint32))[1]
        return [buffer[1 + i] for i in range(listed)]

    def terminate_job(job: int) -> None:
        _kernel.TerminateJobObject(job, 1)

    # Readings

    def cpu_times() -> Tuple[float, float]:
        """Busy and idle seconds of all cores since boot."""
        idle, kernel, user = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
        if not _kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            raise ctypes.WinError(ctypes.get_last_error())
        # The kernel time includes the idle time.
        return (kernel.value + user.value - idle.value) / 1e7, idle.value / 1e7

    class _MemoryStatus(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD)] + [
            (n, ctypes.c_uint64) for n in ("ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                                           "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")]

    def memory() -> Tuple[float, float]:
        """In percent: the physical memory in use, and the memory promised to programs (the commit charge) of
        what the system can promise."""
        status = _MemoryStatus()
        status.dwLength = ctypes.sizeof(status)
        if not _kernel.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise ctypes.WinError(ctypes.get_last_error())
        physical = 100.0 * (status.ullTotalPhys - status.ullAvailPhys) / status.ullTotalPhys
        committed = 100.0 * (status.ullTotalPageFile - status.ullAvailPageFile) / status.ullTotalPageFile
        return physical, committed

    def physical_memory() -> int:
        """In bytes."""
        status = _MemoryStatus()
        status.dwLength = ctypes.sizeof(status)
        if not _kernel.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(status.ullTotalPhys)

    def awake_seconds() -> float:
        """Seconds since boot that the computer was awake. The same for every process."""
        ticks = ctypes.c_uint64()
        _kernel.QueryUnbiasedInterruptTime(ctypes.byref(ticks))
        return ticks.value / 1e7

    def boot_time() -> str:
        buffer = (ctypes.c_int64 * 6)()  # SYSTEM_TIMEOFDAY_INFORMATION starts with BootTime
        if _nt.NtQuerySystemInformation(3, buffer, ctypes.sizeof(buffer), None) != 0:
            raise OSError("NtQuerySystemInformation(SystemTimeOfDayInformation) failed")
        return str(buffer[0])

    def on_battery() -> bool:
        status = (ctypes.c_ubyte * 12)()  # SYSTEM_POWER_STATUS starts with ACLineStatus: 0 offline, 1 online
        return bool(_kernel.GetSystemPowerStatus(status)) and status[0] == 0
