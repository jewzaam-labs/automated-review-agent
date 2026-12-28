"""Infrastructure failures are never remembered: retried forever with exponential backoff (1 min doubling, capped at 30 min) per PR head."""
import json
import time
import unittest
import urllib.parse
from unittest import mock

from orchestrator.run import Outcome
import test_orch_watch as W


class InfraRetry(W.Base):
    def fail(self, reason="sandbox_create_failed", sha="s1"):
        self.outcomes[1] = Outcome(False, step="create", reason=reason, head_sha=sha)

    def setUp(self):
        super().setUp()
        self.gh.set(1)
        self.w = self.watcher([W.U % 1])

    def attempt(self, advance=0):
        self.now[0] += advance
        before = len(self.calls)
        self.w.tick()
        return len(self.calls) - before

    def test_retried_after_the_backoff_and_not_before(self):
        self.fail()
        self.assertEqual(self.attempt(), 1)
        self.assertEqual(self.attempt(59), 0)
        skip = [r for r in self.msgs("skipped") if r.get("reason") == "retry backoff"][-1]
        self.assertEqual(skip["next_attempt_s"], 1)
        self.assertTrue(self.msgs("finished")[0]["retry"])
        self.assertNotIn("failed at this head", self.reasons())
        self.assertEqual(self.attempt(1), 1)

    def test_backoff_doubles_and_caps_at_30_minutes(self):
        self.fail()
        delays = [60, 120, 240, 480, 960, 1800, 1800]
        self.attempt()
        for d in delays:
            self.assertEqual(self.attempt(d - 1), 0, d)
            self.assertEqual(self.attempt(1), 1, d)

    def test_every_infra_reason_is_retried(self):
        for reason in ("sandbox_create_failed", "upload_failed", "gateway_unreachable", "github_api_error"):
            self.fail(reason)
            self.assertEqual(self.attempt(3600), 1, reason)
        self.assertEqual(self.w.failed, {})

    def test_new_head_resets_the_backoff(self):
        self.fail()
        for d in (0, 60, 120):
            self.attempt(d)
        self.gh.set(1, sha="s2")
        self.fail(sha="s2")
        self.assertEqual(self.attempt(), 1)  # not held back by the old head's 4 min wait
        self.assertEqual(self.attempt(59), 0)
        self.assertEqual(self.attempt(1), 1)  # first step again, not 8 min

    def test_success_resets_the_backoff(self):
        self.fail()
        self.attempt()
        self.attempt(60)
        self.outcomes[1] = Outcome(True, head_sha="s1")
        self.assertEqual(self.attempt(120), 1)
        self.assertEqual(self.w.backoff, {})
        self.gh.set(1, sha="s1")
        self.w.reviewed.clear()
        self.fail()
        self.attempt()
        self.assertEqual(self.attempt(60), 1)  # 1 min again, not 4

    def test_deterministic_reason_is_still_remembered(self):
        self.fail("deadline_exceeded")
        self.attempt()
        self.assertEqual(self.attempt(3600), 0)
        self.assertIn("failed at this head", self.reasons())
        self.assertEqual(self.w.backoff, {})

    def test_clone_failed_stops_after_3_and_honours_the_backoff(self):
        self.outcomes[1] = Outcome(False, step="clone", reason="clone_failed", head_sha="s1")
        self.assertEqual(self.attempt(), 1)
        self.assertEqual(self.attempt(), 0)  # the very next tick waits
        self.assertEqual(self.attempt(60), 1)
        self.assertEqual(self.attempt(120), 1)
        self.assertEqual(self.attempt(3600), 0)  # remembered after CLONE_TRIES
        self.assertIn("failed at this head", self.reasons())



class RetryDelay(unittest.TestCase):
    def test_delay_is_capped_for_any_failure_count(self):
        from orchestrator.worklist import BACKOFF_MAX_S, retry_delay
        self.assertEqual([retry_delay(n) for n in (1, 2, 3)], [60.0, 120.0, 240.0])
        for n in (6, 100, 1100, 2000, 10 ** 6):  # 2 ** 1100 used to overflow the float conversion
            self.assertEqual(retry_delay(n), BACKOFF_MAX_S)


class UsageLimited(W.Base):
    def limit(self, n, resets_in):
        self.outcomes[n] = Outcome(False, step="run", reason="usage_limited", head_sha="s1", resets_at=time.time() + resets_in)

    def test_is_infra_not_error(self):
        self.gh.set(1)
        self.limit(1, 600)
        w = self.watcher([W.U % 1])
        w.tick()
        self.assertEqual(w.failed, {})
        self.assertEqual([s for _, s in self.gh.writes][-1], "pending")

    def test_holds_every_new_attempt_until_the_reset(self):
        self.gh.set(1)
        self.gh.set(2)
        self.limit(1, 600)
        w = self.watcher([W.U % 1, W.U % 2])
        w.tick()
        self.assertEqual(self.calls, [1])  # the second PR is not started after the first hit the limit
        self.now[0] += 300
        w.tick()
        self.assertEqual(self.calls, [1])
        self.now[0] += 301
        del self.outcomes[1]  # the limit is lifted
        w.tick()
        self.assertIn(2, self.calls)


class FakeResp:
    def __init__(self, body):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        return self.body


def prom(*values):
    return {"status": "success", "data": {"resultType": "vector", "result": [{"metric": {}, "value": [1, str(v)]} for v in values]}}


class UsageHoldLift(W.Base):
    def held(self, url="http://prom:9090", answer=None):
        self.gh.set(1)
        self.gh.set(2)
        self.limit = Outcome(False, step="run", reason="usage_limited", head_sha="s1", resets_at=time.time() + 6000)
        self.outcomes[1] = self.limit
        self.w = self.watcher([W.U % 1, W.U % 2])
        self.w.cfg.prometheus_url = url
        self.w.tick()  # PR 1 hits the limit
        self.assertEqual(self.calls, [1])
        del self.outcomes[1]
        self.urls = []
        self.answer = answer

    def fake(self, url, timeout=None):
        self.urls.append((url, timeout))
        if isinstance(self.answer, Exception):
            raise self.answer
        return FakeResp(self.answer)

    def tick(self, advance=61):
        self.now[0] += advance
        with mock.patch("orchestrator.worklist.urllib.request.urlopen", self.fake):
            self.w.tick()

    def test_lifts_on_zero(self):
        self.held(answer=prom(0))
        self.tick()
        self.assertIn(2, self.calls)
        self.assertEqual(self.urls[0][1], 5.0)
        self.assertIn("claude_quota_status", urllib.parse.unquote(self.urls[0][0]))
        self.assertTrue(self.msgs("usage limit lifted early"))

    def test_keeps_on_one_empty_and_bad_answers(self):
        for answer in (prom(1), prom(), prom(0, 0), prom("NaN"), prom("abc"), {"status": "error"}, [1], b"not json", OSError("down"), TimeoutError()):
            self.setUp()
            self.held(answer=answer)
            self.tick()
            self.assertEqual(self.calls, [1], answer)
            self.assertEqual(len(self.urls), 1, answer)
            self.assertFalse(self.msgs("usage limit lifted early"), answer)

    def test_errors_warn(self):
        self.held(answer=OSError("down"))
        self.tick()
        self.assertTrue(self.msgs("usage limit check failed"))

    def test_at_most_one_query_per_60_s(self):
        self.held(answer=prom(1))
        self.tick(61)
        self.tick(30)
        self.tick(29)
        self.assertEqual(len(self.urls), 1)
        self.tick(1)
        self.assertEqual(len(self.urls), 2)

    def test_off_when_url_empty(self):
        self.held(url="", answer=prom(0))
        self.tick()
        self.assertEqual(self.urls, [])
        self.assertEqual(self.calls, [1])

