"""Orphan sandbox sweep: the creator marker, the in-flight guard, and the orphan-CR recovery after 409 AlreadyExists."""
import json
import shutil
import tempfile
import unittest

import orch_fakes as F
import test_orch_watch as W
from orchestrator.kube import Kube
from orchestrator.proc import Result
from orchestrator.run import run_review, sandbox_name

NAME = sandbox_name("o/r", 7, F.SHA, "rw-")
ORPHAN = "rw-aaaaaaaaaaaa"
UNMARKED = "rw-bbbbbbbbbbbb"


def deleted(runner):
    return [c[3] for c in runner.calls if c[:3] == ["openshell", "sandbox", "delete"]]


class Marked(F.FakeRunner):
    """The gateway lists the marked sandboxes for `--selector` and also an unmarked one for a plain list."""

    def __init__(self, marked=(ORPHAN,), appears_on_create=False, **kw):
        super().__init__(**kw)
        self.marked, self.appears_on_create = list(marked), appears_on_create  # a real gateway lists a sandbox only once it exists
        self.created = False

    def run(self, argv, **kw):
        self.created = self.created or list(argv[:3]) == ["openshell", "sandbox", "create"]
        if list(argv[:3]) == ["openshell", "sandbox", "list"]:
            self.calls.append(list(argv))
            return Result(0, "\n".join(([] if self.appears_on_create and not self.created else self.marked) + ([] if "--selector" in argv else [UNMARKED])))
        return super().run(argv, **kw)


class Sweep(W.Base):
    def reap(self, runner, live=()):
        w = self.watcher([])
        w.cfg.sandbox_prefix = "rw-"
        w.deps.runner, w.deps.live = runner, set(live)
        w._reap(runner, {})
        return w

    def test_marked_idle_orphan_is_reaped_and_counted(self):
        r = Marked()
        w = self.reap(r)
        self.assertEqual(deleted(r), [ORPHAN])
        self.assertIn(["openshell", "sandbox", "list", "--selector", "created-by=automated-review"], r.calls)
        self.assertIn('autoreview_orphan_reaps_total{kind="gateway",result="deleted"} 1', w.metrics.render())

    def test_unmarked_sandbox_is_never_reaped(self):
        r = Marked()
        self.reap(r)
        self.assertNotIn(UNMARKED, deleted(r))

    def test_a_marked_name_with_another_prefix_is_never_reaped(self):
        r = Marked(marked=["ra-cccccccccccc", ORPHAN])
        self.reap(r)
        self.assertEqual(deleted(r), [ORPHAN])

    def test_a_failed_selector_listing_deletes_nothing(self):
        class R(Marked):
            def run(s, argv, **kw):
                return Result(1, "", "boom") if "--selector" in argv else super().run(argv, **kw)
        r = R()
        self.reap(r)
        self.assertEqual(deleted(r), [])

    def test_in_flight_sandbox_is_never_reaped(self):
        r = Marked(marked=[ORPHAN, NAME])
        self.reap(r, live={NAME})
        self.assertEqual(deleted(r), [ORPHAN])


class RaceWithRun(W.Base):
    """A sweep that runs while a review sits between create and the end of collect must not touch its sandbox."""

    def swept_during(self, trigger, runner_cls=Marked, **kw):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        r = runner_cls(marked=[NAME], appears_on_create=True, **kw)
        cfg, deps, log, buf, _, poster = F.build(tmp, runner=r)
        cfg.sandbox_prefix = "rw-"
        w = self.watcher([])
        w.cfg.sandbox_prefix = "rw-"
        w.deps.runner, w.deps.live = r, deps.live
        hits = []
        orig = r.run

        def run(argv, **k):
            if trigger(list(argv)):
                before = len(deleted(r))
                w._reap(r, {})
                hits.append(len(deleted(r)) - before)
            return orig(argv, **k)
        r.run = run
        out = run_review(cfg, deps, F.URL, log)
        return out, hits, r, deps

    def test_sweep_between_create_and_collect_leaves_the_sandbox(self):
        out, hits, r, deps = self.swept_during(lambda a: a[:3] == ["openshell", "sandbox", "upload"] or "out-stats.json" in " ".join(a))
        self.assertTrue(out.ok)
        self.assertGreaterEqual(len(hits), 2)
        self.assertEqual(hits, [0] * len(hits))
        self.assertEqual(deleted(r), [NAME, NAME])  # create's own leftover cleanup, then the run's own final delete: nothing from the sweep
        self.assertEqual(deps.live, set())

    def test_collect_that_fails_keeps_the_sandbox_until_the_run_is_over(self):
        out, hits, r, deps = self.swept_during(lambda a: "out-stats.json" in " ".join(a) or "tar -cf" in " ".join(a), stats="not json")
        self.assertFalse(out.ok)
        self.assertEqual(out.reason, "outputs_missing")
        self.assertEqual(hits, [0] * len(hits))
        self.assertTrue(hits)
        self.assertEqual(deleted(r)[-1], NAME)  # only the run's own cleanup, after collect gave up
        self.assertEqual(deps.live, set())

    def test_create_carries_the_marker(self):
        out, hits, r, deps = self.swept_during(lambda a: False)
        create = [c for c in r.calls if c[:3] == ["openshell", "sandbox", "create"]][0]
        self.assertEqual(create[create.index("--label") + 1], "created-by=automated-review")


def cr(name=NAME, managed="openshell", label=None, created="2020-01-01T00:00:00Z"):
    return {"metadata": {"name": name, "creationTimestamp": created,
                         "labels": {"openshell.ai/managed-by": managed, "openshell.ai/sandbox-name": label or name}}}


class OrphanCR(W.Base):
    def go(self, cr_doc=None, mode="on", prefix="rw-", gateway_lists=(), kube=True, get_status=200):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        calls = []

        def http(method, path):
            calls.append((method, path))
            if method == "GET":
                return (get_status, json.dumps(cr_doc if cr_doc is not None else cr()).encode())
            calls.append("deleted")
            return 200, b"{}"

        class R(F.FakeRunner):
            exists = True

            def run(s, argv, **k):
                argv = [str(a) for a in argv]
                if argv[:3] == ["openshell", "sandbox", "list"]:
                    return Result(0, "\n".join(gateway_lists))
                if argv[:3] == ["openshell", "sandbox", "create"] and s.exists:
                    s.exists = "deleted" not in calls  # the second create succeeds once the CR is gone
                    if s.exists:
                        return Result(1, "", 'Error: status: AlreadyExists, message: "sandboxes.agents.x-k8s.io \\"x\\" already exists"')
                return super().run(argv, **k)
        r = R()
        cfg, deps, log, buf, _, poster = F.build(tmp, runner=r)
        cfg.sandbox_prefix, cfg.orphan_cr = prefix, mode
        deps.kube = Kube("openshell-sandboxes", http=http) if kube else None
        name = sandbox_name("o/r", 7, F.SHA, prefix)
        return run_review(cfg, deps, F.URL, log), calls, buf, name

    def test_orphan_cr_is_deleted_and_create_recovers(self):
        out, calls, buf, name = self.go()
        self.assertTrue(out.ok, buf.getvalue())
        self.assertEqual(calls[0], ("GET", f"/apis/agents.x-k8s.io/v1beta1/namespaces/openshell-sandboxes/sandboxes/{NAME}"))
        self.assertEqual(calls[1], ("DELETE", f"/apis/agents.x-k8s.io/v1beta1/namespaces/openshell-sandboxes/sandboxes/{NAME}"))
        self.assertIn("orphan sandbox CR deleted", buf.getvalue())

    def test_dry_run_deletes_nothing_and_the_create_still_fails_as_infra(self):
        out, calls, buf, _ = self.go(mode="dry-run")
        self.assertEqual((out.ok, out.reason), (False, "sandbox_create_failed"))
        self.assertNotIn("deleted", calls)
        self.assertIn("dry run", buf.getvalue())

    def test_off_and_no_service_account_do_nothing(self):
        for kw in ({"mode": "off"}, {"kube": False}):
            out, calls, buf, _ = self.go(**kw)
            self.assertEqual(out.reason, "sandbox_create_failed")
            self.assertEqual(calls, [])

    def test_a_cr_the_gateway_still_lists_is_never_deleted(self):
        out, calls, buf, _ = self.go(gateway_lists=[NAME])
        self.assertNotIn("deleted", calls)
        self.assertEqual(calls, [])

    def test_a_cr_without_the_openshell_labels_is_never_deleted(self):
        for doc in (cr(managed="someone"), cr(label="rw-cccccccccccc"), {"metadata": {"name": NAME}}):
            out, calls, buf, _ = self.go(cr_doc=doc)
            self.assertNotIn("deleted", calls)
            self.assertEqual(out.reason, "sandbox_create_failed")

    def test_a_cr_created_after_the_attempt_began_is_never_deleted(self):
        out, calls, buf, _ = self.go(cr_doc=cr(created="2999-01-01T00:00:00Z"))
        self.assertNotIn("deleted", calls)

    def test_one_shot_ra_names_never_touch_a_cr(self):
        out, calls, buf, _ = self.go(prefix="ra-")
        self.assertEqual(calls, [])
        self.assertEqual(out.reason, "sandbox_create_failed")


if __name__ == "__main__":
    unittest.main()
