"""Regression tests for the round 2 findings of the PR #16 review (I0 to I9)."""
import io
import json
import shutil
import tempfile
import unittest
import urllib.request
from pathlib import Path

import orch_fakes as F
from orchestrator import github
from orchestrator.errors import StepError
from orchestrator.logs import Log
from orchestrator.post import Poster
from orchestrator.proc import Result
from orchestrator.run import Outcome, run_review
from orchestrator.sandbox import Sandbox
from orchestrator.scan import Scanner
from orchestrator.deadline import Deadline
import test_orch_watch as W
import test_orch_threads as T


class Redirects(unittest.TestCase):  # I0
    def redirect(self, src, dst):
        h = github._SameHostHttps()
        req = urllib.request.Request(src, headers={"Authorization": "Bearer x"})
        return h.redirect_request(req, None, 302, "Found", {}, dst)

    def test_only_same_host_https_redirects_are_followed(self):
        self.assertIsNone(self.redirect("https://api.github.com/a", "https://evil.example/a"))
        self.assertIsNone(self.redirect("https://api.github.com/a", "http://api.github.com/a"))
        self.assertIsNotNone(self.redirect("https://api.github.com/a", "https://api.github.com/b"))


class PostFailure(unittest.TestCase):  # I1
    def poster(self, result):
        class R:
            def run(self, argv, *, timeout, env=None, cwd=None):
                return result
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        (d / "skills" / "review" / "scripts").mkdir(parents=True)
        (d / "skills" / "review" / "scripts" / "post-review.py").write_text("")
        return Poster(R(), Scanner(), str(d)), d

    def test_nonzero_exit_is_not_a_platform_reason_but_a_timeout_is(self):
        for result, reason in ((Result(2, "", "bad findings"), "other"), (Result(-1, timed_out=True), "github_api_error")):
            p, d = self.poster(result)
            with self.assertRaises(StepError) as cm:
                p.build(F.URL, F.SHA, "f.json", "t", d / "c")
            self.assertEqual(cm.exception.reason, reason)

    def test_a_failed_post_is_not_retried_by_the_watcher(self):
        from orchestrator.worklist import PLATFORM_REASONS
        self.assertNotIn("other", PLATFORM_REASONS)


class Pipeline(unittest.TestCase):
    def go(self, post=False, **kw):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, runner, poster = F.build(tmp, post=post, **kw)
        return run_review(cfg, deps, F.URL, log), buf, Path(tmp)

    def test_failure_line_carries_attempt_sandbox_and_run_id(self):  # I2
        out, buf, _ = self.go(runner=F.FakeRunner(statuses=("dead",)))
        rec = [r for r in F.records(buf) if r["msg"] == "step failed"][0]
        self.assertTrue(rec["attempt"] and rec["sandbox"].startswith("ra-") and rec["run_id"])
        created = [r for r in F.records(buf) if r["msg"] == "sandbox created"][0]
        self.assertEqual(created["sandbox"], rec["sandbox"])

    def test_counts_are_those_of_the_filtered_findings(self):  # I3
        from orchestrator import outputs
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        f = d / "f.json"
        f.write_text(json.dumps({"findings": [{"severity": "critical"}, {"severity": "important"}, {"severity": "important"}]}))
        self.assertEqual(outputs.count_severities(f), {"critical": 1, "important": 2})

    def test_run_dir_is_removed_only_in_watch_mode(self):  # I4
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, *_ = F.build(tmp)
        out = run_review(cfg, deps, F.URL, log)
        self.assertTrue(Path(out.would_post).is_file())  # one-shot keeps what it reports
        tmp2 = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp2, True)
        cfg, deps, log, buf, *_ = F.build(tmp2, post=True, http=F.make_http(reviews=F.GOOD_REVIEW))  # a posting watch run; a dry run keeps would-post.json (round 3 I4)
        cfg.cleanup = True
        run_review(cfg, deps, F.URL, log)
        self.assertEqual(list(tmp2.iterdir()), [])

    def test_log_tail_failure_is_logged(self):  # I5
        runner = F.FakeRunner()
        buf = io.StringIO()
        box = Sandbox(runner, Log(Scanner(), buf), Scanner(), Deadline(100, F.FakeClock()), "n", "i", "p", "q")
        runner.run = lambda argv, **kw: Result(1, "", "gone")
        self.assertEqual(box.log_tail(), [])
        rec = json.loads(buf.getvalue())
        self.assertEqual((rec["msg"], rec["reason"]), ("recipe log tail unavailable", "other"))
        self.assertIn("failed (exit 1)", rec["detail"])

    def test_status_failure_warning_has_the_detail(self):  # I6
        runner = F.FakeRunner()
        buf = io.StringIO()
        box = Sandbox(runner, Log(Scanner(), buf), Scanner(), Deadline(10_000, F.FakeClock()), "n", "i", "p", "q", sleep=lambda s: None)
        runner.run = lambda argv, **kw: Result(1, "", "gone")
        with self.assertRaises(StepError):
            box.wait("tok")
        warn = json.loads(buf.getvalue().splitlines()[0])
        self.assertIn("failed (exit 1)", warn["detail"])

    def test_bad_stats_are_outputs_missing(self):  # I7
        for stats in ('{"files": 1, "bytes": Infinity}', '{"files": 1, "bytes": -5}', '{"files": -1, "bytes": 5}', '{"files": NaN, "bytes": 1}'):
            runner = F.FakeRunner(stats=stats)
            box = Sandbox(runner, Log(Scanner(), io.StringIO()), Scanner(), Deadline(100, F.FakeClock()), "n", "i", "p", "q")
            with self.assertRaises(StepError) as cm:
                box.read_stats(1000)
            self.assertEqual(cm.exception.reason, "outputs_missing", stats)


class Watch(W.Base):
    def test_liveness_refreshes_per_url_and_at_tick_start(self):  # I8
        seen = []
        for n in (1, 2):
            self.gh.set(n)
        w = self.watcher([W.U % 1, W.U % 2])
        orig = w._consider
        def consider(url):
            self.now[0] += 100
            seen.append(w.last_tick)
            orig(url)
        w._consider = consider
        self.now[0] = 5000
        w.tick()
        self.assertEqual(seen, [5000, 5100])  # set before each URL, not only at the end

    def test_catch_alls_log_message_and_traceback(self):  # I9
        self.gh.set(1)
        w = self.watcher([W.U % 1])
        def boom(url):
            raise RuntimeError("kaboom here")
        w._consider = boom
        w.tick()
        rec = self.msgs("skipped")[-1]
        self.assertIn("RuntimeError: kaboom here", rec["detail"])
        self.assertTrue(any("kaboom here" in ln for ln in rec["tail"]))
        def bad_review(*a):
            raise ValueError("deep trouble")
        w2 = self.watcher([W.U % 1])
        w2.review = bad_review
        w2._run("k", W.U % 1)
        rec = self.msgs("finished")[-1]
        self.assertIn("ValueError: deep trouble", rec["detail"])
        self.assertTrue(rec["tail"])


class FilteredCounts(T.Parity):  # I3
    def test_counts_drop_findings_tied_to_open_threads(self):
        runner = F.FakeRunner(files=T.files_with(self.match()), threads=[T.thread()])
        out, buf, *_ = self.go(runner=runner)
        self.assertTrue(out.ok, buf.getvalue())
        self.assertEqual(sum(out.counts.values()), 1)  # two findings came back, one is already a thread


if __name__ == "__main__":
    unittest.main()
