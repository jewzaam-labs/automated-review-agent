"""The review plugin fails with 'Cannot determine default branch ... origin/HEAD is not a symbolic ref' in a clone made by init + fetch (first deploy)."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import orch_fakes as F
from orchestrator.run import run_review


class OriginHead(unittest.TestCase):
    def test_clone_points_origin_head_at_the_base(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, runner, poster = F.build(tmp)
        run_review(cfg, deps, F.URL, log)
        calls = [list(c) for c in runner.calls]
        sym = [c for c in calls if c[:2] == ["git", "symbolic-ref"] or "symbolic-ref" in c]
        self.assertTrue(sym, calls)
        self.assertEqual(sym[0][-2:], ["refs/remotes/origin/HEAD", "refs/remotes/origin/main"])
        fetch_base = next(i for i, c in enumerate(calls) if "fetch" in c)
        self.assertGreater(calls.index(sym[0]), fetch_base)  # the target ref exists only after the fetch

    @unittest.skipUnless(shutil.which("git"), "no git")
    def test_real_git_resolves_the_default_branch_this_way(self):
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, True)
        run = lambda *a: subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True, check=True, timeout=60)  # noqa: E731
        run("init", "-q")
        run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        run("update-ref", "refs/remotes/origin/main", "HEAD")
        run("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.assertEqual(run("symbolic-ref", "refs/remotes/origin/HEAD").stdout.strip(), "refs/remotes/origin/main")


if __name__ == "__main__":
    unittest.main()
