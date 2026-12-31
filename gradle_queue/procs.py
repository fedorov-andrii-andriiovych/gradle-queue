"""The processes of a job: finding all of them, pausing, resuming and stopping them.

A Gradle build is a client, a build JVM, a Kotlin daemon, test workers and whatever its tasks start,
in several process groups. A process belongs to a job when the job's token is in its environment, when
it descends from such a process, or when it shares a process group with one. The environment alone is
not enough: macOS hides that of system programs, and a task may start a program with an empty one.

On Windows a build runs in a job object, and the job object tells its processes.
"""

import contextlib
import ctypes
import os
import signal
import struct
import subprocess
import sys
import time
from typing import Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

from . import metrics, windows

TOKEN_ENV = "GRADLE_QUEUE_JOB"
# In the environment of a supervisor, with the token of its job.
SUPERVISOR_ENV = "GRADLE_QUEUE_SUPERVISOR"

_KILL_SECONDS = 5


class Proc(NamedTuple):
    pid: int
    ppid: int
    pgid: int
    uid: int
    stat: str
    # With the pid this names one process: a pid is used again, a pid with its start time is not.
    start: str
    name: str

    @property
    def stopped(self) -> bool:
        return self.stat.startswith("T")


def table() -> Dict[int, Proc]:
    """Every living process, by pid."""
    for delay in (0.1, 0.2, 0.4, 0.8):
        try:
            return _read_table()
        except (OSError, subprocess.SubprocessError):  # "no more processes" of an overloaded computer
            time.sleep(delay)
    return _read_table()


def _read_table() -> Dict[int, Proc]:
    if sys.platform == "win32":
        return {p.pid: Proc(p.pid, p.ppid, 0, 0, "T" if p.stopped else "", p.start, p.name)
                for p in windows.process_table().values()}
    return _read_ps() if metrics.MACOS else _read_proc()


def _read_proc() -> Dict[int, Proc]:
    procs = {}
    boot = metrics.boot_id()
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as f:
                # pid (name) state ppid pgrp ... starttime; the name may hold spaces and brackets.
                head, tail = f.read().rsplit(")", 1)
            with open(f"/proc/{name}/status", encoding="utf-8", errors="replace") as f:
                uid = next(int(line.split()[2]) for line in f if line.startswith("Uid:"))
        except (OSError, ValueError, StopIteration):  # it has just ended
            continue
        v = tail.split()
        if v[0] not in "ZX":
            procs[int(name)] = Proc(int(name), int(v[1]), int(v[2]), uid, v[0], f"{v[19]} {boot}", head.split("(", 1)[1])
    return procs


def _read_ps() -> Dict[int, Proc]:
    out = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,pgid=,uid=,stat=,lstart=,comm="], stdout=subprocess.PIPE,
                         env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}, check=True).stdout
    procs = {}
    for line in out.decode(errors="replace").splitlines():
        f = line.split(None, 10)
        if len(f) < 11 or f[4].startswith("Z"):
            continue
        p = Proc(int(f[0]), int(f[1]), int(f[2]), int(f[3]), f[4], " ".join(f[5:10]), os.path.basename(f[10].strip()))
        procs[p.pid] = p
    return procs


if sys.platform == "win32":
    def environment(pid: int) -> List[bytes]:
        """The environment a process was started with; empty when it cannot be read."""
        return []

    def arguments(pid: int) -> List[str]:
        """The command line of a process; empty when it cannot be read."""
        return windows.command_line(pid)

    def program(pid: int) -> str:
        """The file a process runs; empty when it cannot be told."""
        return windows.image_path(pid)
elif sys.platform == "darwin":
    _libc = ctypes.CDLL(None, use_errno=True)
    _buffer = ctypes.create_string_buffer(1 << 20)  # KERN_ARGMAX

    def _started_with(pid: int) -> Tuple[List[bytes], List[bytes]]:
        """The arguments and the environment."""
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
        size = ctypes.c_size_t(len(_buffer))
        if _libc.sysctl(mib, 3, _buffer, ctypes.byref(size), None, 0) != 0 or size.value < 4:
            return [], []
        # argc, the path of the program, padding, the arguments, the environment.
        raw = ctypes.string_at(_buffer, size.value)
        argc = struct.unpack_from("i", raw)[0]
        end = raw.find(b"\0", 4)
        strings = raw[end:].lstrip(b"\0").split(b"\0") if end > 0 else []
        return strings[:argc], strings[argc:]

    def environment(pid: int) -> List[bytes]:
        """The environment a process was started with; empty when it cannot be read."""
        return _started_with(pid)[1]

    def arguments(pid: int) -> List[str]:
        """The command line of a process; empty when it cannot be read."""
        return [os.fsdecode(a) for a in _started_with(pid)[0]]

    def program(pid: int) -> str:
        """The file a process runs; empty when it cannot be told."""
        path = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
        return os.fsdecode(path.value) if _libc.proc_pidpath(pid, path, len(path)) > 0 else ""
else:
    def environment(pid: int) -> List[bytes]:
        """The environment a process was started with; empty when it cannot be read."""
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                return f.read().split(b"\0")
        except OSError:
            return []

    def arguments(pid: int) -> List[str]:
        """The command line of a process; empty when it cannot be read."""
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return [os.fsdecode(a) for a in f.read().split(b"\0")[:-1]]
        except OSError:
            return []

    def program(pid: int) -> str:
        """The file a process runs; empty when it cannot be told."""
        try:
            return os.readlink(f"/proc/{pid}/exe")
        except OSError:
            return ""


def members(token: str, known: Iterable[Proc], keep: Iterable[str], group: int = 0, job: int = 0,
            apart: Iterable[int] = ()) -> List[Proc]:
    """The living processes of a job. `known` are processes seen before: one of them may have lost its
    parent since. `group` is the process group of the job's command, for whoever can be sure that it is
    still the same one. Left out are programs named in `keep`, the supervisors of other jobs, and
    whatever those started.

    On Windows `job` is the job object of the build, for whoever has it, and `apart` are the supervisors of
    other jobs: one that could not leave the job object is in it."""
    if sys.platform == "win32":
        if job:
            return _members_windows(known, keep, job, apart)
        opened = windows.open_job(job_name(token))
        try:
            return _members_windows(known, keep, opened or 0, apart)
        finally:
            if opened:
                windows.close_handle(opened)
    procs = {pid: p for pid, p in table().items() if p.uid == os.getuid() and pid != os.getpid()}
    mine, supervisor = f"{TOKEN_ENV}={token}".encode(), f"{SUPERVISOR_ENV}=".encode()
    # Linux cuts the name of a process after 15 characters.
    names = {name if metrics.MACOS else name[:15] for name in keep}
    found, apart = set(), {p.pid for p in procs.values() if p.name in names}
    for pid in procs:
        for entry in environment(pid):
            if entry == mine:
                found.add(pid)
            elif entry.startswith(supervisor) and entry != supervisor + token.encode():
                apart.add(pid)
    _spread(procs, apart)
    found |= {k.pid for k in known if k.pid in procs and procs[k.pid].start == k.start}
    found |= {p.pid for p in procs.values() if group and p.pgid == group}
    found -= apart
    others = {pid: p for pid, p in procs.items() if pid not in apart}
    _spread(others, found, groups=True, but=os.getpgrp())
    return [procs[pid] for pid in sorted(found)]


def _spread(procs: Dict[int, Proc], found: Set[int], groups: bool = False, but: int = 0) -> None:
    """Add the descendants of what was found, and with `groups` whoever shares a process group with it."""
    while True:
        shared = {procs[pid].pgid for pid in found} - {but} if groups else set()
        more = {p.pid for p in procs.values() if p.pid not in found and (p.ppid in found or p.pgid in shared)}
        if not more:
            return
        found |= more


def job_name(token: str) -> str:
    """On Windows: the name of the job object of a build."""
    return f"gradle-queue-{token}"


def _program(name: str) -> str:
    """adb.exe is adb."""
    name = name.lower()
    return name[:-4] if name.endswith(".exe") else name


def _members_windows(known: Iterable[Proc], keep: Iterable[str], job: int, apart: Iterable[int]) -> List[Proc]:
    procs = {pid: p for pid, p in table().items() if pid != os.getpid()}

    def spread(found: Set[int]) -> None:
        while True:
            # Windows keeps the pid of a parent that is gone, and gives it to somebody else: a parent is older.
            more = {p.pid for p in procs.values() if p.pid not in found and p.ppid in found
                    and int(procs[p.ppid].start) <= int(p.start)}
            if not more:
                return
            found |= more

    names = {_program(name) for name in keep}
    left_out = {p.pid for p in procs.values() if _program(p.name) in names} | (set(apart) & set(procs))
    spread(left_out)
    found = {k.pid for k in known if k.pid in procs and procs[k.pid].start == k.start}
    if sys.platform == "win32" and job:
        found |= set(windows.job_pids(job)) & set(procs)
    # Without the job object, or after it: what the kernel has not ended yet.
    spread(found)
    return [procs[pid] for pid in sorted(found - left_out)]


def send(processes: Iterable[Proc], sig: int) -> None:
    for p in processes:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(p.pid, sig)


Asleep = Set[Tuple[int, str]]


def pause(token: str, known: Iterable[Proc], keep: Iterable[str], group: int = 0, job: int = 0,
          apart: Iterable[int] = (), asleep: Optional[Asleep] = None) -> List[Proc]:
    """Stop every process. One may have been started between the look and the signal: look again.

    Windows counts how often a process was suspended and does not tell, so `asleep` is the note of whoever
    pauses: the processes that are suspended already."""
    known = list(known)
    asleep = set() if asleep is None else asleep
    for _ in range(10):
        found = members(token, known, keep, group, job, apart)
        if sys.platform == "win32":
            awake = [p for p in found if (p.pid, p.start) not in asleep]
            asleep.update((p.pid, p.start) for p in awake if windows.suspend(p.pid, p.start))
        else:
            awake = [p for p in found if not p.stopped]
            send(awake, signal.SIGSTOP)
        if not awake:
            break
        time.sleep(0.02)
    return found


def wake(processes: Iterable[Proc], asleep: Asleep) -> None:
    """Let what was paused run, for a moment or for good."""
    if sys.platform == "win32":
        for pid, start in asleep:
            windows.resume(pid, start)
        asleep.clear()
    else:
        send(processes, signal.SIGCONT)


def resume(token: str, known: Iterable[Proc], keep: Iterable[str], group: int = 0, job: int = 0,
           apart: Iterable[int] = (), asleep: Optional[Asleep] = None) -> List[Proc]:
    found = members(token, known, keep, group, job, apart)
    wake(found, {(p.pid, p.start) for p in found if p.stopped} if asleep is None else asleep)
    return found


def stop(token: str, known: Iterable[Proc], keep: Iterable[str], grace: float, group: int = 0, job: int = 0,
         apart: Iterable[int] = ()) -> List[Proc]:
    """End every process: ask, wait up to `grace` seconds, then kill. Returns what is still alive.

    Windows has nothing to ask a program with that a JVM would take for a request to end: there it is killed."""
    seen = {(p.pid, p.start): p for p in known}

    def look() -> List[Proc]:
        nonlocal group
        found = members(token, seen.values(), keep, group, job, apart)
        if all(p.pgid != group for p in found):
            group = 0  # it is empty, so its number may be used again
        seen.update({(p.pid, p.start): p for p in found})
        return found

    left = look()
    if sys.platform == "win32":
        end = time.monotonic() + _KILL_SECONDS
        while left and time.monotonic() < end:
            for p in left:
                windows.terminate(p.pid, p.start)
            time.sleep(0.05)
            left = look()
        return left
    if grace > 0:
        send(left, signal.SIGTERM)
        send(left, signal.SIGCONT)  # a stopped process gets no SIGTERM
        end = time.monotonic() + grace
        while left and time.monotonic() < end:
            time.sleep(0.1)
            left = look()
    end = time.monotonic() + _KILL_SECONDS
    while left and time.monotonic() < end:
        send(left, signal.SIGKILL)
        time.sleep(0.05)
        left = look()
    return left


def to_json(processes: Iterable[Proc]) -> List[list]:
    return [list(p) for p in processes]


def from_json(data: Optional[Iterable[list]]) -> List[Proc]:
    return [Proc(*p) for p in data or []]
