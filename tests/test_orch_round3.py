"""Regression tests for the round 3 findings of the PR #16 review (I0 to I5)."""
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import orch_fakes as F
from orchestrator import cli
from orchestrator.deadline import Deadline
from orchestrator.errors import StepError
from orchestrator.logs import CAP, Log
from orchestrator.proc import Result
from orchestrator.run import run_review
from orchestrator.sandbox import Sandbox
from orchestrator.scan import Scanner

ENV = {"GITHUB_TOKEN": F.TOKEN, "OPENSHELL_IMAGE": "i", "OPENSHELL_PROVIDER": "p", "OPENSHELL_POLICY": "q"}


def run_cli(argv, **env):
    buf = io.StringIO()
    with mock.patch.dict(os.environ, {**ENV, **env}, clear=True):
        rc = cli.main(argv, stream=buf)
    return rc, buf.getvalue()


class Cli(unittest.TestCase):
    def test_pr_beats_the_env_watch_file(self):  # I0
        rc, out = run_cli(["--pr", "nonsense"], ORCH_WATCH_FILE="/etc/watch")
        self.assertEqual(rc, 2)
        self.assertNotIn("together", out)  # not "--pr and --watch together"
        self.assertIn("--pr or --watch", out)

    def test_env_watch_file_still_selects_watch_mode(self):  # I0
        with mock.patch.object(cli, "_watch", return_value=0) as w, mock.patch.dict(os.environ, {**ENV, "ORCH_WATCH_FILE": "/w"}, clear=True):
            self.assertEqual(cli.main([], stream=io.StringIO()), 0)
        self.assertEqual(w.call_args[0][3], "/w")

    def test_explicit_pr_and_watch_still_conflict(self):  # I0
        rc, out = run_cli(["--pr", F.URL, "--watch", "/w"])
        self.assertEqual(rc, 2)
        self.assertIn("together", out)

    def test_numeric_settings_have_upper_bounds_and_must_be_finite(self):  # I1
        for name, val in (("ORCH_HEALTH_PORT", "65536"), ("ORCH_HEALTH_PORT", "99999999999999999999"), ("ORCH_MAX_PARALLEL", "100000"),
                          ("ORCH_POLL_S", "nan"), ("ORCH_DEADLINE_S", "inf"), ("ORCH_GRACE_S", "-inf")):
            rc, out = run_cli(["--pr", F.URL], **{name: val})
            self.assertEqual(rc, 2, (name, val))
            self.assertIn(name, out)
        rc, _ = run_cli(["--pr", F.URL, "--deadline-s", "nan"])  # the flag goes through the same check
        self.assertEqual(rc, 2)

    def test_port_65535_is_accepted(self):  # I1
        with mock.patch.object(cli, "_watch", return_value=0), mock.patch.dict(os.environ, {**ENV, "ORCH_WATCH_FILE": "/w", "ORCH_HEALTH_PORT": "65535"}, clear=True):
            self.assertEqual(cli.main([], stream=io.StringIO()), 0)


class Logging(unittest.TestCase):
    def log(self):
        buf = io.StringIO()
        return Log(Scanner([F.TOKEN]), buf), buf

    def test_a_secret_straddling_the_cap_is_redacted_not_cut(self):  # I2
        log, buf = self.log()
        log.info("m", detail="x" * (CAP - 5) + F.TOKEN)
        rec = json.loads(buf.getvalue())
        self.assertEqual(rec["detail"], "[redacted]")
        self.assertNotIn(F.TOKEN[:4], buf.getvalue())

    def test_a_clean_long_field_is_still_cut(self):  # I2
        log, buf = self.log()
        log.info("m", detail="y" * 1000, tail=["z" * 1000])
        rec = json.loads(buf.getvalue())
        self.assertEqual((len(rec["detail"]), len(rec["tail"][0])), (CAP, CAP))

    def test_only_the_offending_field_is_replaced(self):  # I3
        log, buf = self.log()
        log = log.bind(run_id="r1")
        log.error("step failed", step="run", reason="other", detail=f"boom {F.TOKEN}", tail=["fine", f"bad {F.TOKEN}"])
        rec = json.loads(buf.getvalue())
        self.assertEqual((rec["msg"], rec["step"], rec["reason"], rec["run_id"]), ("step failed", "run", "other", "r1"))
        self.assertEqual((rec["detail"], rec["tail"]), ("[redacted]", ["fine", "[redacted]"]))
        self.assertNotIn(F.TOKEN, buf.getvalue())

    def test_a_pipeline_failure_keeps_step_and_reason_when_the_detail_carries_the_token(self):  # I3
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, *_ = F.build(tmp)
        def boom(*a, **k):
            raise StepError("clone", "clone_failed", f"fatal: {F.TOKEN}")
        deps.github.pr_meta = boom
        out = run_review(cfg, deps, F.URL, log)
        rec = [r for r in F.records(buf) if r["msg"] == "step failed"][0]
        self.assertEqual((out.ok, rec["step"], rec["reason"], rec["detail"]), (False, "clone", "clone_failed", "[redacted]"))
        self.assertNotIn(F.TOKEN, buf.getvalue())


class RunDir(unittest.TestCase):
    def go(self, post):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, *_ = F.build(tmp, post=post, http=F.make_http(reviews=F.GOOD_REVIEW))
        cfg.cleanup = True
        out = run_review(cfg, deps, F.URL, log)
        return out, tmp

    def test_watch_dry_run_keeps_the_file_it_reports(self):  # I4
        out, tmp = self.go(False)
        self.assertTrue(out.ok)
        self.assertTrue(Path(out.would_post).is_file())
        self.assertFalse((Path(out.would_post).parent / "stage").exists())

    def test_watch_posting_removes_the_whole_run_dir(self):  # I4
        out, tmp = self.go(True)
        self.assertTrue(out.posted, out)
        self.assertEqual(list(tmp.iterdir()), [])


class LogTail(unittest.TestCase):
    def test_log_tail_is_fetched_after_the_deadline_has_expired(self):  # I5
        clock = F.FakeClock()
        dl = Deadline(100, clock)
        clock.t += 1000
        self.assertTrue(dl.expired())
        runner = F.FakeRunner(log_text="last words\nboom")
        box = Sandbox(runner, Log(Scanner(), io.StringIO()), Scanner(), dl, "n", "i", "p", "q")
        self.assertEqual(box.log_tail(), ["last words", "boom"])
        self.assertEqual(runner.timeouts[-1], 30)  # its own short bound, not the expired deadline's

    def test_deadline_exceeded_carries_the_tail(self):  # I5
        clock = F.FakeClock()
        dl = Deadline(100, clock)
        runner = F.FakeRunner(statuses=("running",), log_text="still compiling")
        box = Sandbox(runner, Log(Scanner(), io.StringIO()), Scanner(), dl, "n", "i", "p", "q", sleep=clock.sleep)
        with self.assertRaises(StepError) as cm:
            box.wait("tok")
        self.assertEqual((cm.exception.reason, cm.exception.tail), ("deadline_exceeded", ["still compiling"]))


if __name__ == "__main__":
    unittest.main()
