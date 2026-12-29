"""The reviewable predicate: agent-state labels decide, GitHub draft state only for a PR without any `agent/*` label."""
import io
import json
import unittest

from orchestrator.github import reviewable
from orchestrator.logs import Log
from orchestrator.scan import Scanner

D = "agent/done"


class Reviewable(unittest.TestCase):
    def test_table(self):
        for labels, draft, want in (
                ((), False, True), ((), True, False),  # human PR: ready yes, draft no
                ((D,), True, True), ((D,), False, True),  # agent/done: draft or ready
                (("agent/working",), False, False), (("agent/working",), True, False),
                (("agent/question",), False, False), (("agent/question",), True, False),
                ((D, "agent/working"), False, False), (("agent/working", "agent/question"), False, False),
                (("agent/bogus",), False, False), ((D, "agent/bogus"), False, False),
                (("automated-review", "other"), False, True)):
            with self.subTest(labels=labels, draft=draft):
                self.assertEqual(reviewable(labels, draft), want)

    def test_bad_agent_labels_warn_once_per_pr(self):
        buf = io.StringIO()
        log = Log(Scanner([]), buf)
        for _ in range(3):
            self.assertFalse(reviewable(("agent/working", D), False, log, "https://github.com/o/r/pull/901"))
        self.assertFalse(reviewable(("agent/bogus",), False, log, "https://github.com/o/r/pull/902"))
        self.assertTrue(reviewable((D,), True, log, "https://github.com/o/r/pull/903"))
        self.assertFalse(reviewable(("agent/working",), False, log, "https://github.com/o/r/pull/904"))  # valid label: no warning
        rows = [json.loads(x) for x in buf.getvalue().splitlines()]
        self.assertEqual([r["url"] for r in rows], ["https://github.com/o/r/pull/901", "https://github.com/o/r/pull/902"])


if __name__ == "__main__":
    unittest.main()
