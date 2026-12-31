"""Optional local model backend: a second provider and two env values reach the sandbox only when configured; the policy and profile agree."""
import io
import os
import pathlib
import re
import subprocess
import shutil
import unittest
from unittest import mock

import orch_fakes as F
from orchestrator.deadline import Deadline
from orchestrator.logs import Log
from orchestrator.scan import Scanner
from orchestrator.sandbox import SBX_ENV, Sandbox

ROOT = pathlib.Path(__file__).resolve().parent.parent
LOCAL = {"OPENSHELL_LOCAL_PROVIDER": "llama", "REVIEW_ORCHESTRATOR_BASE_URL_LOCAL": "http://bob:8080", "REVIEW_ORCHESTRATOR_MODEL_LOCAL": "m"}


def box(runner):
    return Sandbox(runner, Log(Scanner(), io.StringIO()), Scanner(), Deadline(10_000, F.FakeClock()), "n", "i", "p", "q")


def env_flags(argv):
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--env"]


class Wiring(unittest.TestCase):
    def run_box(self, env):
        runner = F.FakeRunner()
        clean = {k: v for k, v in os.environ.items() if k not in LOCAL}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            b = box(runner)
            b.create()
            b.start_recipe("tok", "o/r", 1, "main")
        create = next(c for c in runner.calls if c[:3] == ["openshell", "sandbox", "create"])
        start = next(c for c in runner.calls if "setsid" in " ".join(c))
        return create, start

    def test_unset_is_unchanged(self):
        create, start = self.run_box({})
        self.assertEqual([create[i + 1] for i, a in enumerate(create) if a == "--provider"], ["p"])
        self.assertEqual(env_flags(start), list(SBX_ENV))

    def test_set_adds_provider_and_env(self):
        create, start = self.run_box(LOCAL)
        self.assertEqual([create[i + 1] for i, a in enumerate(create) if a == "--provider"], ["p", "llama"])
        self.assertEqual(env_flags(start), [*SBX_ENV, "REVIEW_ORCHESTRATOR_BASE_URL_LOCAL=http://bob:8080", "REVIEW_ORCHESTRATOR_MODEL_LOCAL=m"])

    def test_no_key_ever_goes_on_argv(self):
        create, start = self.run_box({**LOCAL, "REVIEW_ORCHESTRATOR_AUTH_TOKEN_LOCAL": "sekrit"})
        self.assertNotIn("sekrit", " ".join(create + start))


class Files(unittest.TestCase):
    def test_local_policy_is_the_base_policy_plus_one_rule(self):
        base = (ROOT / "spike/policy.yaml").read_text(encoding="utf-8").split("\n", 1)[1]
        local = (ROOT / "spike/policy-local.yaml").read_text(encoding="utf-8")
        self.assertIn(base, local)
        self.assertEqual(local[local.index(base) + len(base):].lstrip().split("\n", 1)[0], "local_model:")

    def test_profile_and_policy_endpoint_agree(self):
        def endpoint(text):
            return [re.search(rf"^\s+-?\s*{k}: (.+)$", text, re.M).group(1) for k in ("host", "port", "allowed_ips")]
        local = (ROOT / "spike/policy-local.yaml").read_text(encoding="utf-8")
        rule = local[local.index("local_model:"):]
        profile = (ROOT / "spike/local-model-profile.yaml").read_text(encoding="utf-8")
        self.assertEqual(endpoint(rule), endpoint(profile[profile.index("endpoints:"):]))
        self.assertIn("env_vars: [REVIEW_ORCHESTRATOR_AUTH_TOKEN_LOCAL]", profile)


@unittest.skipUnless(shutil.which("bash") and shutil.which("awk"), "needs bash and awk")
class Scrub(unittest.TestCase):
    def test_both_keys_are_redacted(self):
        text = (ROOT / "orchestrator/bootstrap-provider.sh").read_text(encoding="utf-8")
        fn = re.search(r"^scrub\(\) \{.*?; \}$", text, re.M | re.S).group(0)
        env = {**os.environ, "CLAUDE_CODE_OAUTH_TOKEN": "aaa111", "REVIEW_ORCHESTRATOR_AUTH_TOKEN_LOCAL": "bbb222"}
        out = subprocess.run(["bash", "-c", fn + "\nscrub"], input="x aaa111 y bbb222 z\n", capture_output=True, text=True, env=env, timeout=30).stdout
        self.assertEqual(out, "x [redacted] y [redacted] z\n")


if __name__ == "__main__":
    unittest.main()
