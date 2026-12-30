"""A maintainer's `/autoreview` review at the PR's head is the permit for a PR by an author not in ORCH_AUTHOR_LOGINS; nothing is consumed."""
import dataclasses
import unittest
import types

from orchestrator.github import comment_permit_state
from orchestrator.logs import Log
from orchestrator.scan import Scanner
from orchestrator.worklist import Watcher
from orchestrator.run import Config, Outcome
from test_orch_watch import U, Base


def rev(sha, body="/autoreview", login="Maint", state="COMMENTED", kind="User"):
    return {"user": {"login": login, "type": kind}, "state": state, "body": body, "commit_id": sha}


def com(body, login="Maint", kind="User"):
    return {"user": {"login": login, "type": kind}, "body": body}


HEAD = "abcdef0123456789abcdef0123456789abcdef01"


class CommentState(unittest.TestCase):
    def st(self, comments, sha=HEAD, logins=("maint",)):
        return comment_permit_state(comments, sha, logins)

    def test_prefix_of_head_permits(self):
        self.assertEqual(self.st([com(f"/autoreview {HEAD}")]), "head")
        self.assertEqual(self.st([com("ok" + chr(10) + "  /AutoReview  " + HEAD.upper() + "  " + chr(10) + "thanks")]), "head")

    def test_short_hex_is_rejected(self):
        for n in (7, 12, 20, 39):
            self.assertEqual(self.st([com("/autoreview " + HEAD[:n])]), "none", n)

    def test_other_sha_is_other_and_head_wins(self):
        self.assertEqual(self.st([com("/autoreview " + "1" * 40)]), "other")
        self.assertEqual(self.st([com("/autoreview " + "1" * 40), com("/autoreview " + HEAD)]), "head")

    def test_bare_and_malformed_are_ignored(self):
        for body in ("/autoreview", "/autoreview please", "/autoreview " + HEAD + " now", "run /autoreview " + HEAD, "/autoreview abcdef0x", "", None):
            self.assertEqual(self.st([com(body)]), "none", body)

    def test_over_40_hex_is_ignored(self):
        self.assertEqual(self.st([com("/autoreview " + HEAD + "0")]), "none")

    def test_non_permit_login_is_ignored(self):
        self.assertEqual(self.st([com("/autoreview " + HEAD, login="stranger")]), "none")

    def test_bot_vs_user_identity(self):
        c = com("/autoreview " + HEAD, login="helper[bot]", kind="Bot")
        self.assertEqual(self.st([c], logins=("app/helper",)), "head")
        self.assertEqual(self.st([c], logins=("helper",)), "none")
        self.assertEqual(self.st([com("/autoreview " + HEAD, login="helper", kind="User")], logins=("app/helper",)), "none")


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

    def test_comment_with_sha_permits_an_outside_pr(self):
        self.put(sha=HEAD)
        self.gh.comments = [com("/autoreview " + HEAD)]
        self.watcher_for().tick()
        self.assertEqual((self.calls, self.gh.comment_reads), ([1], 1))

    def test_comments_not_read_when_already_reviewed_at_head(self):
        self.put(sha=HEAD)
        self.gh.reviewed.add((1, HEAD))
        self.gh.comments = [com("/autoreview " + HEAD)]
        self.watcher_for().tick()
        self.assertEqual((self.calls, self.gh.comment_reads), ([], 0))

    def test_comments_are_read_by_the_prefetch_not_the_tick(self):
        self.put(sha=HEAD)
        self.gh.comments = [com("/autoreview " + HEAD)]
        seen, real = [], self.gh.permit_state
        self.gh.permit_state = lambda *a, **k: (seen.append(k.get("comments")), real(*a, **k))[1]
        self.watcher_for().tick()
        self.assertEqual((self.calls, seen), ([1], [self.gh.comments]))

    def test_bare_comment_permits_nothing(self):
        self.put(sha=HEAD)
        self.gh.comments = [com("/autoreview")]
        self.watcher_for().tick()
        self.assertEqual((self.calls, self.reasons()), ([], ["not opted in"]))

    def test_comment_for_old_head_does_not_cover_a_push(self):
        self.put(sha=HEAD)
        self.gh.comments = [com("/autoreview " + HEAD)]
        w = self.watcher_for()
        w.tick()
        self.put(sha="1" * 40)
        self.now[0] += 1000
        w.tick()
        self.assertEqual(self.calls, [1])
        self.assertIn("permit for another head", self.reasons())

    def test_comments_not_read_for_a_listed_author_or_a_review_permit(self):
        self.put("Agent[bot]", kind="Bot", sha=HEAD)
        self.watcher_for(("app/agent",)).tick()
        self.put(sha=HEAD)
        self.gh.reviews = [rev(HEAD)]
        self.now[0] += 1000
        self.watcher_for().tick()
        self.assertEqual(self.gh.comment_reads, 0)  # a listed author and a review permit at the head both skip the comment read

    def test_stable_skip_rereads_comments_when_updated_at_changes(self):
        self.put(sha=HEAD)
        w = self.watcher_for()
        w.discovery.updated = {(U % 1).lower(): "t1"}
        w.tick()
        w.tick()
        self.assertEqual((self.reasons(), self.gh.comment_reads), (["not opted in"], 1))
        self.gh.comments = [com("/autoreview " + HEAD)]
        w.discovery.updated = {(U % 1).lower(): "t2"}
        w.tick()
        self.assertEqual((self.calls, self.gh.comment_reads), ([1], 2))
