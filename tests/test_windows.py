"""What gradleq asks of Windows itself: locks, job objects, suspending, files that are replaced while read."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

from gradle_queue import windows

from .harness import WINDOWS

PY = sys.executable
SLEEP = "import time; time.sleep(60)"
# Counts in a file, so that whoever reads it can tell whether it runs.
COUNT = ("import itertools, os, sys, time\n"
         "for i in itertools.count(): os.mkdir(os.path.join(sys.argv[1], str(i))); time.sleep(0.02)")


@unittest.skipUnless(WINDOWS, "only Windows")
class WindowsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)

    def start(self, code=SLEEP, *args, **kw):
        p = subprocess.Popen([PY, "-c", code, *args], **kw)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def in_job(self, code=SLEEP, *args, **kw):
        """A process in a job object of its own, as the command of a build is."""
        job = windows.create_job()
        p = self.start(code, *args, creationflags=windows.SUSPENDED, **kw)
        windows.assign(job, int(p._handle))
        windows.resume_handle(int(p._handle))
        return job, p

    def until(self, check, seconds=10):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check():
                return
            time.sleep(0.02)
        self.fail("timed out")

    def me(self, p):
        return windows.process_table()[p.pid]

    def test_a_lock_is_held_by_one_and_given_back_when_it_is_closed(self):
        path = os.path.join(self.tmp, "lock")
        lock = windows.open_exclusive(path)
        self.assertIsNotNone(lock)
        self.assertIsNone(windows.open_exclusive(path))
        self.assertTrue(windows.is_open_exclusive(path))
        windows.close_handle(lock)
        self.assertFalse(windows.is_open_exclusive(path))
        self.assertFalse(windows.is_open_exclusive(os.path.join(self.tmp, "none")))

    def test_a_child_keeps_the_lock_until_it_dies_however_it_dies(self):
        path = os.path.join(self.tmp, "alive")
        lock = windows.open_exclusive(path)
        windows.inheritable(lock)
        p = self.start(startupinfo=subprocess.STARTUPINFO(lpAttributeList={"handle_list": [lock]}))
        windows.close_handle(lock)
        self.assertTrue(windows.is_open_exclusive(path))
        p.kill()
        p.wait()
        self.until(lambda: not windows.is_open_exclusive(path))

    def test_a_file_is_replaced_while_it_is_read(self):
        path = os.path.join(self.tmp, "job.json")

        def put(value):
            with open(path + ".new", "w") as f:
                json.dump(value, f)
            windows.replace(path + ".new", path)

        put(1)
        with windows.open_shared(path) as reader:
            put(2)
            with windows.open_shared(path) as f:
                self.assertEqual(json.load(f), 2)
            self.assertEqual(json.load(reader), 1)
        self.assertEqual(os.listdir(self.tmp), ["job.json"])

    def test_the_job_object_has_the_child_and_what_the_child_started(self):
        code = ("import subprocess, sys, time\n"
                f"p = subprocess.Popen([sys.executable, '-c', {SLEEP!r}]); print(p.pid, flush=True); time.sleep(60)")
        job, p = self.in_job(code, stdout=subprocess.PIPE)
        self.addCleanup(p.stdout.close)
        grandchild = int(p.stdout.readline())
        self.assertEqual(sorted(windows.job_pids(job)), sorted([p.pid, grandchild]))
        windows.close_handle(job)
        p.wait(timeout=10)
        self.until(lambda: grandchild not in windows.process_table())

    def test_a_job_object_is_found_by_its_name(self):
        name = f"gradle-queue-test-{os.getpid()}-{time.time_ns()}"
        self.assertIsNone(windows.open_job(name))
        job = windows.create_job(name)
        p = self.start(creationflags=windows.SUSPENDED)
        windows.assign(job, int(p._handle))
        found = windows.open_job(name)
        self.assertEqual(windows.job_pids(found), [p.pid])
        windows.close_handle(found)
        windows.terminate_job(job)
        windows.close_handle(job)

    def test_what_is_to_outlive_the_job_object_does(self):
        job, p = self.in_job()
        windows.keep_alive_on_close(job)
        windows.close_handle(job)
        time.sleep(0.3)
        self.assertIsNone(p.poll())

    def test_a_process_may_leave_the_job_object_of_its_parent(self):
        code = ("import subprocess, sys, time\n"
                f"p = subprocess.Popen([sys.executable, '-c', {SLEEP!r}], creationflags={windows.BREAKAWAY})\n"
                "print(p.pid, flush=True); time.sleep(60)")
        job, p = self.in_job(code, stdout=subprocess.PIPE)
        self.addCleanup(p.stdout.close)
        outside = int(p.stdout.readline())
        self.addCleanup(os.kill, outside, 15)
        self.assertEqual(windows.job_pids(job), [p.pid])
        windows.close_handle(job)
        p.wait(timeout=10)
        self.assertIn(outside, windows.process_table())

    def test_a_suspended_process_stands_still_until_it_is_resumed(self):
        counted = os.path.join(self.tmp, "counted")
        os.mkdir(counted)
        p = self.start(COUNT, counted)
        self.until(lambda: os.listdir(counted))
        me = self.me(p)
        self.assertFalse(me.stopped)
        self.assertTrue(windows.suspend(me.pid, me.start))
        self.until(lambda: self.me(p).stopped)
        last = len(os.listdir(counted))
        time.sleep(0.3)
        self.assertEqual(len(os.listdir(counted)), last)
        self.assertTrue(windows.resume(me.pid, me.start))
        self.until(lambda: len(os.listdir(counted)) > last + 3)
        self.assertFalse(self.me(p).stopped)

    def test_a_pid_that_is_used_again_is_another_process(self):
        p = self.start()
        me = self.me(p)
        self.assertFalse(windows.suspend(me.pid, "1"))
        self.assertFalse(windows.terminate(me.pid, "1"))
        self.assertIsNone(p.poll())
        self.assertTrue(windows.terminate(me.pid, me.start))
        self.assertEqual(p.wait(timeout=10), 1)
        self.assertFalse(windows.terminate(me.pid, me.start))

    def test_the_parent_is_seen_to_go(self):
        code = ("import subprocess, sys, time\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "watch = 'import sys, time; sys.path.insert(0, sys.argv[1]); from gradle_queue import windows\\n"
                "parent = windows.parent_handle(); print(windows.is_alive(parent), flush=True)\\n"
                "while windows.is_alive(parent): time.sleep(0.05)\\nprint(\"gone\", flush=True)'\n"
                "subprocess.Popen([sys.executable, '-c', watch, sys.argv[1]]); time.sleep(60)")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        p = self.start(code, root, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.assertEqual(p.stdout.readline(), "True\n")
        p.kill()
        self.assertEqual(p.stdout.readline(), "gone\n")

    def test_the_program_and_the_arguments_of_a_process(self):
        p = self.start(SLEEP, "one two", "ü", "")
        self.assertEqual(windows.command_line(p.pid)[3:], ["one two", "ü", ""])
        self.assertEqual(os.path.normcase(windows.image_path(p.pid)), os.path.normcase(windows.image_path(os.getpid())))
        p.kill()
        p.wait()
        gone = 2 ** 22 + 4  # no pid is that high
        self.assertEqual((windows.command_line(gone), windows.image_path(gone)), ([], ""))

    def test_the_readings_of_the_computer(self):
        busy, idle = windows.cpu_times()
        physical, committed = windows.memory()
        self.assertTrue(0 < physical <= 100 and 0 < committed <= 100, (physical, committed))
        self.assertGreater(windows.physical_memory(), 2 ** 30)
        self.assertGreater(int(windows.boot_time()), 0)
        self.assertIsInstance(windows.on_battery(), bool)
        awake = windows.awake_seconds()
        time.sleep(0.2)
        self.assertGreaterEqual(windows.cpu_times()[0] + windows.cpu_times()[1], busy + idle)
        self.assertGreater(windows.awake_seconds(), awake + 0.1)


@unittest.skipUnless(WINDOWS, "only Windows")
class NobodyReadsTest(unittest.TestCase):
    def test_only_a_closed_pipe_counts_as_no_reader(self):
        import ctypes
        import errno

        from gradle_queue import cli
        self.assertTrue(cli._nobody_reads(BrokenPipeError()))
        self.assertTrue(cli._nobody_reads(OSError(errno.EINVAL, "Invalid argument")))
        # No memory for a new process, a wrong parameter: these have to be told, not swallowed.
        for code in (1455, 87):
            self.assertFalse(cli._nobody_reads(ctypes.WinError(code)), code)
