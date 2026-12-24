"""Subprocess seam: every call has a timeout, no stdin, and the whole process tree is killed on expiry."""
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

DRAIN_S = 5.0  # how long to wait for the pipes after the tree was killed
SECRET_ENV = ("GITHUB_TOKEN", "GH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "GITHUB_APP_PRIVATE_KEY_FILE")  # the key file: its path is withheld from children


@dataclass
class Result:
    rc: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


def clean_env(extra=None) -> dict:
    """The orchestrator's environment without credentials; a child gets only the ones it is handed explicitly."""
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    env.update(extra or {})
    return env


def describe(argv) -> str:
    """The command for a log line: at most 6 args, each clipped, nothing after a `--` (exec scripts and env values live there)."""
    words = []
    for a in list(argv):
        if a == "--":
            break
        words.append(a if len(a) <= 60 else a[:57] + "...")
    return " ".join(words[:6])


def _tree(pid: int) -> list:
    proc = Path("/proc")
    kids = {}
    if proc.is_dir():
        for stat in proc.glob("[0-9]*/stat"):
            try:
                kids.setdefault(int(stat.read_text().rsplit(")", 1)[1].split()[1]), []).append(int(stat.parent.name))
            except (OSError, IndexError, ValueError):
                continue
    found, todo = [], [pid]
    while todo:
        p = todo.pop()
        found.append(p)
        todo.extend(kids.get(p, []))
    return found


def kill_tree(pid: int) -> None:
    """Walk /proc (killpg can be refused with EPERM, openshell-sandbox gotcha 27); taskkill /T on Windows."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=30)
        except (subprocess.TimeoutExpired, OSError):
            pass  # the caller kills the direct child too
        return
    for sig, grace in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 0.0)):
        pids = _tree(pid)
        for p in pids:
            try:
                os.kill(p, sig)
            except (ProcessLookupError, PermissionError):
                pass
        end = time.monotonic() + grace
        while time.monotonic() < end and any(Path(f"/proc/{p}").exists() for p in pids):
            time.sleep(0.1)


class Runner:
    def run(self, argv, *, timeout: float, env=None, cwd=None) -> Result:
        proc = subprocess.Popen([str(a) for a in argv], cwd=cwd, env=env if env is not None else clean_env(),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", start_new_session=(os.name != "nt"))
        try:
            out, err = proc.communicate(timeout=max(timeout, 0.1))
        except subprocess.TimeoutExpired:
            kill_tree(proc.pid)
            proc.kill()
            try:
                out, err = proc.communicate(timeout=DRAIN_S)
            except subprocess.TimeoutExpired:  # a detached grandchild still holds the pipes: give up on the output, never wait forever
                for pipe in (proc.stdout, proc.stderr):
                    try:
                        pipe.close()
                    except OSError:
                        pass
                out = err = ""
            return Result(-1, out or "", err or "", True)
        return Result(proc.returncode, out, err)
