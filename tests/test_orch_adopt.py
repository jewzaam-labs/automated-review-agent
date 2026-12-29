"""A restarted process adopts the review its predecessor left running in a sandbox (no clone, create, upload or recipe start), and the reaper and the shutdown leave it alone."""
import shutil
import tempfile
import unittest

import orch_fakes as F
import test_orch_labels as L
import test_orch_orphan_sweep as S
import test_orch_watch as W
from orchestrator.proc import Result
from orchestrator.run import run_review, sandbox_name

NAME = sandbox_name("o/r", 7, F.SHA, "ra-")


class Listing(F.FakeRunner):
    """A gateway that already lists NAME, whose recipe answers `statuses` (the dead process started it)."""

    def run(self, argv, **kw):
        if list(argv[:3]) == ["openshell", "sandbox", "list"]:
            self.calls.append(list(argv))
            return Result(0, NAME)
        return super().run(argv, **kw)


def starts(r):
    return [c for c in r.calls if any("setsid" in x for x in c)]


def sub(r, verb):
    return [c for c in r.calls if c[:3] == ["openshell", "sandbox", verb]]


class Adopt(unittest.TestCase):
    def run_with(self, statuses=("running", "done 0"), keep=False):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        r = Listing(statuses=statuses)
        cfg, deps, log, buf, _, poster = F.build(tmp, post=True, runner=r, http=F.make_http(reviews=F.GOOD_REVIEW))
        cfg.keep_sandbox = keep
        out = run_review(cfg, deps, F.URL, log)
        return out, r, poster, deps, buf

    def test_running_sandbox_is_adopted_and_posted_once(self):
        out, r, poster, deps, buf = self.run_with()
        self.assertTrue(out.ok, buf.getvalue())
        self.assertEqual((sub(r, "create"), sub(r, "upload"), starts(r)), ([], [], []))
        self.assertEqual(poster.post_calls, 1)
        self.assertEqual(len(sub(r, "delete")), 1)  # the adopted sandbox is the run's own: deleted at the end
        self.assertEqual((deps.live, deps.running), (set(), set()))

    def test_run_id_and_attempt_are_derived_from_the_sandbox_name(self):
        out, r, poster, deps, buf = self.run_with()
        recs = F.records(buf)
        self.assertTrue(all(x["run_id"] == NAME for x in recs if "run_id" in x))
        self.assertTrue(any(x.get("attempt") == NAME for x in recs))

    def test_a_dead_or_absent_recipe_is_not_adopted(self):
        for st in ("dead", "absent", "done 1"):
            out, r, poster, deps, buf = self.run_with(statuses=(st, "done 0"))
            self.assertEqual(len(sub(r, "create")), 1, st)
            self.assertEqual(len(starts(r)), 1, st)

    def test_keep_sandbox_never_adopts(self):
        out, r, poster, deps, buf = self.run_with(keep=True)
        self.assertEqual(len(sub(r, "create")), 1)

    def test_a_fresh_review_registers_as_running_after_create(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, runner, poster = F.build(tmp)
        seen = []
        orig = runner.run

        def run(argv, **kw):
            if list(argv[:3]) == ["openshell", "sandbox", "upload"]:
                seen.append(set(deps.running))
            return orig(argv, **kw)
        runner.run = run
        self.assertTrue(run_review(cfg, deps, F.URL, log).ok)
        self.assertEqual(seen[0], {NAME})
        self.assertEqual(deps.running, set())


class Reaper(W.Base):
    def tick(self, gh_setup):
        gh_setup()
        keep, gone = sandbox_name("o/r", 1, "s1", "rw-"), sandbox_name("o/r", 2, "s1", "rw-")
        old = sandbox_name("o/r", 1, "old", "rw-")  # the PR's head moved on
        r = S.Marked(marked=[keep, gone, old])
        w = self.watcher([W.U % 1, W.U % 2])
        w.cfg.sandbox_prefix = "rw-"
        w.deps.runner = r
        w.tick()
        return keep, gone, old, S.deleted(r)

    def test_keeps_the_head_it_will_adopt_and_deletes_orphans(self):
        def setup():
            self.gh.set(1, sha="s1")
            self.gh.set(2, state="closed")
        keep, gone, old, deleted = self.tick(setup)
        self.assertEqual(sorted(deleted), sorted([gone, old]))

    def test_keeps_a_waiting_pr_at_capacity(self):
        def setup():
            self.gh.set(1, sha="s1")
            self.gh.set(2, sha="s1")
        keep, gone, old, deleted = self.tick(setup)
        self.assertEqual(deleted, [old])  # both heads are open reviewable PRs

    def test_waits_while_a_pr_cannot_be_read(self):
        def setup():
            self.gh.set(1, sha="s1")
            self.gh.set(2)
            self.gh.fail.add(1)
        keep, gone, old, deleted = self.tick(setup)
        self.assertEqual(deleted, [])  # an unknown head must not cost a running review


class Shutdown(L.Transitions):
    def stop(self, running):
        self.gh.set(1, labels=[L.P + "reviewing"])
        self.w.labels["o/r#1"] = self.gh.meta[1].labels
        self.w.inflight["o/r#1"] = None
        self.w.names["o/r#1"] = "rw-aaaaaaaaaaaa"
        self.w.deps.running = {"rw-aaaaaaaaaaaa"} if running else set()
        ticks = iter(range(0, 1000, 10))
        self.w.clock = lambda: next(ticks)
        self.w.stop.set()
        self.w.run_forever()

    def test_review_with_a_running_sandbox_stays_reviewing(self):
        self.stop(True)
        self.assertEqual(L.state(self.gh), [L.P + "reviewing"])

    def test_review_without_a_sandbox_is_pending(self):
        self.stop(False)
        self.assertEqual(L.state(self.gh), [L.P + "pending"])


if __name__ == "__main__":
    unittest.main()
