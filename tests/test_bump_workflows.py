"""The image workflows' bump jobs call the shared standards workflow and pin the right setup-k3s files."""
import pathlib
import re
import unittest

WF = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"
USES = re.compile(r"uses: jewzaam-labs/standards/\.github/workflows/gitops-image-bump\.yml@[0-9a-f]{40}\b")

CASES = {
    "sandbox-image.yml": ("ghcr.io/jewzaam-labs/automated-review-agent-sandbox",
                          ["gitops/apps/automated-review/configmap-config.yaml"]),
    "orchestrator-image.yml": ("ghcr.io/jewzaam-labs/automated-review-agent-orchestrator",
                               ["gitops/apps/automated-review/deployment.yaml",
                                "gitops/apps/automated-review/deployment-quota.yaml",
                                "gitops/apps/automated-review-bootstrap/job-bootstrap-provider.yaml"]),
}


class BumpJobs(unittest.TestCase):
    def test_bump_jobs_use_the_standards_workflow(self):
        for name, (image, files) in CASES.items():
            with self.subTest(workflow=name):
                text = (WF / name).read_text(encoding="utf-8")
                bump = text[text.index("\n  bump:"):]
                self.assertRegex(bump, USES)
                self.assertIn(f"image: {image}\n", bump.replace("\r\n", "\n"))
                self.assertIn("files: " + " ".join(files), bump)
                self.assertIn("needs: publish", bump)

    def test_local_bump_workflow_is_gone(self):
        self.assertFalse((WF / "bump-setup-k3s.yml").exists())


if __name__ == "__main__":
    unittest.main()
