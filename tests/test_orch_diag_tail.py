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
