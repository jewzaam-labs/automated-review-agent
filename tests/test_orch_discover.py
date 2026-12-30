"""PR discovery by search with fakes (no network): each rule, union, owner/draft/dismissed/archived filters, pagination, the cache, a failed
query, stack order, the Watcher's `both` mode and last_poll_success, and the environment."""
import io
import json
import os
import re
import urllib.parse
import unittest
from unittest import mock

import orch_fakes as F
import test_orch_watch as W
from orchestrator import cli
from orchestrator.discover import Discovery, author_term, parse_logins
from orchestrator.errors import StepError
from orchestrator.logs import Log
from orchestrator.scan import Scanner
from orchestrator.worklist import Watcher

UF = "https://github.com/%s/%s/pull/%d"


class FakeSearchGH:
    """GitHub.get for /search/issues and /repos/o/r/pulls. The search honours the qualifiers the code sends, so a missing one shows up."""

    def __init__(self):
        self.prs = []       # dicts: owner, repo, n, draft, archived, labels, requested, author, head, base, head_repo
        self.calls, self.queries, self.owners_used, self.advanced = [], [], [], []
        self.fail_search = self.fail_pulls = self.incomplete = self.fail_install = False
        self.installs = {}  # owner -> full names its installation can access (App mode)
        self.selection = {}  # owner -> "all" (default "selected"); None = the listing response has no such key
        self.inst_selection = {}  # owner -> what the installation object says (default: nothing known)
        self.leak_owner = False  # answer even for PRs outside the queried owner (the code must still drop them)

    def add(self, owner, repo, n, **kw):
        d = dict(owner=owner, repo=repo, n=n, draft=False, archived=False, labels=(), reviewed=(), requested=(), author="someone", head=f"b{n}", base="main",
                 head_repo=f"{owner}/{repo}")
        d.update(kw)
        self.prs.append(d)

    def get(self, path, step, owner=""):
        self.calls.append(path)
        self.owners_used.append(owner)
        if path.startswith("/search/issues"):
            return self._search(path)
        if path.startswith("/installation/repositories"):
            sel = self.selection.get(owner, "selected")
            if self.fail_install:
                raise StepError(step, "github_api_error", "GET /installation/repositories answered 500")
            page = int(re.search(r"&page=(\d+)", path).group(1))
            names = self.installs[owner]
            return {"total_count": len(names), **({"repository_selection": sel} if sel else {}),
                    "repositories": [{"full_name": n} for n in names[(page - 1) * 100:page * 100]]}
        m = re.match(r"/repos/([^/]+)/([^/]+)/pulls\?", path)
        if m:
            if self.fail_pulls:
                raise StepError(step, "github_api_error", "GET /repos/pulls answered 500")
            page = int(re.search(r"&page=(\d+)", path).group(1))
            rows = [{"number": p["n"], "base": {"ref": p["base"]}, "head": {"ref": p["head"], "repo": {"full_name": p["head_repo"]}}}
                    for p in self.prs if (p["owner"], p["repo"]) == (m.group(1), m.group(2))]
            return rows[(page - 1) * 100:page * 100]
        raise AssertionError(path)

    def installation_selection(self, owner):
        return self.inst_selection.get(owner, "")

    def _search(self, path):
        if self.fail_search:
            raise StepError("search", "github_api_error", "GET /search/issues answered 403: rate limit")
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        q, page, per = qs["q"][0], int(qs["page"][0]), int(qs["per_page"][0])
        self.queries.append(q)
        self.advanced.append(qs.get("advanced_search") == ["true"])
        groups = re.findall(r"\(([^()]*)\)", q)
        terms = re.sub(r"\([^()]*\)", " ", q).split()  # bare terms are ANDed, a parenthesised group is OR-ed
        if groups and not self.advanced[-1]:  # as GitHub: OR needs advanced_search=true
            return {"total_count": 0, "incomplete_results": False, "items": []}

        def hit(t, p):
            k, _, v = t.partition(":")
            if t in ("is:pr", "is:open"):
                return True
            if t == "draft:false":
                return not p["draft"]
            if t == "archived:false":
                return not p["archived"]
            if t.startswith("-label:"):
                return t[7:] not in p["labels"]
            if k == "user":
                return p["owner"].lower() == v.lower() or self.leak_owner
            if k == "repo":
                return f"{p['owner']}/{p['repo']}".lower() == v.lower()
            if k == "label":
                assert v != "automated-review", "the label no longer permits"
                return v in p["labels"]
            if k == "reviewed-by":
                return v in p["reviewed"]
            if k == "commenter":
                return v in p.get("commented", ())
            if k == "review-requested":
                return v in p["requested"]
            if k == "author":
                return v == p["author"] or (v.startswith("app/") and p["author"] == v[4:] + "[bot]")
            raise AssertionError(t)

        def ok(p):
            if "is:pr" not in terms or "is:open" not in terms:
                return False
            return all(hit(t, p) for t in terms) and all(any(hit(t, p) for t in g.split(" OR ")) for g in groups)

        rows = [p for p in self.prs if ok(p)]
        items = [{"html_url": UF % (p["owner"], p["repo"], p["n"]), "pull_request": {}, "number": p["n"], "draft": p["draft"], "labels": [{"name": x} for x in p["labels"]], **({"updated_at": p["updated"]} if "updated" in p else {})} for p in rows]
        return {"total_count": len(items), "incomplete_results": self.incomplete, "items": items[(page - 1) * per:page * per]}


class Base(unittest.TestCase):
    def setUp(self):
        self.gh = FakeSearchGH()
        self.now = [0.0]
        self.buf = io.StringIO()

    def disc(self, owners=("o",), authors=(), interval_s=120.0, app_mode=False, permits=("rev",)):
        return Discovery(self.gh, owners, authors, interval_s, clock=lambda: self.now[0], log=Log(Scanner([]), self.buf), app_mode=app_mode, permits=permits)

    def urls(self, d):
        return d.urls()[0]

    def msgs(self, msg):
        return [json.loads(x) for x in self.buf.getvalue().splitlines() if json.loads(x)["msg"] == msg]


class InstallationRepos(Base):
    """App mode: only PRs of repositories the owner's installation can access are listed."""

    def test_selected_repos_filter_and_count(self):
        self.gh.installs, self.gh.selection = {"o": ["O/in"]}, {"o": "all"}  # case-insensitive; "all" searches user:o, so the guard does the dropping
        self.gh.add("o", "in", 1, reviewed=("rev",), requested=("rev",))
        self.gh.add("o", "out", 2, reviewed=("rev",), requested=("rev",))
        d = self.disc(app_mode=True)
        self.assertEqual(self.urls(d), [UF % ("o", "in", 1)])
        self.assertEqual(self.msgs("discovered")[0]["outside_installation"], 1)
        self.assertEqual(self.gh.owners_used[0], "o")  # the listing uses the owner's installation token

    def test_two_owners_with_different_sets(self):
        self.gh.installs = {"a": ["a/x"], "b": ["b/y", "b/z"]}
        for o, r in (("a", "x"), ("a", "y"), ("b", "x"), ("b", "y"), ("b", "z")):
            self.gh.add(o, r, 1, reviewed=("rev",))
        self.assertEqual(self.urls(self.disc(owners=("a", "b"), app_mode=True)),
                         [UF % ("a", "x", 1), UF % ("b", "y", 1), UF % ("b", "z", 1)])

    def test_list_failure_keeps_previous_results_and_reports(self):
        self.gh.installs = {"o": ["o/r"]}
        self.gh.add("o", "r", 1, reviewed=("rev",))
        d = self.disc(app_mode=True)
        d.urls()
        self.now[0] += 121
        self.gh.fail_install = True
        self.gh.add("o", "other", 2, reviewed=("rev",))
        urls, err, fresh = d.urls()
        self.assertEqual((urls, fresh, err.step), ([UF % ("o", "r", 1)], True, "search"))  # never falls back to all repos

    def test_first_list_failure_is_empty(self):
        self.gh.fail_install = True
        self.gh.add("o", "r", 1, reviewed=("rev",))
        urls, err, _ = self.disc(app_mode=True).urls()
        self.assertEqual((urls, err is not None), ([], True))

    def test_installation_pagination(self):
        names = [f"o/r{i}" for i in range(150)]
        self.gh.installs = {"o": names}
        self.gh.add("o", "r149", 1, reviewed=("rev",))  # on page 2 of the listing
        self.gh.add("o", "nope", 2, reviewed=("rev",))
        self.assertEqual(self.urls(self.disc(app_mode=True)), [UF % ("o", "r149", 1)])
        self.assertEqual([c for c in self.gh.calls if c.startswith("/installation")],
                         ["/installation/repositories?per_page=100&page=1", "/installation/repositories?per_page=100&page=2"])

    def test_exactly_1000_repositories_is_complete_and_1001_fails(self):
        self.gh.installs = {"o": [f"o/r{i}" for i in range(1000)]}
        self.gh.add("o", "r999", 1, reviewed=("rev",))
        urls, err, _ = self.disc(app_mode=True).urls()
        self.assertEqual((urls, err), ([UF % ("o", "r999", 1)], None))
        self.assertEqual(len([c for c in self.gh.calls if c.startswith("/installation")]), 10)
        self.gh.installs["o"].append("o/r1000")
        _, err, _ = self.disc(app_mode=True).urls()
        self.assertIn("more than 1000", err.detail)

    def test_selected_queries_carry_repo_qualifiers_not_user(self):
        self.gh.installs = {"o": ["O/in", "o/in2"]}
        self.gh.add("o", "in", 1, reviewed=("rev",))
        self.gh.add("o", "out", 2, reviewed=("rev",))
        self.assertEqual(self.urls(self.disc(app_mode=True)), [UF % ("o", "in", 1)])
        self.assertEqual(self.gh.queries[0].split()[-4:], ["OR", "reviewed-by:rev", "OR", "commenter:rev)"])
        self.assertFalse([q for q in self.gh.queries if "user:" in q])
        self.assertEqual(self.msgs("discovered")[0]["outside_installation"], 0)

    def test_all_selection_keeps_user_qualifier(self):
        self.gh.installs, self.gh.selection = {"o": ["o/in"]}, {"o": "all"}
        self.gh.add("o", "new", 1, reviewed=("rev",))
        self.assertEqual(self.urls(self.disc(app_mode=True)), [])  # the membership guard still applies
        self.assertTrue(self.gh.queries and all("user:o" in q.split() and "repo:" not in q for q in self.gh.queries))
        self.assertEqual(self.msgs("discovered")[0]["outside_installation"], 1)

    def test_installation_object_selected_beats_a_listing_without_the_field(self):
        self.gh.installs, self.gh.selection, self.gh.inst_selection = {"o": ["o/in"]}, {"o": None}, {"o": "selected"}
        self.gh.add("o", "in", 1, reviewed=("rev",))
        self.assertEqual(self.urls(self.disc(app_mode=True)), [UF % ("o", "in", 1)])
        self.assertTrue(self.gh.queries and all("repo:o/in" in q.split() and "user:o" not in q.split() for q in self.gh.queries))

    def test_installation_object_wins_over_the_listing_field(self):
        self.gh.installs, self.gh.selection, self.gh.inst_selection = {"o": ["o/in"]}, {"o": "all"}, {"o": "selected"}
        self.disc(app_mode=True).urls()
        self.assertFalse([q for q in self.gh.queries if "user:" in q])

    def test_unknown_selection_behaves_as_selected(self):
        self.gh.installs, self.gh.selection = {"o": ["o/in"]}, {"o": None}
        self.gh.add("o", "in", 1, reviewed=("rev",))
        self.assertEqual(self.urls(self.disc(app_mode=True)), [UF % ("o", "in", 1)])
        self.assertFalse([q for q in self.gh.queries if "user:" in q])
        self.assertEqual(self.msgs("discovered")[0]["installations"], "o:selected:1")

    def test_installation_object_all_keeps_user_qualifier(self):
        self.gh.installs, self.gh.selection, self.gh.inst_selection = {"o": ["o/in"]}, {"o": None}, {"o": "all"}
        self.disc(app_mode=True).urls()
        self.assertTrue(self.gh.queries and all("user:o" in q.split() and "repo:" not in q for q in self.gh.queries))

    def test_installations_log_field_per_owner_without_names(self):
        self.gh.installs, self.gh.selection, self.gh.inst_selection = {"a": ["a/x", "a/y"], "b": ["b/z"]}, {"a": "all"}, {"b": "selected"}
        self.disc(owners=("a", "b"), app_mode=True).urls()
        self.assertEqual(self.msgs("discovered")[0]["installations"], "a:all:2,b:selected:1")

    def test_pat_mode_has_no_installations_field(self):
        self.disc().urls()
        self.assertNotIn("installations", self.msgs("discovered")[0])

    def test_chunking_at_the_length_limit(self):
        self.gh.installs = {"o": [f"o/repo-number-{i:03d}" for i in range(200)]}
        for i in (0, 99, 199):
            self.gh.add("o", f"repo-number-{i:03d}", i + 1, reviewed=("rev",))
        got = self.urls(self.disc(app_mode=True))
        self.assertEqual(got, [UF % ("o", f"repo-number-{i:03d}", i + 1) for i in (0, 99, 199)])
        self.assertGreater(len(self.gh.queries), 2)
        self.assertTrue(all(len(q) <= 1500 for q in self.gh.queries))
        qualifiers = [t for q in self.gh.queries for t in re.findall(r"repo:\S+?(?=\)|\s|$)", q)]
        self.assertEqual(len(qualifiers), 200)

    def test_zero_selected_repositories_search_nothing(self):
        self.gh.installs = {"o": []}
        self.gh.add("o", "r", 1, reviewed=("rev",))
        urls, err, _ = self.disc(app_mode=True).urls()
        self.assertEqual((urls, err, self.gh.queries), ([], None, []))

    def test_malformed_or_foreign_names_never_reach_a_query(self):
        bad = ["o/x repo:evil/y", "p/other", "o/a:b", "noslash", "o/", "o/ok"]
        self.gh.installs = {"o": bad}
        self.disc(app_mode=True).urls()
        self.assertEqual({t for q in self.gh.queries for t in re.findall(r"repo:[^\s)]+", q)}, {"repo:o/ok"})
        self.assertFalse([q for q in self.gh.queries if "evil" in q or "p/other" in q])

    def test_pat_mode_is_unfiltered(self):
        self.gh.add("o", "any", 1, reviewed=("rev",))
        self.assertEqual(self.urls(self.disc()), [UF % ("o", "any", 1)])
        self.assertFalse([c for c in self.gh.calls if c.startswith("/installation")])
        self.assertNotIn("outside_installation", self.msgs("discovered")[0])


class Rules(Base):
    def test_each_rule_alone(self):
        self.gh.add("o", "r", 1, requested=("rev",))  # review requested from a permit login: a candidate (the permit gate decides)
        self.gh.add("o", "r", 2, author="bot")
        self.gh.add("o", "r", 3, reviewed=("rev",))
        self.gh.add("o", "r", 4, author="dependabot[bot]")
        self.gh.add("o", "r", 5)  # matches nothing
        self.assertEqual(self.urls(self.disc(authors=("bot",))), [UF % ("o", "r", 1), UF % ("o", "r", 2), UF % ("o", "r", 3)])
        self.assertEqual(self.urls(self.disc(authors=(author_term("dependabot[bot]"),))), [UF % ("o", "r", 1), UF % ("o", "r", 3), UF % ("o", "r", 4)])
        self.assertEqual(self.urls(self.disc()), [UF % ("o", "r", 1), UF % ("o", "r", 3)])  # the permit-login rule is always on

    def test_review_request_to_a_permit_login_is_discovered(self):
        # owner, 2026-12-30: a review request plus a `/autoreview <sha>` comment is all it takes; the permit gate (worklist) still decides
        self.gh.add("o", "r", 1, requested=("rev",))
        self.gh.add("o", "r", 2, requested=("rev",), reviewed=("rev",))
        self.gh.add("o", "r", 3, requested=("other",))
        self.assertEqual(self.urls(self.disc(authors=("bot",))), [UF % ("o", "r", 1), UF % ("o", "r", 2)])

    def test_union_dedup_and_order_by_number(self):
        self.gh.add("o", "r", 2, requested=("rev",), author="bot", reviewed=("rev",))
        self.gh.add("o", "r", 1, author="bot")
        self.gh.add("o", "s", 7, author="bot")
        got = self.urls(self.disc(authors=("bot",)))
        self.assertEqual(got, [UF % ("o", "r", 1), UF % ("o", "r", 2), UF % ("o", "s", 7)])

    def test_one_query_per_rule_per_owner_with_the_filters(self):
        d = self.disc(owners=("o", "p"), authors=("a", "app/dependabot"))
        d.urls()
        self.assertEqual(len(self.gh.queries), 2 * 3)  # one query per rule per owner
        for q in self.gh.queries:
            for t in ("is:pr", "is:open", "archived:false", "-label:review-dismissed", "-label:automated-review/skipped"):
                self.assertIn(t, q.split())
        self.assertEqual(sorted({t for q in self.gh.queries for t in q.split() if t.startswith("user:")}), ["user:o", "user:p"])
        self.assertIn("author:app/dependabot", {t for q in self.gh.queries for t in q.split()})

    def test_filters(self):
        self.gh.add("o", "r", 1, reviewed=("rev",), labels=("review-dismissed",))
        self.gh.add("o", "r", 2, reviewed=("rev",), draft=True)
        self.gh.add("o", "r", 6, reviewed=("rev",), labels=("automated-review/skipped",))
        self.gh.add("o", "r", 3, reviewed=("rev",), archived=True)
        self.gh.add("o", "r", 4, reviewed=("rev",))
        self.gh.add("evil", "r", 5, reviewed=("rev",))
        self.assertEqual(self.urls(self.disc()), [UF % ("o", "r", 4)])

    def test_agent_labels_one_query(self):
        done, cases = ("agent/done",), {}
        for n, kw in enumerate((dict(reviewed=("rev",), labels=done, draft=True), dict(reviewed=("rev",), labels=done),
                                dict(reviewed=("rev",), labels=("agent/working",)), dict(reviewed=("rev",), labels=("agent/question",)),
                                dict(reviewed=("rev",), labels=("agent/done", "agent/working")), dict(reviewed=("rev",), labels=("agent/bogus",)),
                                dict(reviewed=("rev",), draft=True), dict(reviewed=("rev",))), 1):
            self.gh.add("o", "r", n, **kw)
        self.assertEqual(self.urls(self.disc()), [UF % ("o", "r", n) for n in (1, 2, 8)])  # done (draft or ready) and the plain ready PR, once each
        qs = self.gh.queries
        self.assertEqual(len(qs), 1)
        self.assertIn("(draft:false OR label:agent/done)", qs[0])
        self.assertTrue({"-label:agent/working", "-label:agent/question", "is:pr", "is:open", "archived:false", "-label:review-dismissed", "-label:automated-review/skipped", "user:o", "(review-requested:rev", "reviewed-by:rev", "commenter:rev)"} <= set(qs[0].split()))
        self.assertEqual(len(self.msgs("unusable agent labels, treated as not reviewable")), 1)  # the unknown label passes the query; agent/working+done does not

    def test_multi_repo_scope_is_an_or_group_with_advanced_search(self):
        self.gh.installs = {"o": ["o/a", "o/b"]}
        self.gh.add("o", "a", 1, reviewed=("rev",))
        self.gh.add("o", "b", 2, reviewed=("rev",))
        self.assertEqual(self.urls(self.disc(app_mode=True)), [UF % ("o", "a", 1), UF % ("o", "b", 2)])
        self.assertIn("(repo:o/a OR repo:o/b)", self.gh.queries[0])
        self.assertTrue(self.gh.advanced and all(self.gh.advanced))
        self.assertTrue(all("advanced_search=true" in c for c in self.gh.calls if "/search/" in c))

    def test_owner_check_after_the_search(self):
        self.gh.leak_owner = True
        self.gh.add("evil", "r", 5, reviewed=("rev",))
        self.gh.add("O", "r", 6, reviewed=("rev",))  # owner case differs from the allowlist entry: allowed
        self.assertEqual(self.urls(self.disc(owners=("o",))), [UF % ("O", "r", 6)])

    def test_pagination(self):
        for n in range(1, 251):
            self.gh.add("o", "r", n, reviewed=("rev",))
        got = self.urls(self.disc())
        self.assertEqual(len(got), 250)
        self.assertEqual(len(self.gh.queries), 3)
        self.assertTrue(all("per_page=100" in c for c in self.gh.calls if "/search/" in c))

    def test_cap_warning(self):
        for n in range(1, 1100):
            self.gh.add("o", "r", n, reviewed=("rev",))
        got = self.urls(self.disc())
        self.assertEqual(len(got), 1000)
        self.assertEqual(len(self.msgs("search hit the 1000 result cap, later PRs are not listed")), 1)

    def test_no_rules_warns_once_and_finds_nothing(self):
        self.gh.add("o", "r", 1, reviewed=("rev",), labels=("automated-review",))
        d = self.disc(permits=())
        d.urls()
        self.now[0] += 500
        d.urls()
        self.assertEqual([m["level"] for m in self.msgs("discovery has no rules: nothing is found (ORCH_AUTHOR_LOGINS, ORCH_PERMIT_LOGINS)")], ["warning"])
        self.assertEqual((d.urls()[0], self.gh.queries), ([], []))

    def test_permit_logins_are_reviewed_by_rules_and_the_label_is_not_one(self):
        self.gh.add("o", "r", 1, labels=("automated-review",))
        d = self.disc(authors=("bot",), permits=("Rev", "app/helper"))
        self.assertEqual(d.urls()[0], [])
        terms = {t for q in self.gh.queries for t in q.split()}
        self.assertTrue({"author:bot", "(review-requested:Rev", "reviewed-by:Rev", "commenter:Rev)", "(review-requested:helper", "reviewed-by:helper", "commenter:helper)"} <= terms)
        self.assertFalse([t for t in terms if t.startswith("label:automated-review") and t != "label:automated-review/skipped" and not t.startswith("-")])

    def test_a_commenter_only_pr_is_found(self):
        self.gh.add("o", "r", 1, commented=("rev",))
        self.assertEqual(self.urls(self.disc()), [UF % ("o", "r", 1)])

    def test_bad_names(self):
        for owners in (("o x",), ("o label:x",), (), ("-",), ("a/b",)):
            with self.assertRaises(ValueError):
                self.disc(owners=owners)
        with self.assertRaises(ValueError):
            author_term("x y")
        problems = []
        self.assertEqual(parse_logins("a, app/dependabot ,dependabot[bot],,b c, App/X", "ORCH_AUTHOR_LOGINS", problems), ["a", "app/dependabot", "app/X"])
        self.assertEqual(len(problems), 1)
        self.assertIn("ORCH_AUTHOR_LOGINS", problems[0])


class Cache(Base):
    def test_interval(self):
        self.gh.add("o", "r", 1, reviewed=("rev",))
        d = self.disc(interval_s=120)
        self.assertEqual(d.urls()[2], True)
        calls = len(self.gh.calls)
        self.now[0] += 119
        self.gh.add("o", "r", 2, reviewed=("rev",))
        urls, err, fresh = d.urls()
        self.assertEqual((urls, err, fresh, len(self.gh.calls)), ([UF % ("o", "r", 1)], None, False, calls))
        self.now[0] += 2
        urls, err, fresh = d.urls()
        self.assertEqual((len(urls), err, fresh), (2, None, True))

    def test_failed_refresh_keeps_the_previous_list(self):
        self.gh.add("o", "r", 1, reviewed=("rev",))
        d = self.disc(interval_s=120)
        d.urls()
        self.now[0] += 121
        self.gh.fail_search = True
        urls, err, fresh = d.urls()
        self.assertEqual((urls, fresh), ([UF % ("o", "r", 1)], True))
        self.assertEqual((err.step, err.reason), ("search", "github_api_error"))
        n = len(self.gh.calls)
        self.now[0] += 10  # inside the failure retry window: no new call, the error is not fresh (so not counted again)
        urls, err2, fresh = d.urls()
        self.assertEqual((urls, err2 is err, fresh, len(self.gh.calls)), ([UF % ("o", "r", 1)], True, False, n))
        self.now[0] += 25  # past the 30 s retry, before the 120 s interval
        self.gh.fail_search = False
        urls, err, fresh = d.urls()
        self.assertEqual((err, fresh), (None, True))

    def test_first_failure_has_an_empty_list(self):
        self.gh.fail_search = True
        self.assertEqual(self.disc().urls()[0], [])

    def test_one_failing_page_fails_the_refresh_whole(self):
        for n in range(1, 151):
            self.gh.add("o", "r", n, reviewed=("rev",))
        d = self.disc()
        d.urls()
        real = self.gh.get
        self.now[0] += 500

        def flaky(path, step, owner=""):
            if "page=2" in path:
                raise StepError("search", "github_api_error", "boom")
            return real(path, step, owner)
        self.gh.get = flaky
        urls, err, _ = d.urls()
        self.assertEqual(len(urls), 150)  # the earlier complete list, not page 1 alone
        self.assertIsNotNone(err)

    def test_incomplete_results_is_a_failure(self):
        self.gh.add("o", "r", 1, reviewed=("rev",))
        self.gh.incomplete = True
        urls, err, _ = self.disc().urls()
        self.assertEqual((urls, err.reason), ([], "github_api_error"))


class Order(Base):
    def stack(self):
        for n, head, base in ((5, "a", "main"), (3, "b", "a"), (4, "c", "b"), (9, "z", "main"), (2, "y", "main")):
            self.gh.add("o", "r", n, reviewed=("rev",), head=head, base=base)

    def test_bottom_first_within_a_stack_then_number(self):
        self.stack()
        # 2 and 9 stand alone; 5 <- 3 <- 4 is a stack rooted at 5: the stack stays together, ranked by its root's number
        self.assertEqual([int(u.rsplit("/", 1)[1]) for u in self.urls(self.disc())], [2, 5, 3, 4, 9])

    def test_fork_branch_and_unlisted_parent_are_no_stack(self):
        self.gh.add("o", "r", 1, reviewed=("rev",), head="a", head_repo="fork/r")
        self.gh.add("o", "r", 2, reviewed=("rev",), head="b", base="a")
        self.gh.add("o", "r", 3, reviewed=("rev",), head="c", base="gone")
        self.assertEqual([int(u.rsplit("/", 1)[1]) for u in self.urls(self.disc())], [1, 2, 3])

    def test_cycle_does_not_loop(self):
        self.gh.add("o", "r", 1, reviewed=("rev",), head="a", base="b")
        self.gh.add("o", "r", 2, reviewed=("rev",), head="b", base="a")
        self.assertEqual(len(self.urls(self.disc())), 2)

    def test_lookup_failure_falls_back_to_number_order(self):
        self.stack()
        self.gh.fail_pulls = True
        d = self.disc()
        urls, err, _ = d.urls()
        self.assertEqual(([int(u.rsplit("/", 1)[1]) for u in urls], err), ([2, 3, 4, 5, 9], None))  # not a failed refresh
        self.assertEqual(len(self.msgs("stack order unavailable, PR number order")), 1)

    def test_single_candidate_repo_needs_no_lookup(self):
        self.gh.add("o", "r", 1, reviewed=("rev",))
        self.gh.add("o", "s", 1, reviewed=("rev",))
        self.urls(self.disc())
        self.assertEqual([c for c in self.gh.calls if "/pulls?" in c], [])

    def test_repos_sorted_and_deterministic(self):
        self.gh.add("o", "b", 1, reviewed=("rev",))
        self.gh.add("o", "a", 9, reviewed=("rev",))
        first = self.urls(self.disc())
        self.assertEqual(first, [UF % ("o", "a", 9), UF % ("o", "b", 1)])
        self.assertEqual(first, self.urls(self.disc()))


class WatcherModes(W.Base):
    """The Watcher with a Discovery: `search` (no file), `both` (file as explicit includes), failure semantics, metrics."""

    def setUp(self):
        super().setUp()
        self.sgh = FakeSearchGH()

    def watch(self, file_urls=None, owners=("o",), **kw):
        d = Discovery(self.sgh, owners, ("bot",), 120, clock=lambda: self.now[0], log=Log(Scanner([]), self.buf))
        if file_urls is not None:
            self.file.write_text("\n".join(file_urls), encoding="utf-8")
        cfg = W.Config("t", self.tmp, "i", "p", "pol", post=True)
        deps = type("D", (), {"github": self.gh})()
        return Watcher(cfg, deps, Log(Scanner([]), self.buf), self.file if file_urls is not None else None, owners, 60, 2, 1.0, self.review,
                       lambda: self.now[0], lambda fn: fn(), discovery=d)

    def poll_ok(self, w):
        return "\nautoreview_last_poll_success_timestamp_seconds " in w.metrics.render()

    def test_search_mode_needs_no_file(self):
        for n in (1, 2):
            self.gh.set(n)
            self.sgh.add("o", "r", n, author="bot")
        w = self.watch()
        w.tick()
        self.assertEqual(self.calls, [1, 2])
        self.assertTrue(self.poll_ok(w))
        out = w.metrics.render()
        self.assertIn('autoreview_discovered_prs{repo="o/r"} 2', out)
        self.assertEqual([m for m in self.msgs("worklist unreadable")], [])

    def test_both_is_the_union_without_duplicates(self):
        for n in (1, 2, 3):
            self.gh.set(n)
        self.sgh.add("o", "r", 2, author="bot")
        self.sgh.add("o", "r", 3, author="bot")
        w = self.watch([W.U % 1, W.U % 3])  # 3 is in both
        w.tick()
        self.assertEqual(self.calls, [2, 3, 1])  # discovered (in order) first, then file-only
        self.assertIn('autoreview_discovered_prs{repo="o/r"} 2', w.metrics.render())

    def test_dismissed_in_the_file_is_still_skipped(self):
        self.gh.set(1, labels=("review-dismissed",))
        w = self.watch([W.U % 1])
        w.tick()
        self.assertEqual((self.calls, self.reasons()), ([], ["dismissed"]))

    def test_failed_search_keeps_previous_list_and_does_not_advance_the_poll(self):
        self.gh.set(1)
        self.sgh.add("o", "r", 1, author="bot")
        w = self.watch()
        w.tick()
        first = w.metrics.render()
        self.assertTrue(self.poll_ok(w))
        self.gh.set(1, sha="s2")  # a new head: due again, so the kept list is used
        self.now[0] += 500
        self.sgh.fail_search = True
        w2 = w
        w2.metrics.series["autoreview_last_poll_success_timestamp_seconds"].clear()
        w2.tick()
        self.assertEqual(self.calls, [1, 1])
        self.assertFalse(self.poll_ok(w2))
        self.assertIn('autoreview_pr_read_failures_total{step="search",reason="github_api_error"} 1', w2.metrics.render())
        self.assertEqual(len(self.msgs("search failed, previous list kept")), 1)
        self.now[0] += 5  # inside the retry window: not counted again, poll still not advanced
        w2.tick()
        self.assertIn('autoreview_pr_read_failures_total{step="search",reason="github_api_error"} 1', w2.metrics.render())
        self.assertFalse(self.poll_ok(w2))
        self.now[0] += 60
        self.sgh.fail_search = False
        w2.tick()
        self.assertTrue(self.poll_ok(w2))
        self.assertIn("autoreview_prs", first)

    def test_unreadable_file_in_both_mode_still_blocks_the_poll(self):
        self.gh.set(1)
        self.sgh.add("o", "r", 1, author="bot")
        w = self.watch([W.U % 1])
        self.file.unlink()
        w.tick()
        self.assertEqual(self.calls, [])
        self.assertFalse(self.poll_ok(w))
        self.assertEqual(len(self.msgs("worklist unreadable")), 1)

    def test_stack_lookup_fallback_is_counted_once_per_refresh(self):
        self.sgh.add("o", "r", 1, author="bot")
        self.sgh.add("o", "r", 2, author="bot")
        self.sgh.fail_pulls = True
        w = self.watch()
        w.tick()
        line = 'autoreview_pr_read_failures_total{step="search",reason="github_api_error"} 1'
        self.assertIn(line, w.metrics.render())
        w.tick()  # cached tick: not counted again
        self.assertIn(line, w.metrics.render())
        self.assertTrue(self.poll_ok(w))  # a degraded order is not a failed poll

    def test_discovered_gauge_zeroed_when_a_repo_drops_out(self):
        self.gh.set(1)
        self.sgh.add("o", "r", 1, author="bot")
        w = self.watch()
        w.tick()
        self.sgh.prs.clear()
        self.now[0] += 500
        w.tick()
        self.assertIn('autoreview_discovered_prs{repo="o/r"} 0', w.metrics.render())


class Env(unittest.TestCase):
    BASE = {"GITHUB_TOKEN": F.TOKEN, "OPENSHELL_IMAGE": "i", "OPENSHELL_PROVIDER": "p", "OPENSHELL_POLICY": "q"}

    def run_cli(self, env, argv=()):
        buf = io.StringIO()
        seen = {}

        def fake_watch(cfg, deps, log, path, owners, poll_s, max_parallel, grace_s, health_port, discovery=None):
            seen.update(path=path, discovery=discovery, owners=owners)
            return 0
        deps = F.build(__import__("tempfile").mkdtemp())[1]
        with mock.patch.dict(os.environ, {**self.BASE, **env}, clear=True), mock.patch.object(cli, "_watch", fake_watch):
            rc = cli.main(list(argv), deps=deps, stream=buf)
        return rc, buf.getvalue(), seen

    def test_file_mode_is_unchanged(self):
        rc, _, seen = self.run_cli({"ORCH_WATCH_FILE": "/c/prs.txt"})
        self.assertEqual((rc, seen["path"], seen["discovery"]), (0, "/c/prs.txt", None))
        rc, _, seen = self.run_cli({"ORCH_DISCOVERY": "file", "ORCH_WATCH_FILE": "/c/prs.txt", "ORCH_AUTHOR_LOGINS": "x"})
        self.assertEqual((rc, seen["discovery"]), (0, None))
        rc, out, _ = self.run_cli({})
        self.assertEqual(rc, 2)  # neither --pr nor a file

    def test_search_mode_needs_no_file_and_ignores_the_baked_in_one(self):
        rc, _, seen = self.run_cli({"ORCH_DISCOVERY": "search", "ORCH_REVIEW_REQUESTED_LOGIN": "jewzaam", "ORCH_AUTHOR_LOGINS": "thelenorith,dependabot[bot]"})
        self.assertEqual((rc, seen["path"]), (0, ""))
        d = seen["discovery"]
        self.assertEqual((d.authors, d.interval_s), (("thelenorith", "app/dependabot"), 120.0))
        rc, _, seen = self.run_cli({"ORCH_DISCOVERY": "search", "ORCH_WATCH_FILE": "/c/prs.txt"}, ["--watch", "/c/prs.txt"])
        self.assertEqual((rc, seen["path"], seen["discovery"] is not None), (0, "", True))

    def test_permit_logins_default_to_the_review_request_login(self):
        _, _, seen = self.run_cli({"ORCH_DISCOVERY": "search", "ORCH_REVIEW_REQUESTED_LOGIN": "jewzaam"})
        self.assertEqual(seen["discovery"].permits, ("jewzaam",))
        _, _, seen = self.run_cli({"ORCH_DISCOVERY": "search", "ORCH_REVIEW_REQUESTED_LOGIN": "jewzaam", "ORCH_PERMIT_LOGINS": "a,b"})
        self.assertEqual(seen["discovery"].permits, ("a", "b"))
        _, _, seen = self.run_cli({"ORCH_DISCOVERY": "search"})
        self.assertEqual(seen["discovery"].permits, ())

    def test_both_keeps_the_file(self):
        rc, _, seen = self.run_cli({"ORCH_DISCOVERY": "both", "ORCH_WATCH_FILE": "/c/prs.txt", "ORCH_SEARCH_INTERVAL_S": "300"})
        self.assertEqual((rc, seen["path"], seen["discovery"].interval_s), (0, "/c/prs.txt", 300.0))

    def test_bad_values_exit_2_naming_the_variable(self):
        for env, name in (({"ORCH_DISCOVERY": "magic"}, "ORCH_DISCOVERY"),
                          ({"ORCH_DISCOVERY": "search", "ORCH_ALLOWED_OWNERS": "ok,bad owner"}, "ORCH_ALLOWED_OWNERS"),
                          ({"ORCH_DISCOVERY": "search", "ORCH_ALLOWED_OWNERS": "o label:x"}, "ORCH_ALLOWED_OWNERS"),
                          ({"ORCH_DISCOVERY": "search", "ORCH_AUTHOR_LOGINS": "a,b c"}, "ORCH_AUTHOR_LOGINS"),
                          ({"ORCH_DISCOVERY": "search", "ORCH_PERMIT_LOGINS": "a,b c"}, "ORCH_PERMIT_LOGINS"),
                          ({"ORCH_DISCOVERY": "search", "ORCH_REVIEW_REQUESTED_LOGIN": "x:y"}, "ORCH_REVIEW_REQUESTED_LOGIN"),
                          ({"ORCH_DISCOVERY": "search", "ORCH_SEARCH_INTERVAL_S": "2"}, "ORCH_SEARCH_INTERVAL_S"),
                          ({"ORCH_DISCOVERY": "search", "ORCH_SEARCH_INTERVAL_S": "soon"}, "ORCH_SEARCH_INTERVAL_S")):
            rc, out, seen = self.run_cli(env)
            self.assertEqual(rc, 2, env)
            self.assertIn(name, out)
            self.assertEqual(seen, {})

    def test_empty_rules_start_and_warn_once(self):
        rc, out, seen = self.run_cli({"ORCH_DISCOVERY": "search"})
        self.assertEqual(rc, 0)
        self.assertEqual(out.count("discovery has no rules"), 1)

    def test_one_shot_pr_stays_one_shot_in_search_mode(self):
        rc, out, seen = self.run_cli({"ORCH_DISCOVERY": "search"}, ["--pr", "https://example.com/x"])
        self.assertEqual(rc, 2)
        self.assertIn("--pr or --watch", out)


if __name__ == "__main__":
    unittest.main()
