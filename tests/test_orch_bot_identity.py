"""App mode: the bot account's REST login (`automated-review[bot]`) differs from `<GET /app slug>[bot]` (`automated-review-bot[bot]`, live cluster).
Ownership there is the Bot account type plus the plugin marker, never the slug-derived string. PAT mode keeps login equality."""
import shutil
import tempfile
import unittest

import orch_fakes as F
from orchestrator.github import ANY_BOT, GitHub
from orchestrator.run import run_review
from orchestrator.threads import load_module

REAL = "automated-review[bot]"


def review(login=REAL, typ="Bot", body="using [jewzaam-reviews](x)"):
    return {"user": {"login": login, "type": typ}, "commit_id": F.SHA, "state": "COMMENTED", "body": body}


class Tokens:
    def token(self, owner, repo, step="clone"):
        return "t" * 30

    def login(self, step="post"):
        return "automated-review-bot[bot]"  # <slug>[bot] from GET /app: not the account's real login


def app_gh(reviews):
    return GitHub("", F.make_http(reviews=reviews), tokens=Tokens())


class Visibility(unittest.TestCase):
    def test_bot_review_seen_although_slug_login_differs(self):
        self.assertEqual(app_gh([review()]).review_at_head("o", "r", 7, F.SHA, "post", ""), "COMMENTED")

    def test_human_or_markerless_review_is_not_ours(self):
        self.assertIsNone(app_gh([review("alice", "User")]).review_at_head("o", "r", 7, F.SHA, "post", ""))
        self.assertIsNone(app_gh([review(body="no marker")]).review_at_head("o", "r", 7, F.SHA, "post", ""))

    def test_explicit_login_still_decides(self):
        self.assertIsNone(app_gh([review()]).review_at_head("o", "r", 7, F.SHA, "post", "someone-else"))

    def test_pat_mode_keeps_login_equality(self):
        gh = GitHub("", F.make_http(reviews=[review()]))  # GET /user -> "bot"
        self.assertIsNone(gh.review_at_head("o", "r", 7, F.SHA, "post", ""))

    def test_observed_login_replaces_slug_login_and_is_noted_once(self):
        gh = app_gh([review()])
        self.assertEqual(gh.me(), "automated-review-bot[bot]")
        gh.review_at_head("o", "r", 7, F.SHA, "post", "")
        self.assertEqual(gh.me(), REAL)  # what --on-behalf-of now gets
        self.assertEqual(gh.identity_note(), ("automated-review-bot[bot]", REAL))
        self.assertIsNone(gh.identity_note())

    def test_reviewer_is_any_bot_in_app_mode_only(self):
        self.assertEqual(app_gh([]).reviewer("clone"), ANY_BOT)
        self.assertEqual(GitHub("", F.make_http()).reviewer("clone"), "bot")

    def test_run_review_post_visible(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, runner, poster = F.build(tmp, post=True)
        deps.github = app_gh([review()])
        out = run_review(cfg, deps, F.URL, log)
        self.assertTrue(out.ok and out.posted, buf.getvalue())
        self.assertIn("app identity", buf.getvalue())


class Threads(unittest.TestCase):
    def fetch(self, me, author, typ):
        mod = load_module()
        doc = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [{"id": "T1", "isResolved": False, "comments": {"nodes": [
            {"databaseId": 1, "author": {"login": author, "__typename": typ}, "body": "#### C0: x"},
            {"databaseId": 2, "author": {"login": "alice", "__typename": "User"}, "body": "no"},
            {"databaseId": 3, "author": {"login": author, "__typename": typ}, "body": "rebuttal"}]}}],
            "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}
        mod.gh_json = lambda args: doc
        return mod.fetch("https://github.com/o/r/pull/7", me)

    def test_bot_thread_and_rebuttal_owned_in_app_mode(self):
        got = self.fetch(ANY_BOT, "automated-review", "Bot")
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["rebutted"] and got[0]["author_replied"])

    def test_human_thread_not_ours_in_app_mode(self):
        self.assertEqual(self.fetch(ANY_BOT, "mallory", "User"), [])

    def test_slug_login_does_not_own_a_differently_named_bot(self):
        self.assertEqual(self.fetch("automated-review-bot[bot]", "automated-review", "Bot"), [])  # PAT-style equality is unchanged


if __name__ == "__main__":
    unittest.main()
