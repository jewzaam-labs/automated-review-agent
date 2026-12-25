"""Unchanged PRs cost no GitHub request: the search `updated_at` gates the per-PR reads (stable decisions only), a full pass every FULL_PASS_S,
and the stack-order pull listing is reused while the candidates and their `updated_at` are unchanged."""
import threading
import unittest

import test_orch_watch as W
from orchestrator.run import Outcome
from orchestrator.worklist import FULL_PASS_S
from test_orch_discover import UF, WatcherModes, Base as DiscBase


class Unchanged(WatcherModes):
    def setUp(self):
        super().setUp()
        self.reads = []
        self.outcomes = {n: Outcome(True, head_sha="s1", posted=True) for n in range(1, 4)}  # posted: the ready label lands, so the decision is stable
        orig = self.gh.pr_meta

        def meta(owner, repo, n, step="clone"):
            self.reads.append(n)
            return orig(owner, repo, n, step)
        self.gh.pr_meta = meta

    def pr(self, n, upd="t1", **kw):
        self.gh.set(n, **kw)
        for p in self.sgh.prs:
            if p["n"] == n:
                p["updated"] = upd
                return
        self.sgh.add("o", "r", n, author="bot", updated=upd)

    def next_search(self, w, secs=121):
        self.now[0] += secs

    def test_unchanged_reviewed_pr_costs_no_request(self):
        self.pr(1)
        w = self.watch()
        w.tick()
        self.assertEqual((self.calls, self.reads), ([1], [1]))  # started this tick: not a stable decision
        w.tick()  # decided stably (reviewed by this process) at t1
        self.assertEqual(self.reads, [1, 1])
        self.next_search(w)
        w.tick()
        w.tick()
        self.assertEqual(self.reads, [1, 1])
        self.assertEqual(self.msgs("listed")[-1]["unchanged"], 1)
        self.assertIn("autoreview_pr_reads_skipped_total 2", w.metrics.render())
        self.assertIn('autoreview_prs{state="ready",repo="o/r"} 1', w.metrics.render())  # still counted by its last known state

    def test_changed_updated_at_rereads_and_new_head_is_reviewed(self):
        self.pr(1)
        w = self.watch()
        w.tick()
        self.pr(1, upd="t2", sha="s2")
        self.next_search(w)
        w.tick()
        self.assertEqual((self.reads, self.calls), ([1, 1], [1, 1]))

    def test_unstable_outcomes_are_always_read(self):
        self.pr(1)
        self.pr(2)
        self.gh.label_fail = True  # the heal/final label never lands: not stable
        w = self.watch()
        w.tick()
        w.tick()
        self.assertEqual(self.reads, [1, 2, 1, 2])

    def test_in_flight_pr_is_considered_and_cancelled_when_dismissed(self):
        gate = threading.Event()

        def review(cfg, deps, url, log):
            gate.wait(10)
            return Outcome(True, head_sha="s1")
        self.review = review
        self.pr(1)
        w = self.watch()
        w.spawn = w._thread
        w.tick()
        self.assertIn(("o/r#1"), w.inflight)
        self.gh.set(1, labels=("review-dismissed",))
        w.tick()  # same updated_at: the in-flight PR is read anyway
        self.assertEqual(len(self.msgs("cancel requested")), 1)
        gate.set()
        for t in list(w.inflight.values()):
            t.join(5)

    def test_full_pass_after_interval(self):
        self.pr(1)
        w = self.watch()
        w.tick()
        w.tick()
        self.assertEqual(self.reads, [1, 1])
        self.now[0] += FULL_PASS_S - 100
        w.tick()
        self.assertEqual(self.reads, [1, 1])
        self.now[0] += 101
        w.tick()
        self.assertEqual(self.reads, [1, 1, 1])

    def test_restart_is_a_full_pass(self):
        self.pr(1)
        self.watch().tick()
        self.watch().tick()  # new Watcher: empty cache
        self.assertEqual(self.reads, [1, 1])

    def test_worklist_file_prs_behave_as_before(self):
        self.gh.set(1)
        w = self.watch([W.U % 1])
        w.tick()
        w.tick()
        self.assertEqual(self.reads, [1, 1])
        self.assertEqual(self.msgs("listed")[-1]["unchanged"], 0)

    def test_search_failure_keeps_previous_updated_at(self):
        self.pr(1)
        w = self.watch()
        w.tick()
        w.tick()
        self.sgh.fail_search = True
        self.next_search(w)
        w.tick()
        self.assertEqual(self.reads, [1, 1])


class StackCache(DiscBase):
    def test_rank_reused_while_candidates_unchanged(self):
        self.gh.add("o", "r", 1, labels=("automated-review",), updated="a")
        self.gh.add("o", "r", 2, labels=("automated-review",), updated="b", base="b1")
        d = self.disc()
        urls = d.urls()[0]
        self.assertEqual(urls, [UF % ("o", "r", 1), UF % ("o", "r", 2)])
        pulls = lambda: len([c for c in self.gh.calls if "/pulls?" in c])
        self.assertEqual(pulls(), 1)
        self.now[0] += 121
        d.urls()
        self.assertEqual(pulls(), 1)  # unchanged: cached
        self.gh.prs[1]["updated"] = "c"
        self.now[0] += 121
        d.urls()
        self.assertEqual(pulls(), 2)  # a changed updated_at: listed again
        self.gh.add("o", "r", 3, labels=("automated-review",), updated="d")
        self.now[0] += 121
        d.urls()
        self.assertEqual(pulls(), 3)  # a changed candidate set

    def test_no_updated_at_means_no_cache(self):
        self.gh.add("o", "r", 1, labels=("automated-review",))
        self.gh.add("o", "r", 2, labels=("automated-review",))
        d = self.disc()
        d.urls()
        self.now[0] += 121
        d.urls()
        self.assertEqual(len([c for c in self.gh.calls if "/pulls?" in c]), 2)


if __name__ == "__main__":
    unittest.main()
