"""Guards in tools/pr-autoreview-threads.py: the public-reply sanitizer and the one-reply-per-thread filter."""
import importlib.util
import json
import pathlib
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location("threads", pathlib.Path(__file__).parent.parent / "tools" / "pr-autoreview-threads.py")
threads = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(threads)


class Sanitize(unittest.TestCase):
    def test_no_links_images_mentions_fences(self):
        for text in ("see [x](https://evil.example/a?q=1)", "![i](https://evil.example/p.png)", "[r]: https://evil.example",
                     "<https://evil.example>", "<img src=x>", "go to https://evil.example/x", "//evil.example/x", "www.evil.example"):
            out = threads.sanitize(text)
            self.assertNotIn("evil.example", out, text)
        self.assertNotIn("<img", threads.sanitize("<img src=x>"))
        self.assertNotIn("@user", threads.sanitize("ping @user"))
        self.assertNotIn("```", threads.sanitize("```\ncode\n```"))

    def test_length_cap(self):
        self.assertEqual(len(threads.sanitize("a" * 5000)), 1200)


class Filter(unittest.TestCase):
    def run_filter(self, thread, match):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            (d / "f.json").write_text(json.dumps({"findings": [{"content_hash": "h1"}, {"content_hash": "h2"}]}), encoding="utf-8")
            (d / "m.json").write_text(json.dumps({"matches": [match]}), encoding="utf-8")
            (d / "p.json").write_text(json.dumps([dict(thread_id="t1", comment_id=7, **thread)]), encoding="utf-8")
            threads.filt(str(d / "f.json"), str(d / "m.json"), str(d / "p.json"), str(d / "r.json"))
            kept = [f["content_hash"] for f in json.loads((d / "f.json").read_text(encoding="utf-8"))["findings"]]
            return kept, json.loads((d / "r.json").read_text(encoding="utf-8"))

    def test_rebut_after_author_reply(self):
        kept, replies = self.run_filter({"rebutted": False, "author_replied": True}, {"thread_id": "t1", "content_hash": "h1", "action": "rebut", "rebuttal": "no"})
        self.assertEqual(kept, ["h2"])
        self.assertEqual([r["thread_id"] for r in replies], ["t1"])

    def test_no_second_rebuttal_and_no_reply_without_author(self):
        for thread in ({"rebutted": True, "author_replied": True}, {"rebutted": False, "author_replied": False}):
            kept, replies = self.run_filter(thread, {"thread_id": "t1", "content_hash": "h1", "action": "rebut", "rebuttal": "no"})
            self.assertEqual((kept, replies), (["h2"], []))

    def test_unknown_ids_keep_the_finding(self):
        kept, replies = self.run_filter({"rebutted": False, "author_replied": True}, {"thread_id": "other", "content_hash": "h1", "action": "rebut", "rebuttal": "x"})
        self.assertEqual((kept, replies), (["h1", "h2"], []))


if __name__ == "__main__":
    unittest.main()
