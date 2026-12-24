"""One canonical login form: REST says `<slug>[bot]`, GraphQL may say `<slug>`; every comparison must agree (live bug: post_not_visible for a bot review)."""
import shutil
import tempfile
import unittest

import orch_fakes as F
from orchestrator.github import GitHub, bare_login
from orchestrator.run import run_review
from orchestrator.threads import load_module

BOT_REVIEW = [{"user": {"login": "automated-review[bot]", "type": "Bot"}, "commit_id": F.SHA, "state": "COMMENTED", "body": "using [jewzaam-reviews](x)"}]


class Tokens:
    def token(self, owner, repo, step="clone"):
        return "t" * 30

    def login(self, step="post"):
        return "automated-review[bot]"


class BareLogin(unittest.TestCase):
    def test_forms_agree(self):
        for form in ("automated-review[bot]", "automated-review", "Automated-Review[BOT]", " automated-review "):
            self.assertEqual(bare_login(form), "automated-review", form)
        self.assertEqual(bare_login(None), "")


class Visibility(unittest.TestCase):
    def review_at_head(self, configured, tokens=True):
        gh = GitHub("", F.make_http(reviews=BOT_REVIEW), tokens=Tokens() if tokens else None)
        return gh.review_at_head("o", "r", 7, F.SHA, "post", configured)

    def test_every_configured_form_sees_the_bots_review(self):
        for configured in ("", "automated-review[bot]", "automated-review", "Automated-Review"):
            self.assertEqual(self.review_at_head(configured), "COMMENTED", configured)

    def test_other_account_is_not_us(self):
        self.assertIsNone(self.review_at_head("someone-else"))
        self.assertIsNone(self.review_at_head("someone-else[bot]"))

    def test_run_review_post_visible_with_bare_reviewer_login(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, runner, poster = F.build(tmp, post=True)
        cfg.reviewer_login = "automated-review"  # the GraphQL form, as an operator may set ORCH_REVIEWER_LOGIN
        deps.github = GitHub("", F.make_http(reviews=BOT_REVIEW), tokens=Tokens())
        out = run_review(cfg, deps, F.URL, log)
        self.assertTrue(out.ok, buf.getvalue())
        self.assertTrue(out.posted)


class ThreadOwnership(unittest.TestCase):
    def fetch(self, me, author):
        mod = load_module()
        doc = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [{"id": "T1", "isResolved": False, "comments": {"nodes": [
            {"databaseId": 1, "author": {"login": author}, "body": "#### C0: x"},
            {"databaseId": 2, "author": {"login": "alice"}, "body": "no"},
            {"databaseId": 3, "author": {"login": author}, "body": "rebuttal"}]}}], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}
        mod.gh_json = lambda args: doc
        return mod.fetch("https://github.com/o/r/pull/7", me)

    def test_all_forms_own_the_thread_and_rebuttal(self):
        for me in ("automated-review[bot]", "automated-review", "Automated-Review[bot]"):
            for author in ("automated-review", "automated-review[bot]"):
                got = self.fetch(me, author)
                self.assertEqual(len(got), 1, (me, author))
                self.assertTrue(got[0]["rebutted"] and got[0]["author_replied"], (me, author))

    def test_other_author_not_ours(self):
        self.assertEqual(self.fetch("automated-review[bot]", "mallory"), [])


if __name__ == "__main__":
    unittest.main()
