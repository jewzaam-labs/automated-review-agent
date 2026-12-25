"""Ask ORCH_REVIEW_REQUESTED_LOGIN to review when a posted review ends `ready` (worklist fakes)."""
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
    def add(gh, approved=False, fail="", raises=False):
        gh.requests, gh.approval_reads, gh.approved = [], 0, approved

        def approved_at(owner, repo, n, sha, login, step="post"):
            gh.approval_reads += 1
            if raises:
                raise OSError("boom")
            return gh.approved

        def request_review(owner, repo, n, login):
            gh.requests.append((n, login))
            return fail

        gh.approved_at, gh.request_review = approved_at, request_review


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

    def test_requested_on_ready(self):
        w = self.run_one()
        self.assertEqual(self.gh.requests, [(1, "jewzaam")])
        self.assertEqual(self.gh.approval_reads, 1)
        self.assertEqual(self.count(w, "requested"), 1)
        self.assertIn("automated-review/ready", self.gh.meta[1].labels)

    def test_not_on_findings_error_or_dry_run(self):
        self.run_one(Outcome(True, head_sha="s1", posted=True, counts={"important": 1}))
        self.assertEqual((self.gh.requests, self.gh.approval_reads), ([], 0))
        self.run_one(Outcome(False, "run", "recipe_nonzero_exit", head_sha="s1"))
        self.assertEqual((self.gh.requests, self.gh.approval_reads), ([], 0))
        self.run_one(Outcome(True, head_sha="s1", posted=False))
        self.assertEqual((self.gh.requests, self.gh.approval_reads), ([], 0))
        self.run_one(post=False)
        self.assertEqual((self.gh.requests, self.gh.approval_reads), ([], 0))

    def test_skips(self):
        for kw in ({"login": ""}, {"author": "JewZaam"}, {"requested": ("jewzaam",)}, {"approved": True}):
            with self.subTest(kw):
                w = self.run_one(**kw)
                self.assertEqual(self.gh.requests, [])
                self.assertEqual(self.count(w, "failed") + self.count(w, "requested"), 0)
                self.assertEqual(self.msgs("label not set"), [])
        self.assertEqual(self.gh.approval_reads, 1)  # only the approval rule reads; the others decide from the PR read

    def test_failure_warns_and_changes_nothing(self):
        for kw in ({"fail": "POST x answered 422"}, {"raises": True}):
            with self.subTest(kw):
                w = self.run_one(**kw)
                self.assertEqual(self.count(w, "failed"), 1)
                self.assertEqual([m["step"] for m in self.msgs("review not requested")][-1], "review_request")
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

    def test_approved_only_at_this_head_by_this_login(self):
        rows = [{"user": {"login": "JewZaam"}, "commit_id": "old", "state": "APPROVED"},
                {"user": {"login": "other"}, "commit_id": "s1", "state": "APPROVED"},
                {"user": {"login": "jewzaam"}, "commit_id": "s1", "state": "COMMENTED"}]
        self.assertFalse(self.gh(reviews=json.dumps(rows).encode()).approved_at("o", "r", 7, "s1", "jewzaam"))
        rows.append({"user": {"login": "JewZaam"}, "commit_id": "s1", "state": "APPROVED"})
        self.assertTrue(self.gh(reviews=json.dumps(rows).encode()).approved_at("o", "r", 7, "s1", "jewzaam"))

    def test_pr_meta_reads_author_and_requested(self):
        pull = {"head": {"sha": "s", "repo": None}, "base": {"ref": "main"}, "state": "open", "user": {"login": "a"},
                "requested_reviewers": [{"login": "jewzaam"}], "labels": []}
        m = self.gh(pull=json.dumps(pull).encode()).pr_meta("o", "r", 7)
        self.assertEqual((m.author, m.requested), ("a", ("jewzaam",)))
