"""A queue of its own in a temporary home, a fake load, and projects with a fake gradlew."""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest

WINDOWS = sys.platform == "win32"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GRADLEQ = os.path.join(ROOT, "bin", "gradleq")

# ./gradlew <seconds> [exit code] [lines...]: notes its start and end in ../events, prints the lines.
GRADLEW = """#!{python}
import os, sys, time
name = os.path.basename(os.getcwd())
def note(what):
    with open(os.path.join(os.path.dirname(os.getcwd()), "events"), "a", encoding="utf-8") as f:
        f.write("%s %s\\n" % (what, name))
note("start")
print("> Task :fake", flush=True)
for line in sys.argv[3:]:
    print(line, flush=True)
end = time.monotonic() + float(sys.argv[1])
while time.monotonic() < end:
    time.sleep(0.05)
note("end")
sys.exit(int(sys.argv[2]) if len(sys.argv) > 2 else 0)
"""


# For a child: an empty environment, but for what a program of Windows needs to start at all.
BARE = "{k: v for k, v in __import__('os').environ.items() if k.upper() == 'SYSTEMROOT'}"
posix = unittest.skipIf(WINDOWS, "Windows has no signals, no process groups and no /bin/sh")


def replace(new, path):
    """os.replace, also while a supervisor reads the file."""
    if WINDOWS:
        from gradle_queue import windows
        windows.replace(new, path)
    else:
        os.replace(new, path)


def kill(pid):
    """Without a chance to clean up."""
    os.kill(pid, signal.SIGTERM if WINDOWS else signal.SIGKILL)


def interrupt(p):
    """What Ctrl+C in a terminal does, or a `kill`."""
    p.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM)


def runs(pid):
    if WINDOWS:
        from gradle_queue import windows
        handle = windows.open_process(pid)
        if handle is None:
            return False
        try:
            return windows.is_alive(handle)
        finally:
            windows.close_handle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def program(path, sh, py):
    """A program for a test: a script for sh, and on Windows a batch file that runs the Python code `py`
    with the same arguments. Returns the file to start."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not WINDOWS:
        with open(path, "w") as f:
            f.write(f"#!/bin/sh\n{sh}\n")
        os.chmod(path, 0o755)
        return path
    with open(path + ".py", "w") as f:
        f.write(f"import os, subprocess, sys, time\nsys.stdout.reconfigure(newline='\\n')\n{py}\n")
    with open(path + ".cmd", "w") as f:
        f.write(f'@"{sys.executable}" "%~dpn0.py" %*\n')
    return path + ".cmd"


class QueueCase(unittest.TestCase):
    config = {}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.home = os.path.join(self.tmp, "home")
        os.mkdir(self.home)
        self.load_file = os.path.join(self.tmp, "load")
        self.load(10)
        self.configure(**self.config)
        self.clients = []
        self.addCleanup(self.stop_everything)

    def configure(self, **settings):
        settings = {"settle_seconds": 1, "budget_max": 4, "budget_initial": 2, "fake_load": self.load_file, **settings}
        with open(os.path.join(self.home, "config.json"), "w") as f:
            json.dump(settings, f)

    def load(self, cpu, mem=20, battery=False):
        with open(self.load_file + ".new", "w") as f:
            f.write(f"{cpu} {mem}{' battery' if battery else ''}\n")
        replace(self.load_file + ".new", self.load_file)

    def stop_everything(self):
        ids = [str(j["id"]) for j in self.jobs()]
        if ids:
            self.gradleq("cancel", *ids)
        for p in self.clients:
            if p.poll() is None:
                p.kill()
            p.communicate()
        if WINDOWS:
            self.until_the_supervisors_are_gone()

    def until_the_supervisors_are_gone(self):
        """Windows deletes no file that a process has open, and a supervisor has some for a moment after its job."""
        from gradle_queue.store import is_locked
        jobs = os.path.join(self.home, "state", "jobs")
        end = time.monotonic() + 15
        while time.monotonic() < end and any(is_locked(os.path.join(jobs, job, "alive")) for job in os.listdir(jobs)):
            time.sleep(0.05)

    def project(self, name):
        path = os.path.join(self.tmp, name)
        os.makedirs(path, exist_ok=True)
        gradlew = os.path.join(path, "gradlew")
        with open(gradlew, "w") as f:
            f.write(GRADLEW.format(python=sys.executable))
        os.chmod(gradlew, 0o755)
        if WINDOWS:
            with open(gradlew + ".bat", "w") as f:
                f.write(f'@"{sys.executable}" "%~dp0gradlew" %*\n')
        return path

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GRADLE")}
        return {**env, "GRADLEQ_HOME": self.home, **extra}

    def gradleq(self, *args, cwd=None, check=False, **env):
        r = subprocess.run([sys.executable, GRADLEQ, *args], cwd=cwd or self.tmp, env=self.env(**env),
                           capture_output=True, text=True, encoding="utf-8" if WINDOWS else None, timeout=60)
        if check and r.returncode != 0:
            self.fail(f"gradleq {args}: {r.returncode}\n{r.stdout}{r.stderr}")
        return r

    def submit(self, project, *command, options=(), **env):
        r = self.gradleq("submit", *options, "--", *(command or ("./gradlew", "0")), cwd=project, check=True, **env)
        return int(r.stdout)

    def client(self, project, *command, options=(), **env):
        """`gradleq run` in the background."""
        # A group of its own, as a terminal of Windows makes one for each command: for `interrupt`.
        p = subprocess.Popen([sys.executable, GRADLEQ, "run", *options, "--", *command], cwd=project,
                             env=self.env(**env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0)
        self.clients.append(p)
        return p

    def job(self, id):
        return json.loads(self.gradleq("status", str(id), "--json", check=True).stdout)

    def jobs(self):
        return json.loads(self.gradleq("status", "--json", check=True).stdout)["jobs"]

    def state(self, id):
        """None while a `gradleq run` in the background has not made its job yet."""
        r = self.gradleq("status", str(id), "--json")
        return json.loads(r.stdout)["state"] if r.returncode == 0 else None

    def events(self):
        try:
            with open(os.path.join(self.tmp, "events"), encoding="utf-8") as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def until(self, check, what="", seconds=20):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check():
                return
            time.sleep(0.1)
        state = self.gradleq("status", "--all").stdout
        self.fail(f"timed out waiting for {what or check}\nevents: {self.events()}\n{state}")

    def until_state(self, id, *states, seconds=20):
        self.until(lambda: self.state(id) in states, f"job {id} to be {states}", seconds)

    def supervisor_pid(self, id):
        return self.job(id)["supervisor"]

    def living(self, id):
        """Processes of a job that still run, asked from outside of the queue."""
        sys.path.insert(0, ROOT)
        from gradle_queue import procs
        with open(os.path.join(self.home, "state", "jobs", f"{id:06d}", "job.json")) as f:
            token = json.load(f)["token"]
        return procs.members(token, (), ())


__all__ = ["QueueCase", "GRADLEQ", "ROOT", "WINDOWS", "BARE", "program", "posix", "kill", "interrupt", "runs",
           "json", "os", "re", "signal", "subprocess", "sys", "time", "unittest"]
