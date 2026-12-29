"""A clean review of a draft PR whose only agent label is agent/done marks it ready for review (worklist fakes)."""
import dataclasses
import json
import unittest

from orchestrator.github import GitHub
from orchestrator.run import Outcome
from test_orch_watch import U, Base

CLEAN = dict(posted=True, counts={})
D = "agent/done"


R = "automated-review/ready"


class MarkReady(Base):
    """Level-triggered: the labels read on a tick, for a head that has its review, decide."""

    def tick(self, labels=(D, R), draft=True, fail="", raises=False, reviewed=True, ticks=1):
        self.gh.set(1, draft=draft, labels=labels)
        self.gh.meta[1] = dataclasses.replace(self.gh.meta[1], node_id="PR_node")
        self.gh.reviewed.clear()
        self.buf.seek(0)
        self.buf.truncate()
        if reviewed:
            self.gh.reviewed.add((1, "s1"))
        self.marked = []

        def mark_ready(owner, node_id):
            self.marked.append((owner, node_id))
            if raises:
                raise OSError("boom")
            return fail
        self.gh.mark_ready = mark_ready
        w = self.watcher([U % 1])
        for _ in range(ticks):
            w.tick()
        return w

    def count(self, w, result):
        return w.metrics.series["autoreview_mark_ready_total"].get(("o/r", result), 0)

    def test_both_labels_on_a_draft_is_marked(self):
        w = self.tick()
        self.assertEqual(self.marked, [("o", "PR_node")])
        self.assertEqual(self.count(w, "marked"), 1)

    def test_a_review_made_by_this_process_leads_to_the_mark(self):
        self.gh.set(1, draft=True, labels=(D,))
        self.gh.meta[1] = dataclasses.replace(self.gh.meta[1], node_id="PR_node")
        self.marked = []
        self.gh.mark_ready = lambda owner, node_id: self.marked.append(node_id) or ""
        self.outcomes[1] = Outcome(True, head_sha="s1", **CLEAN)
        w = self.watcher([U % 1])
        w.tick()
        w.tick()
        self.assertEqual(self.marked, ["PR_node"])

    def test_not_called(self):
        for name, kw in (("only agent/done", {"labels": (D,), "reviewed": False}), ("only ready", {"labels": (R,)}),
                         ("findings", {"labels": (D, "automated-review/findings")}), ("error", {"labels": (D, "automated-review/error")}),
                         ("pending", {"labels": (D, "automated-review/pending")}), ("reviewing", {"labels": (D, "automated-review/reviewing")}),
                         ("not draft", {"draft": False}), ("two agent labels", {"labels": (D, "agent/question", R)}),
                         ("unknown agent label", {"labels": ("agent/bogus", R)}), ("no review at this head", {"reviewed": False}),
                         ("dismissed", {"labels": (D, R, "review-dismissed")})):
            with self.subTest(name):
                w = self.tick(**kw)
                self.assertEqual(self.marked, [])
                self.assertEqual(self.count(w, "marked") + self.count(w, "failed"), 0)

    def test_failure_warns_and_is_not_retried_every_tick(self):
        for kw in ({"fail": "POST /graphql answered 403"}, {"raises": True}):
            with self.subTest(kw):
                w = self.tick(ticks=3, **kw)
                self.assertEqual(len(self.marked), 1)  # the next tries wait retry_delay
                self.assertEqual(self.count(w, "failed"), 1)
                self.assertEqual([m["step"] for m in self.msgs("not marked ready")], ["mark_ready"])
                self.assertEqual(self.msgs("label not set"), [])
                self.assertIn(R, self.gh.meta[1].labels)
                self.now[0] += 61
                w.tick()
                self.assertEqual(len(self.marked), 2)


class Rest(unittest.TestCase):
    def gh(self, status=200, body=b'{"data":{}}'):
        self.sent = []

        def http(url, headers, method=None, data=None):
            self.sent.append((method, url.split("api.github.com")[1], data))
            return status, body
        return GitHub("t", http)

    def test_mutation_and_failures(self):
        self.assertEqual(self.gh().mark_ready("o", "PR_node"), "")
        method, path, data = self.sent[0]
        self.assertEqual((method, path, data["variables"]), ("POST", "/graphql", {"id": "PR_node"}))
        self.assertIn("markPullRequestReadyForReview(input:{pullRequestId:$id})", data["query"])
        self.assertIn("403", self.gh(403).mark_ready("o", "x"))
        self.assertNotEqual(self.gh(200, b'{"errors":[{"message":"no"}]}').mark_ready("o", "x"), "")

    def test_graphql_error_text_is_kept(self):
        fail = self.gh(200, b'{"data":null,"errors":[{"type":"FORBIDDEN","message":"Resource not  accessible\\nby integration"}]}').mark_ready("o", "x")
        self.assertTrue(fail.endswith(": Resource not accessible by integration"), fail)
        self.assertTrue(self.gh(403, b'{"message":"Forbidden","errors":[{"message":"other"}]}').mark_ready("o", "x").endswith(": Forbidden"))
        self.assertTrue(self.gh(200, b'{"errors":"x"}').mark_ready("o", "x").endswith("answered 200"))

    def test_accepted_permissions_header_is_added_when_present(self):
        from orchestrator.github import _body
        body = _body(b'{"errors":[{"message":"Resource not accessible by integration"}]}', {"X-Accepted-GitHub-Permissions": "pull_requests=write"})
        self.assertTrue(self.gh(200, body).mark_ready("o", "x").endswith("integration (X-Accepted-GitHub-Permissions: pull_requests=write)"))
        self.assertNotIn("X-Accepted", self.gh(200, _body(b'{"errors":[{"message":"m"}]}', {})).mark_ready("o", "x"))

    def test_pr_meta_reads_node_id(self):
        pull = {"head": {"sha": "s", "repo": None}, "base": {"ref": "main"}, "state": "open", "node_id": "PR_x", "labels": []}
        self.assertEqual(self.gh(body=json.dumps(pull).encode()).pr_meta("o", "r", 7).node_id, "PR_x")


if __name__ == "__main__":
    unittest.main()
