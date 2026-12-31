import os
import subprocess
import sys
import tempfile
import unittest

from gradle_queue import command

from .harness import WINDOWS

# Prints its arguments, a line each, the way a gradlew.bat hands them to Java.
ECHO = '@"{python}" -c "import sys; print(chr(10).join(sys.argv[1:]))" %*\n'


class ResolveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(os.path.realpath(tmp.name), "my проєкт & co")
        os.mkdir(self.dir)

    @unittest.skipIf(WINDOWS, "another system starts the command as it is")
    def test_elsewhere_the_command_is_started_as_it_is(self):
        self.assertEqual(command.resolve(["./gradlew", "a b"], self.dir, {}), ["./gradlew", "a b"])

    def batch(self, name="gradlew.bat"):
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(ECHO.format(python=sys.executable))

    def run_(self, *args):
        r = subprocess.run(command.resolve(["./gradlew", *args], self.dir, dict(os.environ)), cwd=self.dir,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.splitlines()

    @unittest.skipUnless(WINDOWS, "only Windows")
    def test_gradlew_is_the_batch_file_and_gets_every_argument_as_it_was_given(self):
        self.batch()
        with open(os.path.join(self.dir, "gradlew"), "w") as f:
            f.write("#!/bin/sh\nexit 9\n")
        args = [":app:test", "--tests", "a.B.it works", "-Pname=a&b|c", "-Dpath=C:\\dir with space\\", "<>^()", "50%",
                "-Pempty="]
        self.assertEqual(self.run_(*args), args)

    @unittest.skipUnless(WINDOWS, "only Windows")
    def test_what_cmd_would_change_is_refused_with_the_reason(self):
        self.batch()
        for arg, word in (('say "hi"', "double quote"), ("%PATH%", "%NAME%")):
            with self.subTest(arg=arg), self.assertRaises(command.CannotStart) as raised:
                command.resolve(["./gradlew", arg], self.dir, dict(os.environ))
            self.assertIn(word, str(raised.exception))

    @unittest.skipUnless(WINDOWS, "only Windows")
    def test_a_directory_whose_name_cmd_would_split_is_still_one_program(self):
        for name in ("app,v2", "a;b", "k=v"):
            with self.subTest(name=name):
                self.dir = os.path.join(os.path.dirname(self.dir), name)
                os.mkdir(self.dir)
                self.batch()
                self.assertEqual(self.run_("build"), ["build"])

    @unittest.skipUnless(WINDOWS, "only Windows")
    def test_a_variable_of_cmd_is_refused_however_it_is_spelled(self):
        self.batch()
        env = {**os.environ, "Two Words": "9"}
        for args in (["%PATH:a b=c%"], ["%two", "words%"], ["one\ntwo"]):
            with self.subTest(args=args), self.assertRaises(command.CannotStart):
                command.resolve(["./gradlew", *args], self.dir, env)
        # Two percent signs with no variable between them stay what they are.
        self.assertEqual(self.run_("-Pa=50%", "-Pb=60%"), ["-Pa=50%", "-Pb=60%"])

    @unittest.skipUnless(WINDOWS, "only Windows")
    def test_a_program_is_started_as_it_is(self):
        self.assertEqual(command.resolve([sys.executable, 'say "hi"', "%PATH%"], self.dir, dict(os.environ)),
                         [sys.executable, 'say "hi"', "%PATH%"])
        self.assertEqual(command.resolve(["no-such-program", "x"], self.dir, dict(os.environ)), ["no-such-program", "x"])

    @unittest.skipUnless(WINDOWS, "only Windows")
    def test_a_script_for_a_posix_shell_needs_one(self):
        with open(os.path.join(self.dir, "gradlew"), "w") as f:
            f.write("#!/bin/sh\necho from sh\n")
        with self.assertRaises(command.CannotStart) as raised:
            command.resolve(["./gradlew"], self.dir, {"PATH": self.dir})
        self.assertIn("no sh on PATH", str(raised.exception))
