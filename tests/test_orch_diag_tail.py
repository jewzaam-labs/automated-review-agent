"""The failure tail must carry the review step's own error output, not only recipe.log (first deploy: 'review wrote no Findings-review*.json')."""
import unittest

from orchestrator.sandbox import TAIL_SH


class TailScript(unittest.TestCase):
    def test_tail_includes_recipe_log_and_err_files(self):
        self.assertIn("/sandbox/run/recipe.log", TAIL_SH)
        self.assertIn("/sandbox/files/*.err", TAIL_SH)
        self.assertTrue(TAIL_SH.rstrip().endswith("true"))  # never a nonzero exit: an absent file is not a failure


if __name__ == "__main__":
    unittest.main()


class TailBudget(unittest.TestCase):
    def test_recipe_log_and_two_err_files_fit_the_line_budget(self):
        import shutil
        import subprocess
        import tempfile
        from pathlib import Path

        from orchestrator.sandbox import TAIL_LINES
        sh = shutil.which("bash")
        if not sh:
            self.skipTest("no bash")
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / "run").mkdir()
        (root / "files").mkdir()
        (root / "run" / "recipe.log").write_text("".join(f"log {i}\n" for i in range(50)))
        for name in ("01-review.err", "02-other.err"):
            (root / "files" / name).write_text("".join(f"{name} {i}\n" for i in range(50)))
        out = subprocess.run([sh, "-c", TAIL_SH.replace("/sandbox", root.as_posix())], capture_output=True, text=True, timeout=30).stdout.splitlines()
        self.assertLessEqual(len(out), TAIL_LINES)  # tail_lines would cut the START of recipe.log otherwise
        self.assertIn("log 49", out)
        self.assertIn("log 44", out)  # the recipe.log part survives whole next to both .err parts
        self.assertIn("01-review.err 49", out)
        self.assertIn("02-other.err 49", out)
