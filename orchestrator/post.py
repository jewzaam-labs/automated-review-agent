"""Posting goes through the plugin's post-review.py (a seam). The token reaches it only through that child's environment."""
import json
import os
import sys
from pathlib import Path

from .errors import StepError
from .proc import clean_env
from .scan import tail_lines

SCRIPT = ("skills", "review", "scripts", "post-review.py")


class Poster:
    def __init__(self, runner, scanner, plugin_dir: str, python: str = ""):
        self.runner, self.scanner = runner, scanner
        self.script = Path(plugin_dir).joinpath(*SCRIPT)
        self.python = python or sys.executable

    def _argv(self, pr_url, sha, findings, extra):
        return [self.python, "-I", str(self.script), "--pr", pr_url, "--commit", sha, "--findings", str(findings), "--automated", "--submit", *extra]

    def _run(self, argv, token, cwd, timeout):
        if not self.script.is_file():
            raise StepError("post", "other", "post-review.py not found (set REVIEWS_PLUGIN_DIR)")
        env = clean_env({"GITHUB_TOKEN": token, "GH_TOKEN": token, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"})
        Path(cwd).mkdir(parents=True, exist_ok=True)
        r = self.runner.run(argv, env=env, cwd=str(cwd), timeout=timeout)
        if r.timed_out or r.rc != 0:
            raise StepError("post", "github_api_error", "post-review.py " + ("timed out" if r.timed_out else f"failed (exit {r.rc})"),
                            tail_lines(r.stderr or r.stdout, self.scanner))
        return r.stdout

    def build(self, pr_url, sha, findings, token, cwd, timeout=300) -> dict:
        """The review payload post-review.py would post (--dry-run: it reads GitHub, posts nothing)."""
        out = self._run(self._argv(pr_url, sha, findings, ["--dry-run"]), token, cwd, timeout)
        try:
            payload = json.loads(out)
        except ValueError:
            raise StepError("post", "other", "post-review.py --dry-run printed no JSON")
        if not isinstance(payload, dict):
            raise StepError("post", "other", "post-review.py --dry-run printed an unexpected shape")
        return payload

    def post(self, pr_url, sha, findings, token, cwd, timeout=300) -> None:
        self._run(self._argv(pr_url, sha, findings, []), token, cwd, timeout)
