"""What is different on Windows: batch files, job objects, a caller that is ended without a word."""

from .harness import *

# Starts a child every 50 ms, as often as told, and each child lives for 2 seconds of its own time: a
# pause does not make it older.
CHILD = "import time\nfor _ in range(40): time.sleep(0.05)"
SPAWNING = ("import subprocess, sys, time\n"
            "for _ in range(int(sys.argv[1])):\n"
            f"    subprocess.Popen([sys.executable, '-c', {CHILD!r}])\n"
            "    time.sleep(0.05)\n"
            "print('all started', flush=True)")


@unittest.skipUnless(WINDOWS, "only Windows")
class WindowsTest(QueueCase):
    def test_gradlew_in_a_directory_with_spaces_and_other_letters(self):
        a = self.project("мій проєкт & co")
        r = self.gradleq("run", "--", "./gradlew", "0", "3", "hello world", "a&b", cwd=a)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(r.stdout.splitlines()[-2:], ["hello world", "a&b"])
        self.assertEqual(self.job(1)["dir"], a)

    def test_letters_outside_the_code_page_reach_a_pipe(self):
        a = self.project("проєкт 日本")
        self.submit(a)
        self.assertEqual(self.job(1)["dir"], a)
        self.assertIn("проєкт 日本", self.gradleq("status", check=True).stdout)
        self.until_state(1, "succeeded")

    def test_an_argument_that_cmd_would_change_is_refused(self):
        r = self.gradleq("run", "--", "./gradlew", "0", "0", 'say "hi"', cwd=self.project("a"))
        self.assertEqual(r.returncode, 127, r.stdout + r.stderr)
        self.assertIn("double quote", self.job(1)["reason"])
        self.assertEqual(self.events(), [])

    def test_ending_what_started_run_cancels_its_job(self):
        # A launcher, gradleq.cmd or a shell, is ended and `gradleq run` is not: Windows ends no children.
        code = ("import subprocess, sys, time\n"
                "subprocess.Popen([sys.executable, *sys.argv[1:]]); time.sleep(120)")
        p = subprocess.Popen([sys.executable, "-c", code, GRADLEQ, "run", "--", "./gradlew", "60"],
                             cwd=self.project("a"), env=self.env(), stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        self.clients.append(p)
        self.until_state(1, "running")
        p.kill()
        self.until_state(1, "cancelled")
        self.assertEqual(self.living(1), [])

    def test_what_is_started_between_two_looks_is_paused_and_goes_on_with_the_rest(self):
        self.submit(self.project("a"), "./gradlew", "60")
        b = self.submit(self.project("b"), sys.executable, "-c", SPAWNING, "80")
        self.until_state(b, "running")
        self.until(lambda: len(self.living(b)) > 5, "its children")
        self.load(97)
        self.until_state(b, "paused")
        # Longer than the time between two of the moments in which a paused build is awake.
        time.sleep(5)
        self.until(lambda: all(p.stopped for p in self.living(b)), "all of them to be stopped")
        self.assertGreater(len(self.living(b)), 1)
        self.load(10)
        self.until_state(b, "succeeded", seconds=30)
        self.assertIn("all started", self.gradleq("log", str(b)).stdout)
        self.assertEqual(self.living(b), [])

    def test_a_supervisor_outlives_the_job_object_of_whoever_submitted(self):
        from gradle_queue import windows
        job = windows.create_job()
        p = subprocess.Popen([sys.executable, GRADLEQ, "submit", "--", "./gradlew", "2"], cwd=self.project("a"),
                             env=self.env(), stdout=subprocess.PIPE, text=True, creationflags=windows.SUSPENDED)
        windows.assign(job, windows.handle_of(p))
        windows.resume_handle(windows.handle_of(p))
        i = int(p.communicate(timeout=30)[0])
        windows.terminate_job(job)
        windows.close_handle(job)
        self.until_state(i, "succeeded")
        self.assertEqual(self.events(), ["start a", "end a"])
