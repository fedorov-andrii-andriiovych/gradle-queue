"""How the command of a job is started. On Windows `./gradlew` is not a program: gradlew.bat next to it is."""

import os
import re
import shutil
import subprocess
import sys
from typing import List, Mapping, Optional, Union

_BATCH = (".bat", ".cmd")
# What cmd.exe takes for more than text outside of quotes.
_SPECIAL = re.compile(r'[\s&|<>^()]')
_VARIABLE = re.compile(r"%[^%\s]+%")
_ANY_VARIABLE = re.compile(r"(?=%([^%]+)%)")
# Variables that cmd.exe makes up itself.
_DYNAMIC = {"CD", "DATE", "TIME", "RANDOM", "ERRORLEVEL", "CMDCMDLINE", "CMDEXTVERSION", "HIGHESTNUMANODENUMBER"}


class CannotStart(Exception):
    pass


def resolve(command: List[str], cwd: str, env: Mapping[str, str]) -> Union[List[str], str]:
    """What to give to subprocess.Popen for this command. Raises CannotStart with the reason."""
    if sys.platform != "win32":
        return command
    path = _find(command[0], cwd, env)
    if path is None:
        return command
    if path.lower().endswith(_BATCH):
        return _through_cmd([path, *command[1:]], env)
    if _is_posix_script(path):
        shell = shutil.which("sh", path=env.get("PATH"))
        if shell is None:
            raise CannotStart(f"{command[0]} is a script for a POSIX shell, and there is no sh on PATH")
        return [shell, path, *command[1:]]
    return [path, *command[1:]]


def _find(name: str, cwd: str, env: Mapping[str, str]) -> Optional[str]:
    if not os.path.dirname(name):
        return shutil.which(name, path=env.get("PATH"))
    path = os.path.normpath(os.path.join(cwd, name))
    if os.path.splitext(path)[1].lower() in (*_BATCH, ".exe", ".com") and os.path.isfile(path):
        return path
    # gradlew is for a POSIX shell, and gradlew.bat does the same here.
    for end in (*_BATCH, ".exe"):
        if os.path.isfile(path + end):
            return path + end
    return path if os.path.isfile(path) else None


def _is_posix_script(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(2) == b"#!"
    except OSError:
        return False


def _through_cmd(command: List[str], env: Mapping[str, str]) -> str:
    """A batch file is run by cmd.exe, which reads its line by rules of its own."""
    for arg in command[1:]:
        if '"' in arg:
            raise CannotStart(f"cmd.exe cannot pass an argument with a double quote to {command[0]}: {arg}")
        if _VARIABLE.search(arg):
            raise CannotStart(f"cmd.exe would replace the %NAME% in an argument of {command[0]}: {arg}")
        if "\n" in arg or "\r" in arg:
            raise CannotStart(f"cmd.exe cannot pass an argument with a line break to {command[0]}: {arg!r}")
    # A name of cmd.exe is one whole word: a comma or a semicolon in an unquoted path would end it.
    line = " ".join(['"' + command[0] + '"', *(_quoted(arg) for arg in command[1:])])
    known = _DYNAMIC | {name.upper() for name in env}
    for found in _ANY_VARIABLE.finditer(line):
        if found.group(1).split(":")[0].upper() in known:
            raise CannotStart(f"cmd.exe would replace %{found.group(1)}% in the command of {command[0]}")
    shell = env.get("COMSPEC") or os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "cmd.exe")
    # With /s cmd takes away the first and the last quote and runs what is between them as it is.
    return f'{subprocess.list2cmdline([shell])} /d /s /c "{line}"'


def _quoted(arg: str) -> str:
    if arg and not _SPECIAL.search(arg):
        return arg
    # A backslash before the closing quote would take the quote for a part of the argument.
    return '"' + arg + "\\" * (len(arg) - len(arg.rstrip("\\"))) + '"'
