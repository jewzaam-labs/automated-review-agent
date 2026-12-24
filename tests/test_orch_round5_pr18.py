"""PR 18 round 5: I0 status_denied is per repo, permission 403 only, retried after 30 min; I1 the queue wait keeps the capacity timestamp."""
import unittest

import test_orch_watch as W
from orchestrator.worklist import ERROR_CONTEXT

P = "automated-review/"
FORBIDDEN = "POST /repos/o/%s/statuses/<sha> answered 403: Resource not accessible by integration"
RATE = "POST /repos/o/r/statuses/<sha> answered 403: API rate limit exceeded for user ID 1"


class StatusDenied(W.Base):
    def fail_for(self, repos, text=FORBIDDEN):
        ok = self.gh.set_status

        def set_status(owner, repo, sha, context, state, description=""):
            return (text % repo if "%s" in text else text) if repo in repos else ok(owner, repo, sha, context, state, description)
        self.gh.set_status = set_status

    def test_denial_is_per_repo(self):
        self.fail_for({"r"})
        w = self.watcher([W.U % 1])
        w._status("o/r#1", "s1", "c", "pending", "d")
        self.assertIn("o/r", w.status_denied)
        w._status("o/q#1", "s1", "c", "pending", "d")  # another repo is unaffected
        self.assertEqual(self.gh.statuses[("s1", "c")], ("pending", "d"))
        self.assertNotIn("o/q", w.status_denied)

    def test_rate_limit_403_is_not_a_denial(self):
        self.gh.status_fail = RATE
        w = self.watcher([W.U % 1])
        w._status("o/r#1", "s1", "c", "pending", "d")
        self.assertEqual(w.status_denied, {})
        self.assertEqual(len(self.msgs("status not set")), 1)

    def test_denied_repo_is_retried_after_30_minutes(self):
        self.fail_for({"r"})
        w = self.watcher([W.U % 1])
        w._status("o/r#1", "s1", "c", "pending", "d")
        self.gh.set_status = lambda *a, **k: self.fail.append(a) or ""  # would succeed, if asked
        self.fail = []
        self.now[0] += 1799
        w._status("o/r#1", "s1", "c", "pending", "d")
        self.assertEqual(self.fail, [])  # still denied
        self.now[0] += 2
        w._status("o/r#1", "s1", "c", "pending", "d")
        self.assertEqual(len(self.fail), 1)
        self.assertEqual(w.status_denied, {})

    def test_error_status_read_follows_the_same_rule(self):
        self.gh.set(1, labels=[P + "error"])
        self.gh.statuses[("s1", ERROR_CONTEXT)] = ("error", "x")
        w = self.watcher([W.U % 1])
        w.status_denied["o/r"] = self.now[0]
        w.tick()
        self.assertEqual(self.gh.status_reads, 0)  # denied repo: the label alone blocks
        self.now[0] += 1800
        w.tick()
        self.assertEqual(self.gh.status_reads, 1)  # retry window: read again
        self.assertEqual(self.calls, [])  # error status on the head: still blocked


class QueueWaitKeepsCapacity(W.Base):
    def at_capacity(self, w):
        w.inflight["o/r#9"] = None
        w.tick()
        self.assertEqual(w.seen["o/r#1"], ("", self.now[0]))
        del w.inflight["o/r#9"]

    def test_capacity_wait_is_in_the_metric_for_the_same_head(self):
        self.gh.set(1)
        w = self.watcher([W.U % 1], max_parallel=1)
        self.at_capacity(w)
        self.now[0] += 50
        w.tick()  # due for s1: the review starts and observes the whole wait
        self.assertEqual(w.metrics.render().count("autoreview_queue_wait_seconds_sum 50"), 1)

    def test_capacity_entry_is_kept_at_due_time_and_a_real_other_head_replaces_it(self):
        self.gh.set(1)
        w = self.watcher([W.U % 1], max_parallel=1)
        self.at_capacity(w)
        t0 = self.now[0]
        w.gateway_ok = False  # due, cannot start: the entry stays
        self.now[0] += 30
        w.tick()
        self.assertEqual(w.seen["o/r#1"], ("s1", t0))
        self.now[0] += 30
        w.tick()
        self.assertEqual(w.seen["o/r#1"], ("s1", t0))  # same head: kept
        self.gh.set(1, sha="s2")
        self.now[0] += 30
        w.tick()
        self.assertEqual(w.seen["o/r#1"], ("s2", self.now[0]))  # a real, different head restarts the wait

    def test_capacity_then_not_due_skip_does_not_leak_into_a_later_head(self):
        self.gh.set(1)
        w = self.watcher([W.U % 1], max_parallel=1)
        self.at_capacity(w)
        self.gh.reviewed.add((1, "s1"))
        self.now[0] += 100
        w.tick()
        self.assertNotIn("o/r#1", w.seen)  # not due: popped
        self.gh.set(1, sha="s2")
        w.gateway_ok = False
        self.now[0] += 100
        w.tick()
        self.assertEqual(w.seen["o/r#1"], ("s2", self.now[0]))


if __name__ == "__main__":
    unittest.main()
