"""PR 18 round 3: I0 queue wait starts when the PR is due for its current head; I1 the state label self-heals when a review already exists."""
import unittest

import test_orch_watch as W
from orchestrator.errors import StepError

P = "automated-review/"


def state(gh, n=1):
    return sorted(x for x in gh.meta[n].labels if x.startswith(P))


class QueueWait(W.Base):
    def test_capacity_timestamp_does_not_reach_a_later_head(self):
        self.gh.set(1)
        w = self.watcher([W.U % 1], max_parallel=1)
        w.inflight["o/r#9"] = None  # a slot is taken
        w.tick()
        self.assertEqual(w.seen["o/r#1"][0], "")
        del w.inflight["o/r#9"]
        self.gh.reviewed.add((1, "s1"))  # no longer due
        self.now[0] += 5000
        w.tick()
        self.assertNotIn("o/r#1", w.seen)  # popped: not due
        self.gh.set(1, sha="s2")
        self.now[0] += 100
        w.tick()  # due for s2 now: the wait is measured from here
        self.assertEqual(w.metrics.render().count("autoreview_queue_wait_seconds_sum 0"), 1)

    def test_not_due_for_backoff_pops_entry_and_due_keeps_same_head_start(self):
        self.gh.set(1)
        w = self.watcher([W.U % 1])
        w.seen["o/r#1"] = ("", 1.0)
        w.backoff["o/r#1"] = ("s1", 1, self.now[0] + 60)
        w.tick()
        self.assertNotIn("o/r#1", w.seen)
        w.gateway_ok = False  # due, but cannot start: entry is (head, now) and stays for the same head
        w.backoff.clear()
        w.tick()
        t0 = w.seen["o/r#1"]
        self.assertEqual(t0, ("s1", self.now[0]))
        self.now[0] += 30
        w.tick()
        self.assertEqual(w.seen["o/r#1"], t0)


class Heal(W.Base):
    def setUp(self):
        super().setUp()
        self.fetched = []
        self.threads_result = []
        outer = self

        class Th:
            def __init__(self, *a):
                pass

            def fetch(self, url, me):
                outer.fetched.append((url, me))
                if isinstance(outer.threads_result, Exception):
                    raise outer.threads_result
                return outer.threads_result

        self.Th = Th

    def w(self, **kw):
        w = self.watcher([W.U % 1], **kw)
        w.deps.threads = self.Th
        w.cfg.reviewer_login = "bot"
        return w

    def test_reviewed_at_head_without_label_becomes_ready(self):
        self.gh.set(1, labels=[P + "reviewing"])
        self.gh.reviewed.add((1, "s1"))
        w = self.w()
        w.tick()
        self.assertEqual(state(self.gh), [P + "ready"])
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.fetched), 1)
        w.tick()  # healed: no more writes, no more fetches
        self.assertEqual(len(self.fetched), 1)
        self.assertEqual(len(self.gh.writes), 1)

    def test_open_threads_make_it_findings(self):
        self.gh.set(1)
        self.gh.reviewed.add((1, "s1"))
        self.threads_result = [{"id": "T"}]
        self.w().tick()
        self.assertEqual(state(self.gh), [P + "findings"])

    def test_fetch_failure_leaves_label_alone_and_warns(self):
        self.gh.set(1, labels=[P + "pending"])
        self.gh.reviewed.add((1, "s1"))
        self.threads_result = StepError("clone", "github_api_error", "x")
        self.w().tick()
        self.assertEqual(state(self.gh), [P + "pending"])
        self.assertEqual(len(self.msgs("label not healed, open threads unreadable")), 1)

    def test_ready_findings_inflight_error_dry_run_and_closed_untouched(self):
        for labels in ([P + "ready"], [P + "findings"]):
            self.gh.set(1, labels=labels)
            self.gh.reviewed.add((1, "s1"))
            self.w().tick()
        self.assertEqual((self.fetched, self.gh.writes), ([], []))
        self.gh.set(1, labels=[P + "error"])  # error at this head: still blocked, untouched
        self.gh.statuses[("s1", P + "error")] = ("error", "x")
        self.w().tick()
        self.gh.set(1, state="closed")
        self.w().tick()
        self.gh.set(1, labels=[P + "reviewing"])
        w = self.w()
        w.inflight["o/r#1"] = None
        w.tick()
        w.inflight.clear()
        w.cfg.post = False  # dry run
        w.tick()
        self.assertEqual((self.fetched, self.gh.writes), ([], []))

    def test_reviewed_by_this_process_heals(self):
        self.gh.set(1)
        w = self.w()
        w.reviewed["o/r#1"] = "s1"
        w.tick()
        self.assertEqual(state(self.gh), [P + "ready"])

    def test_failed_head_with_lost_error_label_is_relabelled(self):
        self.gh.set(1, labels=[P + "reviewing"])
        w = self.w()
        w.failed["o/r#1"] = "s1"
        w.tick()
        self.assertEqual(state(self.gh), [P + "error"])
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
