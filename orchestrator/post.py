"""Posting goes through the plugin's post-review.py (a seam). The token reaches it only through that child's environment."""
import json
import os
import sys
from pathlib import Path

from .errors import StepError
from .proc import clean_env
from .scan import tail_lines

SCRIPT = ("skills", "review", "scripts", "post-review.py")
# The person the review header names (owner's choice), not the posting account. The plugin's already-posted check then trusts only this
# login, which never matters here: every run has a fresh run_id and the orchestrator never re-posts a run.
ON_BEHALF_OF = "jewzaam"


class Poster:
    def __init__(self, runner, scanner, plugin_dir: str, python: str = "", on_behalf_of=None):
        """on_behalf_of: a callable returning a login. Set for a GitHub App: post-review.py must not ask GET /user (an installation token cannot),
        the orchestrator passes ON_BEHALF_OF."""
        self.runner, self.scanner, self.on_behalf_of = runner, scanner, on_behalf_of
        self.script = Path(plugin_dir).joinpath(*SCRIPT)
        self.python = python or sys.executable

    def _argv(self, pr_url, sha, findings, extra):
        who = ["--on-behalf-of", self.on_behalf_of()] if self.on_behalf_of else []
        return [self.python, "-I", str(self.script), "--pr", pr_url, "--commit", sha, "--findings", str(findings), "--automated", "--submit", *who, *extra]

    def _run(self, argv, token, cwd, timeout, log=None):
        if not self.script.is_file():
            raise StepError("post", "other", f"post-review.py not found at {self.script} (set REVIEWS_PLUGIN_DIR)")
        env = clean_env({"GITHUB_TOKEN": token, "GH_TOKEN": token, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"})
        Path(cwd).mkdir(parents=True, exist_ok=True)
        r = self.runner.run(argv, env=env, cwd=str(cwd), timeout=timeout)
        if r.timed_out or r.rc != 0:
            # a timeout may be the platform (retried); a nonzero exit is deterministic for this head (remembered, not retried every tick)
            raise StepError("post", "github_api_error" if r.timed_out else "other", "post-review.py " + ("timed out" if r.timed_out else f"failed (exit {r.rc})"),
                            tail_lines(r.stderr or r.stdout, self.scanner))
        if log and r.stderr.strip():  # warnings of a successful run (a head mismatch, for one)
            log.info("post-review.py wrote to stderr", tail=tail_lines(r.stderr, self.scanner))
        return r.stdout

    def build(self, pr_url, sha, findings, token, cwd, timeout=300, log=None) -> dict:
        """The review payload post-review.py would post (--dry-run: it reads GitHub, posts nothing)."""
        out = self._run(self._argv(pr_url, sha, findings, ["--dry-run"]), token, cwd, timeout, log)
        try:
            payload = json.loads(out)
        except ValueError:
            raise StepError("post", "other", "post-review.py --dry-run printed no JSON", tail_lines(out, self.scanner))
        if not isinstance(payload, dict):
            raise StepError("post", "other", "post-review.py --dry-run printed an unexpected shape", tail_lines(out, self.scanner))
        return payload

    def post(self, pr_url, sha, findings, token, cwd, timeout=300, log=None) -> None:
        self._run(self._argv(pr_url, sha, findings, []), token, cwd, timeout, log)
