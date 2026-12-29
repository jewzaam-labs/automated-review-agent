"""A maintainer's `/autoreview` review at the PR's head is the permit for a PR by an author not in ORCH_AUTHOR_LOGINS; nothing is consumed."""
import dataclasses
import types

from orchestrator.logs import Log
from orchestrator.scan import Scanner
from orchestrator.worklist import Watcher
from orchestrator.run import Config, Outcome
from test_orch_watch import U, Base


def rev(sha, body="/autoreview", login="Maint", state="COMMENTED", kind="User"):
    return {"user": {"login": login, "type": kind}, "state": state, "body": body, "commit_id": sha}


class Permit(Base):
    def setUp(self):
        super().setUp()
        self.found = [U % 1]

    def watcher_for(self, authors=("agent",), explicit=(), permits=("maint",)):
        self.file.write_text("\n".join(explicit), encoding="utf-8")
        d = types.SimpleNamespace(authors=tuple(authors), permits=tuple(permits), updated={}, fallbacks=[], urls=lambda: (list(self.found), None, True))
        cfg = Config("t", self.tmp, "i", "p", "pol", post=True)
        deps = type("D", (), {"github": self.gh})()
        return Watcher(cfg, deps, Log(Scanner([]), self.buf), self.file, ("o",), 60, 2, 1.0, self.review, lambda: self.now[0], lambda fn: fn(), discovery=d)

    def put(self, author="human", sha="s1", kind="User"):
        self.gh.set(1, sha=sha)
        self.gh.meta[1] = dataclasses.replace(self.gh.meta[1], author=author, author_type=kind)

    def test_author_listed_is_reviewed_without_permit(self):
        self.put("Agent[bot]", kind="Bot")
        self.watcher_for(("app/agent",)).tick()
        self.assertEqual(self.calls, [1])

    def test_author_gate_matches_login_and_type(self):
        for term, author, kind, ok in [("app/agent", "agent[bot]", "Bot", True), ("app/agent", "agent", "User", False),
                                       ("app/agent", "agent[bot]", "User", False), ("agent", "agent[bot]", "Bot", False),
                                       ("agent", "agent", "Bot", False), ("agent", "Agent", "User", True)]:
            self.calls.clear()
            self.put(author, kind=kind)
            self.watcher_for((term,), permits=()).tick()
            self.assertEqual(self.calls, [1] if ok else [], (term, author, kind))

    def test_permit_matches_login_and_type(self):
        for term, login, kind, ok in [("app/bot1", "bot1[bot]", "Bot", True), ("app/bot1", "Bot1[BOT]", "Bot", True),
                                      ("app/bot1", "bot1", "User", False), ("app/bot1", "bot1[bot]", "User", False),
                                      ("jewzaam", "jewzaam", "Bot", False), ("jewzaam", "JewZaam", "User", True)]:
            self.calls.clear()
            self.put()
            self.gh.reviews = [rev("s1", login=login, kind=kind)]
            self.watcher_for(permits=(term,)).tick()
            self.assertEqual(self.calls, [1] if ok else [], (term, login, kind))

    def test_reviews_are_read_once_per_tick_for_an_outside_pr(self):
        self.put()
        self.gh.reviews = [rev("s1")]
        self.watcher_for().tick()
        self.assertEqual((self.calls, self.gh.review_reads), ([1], 1))

    def test_not_permitted_pr_is_not_read_again_until_updated_at_changes(self):
        self.put()
        w = self.watcher_for()
        w.discovery.updated = {(U % 1).lower(): "t1"}
        w.tick()
        self.assertEqual((self.reasons(), self.gh.review_reads), (["not opted in"], 1))
        w.tick()
        self.assertEqual((self.reasons(), self.gh.review_reads), (["not opted in"], 1))
        w.discovery.updated = {(U % 1).lower(): "t2"}
        w.tick()
        self.assertEqual(self.gh.review_reads, 2)

    def test_outside_pr_without_permit_is_not_reviewed(self):
        self.put()
        self.watcher_for().tick()
        self.assertEqual((self.calls, self.reasons()), ([], ["not opted in"]))

    def test_permit_review_at_head_is_reviewed(self):
        self.put()
        self.gh.reviews = [rev("s1", "looks fine\n  /AutoReview  \nthanks")]
        self.watcher_for().tick()
        self.assertEqual(self.calls, [1])

    def test_permit_at_old_head_does_not_cover_a_new_push(self):
        self.put()
        self.gh.reviews = [rev("s1")]
        w = self.watcher_for()
        w.tick()
        self.put(sha="s2")
        self.now[0] += 1000
        w.tick()
        self.assertEqual(self.calls, [1])
        self.assertIn("permit for another head", self.reasons())

    def test_permit_by_non_maintainer_is_ignored(self):
        self.put()
        self.gh.reviews = [rev("s1", login="stranger")]
        self.watcher_for().tick()
        self.assertEqual((self.calls, self.reasons()), ([], ["not opted in"]))

    def test_body_without_exact_line_is_ignored(self):
        self.put()
        for body in ("/autoreview please", "run /autoreview", "/autoreviews", "", None):
            self.gh.reviews = [rev("s1", body)]
            self.watcher_for().tick()
        self.assertEqual(self.calls, [])

    def test_same_head_retry_after_infra_failure_is_reviewed(self):
        self.put()
        self.gh.reviews = [rev("s1")]
        self.outcomes[1] = Outcome(False, step="create", reason="sandbox_create_failed", head_sha="s1")
        w = self.watcher_for()
        w.tick()
        self.now[0] += 61
        w.tick()
        self.assertEqual(self.calls, [1, 1])
        self.assertEqual(self.gh.reviews, [rev("s1")])  # nothing consumed

    def test_explicit_watch_url_is_not_gated(self):
        self.put()
        self.watcher_for(explicit=[U % 1]).tick()
        self.assertEqual(self.calls, [1])
