"""Cooperative cancellation of an in-flight review: the watcher sets a per-PR token from what GitHub says, run_review and Sandbox.wait obey it."""
import tempfile
import unittest

import orch_fakes as F
import test_orch_watch as W
from orchestrator.cancel import CancelToken
from orchestrator.metrics import Metrics
from orchestrator.run import Outcome, run_review

KEY = "o/r#7"


class CancelRunner(F.FakeRunner):
    """Sets the token the n-th time the recipe status is polled (what the watcher does when a tick sees the dismiss label)."""

    def __init__(self, tok, why, at=2, **kw):
        super().__init__(statuses=("running",), **kw)
        self.tok, self.why, self.at, self.polls = tok, why, at, 0

    def run(self, argv, *, timeout, env=None, cwd=None):
        if "kill -0" in " ".join(map(str, argv)):
            self.polls += 1
            if self.polls == self.at:
                self.tok.cancel(self.why)
        return super().run(argv, timeout=timeout, env=env, cwd=cwd)


class RunReview(unittest.TestCase):
    def go(self, why=None, post=True, poster=None):
        tok = CancelToken()
        tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        runner = CancelRunner(tok, why) if why else F.FakeRunner()
        cfg, deps, log, buf, runner, poster = F.build(tmp, post=post, runner=runner, poster=poster, http=F.make_http(reviews=F.GOOD_REVIEW))
        deps.cancels[KEY] = tok
        deps.metrics = Metrics()
        return run_review(cfg, deps, F.URL, log), deps, runner, poster, buf, tok

    def test_cancel_while_polling_the_recipe(self):
        for why in ("dismissed", "closed", "draft", "stale head"):
            with self.subTest(why=why):
                out, deps, runner, poster, buf, _ = self.go(why)
                self.assertTrue(out.cancelled and not out.ok and out.why == why and out.reason == "")
                self.assertEqual(runner.polls, 2)  # stopped at the next poll, not at the end of the recipe
                self.assertEqual(runner.deleted, 2)  # the leftover cleanup at create + the cancel's delete
                self.assertFalse(any("tar -cf" in " ".join(c) for c in runner.calls))  # nothing collected
                self.assertEqual((poster.build_calls, poster.post_calls), (0, 0))
                self.assertEqual(deps.live, set())
                self.assertIn('autoreview_reviews_total{repo="other",result="cancelled"} 1', deps.metrics.render())
                self.assertIn('autoreview_review_duration_seconds_count{repo="other",step="run"} 1', deps.metrics.render())  # the step the cancel stopped is observed
                rec = [r for r in F.records(buf) if r["msg"] == "cancelled"]
                self.assertEqual([(r["level"], r["why"]) for r in rec], [("info", why)])
                self.assertFalse([r for r in F.records(buf) if r["msg"] == "step failed"])

    def test_boundary_cancel_reports_the_finished_step_and_records_no_sample(self):
        tok = CancelToken()
        real = tok.check
        calls = []

        def check():
            calls.append(1)
            if len(calls) == 3:  # meta read, then the strip and create boundaries: cancel at `create`
                tok.cancel("closed")
            return real()
        tok.check = check
        cfg, deps, log, buf, runner, poster = F.build(tempfile.mkdtemp(), post=True)
        deps.cancels[KEY] = tok
        deps.metrics = Metrics()
        out = run_review(cfg, deps, F.URL, log)
        self.assertTrue(out.cancelled)
        self.assertEqual([r["step"] for r in F.records(buf) if r["msg"] == "cancelled"], ["strip"])  # the last finished step, not the one never started
        self.assertNotIn('step="create"', deps.metrics.render())

    def test_cancel_before_the_first_step(self):
        tok = CancelToken()
        tok.cancel("closed")
        cfg, deps, log, buf, runner, poster = F.build(tempfile.mkdtemp(), post=True)
        deps.cancels[KEY] = tok
        out = run_review(cfg, deps, F.URL, log)
        self.assertTrue(out.cancelled)
        self.assertEqual(runner.deleted, 0)  # no sandbox yet

    def test_cancel_once_post_began_is_ignored(self):
        tok = CancelToken()

        class Poster(F.FakePoster):
            def post(s, *a, **k):
                self.late = tok.cancel("dismissed")  # a tick sees the label while posting
                super().post(*a, **k)
        out, deps, runner, poster, buf, _ = self._late(tok, Poster())
        self.assertFalse(self.late)
        self.assertTrue(out.ok and out.posted and not out.cancelled)
        self.assertEqual(poster.post_calls, 1)

    def _late(self, tok, poster):
        cfg, deps, log, buf, runner, poster = F.build(tempfile.mkdtemp(), post=True, poster=poster, http=F.make_http(reviews=F.GOOD_REVIEW))
        deps.cancels[KEY] = tok
        return run_review(cfg, deps, F.URL, log), deps, runner, poster, buf, tok

    def test_normal_review_unaffected(self):
        out, deps, runner, poster, buf, tok = self.go()
        self.assertTrue(out.ok and out.posted and not out.cancelled)
        self.assertEqual(poster.post_calls, 1)
        self.assertNotIn("cancelled", buf.getvalue())

    def test_token_set_by_a_poll_before_commit_wins_over_commit(self):
        tok = CancelToken()
        self.assertTrue(tok.cancel("draft"))
        self.assertFalse(tok.cancel("closed"))  # the first reason stays
        with self.assertRaises(Exception):
            tok.commit()


class WatcherCancel(W.Base):
    def setUp(self):
        super().setUp()
        self.spawned = []
        self.tokens = {}

    def review(self, cfg, deps, url, log):  # like run_review: a set token ends it as cancelled
        n = int(url.rsplit("/", 1)[1])
        tok = deps.cancels.get(f"o/r#{n}")
        if tok.why:
            return Outcome(False, head_sha="s1", cancelled=True, why=tok.why)
        return Outcome(True, head_sha=self.gh.meta[n].head_sha)

    def start(self):
        self.gh.set(1, labels=("automated-review/pending",))
        w = self.watcher([W.U % 1], sync=False)
        w.spawn = self.spawned.append  # the review thread is held: the tick sees an in-flight PR
        w.tick()
        self.assertIn("o/r#1", w.inflight)
        return w

    def finish(self, w):
        before = list(self.gh.writes)
        w._run("o/r#1", W.U % 1, "s1")
        return before

    def test_each_trigger_sets_the_token_and_the_review_ends_cancelled(self):
        cases = {"dismissed": dict(labels=("review-dismissed",)), "skipped": dict(labels=("automated-review/skipped",)), "closed": dict(state="closed"), "draft": dict(draft=True), "stale head": dict(sha="s2")}
        for why, change in cases.items():
            with self.subTest(why=why):
                self.setUp()
                w = self.start()
                self.gh.set(1, **change)
                w.tick()
                self.assertEqual(w.cancels["o/r#1"].why, why)
                self.assertEqual([r["why"] for r in self.msgs("cancel requested")], [why])
                w.tick()  # asked once
                self.assertEqual(len(self.msgs("cancel requested")), 1)
                before = self.finish(w)
                self.assertEqual(w.failed, {})
                self.assertEqual(w.reviewed, {})
                self.assertEqual(w.backoff, {})
                self.assertNotIn((1, "error"), self.gh.writes)
                self.assertEqual(self.gh.statuses[("s1", "automated-review/running")], ("success", "stopped"))
                self.assertNotIn(("s1", "automated-review/error"), self.gh.statuses)
                self.assertEqual(w.cancels, {})
                self.assertEqual(self.msgs("finished")[-1].get("cancelled"), True)

    def test_agent_pr_losing_done_is_cancelled_as_not_done(self):
        for change, expect in ((dict(labels=("agent/working",)), "not done"), (dict(labels=("agent/done", "agent/question")), "not done"),
                               (dict(labels=("agent/done",), draft=False), ""), (dict(labels=(), draft=True), "draft")):  # last: label removed, human draft
            with self.subTest(change=change):
                self.setUp()
                self.gh.set(1, labels=("agent/done", "automated-review/pending"), draft=True)  # an agent PR in draft is reviewed
                w = self.watcher([W.U % 1], sync=False)
                w.spawn = self.spawned.append
                w.tick()
                self.assertIn("o/r#1", w.inflight)
                w.tick()
                self.assertFalse(w.cancels["o/r#1"].why)
                self.gh.set(1, **change)
                w.tick()
                self.assertEqual(w.cancels["o/r#1"].why, expect)

    def test_unchanged_pr_is_not_cancelled(self):
        w = self.start()
        w.tick()
        self.assertFalse(w.cancels["o/r#1"].why)
        self.assertEqual(self.msgs("cancel requested"), [])

    def test_after_post_began_the_tick_cannot_cancel(self):
        w = self.start()
        w.cancels["o/r#1"].commit()
        self.gh.set(1, labels=("review-dismissed",))
        w.tick()
        self.assertFalse(w.cancels["o/r#1"].why)
        self.assertEqual(self.msgs("cancel requested"), [])

    def test_head_dropped_by_the_finishing_review_between_reads_is_not_an_error(self):
        class Racy(dict):  # the review thread's pop lands right after the first read
            def get(self, k, d=None):
                v = super().get(k, d)
                self.pop(k, None)
                return v

        w = self.start()
        w.heads = Racy(w.heads)
        self.gh.set(1, sha="s2")
        w.tick()  # must not raise KeyError
        self.assertEqual(w.cancels["o/r#1"].why, "stale head")

    def test_cancelled_review_keeps_its_label_but_is_not_counted_as_reviewing(self):
        w = self.start()
        self.gh.set(1, labels=("review-dismissed",))
        w.tick()
        self.finish(w)  # label stays reviewing (by request)
        self.assertIn("automated-review/reviewing", w.labels["o/r#1"])
        self.gh.set(1, labels=("review-dismissed", "automated-review/reviewing"))  # as GitHub holds it: still dismissed
        w.tick()
        self.assertEqual(w.inflight, {})
        out = w.metrics.render()
        self.assertIn('autoreview_prs{state="reviewing",repo="o/r"} 0', out)
        self.assertNotIn('autoreview_prs{state="reviewing",repo="o/r"} 1', out)


if __name__ == "__main__":
    unittest.main()
