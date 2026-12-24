"""The watch tick: every due PR starts in one tick, reads overlap, decisions stay in list order, cheap signals skip review-page reads."""
import threading
import time
import unittest

import test_orch_watch as W
from orchestrator.run import Outcome
from orchestrator.worklist import REVIEW_RECHECK


class Tick(W.Base):
    def blocking(self):
        self.gate = threading.Event()

        def review(cfg, deps, url, log):
            self.calls.append(int(url.rsplit("/", 1)[1]))
            self.gate.wait(10)
            return Outcome(True, head_sha="s1")
        self.review = review

    def test_all_due_prs_start_in_one_tick(self):
        self.blocking()
        for n in range(1, 6):
            self.gh.set(n)
        w = self.watcher([W.U % n for n in range(1, 6)], sync=False, max_parallel=6)
        w.tick()
        self.assertEqual([r["url"] for r in self.msgs("started")], [W.U % n for n in range(1, 6)])
        self.assertNotIn("at capacity", self.reasons())
        self.gate.set()
        for t in list(w.inflight.values()):
            t.join(5)

    def test_reads_overlap(self):
        barrier = threading.Barrier(4, timeout=5)  # four reads must be in flight together; one thread would time out
        orig = self.gh.pr_meta

        def meta(owner, repo, n, step="clone"):
            barrier.wait()
            return orig(owner, repo, n, step)
        self.gh.pr_meta = meta
        for n in range(1, 5):
            self.gh.set(n, state="closed")
        w = self.watcher([W.U % n for n in range(1, 5)])
        w.tick()
        self.assertEqual(self.reasons(), ["closed"] * 4)
        self.assertEqual(self.msgs("skipped")[0]["url"], W.U % 1)  # decisions in list order

    def test_start_order_is_list_order_when_capacity_is_short(self):
        orig = self.gh.pr_meta

        def meta(owner, repo, n, step="clone"):
            time.sleep(0.05 * (5 - n))  # the first URL answers last
            return orig(owner, repo, n, step)
        self.gh.pr_meta = meta
        for n in range(1, 5):
            self.gh.set(n)
        self.blocking()
        w = self.watcher([W.U % n for n in range(1, 5)], sync=False, max_parallel=2)
        w.tick()
        self.assertEqual([r["url"] for r in self.msgs("started")], [W.U % 1, W.U % 2])
        self.gate.set()

    def test_review_pages_are_not_reread_while_the_head_is_unchanged(self):
        self.gh.set(1)
        self.gh.reviewed.add((1, "s1"))
        reads = []
        orig = self.gh.review_at_head
        self.gh.review_at_head = lambda *a, **k: reads.append(a[3]) or orig(*a, **k)
        w = self.watcher([W.U % 1])
        for _ in range(REVIEW_RECHECK):
            w.tick()
        self.assertEqual(reads, ["s1"])
        w.tick()  # the recheck
        self.assertEqual(reads, ["s1", "s1"])
        self.gh.set(1, sha="s2")  # a new head is always read
        w.tick()
        self.assertEqual(reads, ["s1", "s1", "s2"])
        self.assertEqual(self.reasons().count("already reviewed at head"), REVIEW_RECHECK + 1)

    def test_read_workers_count_as_progress_but_review_threads_do_not(self):
        w = self.watcher([])
        w._tick_thread = -1
        w.last_tick = 0
        w._readers.add(threading.get_ident())
        w._beat()
        self.assertEqual(w.last_tick, self.now[0])
        w._readers.clear()
        w.last_tick = 0
        w._beat()
        self.assertEqual(w.last_tick, 0)

    def test_reads_made_before_a_review_ended_are_discarded(self):
        self.gh.set(1)
        calls = []
        orig = self.gh.pr_meta
        self.gh.pr_meta = lambda *a, **k: calls.append(1) or orig(*a, **k)
        w = self.watcher([W.U % 1])
        pre = w._prefetch(W.U % 1)
        w.finished["o/r#1"] = 1  # a review of it ended after the reads
        f = type("F", (), {"result": lambda self: pre})()
        w._pre = {W.U % 1: f}
        w._consider(W.U % 1)
        self.assertEqual(len(calls), 2)

    def test_poll_period_is_fixed(self):
        w = self.watcher([], poll_s=60)
        waits = []

        def tick():
            self.now[0] += 5
        w.tick = tick
        w.stop.wait = lambda s: waits.append(s) or w.stop.set()
        w.run_forever()
        self.assertEqual(waits, [55])


if __name__ == "__main__":
    unittest.main()
