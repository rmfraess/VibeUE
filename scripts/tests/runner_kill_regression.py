"""Regression checks for run_isolated_editor.py being killed: its editor ends with it (Windows job object).

Offline, with a Python stand-in for the editor that starts a child of its own (as an editor starts a shared zenserver):

    python scripts/tests/runner_kill_regression.py

- the runner ends inside the call that creates the editor, before any more of its code runs: the editor ends;
- the runner is killed later: the editor ends, the child does not;
- Windows refuses the job object: the warning is on stderr before the kill, and says what is left;
- the clean-up of a failed check ends the editor only, never its child;
- an editor created in the job gets the priority, environment, folder and stdio subprocess.Popen gives it.

Live, the first two with a real commandlet editor (it writes nothing to the project):

    python scripts/tests/runner_kill_regression.py --project <Project>.uproject [--priority below]

--runner checks another copy of run_isolated_editor.py. Off Windows there is nothing to check.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.path.join(os.path.dirname(HERE), "run_isolated_editor.py")
RESULTS = []


def check(name, expected, actual):
    ok = expected == actual
    RESULTS.append(ok)
    print("{} {}: expected {!r}, got {!r}".format("PASS" if ok else "FAIL", name, expected, actual))
    sys.stdout.flush()


def _wait(condition, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return bool(condition())


def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


class HeldProcess(object):
    """One process, held by a handle: that very process, never a later one with its pid. terminate() ends only it."""

    def __init__(self, handle):
        import ctypes
        from ctypes import wintypes
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        for name in ("WaitForSingleObject", "TerminateProcess"):
            getattr(self.kernel32, name).argtypes = (wintypes.HANDLE, wintypes.DWORD)
        self.kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.handle = handle

    @classmethod
    def open(cls, pid, parent_runs):
        """The process `pid`, as its parent reported it. The parent holds a handle to it, so if the parent still runs
        after the open, the pid cannot have passed to another process."""
        import ctypes
        from ctypes import wintypes
        open_process = ctypes.WinDLL("kernel32", use_last_error=True).OpenProcess
        open_process.restype = wintypes.HANDLE
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        handle = open_process(0x100001, False, int(pid))        # SYNCHRONIZE | PROCESS_TERMINATE
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        held = cls(handle)
        if not parent_runs():
            held.close()
            raise RuntimeError("the parent of pid {} ended: the pid may be another process's now".format(pid))
        return held

    def running(self, seconds=0.0):
        """Whether it still runs after waiting up to `seconds` for its end."""
        return self.kernel32.WaitForSingleObject(self.handle, int(seconds * 1000)) == 0x102      # WAIT_TIMEOUT

    def terminate(self):
        if self.running():
            self.kernel32.TerminateProcess(self.handle, 1)
            self.running(10)

    def close(self):
        self.kernel32.CloseHandle(self.handle)


def clean_up(proc, *held):
    """End the runner and the held processes: only those, not what they started (it may serve other editors)."""
    if proc.poll() is None:
        proc.kill()
    proc.wait(10)
    for process in held:
        if process is not None:
            process.terminate()
            process.close()


# The stand-in editor. Run.launch() starts `<editor> <uproject> ...`: with Python as the editor, this is the .uproject.
STAND_IN = """import ctypes, json, os, subprocess, sys, time
k = ctypes.WinDLL('kernel32')
k.GetCurrentProcess.restype = ctypes.c_void_p
k.GetPriorityClass.argtypes = (ctypes.c_void_p,)
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
seen = {{'pid': os.getpid(), 'child': child.pid, 'priority': k.GetPriorityClass(k.GetCurrentProcess()),
        'env': dict(os.environ), 'cwd': os.getcwd(), 'argv': sys.argv[1:], 'stdin': sys.stdin.read(),
        'wrote': [os.write(1, b'x'), os.write(2, b'x')]}}
with open({out!r} + '.tmp', 'w') as f:
    json.dump(seen, f)
os.replace({out!r} + '.tmp', {out!r})
time.sleep({seconds})
sys.exit(7)
"""

# The runner's process: imports the runner as `r`, changes it with {hook}, launches.
DRIVER = """import ctypes, os, sys, time
from ctypes import wintypes
sys.path.insert(0, {scripts!r})
import run_isolated_editor as r
{hook}
{launch}
time.sleep(60)
"""

# TerminateProcess on ourselves inside the call that created the editor: none of the runner's code runs after it. The
# test process gets a handle to the editor first, to see whether that very process ends.
DIE_AT_CREATION = """
k = ctypes.WinDLL('kernel32', use_last_error=True)
k.OpenProcess.restype = wintypes.HANDLE
k.DuplicateHandle.argtypes = (wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                              wintypes.BOOL, wintypes.DWORD)
k.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
tester = k.OpenProcess(0x40, False, {tester})       # PROCESS_DUP_HANDLE
def die(process):
    copy = wintypes.HANDLE()
    k.DuplicateHandle(-1, process, tester, ctypes.byref(copy), 0, False, 2)     # DUPLICATE_SAME_ACCESS
    with open({out!r}, 'w') as f:
        f.write(str(copy.value))
    k.TerminateProcess(-1, 9)
plain = r.subprocess._winapi.CreateProcess          # what subprocess.Popen calls
def create_plain(exe, line, *rest):
    made = plain(exe, line, *rest)
    if '-run=pythonscript' in line:
        die(int(made[0]))
    return made
r.subprocess._winapi.CreateProcess = create_plain
class Kernel(object):                               # what KillOnCloseJob.start calls
    def __init__(self, real):
        self.real = real
    def __getattr__(self, name):
        return getattr(self.real, name)
    def CreateProcessW(self, *args):
        made = self.real.CreateProcessW(*args)
        if made:
            die(args[-1]._obj.hProcess)
        return made
real_init = r.KillOnCloseJob.__init__
def init(self, *args):
    real_init(self, *args)
    self.kernel32 = Kernel(self.kernel32)
r.KillOnCloseJob.__init__ = init
"""

REFUSE = """
def refuse(*args):
    raise PermissionError(13, 'refused by the test')
r.KillOnCloseJob.{0} = refuse
"""


def _driver(hook, launch):
    return [sys.executable, "-I", "-c", DRIVER.format(scripts=os.path.dirname(RUNNER), hook=hook, launch=launch)]


def _stand_in_driver(folder, hook):
    return _driver("r.editor_cmd_exe = lambda root: sys.executable\n" + hook,
                   "a = r.parse_args(['--project', 'x', '--commandlet', '--exec', '1', '--runs-dir', {!r}])\n"
                   "r.Run(a, {!r}, 'x').launch()".format(os.path.join(folder, "runs"),
                                                        os.path.join(folder, "Host.uproject")))


def _write_stand_in(folder, seconds):
    """Write the stand-in; returns the file it reports to."""
    out = os.path.join(folder, "seen.json")
    if os.path.exists(out):
        os.remove(out)
    with open(os.path.join(folder, "Host.uproject"), "w", encoding="utf-8") as handle:
        handle.write(STAND_IN.format(out=out, seconds=seconds))
    return out


def _killed_at_creation(folder, driver):
    """(the runner's exit code, whether the editor it created still runs) for a DIE_AT_CREATION driver."""
    out = os.path.join(folder, "handle.txt")
    if os.path.exists(out):
        os.remove(out)
    hook = DIE_AT_CREATION.format(tester=os.getpid(), out=out)
    proc = subprocess.Popen(driver(hook), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    editor = None
    try:
        proc.wait(120)
        editor = HeldProcess(int(_read(out)))
        return proc.returncode, editor.running(10)
    finally:
        clean_up(proc, editor)


def stand_in_checks(folder):
    check("runner ended inside the call that creates the editor: the editor ends", (9, False),
          _killed_at_creation(folder, lambda hook: _stand_in_driver(folder, hook)))
    created, held = "cannot be created in a job object", "no job object holds editor pid"
    for label, hook, survives, warnings in (
            ("runner killed", "", False, []),
            ("runner killed, the editor added to the job after its start", REFUSE.format("start"), False, [created]),
            ("runner killed, no job at all", REFUSE.format("start") + REFUSE.format("assign"), True, [created, held])):
        _killed_later(folder, label, hook, survives, warnings)


def _killed_later(folder, label, hook, survives, warnings):
    out = _write_stand_in(folder, 60)
    errors = os.path.join(folder, "stderr.txt")
    with open(errors, "w", encoding="utf-8") as handle:
        proc = subprocess.Popen(_stand_in_driver(folder, hook), stdout=subprocess.DEVNULL, stderr=handle)
    editor = child = None
    try:
        _wait(lambda: _read(out), 20)
        seen = json.loads(_read(out))
        editor = HeldProcess.open(seen["pid"], lambda: proc.poll() is None)
        child = HeldProcess.open(seen["child"], editor.running)
        _wait(lambda: "run folder" in _read(errors), 10)        # the last line launch() logs
        proc.kill()
        proc.wait(10)
        check(label + ": the editor is left, its child is left", (survives, True),
              (editor.running(1 if survives else 5), child.running()))
        said = [line for line in _read(errors).splitlines() if "warning: " in line]
        check(label + ": the warnings on stderr", warnings,
              [next((w for w in warnings if w in line), line) for line in said])
        held, editor = editor, None
        held.terminate()                # what clean_up() does to an editor that is left
        check(label + ": after the clean-up the editor is gone, its child is left", (False, True),
              (held.running(), child.running()))
        held.close()
    finally:
        clean_up(proc, editor, child)


def _start(runner, command, env, folder, priority, out, refuse):
    """Start the stand-in through start_editor(): what it saw, and what its process object said."""
    real, warned = runner.KillOnCloseJob.start, []
    if refuse:
        def start(*args):
            raise PermissionError(13, "refused by the test")
        runner.KillOnCloseJob.start = start
    try:
        proc, job = runner.start_editor(command, env, folder, runner._priority_flags(priority), warned.append)
    finally:
        runner.KillOnCloseJob.start = real
    child = None
    try:
        try:
            proc.wait(0.01)
            waited = "ended"
        except subprocess.TimeoutExpired:
            waited = "TimeoutExpired"
        first_poll = proc.poll()
        _wait(lambda: _read(out), 20)
        seen = json.loads(_read(out))
        child = HeldProcess.open(seen.pop("child"), lambda: proc.poll() is None)
        said = (type(proc).__name__, seen.pop("pid") == proc.pid, waited, first_poll, proc.wait(20), proc.poll(),
                proc.returncode, len(warned))
        return seen, said
    finally:
        job.close()
        if child is not None:
            child.terminate()
            child.close()
        proc.wait(10)
        os.remove(out)


def start_checks(folder):
    sys.path.insert(0, os.path.dirname(RUNNER))
    import run_isolated_editor as runner
    text = "a=b \u00e9 \U0001f600"
    env = dict(os.environ, VIBEUE_PROBE=text, vibeue_lower="1", VIBEUE_EMPTY="")
    out = _write_stand_in(folder, 1)
    command = runner._command_line([sys.executable, os.path.join(folder, "Host.uproject"), "a b", "-c=d e"])
    for priority, value in (("normal", 0x20), ("below", 0x4000), ("idle", 0x40)):
        made, made_said = _start(runner, command, env, folder, priority, out, False)
        plain, plain_said = _start(runner, command, env, folder, priority, out, True)
        variables = made.pop("env"), plain.pop("env")       # by name only: the environment may hold secrets
        check("created in the job, {}: priority, folder, arguments, stdio as with Popen".format(priority), plain, made)
        check("created in the job, {}: the variables that differ from Popen's".format(priority), [],
              sorted(n for n in set(variables[0]) | set(variables[1]) if variables[0].get(n) != variables[1].get(n)))
        check("created in the job, {}: priority class, a variable, an empty variable, stdin".format(priority),
              (value, text, "", ""),
              (made["priority"], variables[0].get("VIBEUE_PROBE"), variables[0].get("VIBEUE_EMPTY"), made["stdin"]))
        check("created in the job, {}: pid, wait, poll and exit code as with Popen".format(priority),
              [("JobProcess", True, "TimeoutExpired", None, 7, 7, 7, 0), ("Popen", True, "TimeoutExpired", None, 7, 7, 7, 1)],
              [made_said, plain_said])
    warned = []
    try:
        runner.start_editor('"{}"'.format(os.path.join(folder, "none.exe")), env, folder, 0, warned.append)
        got = "started"
    except FileNotFoundError:
        got = "FileNotFoundError"
    check("a missing editor: FileNotFoundError, no job warning", ("FileNotFoundError", []), (got, warned))


def live_checks(project, priority, folder):
    def arguments(runs):
        return ["--project", os.path.abspath(project), "--commandlet", "--priority", priority, "--exec", "1",
                "--runs-dir", os.path.join(folder, runs)]
    check("live, runner ended inside the call that creates the editor: the editor ends", (9, False),
          _killed_at_creation(folder, lambda hook: _driver(hook, "r.main({!r})".format(arguments("created")))))

    runs = os.path.join(folder, "started")
    proc = subprocess.Popen([sys.executable, "-I", RUNNER] + arguments("started"), stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    editor = None

    def info():
        for name in os.listdir(runs) if os.path.isdir(runs) else ():
            text = _read(os.path.join(runs, name, "run.json"))
            if text:
                return json.loads(text), os.path.join(runs, name, "editor.log")
        return None
    try:
        _wait(info, 120)
        run, log = info()
        editor = HeldProcess.open(run["editor_pid"], lambda: proc.poll() is None)
        # Mid-start: the engine has opened its log, so it is past the loader and well before the script.
        _wait(lambda: os.path.isfile(log), 120)
        before = editor.running()
        proc.kill()
        proc.wait(10)
        t0 = time.monotonic()
        left = editor.running(10)
        check("live, runner killed while the editor starts: it ran, it is left", (True, False), (before, left))
        print("     editor {} {:.1f} s after the kill".format("still running" if left else "gone",
                                                              time.monotonic() - t0))
    finally:
        clean_up(proc, editor)


def main():
    global RUNNER
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", help="also run the live checks, on this .uproject")
    parser.add_argument("--priority", default="below", choices=("normal", "below", "idle"))
    parser.add_argument("--runner", default=RUNNER)
    args = parser.parse_args()
    RUNNER = os.path.abspath(args.runner)
    if os.name != "nt":
        print("nothing to check: job objects are Windows only")
        return 0
    checks = [stand_in_checks, start_checks]
    if args.project:
        checks.append(lambda folder: live_checks(args.project, args.priority, folder))
    for function in checks:
        folder = tempfile.mkdtemp(prefix="kill-")
        try:
            _write_stand_in(folder, 60)
            function(folder)
        except Exception as exc:
            check(getattr(function, "__name__", "live"), "no exception", "{}: {}".format(type(exc).__name__, exc))
        finally:
            time.sleep(0.5)
            shutil.rmtree(folder, ignore_errors=True)
    print("{} passed, {} failed".format(sum(RESULTS), len(RESULTS) - sum(RESULTS)))
    return 1 if RESULTS.count(False) else 0


if __name__ == "__main__":
    sys.exit(main())
