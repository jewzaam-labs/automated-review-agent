import json
import shutil
import tempfile
import unittest
from pathlib import Path

import orch_fakes as F
from orchestrator.errors import REASONS, STEPS
from orchestrator.run import run_review, sandbox_name


class Pipeline(unittest.TestCase):
    def go(self, **kw):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, runner, poster = F.build(tmp, **kw)
        out = run_review(cfg, deps, F.URL, log)
        return out, buf, runner, poster, Path(tmp)

    def test_dry_run_writes_payload_and_never_posts(self):  # (g)
        out, buf, runner, poster, tmp = self.go()
        self.assertTrue(out.ok, buf.getvalue())
        self.assertEqual(poster.post_calls, 0)
        self.assertEqual(poster.build_calls, 1)
        self.assertTrue(Path(out.would_post).is_file())
        self.assertEqual(json.loads(Path(out.would_post).read_text())["comments"], [])
        steps = [r["step"] for r in F.records(buf) if r["msg"] == "step done"]
        self.assertEqual(steps, ["clone", "strip", "create", "upload", "run", "collect", "validate", "post"])
        self.assertGreaterEqual(runner.deleted, 2)  # leftover cleanup + final delete
        self.assertFalse(list(tmp.glob("*/stage")), "the untrusted clone is removed")

    def test_post_confirms_review_at_head(self):
        out, buf, runner, poster, _ = self.go(post=True, http=F.make_http(reviews=F.GOOD_REVIEW))
        self.assertTrue(out.ok and out.posted, buf.getvalue())
        self.assertEqual(poster.post_calls, 1)
        self.assertIn(F.TOKEN, poster.token_seen)

    def test_post_not_visible(self):
        out, *_ = self.go(post=True)
        self.assertEqual((out.step, out.reason), ("post", "post_not_visible"))

    def test_secret_in_payload_blocks_post(self):
        poster = F.FakePoster({"body": "see " + F.TOKEN, "comments": []})
        out, buf, _, poster, _ = self.go(post=True, poster=poster, http=F.make_http(reviews=F.GOOD_REVIEW))
        self.assertEqual((out.step, out.reason), ("post", "secret_scan_hit"))
        self.assertEqual(poster.post_calls, 0)
        self.assertNotIn(F.TOKEN, buf.getvalue())

    def test_token_never_logged(self):  # (a)
        log_text = "\n".join([F.TOKEN, F.b64("x-access-token:" + F.TOKEN), "http.extraheader = AUTHORIZATION: basic abc", "fine line"])
        out, buf, runner, _, _ = self.go(runner=F.FakeRunner(statuses=("done 3",), log_text=log_text))
        text = buf.getvalue()
        for needle in (F.TOKEN, F.b64(F.TOKEN), F.b64("x-access-token:" + F.TOKEN), "extraheader"):
            self.assertNotIn(needle, text)
        self.assertIn("fine line", text)
        self.assertEqual(out.reason, "recipe_nonzero_exit")
        # the clone really did carry the credential, in the environment only
        git_envs = [e for c, e in zip(runner.calls, runner.envs) if c[0] == "git"]
        self.assertTrue(git_envs and all("GIT_CONFIG_VALUE_0" in e for e in git_envs))
        self.assertFalse(any(F.TOKEN in " ".join(c) for c in runner.calls))

    def test_sandbox_output_with_token_does_not_reach_log(self):  # (a), the success path: the review text carries the token
        files = dict(F.GOOD_FILES)
        files["Findings-review-pr-7.md"] = f"leak {F.TOKEN} {F.b64(F.TOKEN)} extraheader"
        poster = F.FakePoster({"body": f"leak {F.TOKEN}", "comments": []})
        out, buf, *_ = self.go(runner=F.FakeRunner(files=files), poster=poster)
        self.assertEqual(out.reason, "secret_scan_hit")
        self.assertNotIn(F.TOKEN, buf.getvalue())

    def test_failing_recipe_logs_capped_scanned_tail(self):  # (b)
        lines = [f"line {i} " + "x" * 600 for i in range(60)] + [f"secret {F.TOKEN}"]
        out, buf, runner, _, _ = self.go(runner=F.FakeRunner(statuses=("done 1",), log_text="\n".join(lines)))
        self.assertEqual((out.step, out.reason), ("run", "recipe_nonzero_exit"))
        fail = [r for r in F.records(buf) if r["msg"] == "step failed"][0]
        self.assertLessEqual(len(fail["tail"]), 15)
        self.assertTrue(all(len(x) <= 300 for x in fail["tail"]))
        self.assertEqual(fail["tail"][-1], "[redacted]")
        self.assertNotIn(F.TOKEN, buf.getvalue())
        self.assertEqual(fail["reason"], "recipe_nonzero_exit")

    def test_failed_recipe_still_records_turn_cost(self):
        files = {"costs.json": json.dumps({"entries": [{"model": "sonnet", "cost_usd": 2.5, "token_usage": {"output_tokens": 9}}]})}
        out, buf, *_ = self.go(runner=F.FakeRunner(statuses=("done 1",), files=files))
        self.assertEqual(out.reason, "recipe_nonzero_exit")
        rec = [r for r in F.records(buf) if r["msg"] == "turn quota"]
        self.assertEqual((len(rec), rec[0]["source"], rec[0]["cost_usd"]), (1, "review", 2.5))

    def test_usage_limited_exit_carries_the_reset_time(self):
        out, *_ = self.go(runner=F.FakeRunner(statuses=("done 75",), log_text="review wrote no Findings\nusage_limited resetsAt=1798434000"))
        self.assertEqual((out.step, out.reason, out.resets_at), ("run", "usage_limited", 1798434000.0))

    def test_dead_recipe(self):
        out, *_ = self.go(runner=F.FakeRunner(statuses=("running", "dead")))
        self.assertEqual(out.reason, "recipe_process_dead")

    def test_deadline(self):
        out, buf, runner, *_ = self.go(runner=F.FakeRunner(statuses=("running",)), deadline_s=100)
        self.assertEqual((out.step, out.reason), ("deadline", "deadline_exceeded"))
        self.assertGreaterEqual(runner.deleted, 2)

    def test_gateway_unreachable(self):
        out, _, runner, *_ = self.go(runner=F.FakeRunner(gateway_ok=False))
        self.assertEqual(out.reason, "gateway_unreachable")
        self.assertFalse(any(c[:3] == ["openshell", "sandbox", "create"] for c in runner.calls))

    def test_create_failed_still_deletes(self):
        out, _, runner, *_ = self.go(runner=F.FakeRunner(create_ok=False))
        self.assertEqual((out.step, out.reason), ("create", "sandbox_create_failed"))
        self.assertGreaterEqual(runner.deleted, 2)

    def test_closed_pr_rejected(self):
        out, *_ = self.go(http=F.make_http(state="closed"))
        self.assertEqual((out.step, out.reason), ("clone", "clone_failed"))

    def test_github_down(self):
        out, *_ = self.go(http=lambda u, h: (500, b""))
        self.assertEqual(out.reason, "github_api_error")

    def test_credential_planted_in_git_config(self):  # (f), end to end
        out, buf, runner, *_ = self.go(runner=F.FakeRunner(plant_in_git_config=F.TOKEN))
        self.assertEqual((out.step, out.reason), ("clone", "credential_in_tree"))
        self.assertNotIn(F.TOKEN, buf.getvalue())
        self.assertFalse(any(c[:2] == ["openshell", "sandbox"] for c in runner.calls), "nothing reaches the sandbox")

    def test_unknown_exception_is_other(self):
        class Boom(F.FakeRunner):
            def run(self, argv, **kw):
                if list(argv)[:3] == ["openshell", "sandbox", "upload"]:
                    raise RuntimeError("secret detail " + F.TOKEN)
                return super().run(argv, **kw)
        out, buf, *_ = self.go(runner=Boom())
        self.assertEqual((out.step, out.reason), ("upload", "other"))
        self.assertNotIn(F.TOKEN, buf.getvalue())

    def test_all_logged_reasons_in_closed_set(self):
        out, buf, *_ = self.go(runner=F.FakeRunner(statuses=("done 1",)))
        for r in F.records(buf):
            if "reason" in r:
                self.assertIn(r["reason"], REASONS)
            if "step" in r:
                self.assertIn(r["step"], STEPS)

    def test_sandbox_name_is_short_and_stable(self):
        n = sandbox_name("o/r", 7, F.SHA)
        self.assertEqual(n, sandbox_name("o/r", 7, F.SHA))
        self.assertRegex(n, r"^ra-[0-9a-f]{12}$")


if __name__ == "__main__":
    unittest.main()
