"""Worklist mode with fakes: parsing, skip rules, the parallelism bound, failed-head memory, platform retry, a missing file, /healthz, stop."""
import dataclasses
import io
import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import orch_fakes as F
from orchestrator.errors import StepError
from orchestrator.github import PRMeta, comment_permit_state, permit_state
from orchestrator.logs import Log
from orchestrator.run import Config, Outcome
from orchestrator.scan import Scanner
from orchestrator.worklist import Watcher, parse_worklist, serve_health

U = "https://github.com/o/r/pull/%d"


class Parse(unittest.TestCase):
    def test_format(self):
        text = "\n".join(["# a comment", "", "  " + U % 1 + "  # trailing comment", U % 2, U % 2, "https://github.com/o/r/pull/3#frag",
                          "https://github.com/evil/r/pull/4", "https://example.com/o/r/pull/5", "not a url", "JEWZAAM/x", "https://github.com/JewZaam/r/pull/6"])
        urls, skipped = parse_worklist(text, ("o", "jewzaam"))
        self.assertEqual(urls, [U % 1, U % 2, "https://github.com/JewZaam/r/pull/6"])
        self.assertEqual([(n, w) for n, w in skipped],
                         [(6, "not a pull request url"), (7, "owner not allowed"), (8, "not a pull request url"), (9, "not a pull request url"), (10, "not a pull request url")])

    def test_default_owners_and_bom(self):
        urls, skipped = parse_worklist("﻿" + "\n".join(f"https://github.com/{o}/r/pull/1" for o in ("jewzaam", "jewzaam-labs", "thelenorith", "other")))
        self.assertEqual(len(urls), 3)
        self.assertEqual(skipped, [(4, "owner not allowed")])

    def test_empty(self):
        self.assertEqual(parse_worklist(""), ([], []))


class FakeGH:
    def __init__(self):
        self.meta, self.reviewed, self.fail = {}, set(), set()
        self.writes, self.label_fail = [], False
        self.review_reads = 0  # GETs of the review list
        self.comments, self.comment_reads = [], 0  # issue comment dicts (user, body) and the GETs of them
        self.reviews = []  # review dicts (user, state, body, commit_id) for permit_state
        self.statuses, self.status_fail, self.status_reads = {}, "", 0  # (sha, context) -> (state, description); status_fail: failure text

    def set(self, n, sha="s1", state="open", draft=False, labels=(), author="bot"):
        self.meta[n] = PRMeta("o", "r", n, sha, "main", "t", "b", state, draft, "o/r", U % n, tuple(labels), author)

    def pr_meta(self, owner, repo, n, step="clone"):
        if n in self.fail:
            raise StepError("clone", "github_api_error", "GET answered 500")
        return self.meta[n]

    def set_state(self, owner, repo, n, state, current=()):
        """Like GitHub.set_state without the HTTP: the PR keeps exactly one state label; `label_fail` simulates a refused write."""
        self.writes.append((n, state))
        if self.label_fail:
            return tuple(current), "POST answered 403"
        keep = [x for x in current if not x.startswith("automated-review/")]
        self.meta[n] = dataclasses.replace(self.meta[n], labels=tuple(keep + ["automated-review/" + state]))
        return self.meta[n].labels, ""

    def reviews_read(self, reviews):
        """One GET of the review list, unless the caller already holds the rows."""
        if reviews is None:
            self.review_reads += 1
            return self.reviews
        return reviews

    def read_reviews(self, owner, repo, n, step="clone"):
        return self.reviews_read(None)

    def read_comments(self, owner, repo, n, step="clone"):
        self.comment_reads += 1
        return self.comments

    def permit_state(self, owner, repo, n, sha, logins, step="clone", reviews=None, comments=None):
        state = permit_state(self.reviews_read(reviews), sha, logins)
        if state == "head":
            return state
        by_comment = comment_permit_state(self.comments if comments is not None else self.read_comments(owner, repo, n, step), sha, logins)
        return "head" if by_comment == "head" else "other" if "other" in (state, by_comment) else "none"

    def review_at_head(self, owner, repo, n, sha, step="post", login="", reviews=None):
        return "COMMENTED" if (n, sha) in self.reviewed else None

    def set_status(self, owner, repo, sha, context, state, description=""):
        if self.status_fail:
            return self.status_fail
        self.statuses[(sha, context)] = (state, description)
        return ""

    def has_status(self, owner, repo, sha, context, state, step="clone"):
        self.status_reads += 1
        return self.statuses.get((sha, context), ("",))[0] == state


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.file = self.tmp / "prs.txt"
        self.buf = io.StringIO()
        self.gh = FakeGH()
        self.calls, self.outcomes = [], {}
        self.now = [1000.0]

    def review(self, cfg, deps, url, log):
        n = int(url.rsplit("/", 1)[1])
        self.calls.append(n)
        return self.outcomes.get(n, Outcome(True, head_sha=self.gh.meta[n].head_sha))

    def watcher(self, urls, sync=True, **kw):
        self.file.write_text("\n".join(urls), encoding="utf-8")
        cfg = Config("t", self.tmp, "i", "p", "pol", post=True)
        deps = type("D", (), {"github": self.gh})()
        spawn = (lambda fn: fn()) if sync else None
        return Watcher(cfg, deps, Log(Scanner([]), self.buf), self.file, ("o",), kw.pop("poll_s", 60), kw.pop("max_parallel", 2), 1.0, self.review,
                       lambda: self.now[0], spawn)

    def msgs(self, msg):
        return [json.loads(x) for x in self.buf.getvalue().splitlines() if json.loads(x)["msg"] == msg]

    def reasons(self):
        return [r["reason"] for r in self.msgs("skipped") if "reason" in r]


class Ticks(Base):
    def test_skips_closed_draft_dismissed_reviewed(self):
        self.gh.set(1, state="closed")
        self.gh.set(2, draft=True)
        self.gh.set(3, labels=("review-dismissed",))
        self.gh.set(4)
        self.gh.reviewed.add((4, "s1"))
        self.gh.set(5)
        w = self.watcher([U % i for i in range(1, 6)])
        w.tick()
        self.assertEqual(self.calls, [5])
        self.assertEqual(self.reasons(), ["closed", "draft", "dismissed", "already reviewed at head"])
        self.assertEqual([r["url"] for r in self.msgs("started")], [U % 5])

    def test_skipped_label_is_not_reviewed(self):
        self.gh.set(1, labels=("automated-review/skipped",))
        w = self.watcher([U % 1])
        w.tick()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.reasons(), ["skipped"])

    def test_reviewed_head_is_not_reviewed_again_until_it_changes(self):
        self.gh.set(1)
        w = self.watcher([U % 1])
        w.tick()
        w.tick()  # a dry run posts nothing, GitHub cannot say: this process remembers
        self.assertEqual(self.calls, [1])
        self.gh.set(1, sha="s2")
        w.tick()
        self.assertEqual(self.calls, [1, 1])

    def test_failed_head_is_not_retried_until_the_head_changes(self):
        self.gh.set(1)
        self.outcomes[1] = Outcome(False, "run", "recipe_nonzero_exit", head_sha="s1")
        w = self.watcher([U % 1])
        w.tick()
        w.tick()
        self.assertEqual(self.calls, [1])
        self.assertIn("failed at this head", self.reasons())
        self.gh.set(1, sha="s2")
        self.outcomes[1] = Outcome(True, head_sha="s2")
        w.tick()
        self.assertEqual(self.calls, [1, 1])
        w2 = self.watcher([U % 1])  # a restart forgets the memory
        self.gh.set(1, sha="s1")
        w2.tick()
        self.assertEqual(self.calls, [1, 1, 1])

    def test_platform_failures_are_retried_next_tick(self):
        self.gh.set(1)
        w = self.watcher([U % 1])
        for reason in ("gateway_unreachable", "github_api_error"):
            self.outcomes[1] = Outcome(False, "create", reason, head_sha="s1")
            w.tick()
            self.now[0] += 60  # past the first backoff step
        self.assertEqual(self.calls, [1, 1])
        self.assertTrue(all(r["retry"] for r in self.msgs("finished")))

    def test_unreadable_pr_is_skipped_and_retried(self):
        self.gh.set(1)
        self.gh.fail.add(1)
        w = self.watcher([U % 1])
        w.tick()
        self.assertEqual(self.calls, [])
        self.gh.fail.clear()
        w.tick()
        self.assertEqual(self.calls, [1])

    def test_missing_and_unparseable_file_keep_the_loop_alive(self):
        w = self.watcher([])
        self.file.unlink()
        self.now[0] += 50
        w.tick()
        self.assertEqual(w.last_tick, self.now[0])
        self.assertEqual(self.msgs("worklist unreadable")[0]["path"], str(self.file))
        self.file.write_bytes(b"\xff\xfe\x00bad")  # not text
        w.tick()
        self.gh.set(1)
        self.file.write_text(U % 1, encoding="utf-8")  # fixed by hand: picked up on the next tick, nothing cached
        w.tick()
        self.assertEqual(self.calls, [1])

    def test_each_tick_rereads_the_file(self):
        self.gh.set(1)
        self.gh.set(2)
        w = self.watcher([U % 1])
        w.tick()
        self.file.write_text(U % 2, encoding="utf-8")
        w.tick()
        self.assertEqual(self.calls, [1, 2])

    def test_decisions_are_logged_as_json(self):
        self.gh.set(1)
        w = self.watcher([U % 1, "garbage"])
        w.tick()
        for m in ("listed", "skipped", "started", "finished"):
            self.assertTrue(self.msgs(m), m)


class Concurrency(Base):
    def blocking(self):
        self.gate, self.running, self.peak, self.lock = threading.Event(), 0, 0, threading.Lock()

        def review(cfg, deps, url, log):
            with self.lock:
                self.running += 1
                self.peak = max(self.peak, self.running)
            self.calls.append(int(url.rsplit("/", 1)[1]))
            self.gate.wait(10)
            with self.lock:
                self.running -= 1
            return Outcome(True, head_sha="s1")
        self.review = review

    def wait_idle(self, w):
        for _ in range(200):
            if not w.inflight:
                return
            threading.Event().wait(0.05)
        self.fail("reviews did not finish")

    def test_parallelism_is_bounded_and_one_pr_never_runs_twice(self):
        self.blocking()
        for n in range(1, 5):
            self.gh.set(n)
        w = self.watcher([U % n for n in range(1, 5)], sync=False, max_parallel=2)
        w.tick()
        w.tick()  # same PRs again while two run: nothing new starts
        for _ in range(100):
            if self.running == 2:
                break
            threading.Event().wait(0.02)
        self.assertEqual(sorted(self.calls), [1, 2])
        self.assertIn("at capacity", self.reasons())
        self.assertIn("review already running", self.reasons())
        self.gate.set()
        self.wait_idle(w)
        self.assertEqual(self.peak, 2)
        w.tick()
        self.wait_idle(w)
        self.assertEqual(sorted(self.calls), [1, 2, 3, 4])

    def test_stop_waits_for_running_reviews_up_to_the_grace_then_exits_zero(self):
        self.blocking()
        self.gh.set(1)
        w = self.watcher([U % 1], sync=False, poll_s=0.05)
        w.grace_s = 0.2
        w.clock = time.monotonic  # the grace period is real time
        t = threading.Thread(target=lambda: self.__setattr__("rc", w.run_forever()))
        t.start()
        for _ in range(100):
            if self.calls:
                break
            threading.Event().wait(0.02)
        w.stop.set()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(self.rc, 0)
        self.assertTrue(self.msgs("exiting with reviews running"))
        self.gate.set()

    def test_stop_returns_at_once_when_idle(self):
        w = self.watcher([], poll_s=0.05)
        w.stop.set()
        self.assertEqual(w.run_forever(), 0)


class Health(Base):
    def get(self, srv, path="/healthz"):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}{path}", timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_healthz_follows_the_last_tick(self):
        w = self.watcher([], poll_s=60)
        srv = serve_health(w, 0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)  # runs first
        self.assertEqual(self.get(srv), 200)
        self.now[0] += 179
        self.assertEqual(self.get(srv), 200)
        self.now[0] += 2  # more than 3 poll intervals without a finished tick
        self.assertEqual(self.get(srv), 503)
        w.tick()
        self.assertEqual(self.get(srv), 200)
        self.assertEqual(self.get(srv, "/other"), 404)


class Cli(unittest.TestCase):
    def test_watch_needs_the_same_configuration(self):
        import os
        from unittest import mock
        from orchestrator import cli
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": F.TOKEN}, clear=True):
            self.assertEqual(cli.main(["--watch", "x.txt"], stream=buf), 2)
        self.assertIn("OPENSHELL_IMAGE", buf.getvalue())

    def test_bad_numbers_exit_2_not_a_traceback(self):
        import os
        from unittest import mock
        from orchestrator import cli
        env = {"GITHUB_TOKEN": F.TOKEN, "OPENSHELL_IMAGE": "i", "OPENSHELL_PROVIDER": "p", "OPENSHELL_POLICY": "q", "ORCH_WATCH_FILE": "x",
               "ORCH_POLL_S": "soon", "ORCH_MAX_PARALLEL": "0", "ORCH_DEADLINE_S": "abc"}
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(cli.main([], stream=buf), 2)
        rec = json.loads(buf.getvalue().splitlines()[0])
        self.assertTrue(all(any(n in m for m in rec["missing"]) for n in ("ORCH_POLL_S", "ORCH_MAX_PARALLEL", "ORCH_DEADLINE_S")), rec)
        self.assertNotIn(F.TOKEN, buf.getvalue())

    def test_pr_and_watch_together_is_refused(self):
        import os
        from unittest import mock
        from orchestrator import cli
        env = {"GITHUB_TOKEN": F.TOKEN, "OPENSHELL_IMAGE": "i", "OPENSHELL_PROVIDER": "p", "OPENSHELL_POLICY": "q"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(cli.main(["--pr", F.URL, "--watch", "x"], stream=io.StringIO()), 2)


if __name__ == "__main__":
    unittest.main()
