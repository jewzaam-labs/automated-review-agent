"""Parity with the laptop flow around earlier findings: open threads go to the recipe, matched findings are not posted again, at most one rebuttal."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import orch_fakes as F
from orchestrator.run import run_review

BODY = "#### C0: the old finding"


def thread(tid="T1", cid=55, author="bot", replies=(("alice", "we disagree"),), resolved=False, body=BODY):
    nodes = [{"databaseId": cid, "author": {"login": author}, "body": body}] + [
        {"databaseId": cid + 1 + i, "author": {"login": a}, "body": b} for i, (a, b) in enumerate(replies)]
    return {"id": tid, "isResolved": resolved, "comments": {"nodes": nodes}}


def findings_doc(*hashes):
    return json.dumps({"findings": [{"id": f"C{i}", "title": "t", "severity": "critical", "content_hash": h} for i, h in enumerate(hashes)]})


def files_with(match=None, hashes=("h1", "h2")):
    files = {"Findings-review-pr-7.json": findings_doc(*hashes), "Findings-review-pr-7.md": "#### C0: t\nbody\n", "03-apply.json": '{"verify": "PASS"}'}
    if match is not None:
        files["match.json"] = json.dumps(match)
    return files


class Parity(unittest.TestCase):
    def go(self, post=True, **kw):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        http = F.make_http(reviews=F.GOOD_REVIEW) if post else None
        cfg, deps, log, buf, runner, poster = F.build(tmp, post=post, runner=kw.pop("runner"), http=http)
        out = run_review(cfg, deps, F.URL, log)
        return out, buf, runner, poster, Path(tmp)

    def match(self, **m):
        return {"matches": [{"content_hash": "h1", "thread_id": "T1", "action": "silent", **m}]}

    def test_prior_threads_uploaded_and_passed_to_the_recipe(self):
        runner = F.FakeRunner(files=files_with(self.match()), threads=[thread(), thread("T2", 70, author="someone-else"), thread("T3", 80, resolved=True)])
        out, buf, runner, poster, tmp = self.go(runner=runner)
        self.assertTrue(out.ok, buf.getvalue())
        uploads = [c for c in runner.calls if c[:3] == ["openshell", "sandbox", "upload"]]
        self.assertEqual([Path(c[-2]).name for c in uploads], ["r", "prior-in"])
        start = next(c for c in runner.calls if any("setsid" in x for x in c))
        self.assertEqual(start[-1], "/sandbox/source/prior-in/prior.json")
        prior = json.loads(next(tmp.glob("*/prior.json")).read_text())
        self.assertEqual([t["thread_id"] for t in prior], ["T1"])  # only this account's open finding threads
        self.assertTrue(prior[0]["author_replied"] and not prior[0]["rebutted"])

    def test_no_threads_no_prior_argument_and_no_filter(self):
        out, buf, runner, poster, _ = self.go(runner=F.FakeRunner())
        self.assertTrue(out.ok)
        start = next(c for c in runner.calls if any("setsid" in x for x in c))
        self.assertEqual(start[-1], "")
        self.assertEqual(len([c for c in runner.calls if c[:3] == ["openshell", "sandbox", "upload"]]), 1)

    def test_matched_finding_is_not_posted_again(self):
        runner = F.FakeRunner(files=files_with(self.match()), threads=[thread()])
        out, buf, runner, poster, _ = self.go(runner=runner)
        self.assertTrue(out.ok, buf.getvalue())
        self.assertEqual([f["content_hash"] for f in poster.findings_seen[0]["findings"]], ["h2"])
        self.assertEqual(runner.replies, [])

    def test_rebuttal_after_author_reply_is_sanitized_and_posted_once(self):
        m = self.match(action="rebut", rebuttal="No: see [x](https://evil.example/a) and @bob at src/a.py:3")
        runner = F.FakeRunner(files=files_with(m), threads=[thread()])
        out, buf, runner, poster, _ = self.go(runner=runner)
        self.assertTrue(out.ok and out.posted and out.replied == 1, buf.getvalue())
        self.assertEqual([c for c, _ in runner.replies], ["55"])
        body = runner.replies[0][1]
        self.assertNotIn("evil.example", body)
        self.assertNotIn("@bob", body)
        self.assertIn("src/a.py:3", body)

    def test_no_rebuttal_without_author_reply_or_after_ours(self):
        for replies in ((), (("alice", "no"), ("bot", "already answered"))):
            runner = F.FakeRunner(files=files_with(self.match(action="rebut", rebuttal="x")), threads=[thread(replies=replies)])
            out, buf, runner, poster, _ = self.go(runner=runner)
            self.assertTrue(out.ok, buf.getvalue())
            self.assertEqual(runner.replies, [])
            self.assertEqual([f["content_hash"] for f in poster.findings_seen[0]["findings"]], ["h2"])  # still not posted again

    def test_dry_run_posts_no_rebuttal(self):
        runner = F.FakeRunner(files=files_with(self.match(action="rebut", rebuttal="x")), threads=[thread()])
        out, buf, runner, poster, tmp = self.go(post=False, runner=runner)
        self.assertTrue(out.ok and not out.posted)
        self.assertEqual(runner.replies, [])
        self.assertEqual(len(json.loads(next(tmp.glob("*/replies.json")).read_text())), 1)

    def test_secret_in_rebuttal_is_not_posted(self):
        runner = F.FakeRunner(files=files_with(self.match(action="rebut", rebuttal="token " + F.TOKEN)), threads=[thread()])
        out, buf, runner, *_ = self.go(runner=runner)
        self.assertTrue(out.ok and out.posted)
        self.assertEqual(runner.replies, [])
        self.assertNotIn(F.TOKEN, buf.getvalue())

    def test_missing_match_json_fails_closed(self):
        out, *_ = self.go(runner=F.FakeRunner(files=files_with(None), threads=[thread()]))
        self.assertEqual((out.step, out.reason), ("validate", "outputs_missing"))

    def test_garbage_match_json_fails_closed(self):
        out, *_ = self.go(runner=F.FakeRunner(files=files_with({"matches": ["x"]}), threads=[thread()]))
        self.assertEqual((out.step, out.reason), ("post", "outputs_invalid"))

    def test_unreadable_threads_stop_the_review_before_the_sandbox(self):
        out, buf, runner, *_ = self.go(runner=F.FakeRunner(gh_fail=True))
        self.assertEqual((out.step, out.reason), ("clone", "github_api_error"))
        self.assertFalse(any(c[:2] == ["openshell", "sandbox"] for c in runner.calls))

    def test_token_reaches_gh_only_in_its_environment(self):
        out, buf, runner, *_ = self.go(runner=F.FakeRunner())
        gh = [(c, e) for c, e in zip(runner.calls, runner.envs) if c[0] == "gh"]
        self.assertTrue(gh and all(e.get("GH_TOKEN") == F.TOKEN and F.TOKEN not in " ".join(c) for c, e in gh))


if __name__ == "__main__":
    unittest.main()
