"""State labels (automated-review/<state>, exactly one per PR): the transitions, a refused write never fails a review, error survives a restart."""
import json
import unittest

import test_orch_watch as W
from orchestrator.github import GitHub
from orchestrator.run import Outcome

P = "automated-review/"


def state(gh, n=1):
    return sorted(x for x in gh.meta[n].labels if x.startswith(P))


class Transitions(W.Base):
    def setUp(self):
        super().setUp()
        self.gh.set(1, labels=[P + "pending", "bug"])
        self.w = self.watcher([W.U % 1])

    def test_success_without_findings_is_ready(self):
        self.outcomes[1] = Outcome(True, head_sha="s1", posted=True, counts={"suggestion": 3})
        self.w.tick()
        self.assertEqual([s for _, s in self.gh.writes], ["reviewing", "ready"])
        self.assertEqual(state(self.gh), [P + "ready"])
        self.assertIn("bug", self.gh.meta[1].labels)  # foreign labels untouched
        changes = [(r["from"], r["to"]) for r in self.msgs("label state")]
        self.assertEqual(changes, [("pending", "reviewing"), ("reviewing", "ready")])

    def test_success_with_critical_or_important_is_findings(self):
        for counts in ({"critical": 1}, {"important": 2, "suggestion": 1}):
            self.gh.set(1, labels=[], sha=self.gh.meta[1].head_sha + "x")
            self.outcomes[1] = Outcome(True, head_sha=self.gh.meta[1].head_sha, posted=True, counts=counts)
            self.w.tick()
            self.assertEqual(state(self.gh), [P + "findings"], counts)

    def test_suggestions_only_is_ready(self):
        self.outcomes[1] = Outcome(True, head_sha="s1", posted=True, counts={"suggestion": 1, "needs-review": 1})
        self.w.tick()
        self.assertEqual(state(self.gh), [P + "ready"])

    def test_deterministic_failure_is_error(self):
        self.outcomes[1] = Outcome(False, step="run", reason="deadline_exceeded", head_sha="s1")
        self.w.tick()
        self.assertEqual(state(self.gh), [P + "error"])

    def test_infra_failure_is_pending_never_error(self):
        for reason in ("sandbox_create_failed", "upload_failed", "gateway_unreachable", "github_api_error"):
            self.outcomes[1] = Outcome(False, step="create", reason=reason, head_sha="s1")
            self.now[0] += 3600
            self.w.tick()
            self.assertEqual(state(self.gh), [P + "pending"], reason)

    def test_clone_failed_pending_while_retrying_then_error(self):
        self.outcomes[1] = Outcome(False, step="clone", reason="clone_failed", head_sha="s1")
        seen = []
        for _ in range(3):
            self.now[0] += 3600
            self.w.tick()
            seen.append(state(self.gh))
        self.assertEqual(seen, [[P + "pending"], [P + "pending"], [P + "error"]])

    def test_crash_is_not_left_reviewing(self):
        def boom(*a):
            raise RuntimeError("x")
        self.w.review = boom
        self.w.tick()
        self.assertEqual(state(self.gh), [P + "pending"])

    def test_shutdown_abandons_inflight_to_pending(self):
        self.gh.set(1, labels=[P + "reviewing"])
        self.w.labels["o/r#1"] = self.gh.meta[1].labels
        self.w.inflight["o/r#1"] = None
        ticks = iter(range(0, 1000, 10))
        self.w.clock = lambda: next(ticks)  # the grace period passes without sleeping
        self.w.stop.set()
        self.w.run_forever()
        self.assertEqual(state(self.gh), [P + "pending"])

    def test_stale_reviewing_is_just_reviewed_again(self):
        self.gh.set(1, labels=[P + "reviewing"])
        self.outcomes[1] = Outcome(True, head_sha="s1", posted=True)
        self.w.tick()
        self.assertEqual(self.calls, [1])
        self.assertEqual([s for _, s in self.gh.writes], ["ready"])  # already reviewing: no write at the start


class ErrorIsPersisted(W.Base):
    def fail(self):
        self.outcomes[1] = Outcome(False, step="run", reason="recipe_nonzero_exit", head_sha="s1")

    def setUp(self):
        super().setUp()
        self.gh.set(1)
        self.fail()
        self.w = self.watcher([W.U % 1])
        self.w.tick()
        self.assertEqual(state(self.gh), [P + "error"])

    def test_error_label_skips_across_a_restart(self):
        w2 = self.watcher([W.U % 1])  # a new process: no in-memory failed
        self.calls.clear()
        w2.tick()
        self.assertEqual(self.calls, [])
        self.assertIn("error label", self.reasons())

    def test_removing_the_label_retries_this_head(self):
        self.gh.set(1, labels=[])
        self.outcomes[1] = Outcome(True, head_sha="s1", posted=True)
        self.calls.clear()
        self.w.tick()
        self.assertEqual(self.calls, [1])
        self.assertEqual(state(self.gh), [P + "ready"])

    def test_new_head_is_reviewed_despite_the_label(self):
        self.gh.set(1, sha="s2", labels=[P + "error"])
        self.calls.clear()
        self.w.tick()
        self.assertEqual(self.calls, [1])

    def test_failed_memory_still_applies_when_the_label_could_not_be_set(self):
        self.gh.set(1)
        w2 = self.watcher([W.U % 1])
        self.gh.label_fail = True
        w2.tick()  # fails at the label write
        self.calls.clear()
        self.gh.set(1)  # label absent
        w2.tick()
        self.assertEqual(self.calls, [])
        self.assertIn("failed at this head", self.reasons())


class Refused(W.Base):
    def test_label_failure_does_not_change_the_outcome(self):
        self.gh.set(1)
        self.gh.label_fail = True
        self.outcomes[1] = Outcome(True, head_sha="s1", posted=True)
        w = self.watcher([W.U % 1])
        w.tick()
        self.assertEqual(self.calls, [1])
        self.assertEqual(w.reviewed["o/r#1"], "s1")
        warns = [json.loads(ln) for ln in self.buf.getvalue().splitlines() if "label_set" in ln]
        self.assertTrue(warns and all(r["step"] == "label_set" for r in warns))
        self.assertEqual(self.msgs("finished")[0]["ok"], True)

    def test_set_state_raising_is_contained(self):
        self.gh.set(1)
        self.gh.set_state = lambda *a, **k: 1 / 0
        w = self.watcher([W.U % 1])
        w.tick()
        self.assertEqual(self.calls, [1])

    def test_dry_run_touches_no_labels(self):
        self.gh.set(1)
        w = self.watcher([W.U % 1])
        w.cfg.post = False
        w.tick()
        self.assertEqual(self.gh.writes, [])


class RestApi(unittest.TestCase):
    """GitHub.set_state against a fake transport."""

    def gh(self, answers=None):
        self.sent = []

        def http(url, headers, method=None, data=None):
            self.sent.append((method, url.split("api.github.com")[1], data))
            return (answers or {}).get(method, (200, b"[]"))
        return GitHub("t", http)

    def test_adds_target_then_removes_other_state_labels_only(self):
        have, fail = self.gh().set_state("o", "r", 7, "ready", (P + "reviewing", "bug", "automated-review"))
        self.assertEqual(fail, "")
        self.assertEqual(self.sent, [("POST", "/repos/o/r/issues/7/labels", {"labels": [P + "ready"]}),
                                     ("DELETE", "/repos/o/r/issues/7/labels/automated-review%2Freviewing", None)])
        self.assertEqual(sorted(have), ["automated-review", P + "ready", "bug"])

    def test_skipped_label_is_kept(self):
        have, fail = self.gh().set_state("o", "r", 7, "reviewing", (P + "skipped", P + "ready"))
        self.assertEqual(fail, "")
        self.assertEqual([m for m, *_ in self.sent if m == "DELETE"], ["DELETE"])  # only `ready` goes
        self.assertIn(P + "skipped", have)

    def test_already_in_state_makes_no_call(self):
        self.gh().set_state("o", "r", 7, "ready", (P + "ready",))
        self.assertEqual(self.sent, [])

    def test_404_on_delete_is_fine_and_403_is_reported(self):
        _, fail = self.gh({"DELETE": (404, b"{}")}).set_state("o", "r", 7, "error", (P + "reviewing",))
        self.assertEqual(fail, "")
        have, fail = self.gh({"POST": (403, b'{"message": "Resource not accessible"}')}).set_state("o", "r", 7, "error", (P + "reviewing",))
        self.assertIn("403", fail)
        self.assertEqual(have, (P + "reviewing",))

    def test_network_error_is_a_failure_not_an_exception(self):
        def http(*a):
            raise OSError("down")
        _, fail = GitHub("t", http).set_state("o", "r", 7, "ready")
        self.assertIn("answered 0", fail)


class Recolor(unittest.TestCase):
    """A label GitHub created implicitly (grey) gets its spec colour once; anything else is left alone."""

    def gh(self, color="ededed", desc=None, patch=(200, b"{}")):
        self.sent, self.warns = [], []

        def http(url, headers, method=None, data=None):
            self.sent.append((method, url.split("api.github.com")[1], data))
            if method == "PATCH":
                return patch
            return 200, json.dumps([{"name": "bug", "color": "ff0000"}, {"name": P + "ready", "color": color, "description": desc}]).encode()
        g = GitHub("t", http)
        g.on_warn = self.warns.append
        return g

    def test_default_grey_is_patched_once_with_spec_colour_and_description(self):
        g = self.gh()
        g.set_state("o", "r", 7, "ready")
        self.assertEqual(self.sent[1], ("PATCH", "/repos/o/r/labels/automated-review%2Fready", {"color": "0e8a16", "description": "automated review state"}))
        g.set_state("o", "r", 8, "ready")
        self.assertEqual([m for m, _, _ in self.sent], ["POST", "PATCH", "POST"])  # no second PATCH in this repo

    def test_other_colour_makes_no_request_and_existing_description_is_kept(self):
        self.gh(color="0E8A16").set_state("o", "r", 7, "ready")
        self.assertEqual([m for m, _, _ in self.sent], ["POST"])
        self.gh(color="EDEDED", desc="mine").set_state("o", "r", 7, "ready")
        self.assertEqual(self.sent[1][2], {"color": "0e8a16"})

    def test_patch_failure_warns_and_the_write_still_succeeds_without_retry(self):
        g = self.gh(patch=(403, b'{"message": "Resource not accessible"}'))
        have, fail = g.set_state("o", "r", 7, "ready")
        self.assertEqual(fail, "")
        self.assertIn(P + "ready", have)
        self.assertEqual(len(self.warns), 1)
        g.set_state("o", "r", 8, "ready")
        self.assertEqual([m for m, _, _ in self.sent].count("PATCH"), 1)
        self.assertEqual(len(self.warns), 1)


if __name__ == "__main__":
    unittest.main()
