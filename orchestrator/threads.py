"""Open-finding threads: fetch before the review, filter after it, rebut after the post. The rules live in tools/pr-autoreview-threads.py
(the laptop flow's own file, loaded here, not copied): findings already open in a thread are not posted again, at most one rebuttal per
thread and only after an author reply, threads are never resolved, rebuttal text goes through its `sanitize`."""
import importlib.util
import os
from pathlib import Path

from .errors import StepError
from .proc import clean_env
from .scan import tail_lines

DEFAULT_SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "pr-autoreview-threads.py"


class GhFailed(Exception):
    """A `gh` call of the helper module failed; `tail` is the scanned output."""

    def __init__(self, what, tail):
        super().__init__(what)
        self.what, self.tail = what, tail


def load_module(script=None, gh=None, say=None):
    """A private copy of the module (its `gh` and `print` are replaced per instance, so concurrent reviews never share a patched global)."""
    path = Path(script or os.environ.get("ORCH_THREADS_PY") or DEFAULT_SCRIPT)
    spec = importlib.util.spec_from_file_location("autoreview_threads", path)
    if spec is None or spec.loader is None or not path.is_file():
        raise StepError("post", "other", f"thread helper not found at {path} (set ORCH_THREADS_PY)")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if gh:
        mod.gh = gh
    if say:
        mod.print = say  # shadows the builtin inside the module: its progress lines are returned, not written to our stdout
    return mod


class Threads:
    def __init__(self, runner, scanner, token: str, deadline, script=None):
        self.runner, self.scanner, self.deadline, self.script = runner, scanner, deadline, script
        self._token = token if callable(token) else (lambda: token)  # asked at every gh call: an installation token lasts an hour, a review longer
        self.said = []

    @property
    def env(self):
        t = self._token()
        return clean_env({"GITHUB_TOKEN": t, "GH_TOKEN": t, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"})

    def _gh(self, args):
        r = self.runner.run(["gh", *args], timeout=self.deadline.cap(120), env=self.env)
        if r.timed_out and self.deadline.expired():
            raise StepError("deadline", "deadline_exceeded", "gh cut off by the overall deadline")
        if r.timed_out or r.rc != 0:
            raise GhFailed(f"gh {' '.join(args[:2])} " + ("timed out" if r.timed_out else f"failed (exit {r.rc})"), tail_lines(r.stderr or r.stdout, self.scanner))
        return r.stdout

    def _call(self, step, reason, what, fn, *args):
        try:
            return fn(load_module(self.script, self._gh, lambda *a, **k: self.said.append(" ".join(str(x) for x in a))), *args)
        except StepError:
            raise
        except GhFailed as e:
            raise StepError(step, "github_api_error", f"{what}: {e.what}", e.tail)
        except SystemExit as e:  # the helper ends a bad run this way: its message is scanned, never trusted
            raise StepError(step, reason, f"{what}: the thread helper stopped", tail_lines(str(e.code), self.scanner))
        except (KeyError, ValueError, TypeError, AttributeError, OSError) as e:
            raise StepError(step, reason, f"{what}: unexpected data ({type(e).__name__})")

    def fetch(self, pr_url: str, me: str) -> list:
        """This account's still-open finding threads on the PR, in the shape `prior.json` and the filter expect."""
        return self._call("clone", "github_api_error", "open threads", lambda mod, u, m: mod.fetch(u, m), pr_url, me)

    def filter(self, findings, match, prior, replies) -> str:
        """Drop findings tied to an open thread (in place) and write the rebuttals allowed to be posted; returns the helper's summary line."""
        self.said.clear()
        self._call("post", "outputs_invalid", "thread filter", lambda mod, *a: mod.filt(*[str(x) for x in a]), findings, match, prior, replies)
        return " ".join(self.said)[:200]

    def reply(self, pr_url: str, replies) -> None:
        self._call("post", "github_api_error", "rebuttal", lambda mod, u, r: mod.reply(u, str(r)), pr_url, replies)
