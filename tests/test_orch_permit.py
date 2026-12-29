"""The `automated-review` label is a one-head permit: consumed at review start; a cached candidate without author or label is not reviewed."""
import dataclasses
import types

from orchestrator.logs import Log
from orchestrator.scan import Scanner
from orchestrator.worklist import Watcher
from orchestrator.run import Config, Outcome
from test_orch_watch import U, Base

L = "automated-review"


class Permit(Base):
    def setUp(self):
        super().setUp()
        self.found = [U % 1]

    def watcher_for(self, authors=("agent",), explicit=()):
        self.file.write_text("\n".join(explicit), encoding="utf-8")
        d = types.SimpleNamespace(authors=tuple(authors), updated={}, fallbacks=[], urls=lambda: (list(self.found), None, True))
        cfg = Config("t", self.tmp, "i", "p", "pol", post=True)
        deps = type("D", (), {"github": self.gh})()
        return Watcher(cfg, deps, Log(Scanner([]), self.buf), self.file, ("o",), 60, 2, 1.0, self.review, lambda: self.now[0], lambda fn: fn(), discovery=d)

    def put(self, author, labels=(), sha="s1"):
        self.gh.set(1, sha=sha, labels=labels)
        self.gh.meta[1] = dataclasses.replace(self.gh.meta[1], author=author)

    def test_label_removed_at_review_start(self):
        self.put("human", (L,))
        self.watcher_for().tick()
        self.assertEqual(self.calls, [1])
        self.assertEqual(self.gh.removed, [(1, L)])

    def test_author_listed_without_label_is_reviewed_and_nothing_removed(self):
        self.put("Agent[bot]")
        self.watcher_for(("app/agent",)).tick()
        self.assertEqual((self.calls, self.gh.removed), ([1], []))

    def test_consumed_label_blocks_new_head_until_relabelled(self):
        self.put("human", (L,))
        w = self.watcher_for()
        w.tick()
        self.assertEqual(self.calls, [1])
        self.put("human", (), sha="s2")  # new head, label gone, still in the cached candidate list
        w.tick()
        self.assertEqual(self.calls, [1])
        self.assertIn("not opted in", self.reasons())
        self.assertEqual(self.gh.writes, [(1, "reviewing")])  # no label change for the skipped head
        self.put("human", (L,), sha="s2")
        self.now[0] += 1000
        w.tick()
        self.assertEqual(self.calls, [1, 1])
        self.assertEqual(self.gh.removed, [(1, L), (1, L)])

    def test_removal_failure_warns_and_review_proceeds(self):
        self.put("human", (L,))
        self.gh.remove_fail = "DELETE answered 403"
        w = self.watcher_for()
        w.tick()
        self.assertEqual(self.calls, [1])
        self.assertEqual(len(self.msgs("label not removed")), 1)

    def test_explicit_watch_url_is_not_gated(self):
        self.put("human")
        self.watcher_for(explicit=[U % 1]).tick()
        self.assertEqual(self.calls, [1])

    def count(self, w, result):
        return w.metrics.series["autoreview_permit_consumed_total"].get(("o/r", result), 0)

    def test_failed_removal_does_not_permit_a_new_head(self):
        self.put("human", (L,))
        self.gh.remove_fail = "DELETE answered 403"
        w = self.watcher_for()
        w.tick()
        self.assertEqual((self.calls, self.count(w, "failed"), self.count(w, "consumed")), ([1], 1, 0))
        self.put("human", (L,), sha="s2")  # the label is still there: it must not permit this head
        self.now[0] += 1000
        w.tick()
        self.assertEqual(self.calls, [1])
        self.assertIn("permit not consumed", self.reasons())

    def test_failed_removal_then_label_removed_and_readded_permits_new_head(self):
        self.put("human", (L,))
        self.gh.remove_fail = "DELETE answered 403"
        w = self.watcher_for()
        w.tick()
        self.put("human", (), sha="s2")  # the maintainer removed it
        self.now[0] += 1000
        w.tick()
        self.assertEqual(self.calls, [1])
        self.gh.remove_fail = ""
        self.put("human", (L,), sha="s2")  # and added it again
        self.now[0] += 1000
        w.tick()
        self.assertEqual(self.calls, [1, 1])
        self.assertEqual((self.count(w, "failed"), self.count(w, "consumed")), (1, 1))

    def test_failed_removal_does_not_block_a_listed_author(self):
        self.put("agent", (L,))
        self.gh.remove_fail = "DELETE answered 403"
        w = self.watcher_for()
        w.tick()
        self.put("agent", (L,), sha="s2")  # the author rule does not depend on the label
        self.now[0] += 1000
        w.tick()
        self.assertEqual(self.calls, [1, 1])

    def test_consumed_permit_covers_same_head_retry(self):
        self.put("human", (L,))
        self.outcomes[1] = Outcome(False, step="create", reason="sandbox_create_failed", head_sha="s1")
        w = self.watcher_for()
        w.tick()
        self.assertEqual((self.calls, self.count(w, "consumed")), ([1], 1))
        self.put("human", (), sha="s1")  # label consumed, same head
        self.now[0] += 61
        w.tick()
        self.assertEqual(self.calls, [1, 1])
        self.assertEqual(self.gh.removed, [(1, L)])
        self.put("human", (), sha="s2")  # new head: needs the label again
        self.now[0] += 1000
        w.tick()
        self.assertEqual(self.calls, [1, 1])
