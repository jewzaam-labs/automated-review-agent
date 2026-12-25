"""Ask ORCH_REVIEW_REQUESTED_LOGIN to review when a review starts (worklist fakes)."""
import dataclasses
import json
import unittest

from orchestrator.github import GitHub
from orchestrator.run import Outcome
from test_orch_watch import U, Base

READY = dict(posted=True, counts={})


class Gh:
    """FakeGH mixin: the two review-request calls, recorded."""

    @staticmethod
    def add(gh, reviewed="", fail="", raises=False):
        gh.requests, gh.review_reads = [], 0

        def reviewed_at(owner, repo, n, sha, login, step="post"):
            gh.review_reads += 1
            if raises:
                raise OSError("boom")
            return bool(reviewed)

        def request_review(owner, repo, n, login):
            gh.requests.append((n, login))
            return fail

        gh.reviewed_at, gh.request_review = reviewed_at, request_review


class RequestReview(Base):
    def run_one(self, outcome=None, login="jewzaam", post=True, author="agent", requested=(), **add):
        self.gh.set(1)
        self.gh.meta[1] = dataclasses.replace(self.gh.meta[1], author=author, requested=tuple(requested))
        Gh.add(self.gh, **add)
        self.outcomes[1] = outcome or Outcome(True, head_sha="s1", **READY)
        w = self.watcher([U % 1])
        w.cfg.review_request_login = login
        w.cfg.post = post
        w.tick()
        return w

    def count(self, w, result):
        return w.metrics.series["autoreview_review_requests_total"].get(("o/r", result), 0)

    def test_requested_at_start_whatever_the_outcome(self):
        for out in (Outcome(True, head_sha="s1", **READY), Outcome(True, head_sha="s1", posted=True, counts={"important": 1}),
                    Outcome(False, "run", "recipe_nonzero_exit", head_sha="s1")):
            with self.subTest(out.reason):
                w = self.run_one(out)
                self.assertEqual(self.gh.requests, [(1, "jewzaam")])
                self.assertEqual(self.gh.review_reads, 1)
                self.assertEqual(self.count(w, "requested"), 1)

    def test_requested_before_the_review_runs(self):
        seen, base = [], self.review

        def review(cfg, deps, url, log):
            seen.append((list(self.gh.requests), set(self.gh.meta[1].labels)))
            return base(cfg, deps, url, log)
        self.review = review
        self.run_one()
        self.assertEqual(self.gh.requests, [(1, "jewzaam")])
        self.assertEqual(seen, [([(1, "jewzaam")], {"automated-review/reviewing"})])

    def test_not_when_posting_is_off(self):
        self.run_one(post=False)
        self.assertEqual((self.gh.requests, self.gh.review_reads), ([], 0))

    def test_skips(self):
        for kw in ({"login": ""}, {"author": "JewZaam"}, {"requested": ("jewzaam",)}, {"reviewed": "APPROVED"},
                   {"reviewed": "CHANGES_REQUESTED"}, {"reviewed": "COMMENTED"}):
            with self.subTest(kw):
                w = self.run_one(**kw)
                self.assertEqual(self.gh.requests, [])
                self.assertEqual(self.count(w, "failed") + self.count(w, "requested"), 0)
                self.assertEqual(self.msgs("label not set"), [])
                self.assertEqual(self.msgs("finished")[-1]["ok"], True)  # the review ran regardless

    def test_failure_warns_and_the_review_still_runs(self):
        for kw in ({"fail": "POST x answered 422"}, {"raises": True}):
            with self.subTest(kw):
                w = self.run_one(**kw)
                self.assertEqual(self.count(w, "failed"), 1)
                self.assertEqual([m["step"] for m in self.msgs("review not requested")][-1], "review_request")
                self.assertEqual(self.msgs("label not set"), [])
                self.assertIn("automated-review/ready", self.gh.meta[1].labels)
                self.assertEqual(w.reviewed[list(w.reviewed)[0]], "s1")
                self.assertEqual(self.msgs("finished")[-1]["ok"], True)


class Rest(unittest.TestCase):
    def gh(self, status=201, reviews=b"[]", pull=b"{}"):
        self.sent = []

        def http(url, headers, method=None, data=None):
            self.sent.append((method or "GET", url.split("api.github.com")[1], data))
            return (status, b"{}") if method else (200, reviews if "/reviews" in url else pull)
        return GitHub("t", http)

    def test_request_body_and_failures(self):
        self.assertEqual(self.gh().request_review("o", "r", 7, "jewzaam"), "")
        self.assertEqual(self.sent, [("POST", "/repos/o/r/pulls/7/requested_reviewers", {"reviewers": ["jewzaam"]})])
        self.assertIn("422", self.gh(422).request_review("o", "r", 7, "x"))

    def test_reviewed_only_at_this_head_by_this_login_any_submitted_state(self):
        rows = [{"user": {"login": "JewZaam"}, "commit_id": "old", "state": "APPROVED"},
                {"user": {"login": "other"}, "commit_id": "s1", "state": "APPROVED"},
                {"user": {"login": "jewzaam"}, "commit_id": "s1", "state": "PENDING"}]
        self.assertFalse(self.gh(reviews=json.dumps(rows).encode()).reviewed_at("o", "r", 7, "s1", "jewzaam"))
        for state in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED"):
            r = rows + [{"user": {"login": "JewZaam"}, "commit_id": "s1", "state": state}]
            self.assertTrue(self.gh(reviews=json.dumps(r).encode()).reviewed_at("o", "r", 7, "s1", "jewzaam"), state)

    def test_pr_meta_reads_author_and_requested(self):
        pull = {"head": {"sha": "s", "repo": None}, "base": {"ref": "main"}, "state": "open", "user": {"login": "a"},
                "requested_reviewers": [{"login": "jewzaam"}], "labels": []}
        m = self.gh(pull=json.dumps(pull).encode()).pr_meta("o", "r", 7)
        self.assertEqual((m.author, m.requested), ("a", ("jewzaam",)))
