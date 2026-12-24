"""Regression tests for the round 4 findings of the PR #16 review (I0, I1)."""
import threading
import unittest

import orch_fakes as F
from orchestrator import github
from orchestrator.run import Outcome
import test_orch_watch as W


class CloneRetry(W.Base):  # I0
    def test_clone_failed_is_retried_a_bounded_number_of_times_per_head(self):
        self.gh.set(1)
        self.outcomes[1] = Outcome(False, step="clone", reason="clone_failed", head_sha="s1")
        w = self.watcher([W.U % 1])
        for _ in range(6):
            w.tick()
            self.now[0] += 3600  # past any backoff step
        self.assertEqual(self.calls, [1, 1, 1])  # CLONE_TRIES, then remembered
        self.assertTrue(self.msgs("finished")[0]["retry"])
        self.assertIsNone(self.msgs("finished")[-1].get("retry"))
        self.gh.set(1, sha="s2")  # a new head starts counting again
        self.outcomes[1] = Outcome(False, step="clone", reason="clone_failed", head_sha="s2")
        w.tick()
        self.assertEqual(self.calls, [1, 1, 1, 1])

    def test_other_step_errors_are_still_remembered_at_once(self):
        self.gh.set(1)
        self.outcomes[1] = Outcome(False, step="run", reason="recipe_nonzero_exit", head_sha="s1")
        w = self.watcher([W.U % 1])
        w.tick()
        w.tick()
        self.assertEqual(self.calls, [1])


class Heartbeat(W.Base):  # I1
    def test_each_github_request_on_the_tick_thread_refreshes_liveness(self):
        clock = [0.0]
        def http(url, headers):
            clock[0] += 100  # a slow request; three of them exceed the 3 x 60 s window
            seen.append(w.last_tick)
            return 200, b"[]"
        seen = []
        gh = github.GitHub("t", http=http)
        self.gh = gh
        w = self.watcher([])
        w.clock = lambda: clock[0]
        w.deps.github = gh
        gh.beat = w._beat
        w._tick_thread = threading.get_ident()
        for _ in range(3):
            gh.get("/x", "clone")
        self.assertEqual(w.last_tick, 300.0)
        self.assertTrue(w.healthy())

    def test_requests_from_other_threads_do_not_count(self):
        gh = github.GitHub("t", http=lambda u, h: (200, b"[]"))
        w = self.watcher([])
        gh.beat = w._beat
        w.last_tick = -1.0
        w._tick_thread = threading.get_ident()
        t = threading.Thread(target=lambda: gh.get("/x", "clone"))
        t.start()
        t.join()
        self.assertEqual(w.last_tick, -1.0)


if __name__ == "__main__":
    unittest.main()
