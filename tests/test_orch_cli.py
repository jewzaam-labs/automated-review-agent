import io
import os
import shutil
import tempfile
import unittest
from unittest import mock

import orch_fakes as F
from orchestrator import cli
from orchestrator.proc import clean_env, describe
from orchestrator.post import Poster


class Cli(unittest.TestCase):
    def run_cli(self, argv, env, deps=None):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            rc = cli.main(argv, deps=deps, stream=buf)
        return rc, buf

    def test_missing_config_exits_2_without_token_in_log(self):
        rc, buf = self.run_cli(["--pr", F.URL], {"GITHUB_TOKEN": F.TOKEN})
        self.assertEqual(rc, 2)
        self.assertNotIn(F.TOKEN, buf.getvalue())

    def test_quota_mode_needs_no_github_credentials(self):
        rc, buf = self.run_cli(["--quota"], {})
        self.assertEqual(rc, 2)
        self.assertIn("OPENSHELL_IMAGE", buf.getvalue())
        self.assertNotIn("GITHUB_TOKEN", buf.getvalue())
        rc, buf = self.run_cli(["--quota", "--image", "i", "--provider", "p", "--policy", "q"], {"QUOTA_INTERVAL_S": "1"})
        self.assertEqual(rc, 2)
        self.assertIn("QUOTA_INTERVAL_S", buf.getvalue())

    def test_bad_url_exits_2(self):
        rc, _ = self.run_cli(["--pr", "https://example.com/x", "--image", "i", "--provider", "p", "--policy", "q"], {"GITHUB_TOKEN": F.TOKEN})
        self.assertEqual(rc, 2)

    def test_dry_run_exit_codes(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for runner, want in ((F.FakeRunner(), 0), (F.FakeRunner(statuses=("done 1",)), 1)):
            cfg, deps, *_ = F.build(tmp, runner=runner)
            rc, buf = self.run_cli(["--pr", F.URL, "--work-dir", tmp, "--image", "i", "--provider", "p", "--policy", "q"],
                                   {"GITHUB_TOKEN": F.TOKEN}, deps)
            self.assertEqual(rc, want, buf.getvalue())
            self.assertEqual(F.records(buf)[-1]["msg"], "result")


class Seams(unittest.TestCase):
    def test_clean_env_drops_credentials(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "a", "ANTHROPIC_API_KEY": "b", "CLAUDE_CODE_OAUTH_TOKEN": "c", "KEEP": "1"}):
            env = clean_env()
        self.assertEqual([k for k in env if k in ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")], [])
        self.assertEqual(env["KEEP"], "1")

    def test_describe_stops_at_double_dash(self):
        s = describe(["openshell", "sandbox", "exec", "-n", "x", "--", "sh", "-c", "SECRET SCRIPT"])
        self.assertNotIn("SECRET", s)

    def test_poster_passes_token_only_in_env(self):
        seen = {}

        class R:
            def run(self, argv, *, timeout, env=None, cwd=None):
                seen.update(argv=argv, env=env)
                from orchestrator.proc import Result
                return Result(0, "{\"body\": \"b\"}")
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        script = os.path.join(tmp, "skills", "review", "scripts")
        os.makedirs(script)
        open(os.path.join(script, "post-review.py"), "w").close()
        p = Poster(R(), F.Scanner([F.TOKEN]), tmp)
        self.assertEqual(p.build(F.URL, F.SHA, "f.json", F.TOKEN, os.path.join(tmp, "cwd")), {"body": "b"})
        self.assertIn("--dry-run", seen["argv"])
        self.assertNotIn(F.TOKEN, " ".join(seen["argv"]))
        self.assertEqual(seen["env"]["GITHUB_TOKEN"], F.TOKEN)
        p.post(F.URL, F.SHA, "f.json", F.TOKEN, os.path.join(tmp, "cwd"))
        self.assertNotIn("--dry-run", seen["argv"])
        self.assertIn("--submit", seen["argv"])


if __name__ == "__main__":
    unittest.main()
