"""App mode: the bot account's REST login (`automated-review[bot]`) differs from `<GET /app slug>[bot]` (`automated-review-bot[bot]`, live cluster).
The identity is an explicit AppIdentity object: slug login until verified, an explicit ORCH_REVIEWER_LOGIN exactly, or the author of the review that
carries OUR run tag. A foreign Bot's marker review is never ours. PAT mode keeps login equality."""
import json
import shutil
import tempfile
import unittest

import orch_fakes as F
from orchestrator.github import AppIdentity, GitHub
from orchestrator.post import Poster
from orchestrator.run import run_review
from orchestrator.threads import load_module

REAL = "automated-review[bot]"
SLUG = "automated-review-bot[bot]"
RUN = "20261224T000000-abc123"
TAG = f"(run {RUN})"


def review(login=REAL, typ="Bot", body="using [jewzaam-reviews](x)", state="COMMENTED"):
    return {"user": {"login": login, "type": typ}, "commit_id": F.SHA, "state": state, "body": body}


class Tokens:
    def token(self, owner, repo, step="clone"):
        return "t" * 30

    def login(self, step="post"):
        return SLUG  # <slug>[bot] from GET /app: not the account's real login


def app_gh(reviews, explicit=""):
    ident = AppIdentity(Tokens().login, explicit)
    return GitHub("", F.make_http(reviews=reviews), tokens=Tokens(), identity=ident), ident


class Visibility(unittest.TestCase):
    def test_foreign_bot_marker_review_is_not_ours_and_sets_no_identity(self):
        gh, ident = app_gh([review("evil[bot]")])
        self.assertIsNone(gh.review_at_head("o", "r", 7, F.SHA, "post", ""))
        self.assertEqual((gh.me(), ident.login()), (SLUG, SLUG))

    def test_slug_login_review_is_ours(self):
        gh, _ = app_gh([review(SLUG)])
        self.assertEqual(gh.review_at_head("o", "r", 7, F.SHA, "post", ""), "COMMENTED")

    def test_explicit_login_is_used_exactly(self):
        gh, ident = app_gh([review(), review("evil[bot]")], explicit=REAL)
        self.assertEqual(ident.login(), REAL)
        self.assertEqual(gh.me(), REAL)
        self.assertEqual(gh.review_at_head("o", "r", 7, F.SHA, "post", ""), "COMMENTED")
        gh2, _ = app_gh([review("evil[bot]")], explicit=REAL)
        self.assertIsNone(gh2.review_at_head("o", "r", 7, F.SHA, "post", ""))
        self.assertFalse(ident.learn("evil[bot]", "x"))  # an explicit login is never replaced
        self.assertEqual(ident.login(), REAL)

    def test_pat_mode_keeps_login_equality(self):
        gh = GitHub("", F.make_http(reviews=[review()]))  # GET /user -> "bot"
        self.assertIsNone(gh.review_at_head("o", "r", 7, F.SHA, "post", ""))

    def test_reviewer_is_the_identity_login(self):
        gh, _ = app_gh([])
        self.assertEqual(gh.reviewer("clone"), SLUG)
        self.assertEqual(GitHub("", F.make_http()).reviewer("clone"), "bot")


class Learning(unittest.TestCase):
    def test_review_by_run_matches_only_our_run_tag(self):
        rows = [review("evil[bot]", body="using [jewzaam-reviews](x)"),  # foreign: marker, no tag
                review("alice", "User", body=f"x jewzaam-reviews {TAG}"),  # a person echoing the tag
                review(REAL, body=f"Automated ... [jewzaam-reviews](x) {TAG}")]
        gh, ident = app_gh(rows)
        self.assertEqual(gh.review_by_run("o", "r", 7, F.SHA, TAG), ("COMMENTED", REAL))
        self.assertEqual(ident.login(), SLUG)  # reading learns nothing: the caller decides

    def test_review_by_run_none_without_tag(self):
        gh, _ = app_gh([review("evil[bot]")])
        self.assertIsNone(gh.review_by_run("o", "r", 7, F.SHA, TAG))

    def test_learn_once_and_order_independent(self):
        gh, ident = app_gh([])
        poster = Poster(None, None, "/x", on_behalf_of=ident.login)
        before = (gh.me(), poster.on_behalf_of())
        self.assertEqual(before, (SLUG, SLUG))
        self.assertTrue(ident.learn(REAL, "run tag"))
        self.assertFalse(ident.learn("evil[bot]", "later"))  # the first verified login stays
        self.assertEqual((poster.on_behalf_of(), gh.me()), (REAL, REAL))  # either call order, same answer
        self.assertEqual(ident.login(), REAL)

    def run_post(self, reviews):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        files = dict(F.GOOD_FILES, **{"Findings-review-pr-7.json": json.dumps({"run_id": RUN, "findings": [{"id": "C0", "title": "t", "severity": "critical"}]})})
        cfg, deps, log, buf, runner, poster = F.build(tmp, post=True, runner=F.FakeRunner(files=files))
        gh, ident = app_gh(reviews)
        deps.github = gh
        return run_review(cfg, deps, F.URL, log), ident, buf

    def test_run_review_learns_from_run_tag_review(self):
        out, ident, buf = self.run_post([review("evil[bot]"), review(REAL, body=f"[jewzaam-reviews](x) {TAG}")])
        self.assertTrue(out.ok and out.posted, buf.getvalue())
        self.assertEqual(ident.login(), REAL)
        self.assertIn("app identity", buf.getvalue())

    def test_run_review_foreign_bot_alone_is_post_not_visible(self):
        out, ident, buf = self.run_post([review("evil[bot]")])
        self.assertEqual((out.ok, out.reason), (False, "post_not_visible"))
        self.assertEqual(ident.login(), SLUG)


class Threads(unittest.TestCase):
    def fetch(self, me, author):
        mod = load_module()
        doc = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [{"id": "T1", "isResolved": False, "comments": {"nodes": [
            {"databaseId": 1, "author": {"login": author}, "body": "#### C0: x"},
            {"databaseId": 2, "author": {"login": "alice"}, "body": "no"},
            {"databaseId": 3, "author": {"login": author}, "body": "rebuttal"}]}}],
            "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}
        mod.gh_json = lambda args: doc
        return mod.fetch("https://github.com/o/r/pull/7", me)

    def test_learned_login_owns_thread_and_rebuttal(self):
        got = self.fetch(REAL, "automated-review")
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["rebutted"] and got[0]["author_replied"])

    def test_foreign_bot_thread_not_ours(self):
        self.assertEqual(self.fetch(REAL, "evil"), [])
        self.assertEqual(self.fetch(SLUG, "evil"), [])

    def test_unverified_slug_login_does_not_own_the_real_account(self):
        self.assertEqual(self.fetch(SLUG, "automated-review"), [])


if __name__ == "__main__":
    unittest.main()
