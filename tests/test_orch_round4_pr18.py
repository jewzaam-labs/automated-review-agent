"""PR 18 round 4: I0 persistent per-tick side-effect failures back off (retry_delay); I1 no `cancelled` count at shutdown."""
import unittest

import test_orch_watch as W
from orchestrator.errors import StepError

P = "automated-review/"


class Backoff(W.Base):
    def setUp(self):
        super().setUp()
        self.fetched = 0
        outer = self

        class Th:
            def __init__(self, *a):
                pass

            def fetch(self, url, me):
                outer.fetched += 1
                if outer.fetch_error:
                    raise outer.fetch_error
                return []

        self.fetch_error = None
        self.Th = Th

    def w(self):
        w = self.watcher([W.U % 1])
        w.deps.threads = self.Th
        w.cfg.reviewer_login = "bot"
        return w

    def tick(self, w, secs=0):
        self.now[0] += secs
        w.tick()

    def test_heal_fetch_failure_backs_off_doubles_and_resets_on_head_change(self):
        self.gh.set(1, labels=[P + "pending"])
        self.gh.reviewed.add((1, "s1"))
        self.fetch_error = StepError("clone", "github_api_error", "x")
        w = self.w()
        w.tick()
        self.tick(w, 10)
        self.tick(w, 10)  # inside the 60 s wait: no fetch, no second warning
        self.assertEqual((self.fetched, len(self.msgs("label not healed, open threads unreadable"))), (1, 1))
        self.tick(w, 60)  # past 60 s: second try, next wait 120 s
        self.assertEqual(self.fetched, 2)
        self.tick(w, 100)
        self.assertEqual(self.fetched, 2)
        self.tick(w, 30)
        self.assertEqual(self.fetched, 3)
        self.gh.set(1, sha="s2", labels=[P + "pending"])  # new head: count restarts, and it is simply reviewed
        self.gh.reviewed.add((1, "s2"))
        self.tick(w, 1)
        self.assertEqual(self.fetched, 4)

    def test_heal_label_write_failure_backs_off_and_success_clears(self):
        self.gh.set(1, labels=[P + "pending"])
        self.gh.reviewed.add((1, "s1"))
        self.gh.label_fail = True
        w = self.w()
        w.tick()
        self.tick(w, 5)
        self.tick(w, 5)
        self.assertEqual((self.fetched, len(self.gh.writes)), (1, 1))
        self.assertEqual(len(self.msgs("label not set")), 1)
        self.gh.label_fail = False
        self.tick(w, 60)
        self.assertEqual([x[1] for x in self.gh.writes][-1], "ready")
        self.assertNotIn(("heal", "o/r#1"), w.side)

    def test_labels_change_ends_the_wait(self):
        self.gh.set(1, labels=[P + "pending"])
        self.gh.reviewed.add((1, "s1"))
        self.fetch_error = StepError("clone", "github_api_error", "x")
        w = self.w()
        w.tick()
        self.gh.set(1, labels=[P + "reviewing"])
        self.tick(w, 1)
        self.assertEqual(self.fetched, 2)

    def test_error_label_repair_backs_off(self):
        self.gh.set(1)
        w = self.w()
        w.failed["o/r#1"] = "s1"  # failed at this head, the error label write failed earlier
        self.gh.label_fail = True
        w.tick()
        self.tick(w, 10)
        self.tick(w, 10)
        self.assertEqual(len(self.gh.writes), 1)
        self.tick(w, 60)
        self.assertEqual(len(self.gh.writes), 2)
        self.gh.label_fail = False
        self.tick(w, 200)
        self.assertEqual(state_of(self.gh), [P + "error"])

    def test_unreadable_error_status_backs_off_and_label_keeps_blocking(self):
        self.gh.set(1, labels=[P + "error"])
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise StepError("clone", "github_api_error", "GET answered 500")

        self.gh.has_status = boom
        w = self.w()
        w.tick()
        self.tick(w, 10)
        self.tick(w, 10)
        self.assertEqual((len(calls), self.calls), (1, []))  # no review started either
        self.assertEqual(len(self.msgs("error status unreadable, label kept")), 1)
        self.tick(w, 60)
        self.assertEqual(len(calls), 2)


def state_of(gh, n=1):
    return sorted(x for x in gh.meta[n].labels if x.startswith(P))


class Cancelled(W.Base):
    def test_no_cancelled_series_after_abandon(self):
        self.gh.set(1)
        w = self.watcher([W.U % 1])
        w.inflight["o/r#1"] = None
        ticks = iter(range(0, 1000, 10))
        w.clock = lambda: next(ticks)
        w.stop.set()
        w.run_forever()
        self.assertNotIn("cancelled", w.metrics.render())
        self.assertEqual(self.msgs("exiting with reviews running")[0]["count"], 1)


if __name__ == "__main__":
    unittest.main()
