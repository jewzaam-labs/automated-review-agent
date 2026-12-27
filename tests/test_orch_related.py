import json
import shutil
import tempfile
import unittest
from pathlib import Path

import orch_fakes as F
from orchestrator import clone as clone_mod
from orchestrator import outputs, related
from orchestrator.errors import StepError
from orchestrator.proc import Result
from orchestrator.run import run_review

OWNERS = ("o", "dep")
ADMIT = lambda o, r: ("", 0)  # noqa: E731
WORKFLOW = """jobs:
  a:
    steps:
      - uses: actions/checkout@v4
      - uses: ./.github/actions/local
      - uses: docker://alpine:3
      - uses: dep/lib/.github/workflows/x.yml@v1
      - uses: "dep/act@0123456789abcdef0123456789abcdef01234567"  # pinned
      - uses: o/r/sub@main
  b:
    uses: dep/lib/.github/workflows/y.yml@v2
"""
PIP = """[project]
dependencies = ["tool @ git+https://github.com/dep/tool.git@v3", "x @ git+https://github.com/dep/bare#egg=x", "y @ git+https://github.com/other/z@main"]
"""
YAML = """# image: ghcr.io/dep/commented:1
spec:
  image: ghcr.io/dep/img:1.2
  X_IMAGE: "ghcr.io/dep/nested/app@sha256:%s"
  t: ghcr.io/${NAME}/z:1
  u: ghcr.io/other/img:1
""" % ("a" * 64)
DOCKER = "FROM --platform=linux/amd64 ghcr.io/dep/base:9 AS b\nFROM python:3\n"


def tree(root, files):
    for rel, text in files.items():
        p = Path(root) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


class Parsers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_each_rule(self):
        tree(self.tmp, {".github/workflows/ci.yml": WORKFLOW, "pyproject.toml": PIP, "requirements-dev.txt": "git+https://github.com/dep/rq@abc\n",
                        "deploy/k.yaml": YAML, "Containerfile": DOCKER, "other.yml": "uses: dep/ignored@v1\n"})
        got = {(c, o, n, r) for c, o, n, r in related.candidates(Path(self.tmp))}
        self.assertEqual({x for x in got if x[0] == "workflow"}, {
            ("workflow", "actions", "checkout", "v4"), ("workflow", "dep", "lib", "v1"), ("workflow", "dep", "act", "0123456789abcdef0123456789abcdef01234567"),
            ("workflow", "o", "r", "main"), ("workflow", "dep", "lib", "v2")})
        self.assertEqual({x for x in got if x[0] == "pip"}, {("pip", "dep", "tool", "v3"), ("pip", "dep", "bare", ""), ("pip", "other", "z", "main"),
                                                              ("pip", "dep", "rq", "abc")})
        self.assertEqual({x for x in got if x[0] == "image"}, {("image", "dep", "img", "1.2"), ("image", "dep", "nested/app", "sha256:" + "a" * 64),
                                                                ("image", "other", "img", "1")})
        self.assertEqual({x for x in got if x[0] == "dockerfile"}, {("dockerfile", "dep", "base", "9")})

    def test_filter_dedupe_self_depth_and_submodules(self):
        tree(self.tmp, {".github/workflows/ci.yml": WORKFLOW, "pyproject.toml": PIP, "deploy/k.yaml": YAML,
                        "vendor/sub/.git": "gitdir: ../../.git/modules/sub", "vendor/sub/.github/workflows/z.yml": "uses: dep/fromsub@v1\n"})
        labels = {("dep", "img", "1.2"): ("dep/lib-src", "b" * 40), ("dep", "nested/app", "sha256:" + "a" * 64): ("dep/lib", "")}

        def resolve(o, i, t):
            if (o, i, t) not in labels:
                raise related.Unresolved("no_label")
            return labels[(o, i, t)]
        found, by_case, skipped, conflicts = related.discover(Path(self.tmp), "o/r", OWNERS, resolve)
        self.assertEqual(found["dep/lib"], ("v1", "workflow"))  # first ref wins (workflow v1 before v2 and before the image)
        self.assertEqual(found["dep/act"], ("0123456789abcdef0123456789abcdef01234567", "workflow"))
        self.assertEqual(found["dep/tool"], ("v3", "pip"))
        self.assertEqual(found["dep/bare"], ("", "pip"))
        self.assertEqual(found["dep/lib-src"], ("b" * 40, "image"))  # the image's revision label is the ref
        self.assertNotIn("dep/fromsub", found)  # submodule tree is not scanned
        self.assertNotIn("o/r", found)
        self.assertNotIn("actions/checkout", found)
        self.assertEqual(sorted(conflicts), ["dep/lib", "dep/lib"])  # v2 and the image's (empty) ref differ from v1
        self.assertEqual(by_case, {"workflow": 2, "pip": 2, "image": 1})
        self.assertGreaterEqual(skipped["owner"], 2)  # actions/, other/
        self.assertEqual(skipped["self"], 1)

    def test_unresolved_image_is_skipped_and_counted(self):
        tree(self.tmp, {"k.yml": "image: ghcr.io/dep/img:1\n"})

        def resolve(o, i, t):
            raise related.Unresolved("no_label")
        found, _, skipped, _ = related.discover(Path(self.tmp), "o/r", OWNERS, resolve)
        self.assertEqual((found, skipped), ({}, {"no_label": 1}))


def oci_http(labels, index=True, calls=None):
    manifest = {"config": {"digest": "sha256:" + "c" * 64}}

    def http(url, headers):
        calls.append((url, headers)) if calls is not None else None
        if "/token?" in url:
            return 200, b'{"token": "anon"}'
        if url.endswith("/manifests/1.2"):
            return 200, json.dumps({"manifests": [
                {"digest": "sha256:" + "e" * 64, "platform": {"os": "unknown", "architecture": "unknown"}},
                {"digest": "sha256:" + "d" * 64, "platform": {"os": "linux", "architecture": "arm64"}},
                {"digest": "sha256:" + "f" * 64, "platform": {"os": "linux", "architecture": "amd64"}}]} if index else manifest).encode()
        if url.endswith("/manifests/sha256:" + "f" * 64):
            return 200, json.dumps(manifest).encode()
        if url.endswith("/blobs/sha256:" + "c" * 64):
            return 200, json.dumps({"config": {"Labels": labels}}).encode()
        return 404, b""
    return http


class Oci(unittest.TestCase):
    def test_label_maps_image_to_a_differently_named_repo(self):
        calls = []
        labels = {"org.opencontainers.image.source": "https://github.com/dep/other-name.git", "org.opencontainers.image.revision": "9" * 40}
        self.assertEqual(related.oci_source("dep", "img", "1.2", oci_http(labels, calls=calls)), ("dep/other-name", "9" * 40))
        self.assertIn("scope=repository:dep%2Fimg:pull", calls[0][0])
        self.assertTrue(any("manifests/sha256:" + "f" * 64 in u for u, _ in calls))  # the linux/amd64 entry
        self.assertEqual(calls[-1][1]["Authorization"], "Bearer anon")

    def test_plain_manifest_and_no_revision(self):
        labels = {"org.opencontainers.image.source": "https://github.com/dep/x"}
        self.assertEqual(related.oci_source("dep", "img", "1.2", oci_http(labels, index=False)), ("dep/x", ""))

    def test_missing_label_and_errors(self):
        with self.assertRaises(related.Unresolved) as c:
            related.oci_source("dep", "img", "1.2", oci_http({}))
        self.assertEqual(c.exception.args[0], "no_label")
        with self.assertRaises(related.Unresolved) as c:
            related.oci_source("dep", "img", "9.9", oci_http({}))
        self.assertEqual(c.exception.args[0], "image_http_404")
        with self.assertRaises(related.Unresolved) as c:
            related.oci_source("dep", "img", "1.2", oci_http({"org.opencontainers.image.source": "https://gitlab.com/a/b"}))
        self.assertEqual(c.exception.args[0], "label_not_github")


class OciLogging(unittest.TestCase):  # I0
    def lookup(self, http):
        buf = __import__("io").StringIO()
        log = F.Log(F.Scanner([F.TOKEN]), buf)
        with self.assertRaises(related.Unresolved) as c:
            related.oci_source("dep", "img", "1.2", http, log)
        return c.exception.args[0], [json.loads(x) for x in buf.getvalue().splitlines()]

    def test_http_status_is_the_reason_and_logged_once(self):
        why, lines = self.lookup(lambda url, h: (429, b""))
        self.assertEqual(why, "image_http_429")
        self.assertEqual([(x["level"], x["image"], x.get("status"), x["reason"]) for x in lines], [("warning", "dep/img:1.2", 429, "image_http_429")])

    def test_network_error_is_image_network(self):
        def http(url, h):
            raise TimeoutError("slow")
        why, lines = self.lookup(http)
        self.assertEqual((why, len(lines), lines[0]["reason"]), ("image_network", 1, "image_network"))


class Submodules(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_vetting_tokens_and_recursion(self):
        (self.tmp / ".gitmodules").write_text('[submodule "a"]\n\tpath = libs/a\n\turl = https://github.com/dep/a.git\n'
                                              '[submodule "b"]\n\tpath = libs/b\n\turl = https://github.com/evil/b.git\n'
                                              '[submodule "c"]\n\tpath = libs/c\n\turl = git@github.com:dep/c.git\n'
                                              '[submodule "d"]\n\tpath = ../up\n\turl = https://github.com/dep/d\n'
                                              '[submodule "e"]\n\tpath = libs/e\n\turl = ../e\n'
                                              '[submodule "f"]\n\tpath = libs/f\n\turl = https://github.com/dep/gone\n')
        tmp = self.tmp

        class R:
            calls, envs = [], []

            def run(self, argv, *, timeout, env=None, cwd=None):
                self.calls.append((argv, str(cwd)))
                self.envs.append(env)
                if argv[-1] == "libs/f":
                    return Result(1, "", "not found")
                if argv[-1] == "libs/a":
                    (Path(cwd) / "libs/a").mkdir(parents=True)
                    (Path(cwd) / "libs/a/.gitmodules").write_text('[submodule "n"]\n\tpath = n\n\turl = https://github.com/other/n\n[submodule "m"]\n\tpath = m\n\turl = https://github.com/dep/m\n')
                return Result(0)
        r = R()
        asked = []
        res = clone_mod.init_submodules(r, None, F.Scanner([F.TOKEN]), tmp, "o", lambda o, n: asked.append((o, n)) or "tok-" + o, OWNERS)
        self.assertEqual(asked, [("dep", "a"), ("dep", "m"), ("o", "e"), ("dep", "gone")])
        self.assertEqual(res["initialised"], 3)
        self.assertEqual(res["skipped"], {"url_not_allowed": 3, "unreadable": 1})  # evil/b, c (ssh), other/n; ../up is dropped unseen
        self.assertTrue(all(a[0][:2] == ["git", "-c"] and "--depth" in a[0] and "--init" in a[0] for a in r.calls))
        self.assertTrue(all("GIT_CONFIG_VALUE_0" in e and "tok-" not in " ".join(a[0]) for e, a in zip(r.envs, r.calls)))
        self.assertTrue(r.calls[1][1].endswith("a"))  # the nested one runs inside the submodule

    def _run(self, gitmodules):
        (self.tmp / ".gitmodules").write_text(gitmodules)

        class R:
            calls = []

            def run(self, argv, *, timeout, env=None, cwd=None):
                self.calls.append(argv)
                return Result(0)
        r = R()
        return r, clone_mod.init_submodules(r, None, F.Scanner([F.TOKEN]), self.tmp, "o", lambda o, n: "tok", OWNERS)

    def test_submodule_failure_is_logged_with_path_url_and_tail(self):
        import io
        (self.tmp / ".gitmodules").write_text('[submodule "a"]\n\tpath = libs/a\n\turl = https://github.com/dep/a\n[submodule "b"]\n\tpath = libs/b\n\turl = https://evil/x\n')

        class Bad:
            def run(self, argv, *, timeout, env=None, cwd=None):
                return Result(1, "", "fatal: no such remote")
        log = F.Log(F.Scanner([F.TOKEN]), io.StringIO())
        res = clone_mod.init_submodules(Bad(), log, F.Scanner([F.TOKEN]), self.tmp, "o", lambda o, n: "tok", OWNERS)
        self.assertEqual(res["skipped"], {"unreadable": 1, "url_not_allowed": 1})
        w = [x for x in map(json.loads, log.stream.getvalue().splitlines()) if x["level"] == "warning"]
        nf = [x for x in w if x["msg"] == "submodule not fetched"]
        self.assertEqual([(x["path"], x["url"]) for x in nf], [("libs/a", "https://github.com/dep/a")])
        self.assertIn("no such remote", json.dumps(nf))
        self.assertEqual([x["path"] for x in w if x["msg"] == "submodule skipped"], ["libs/b"])

    def test_credentials_in_submodule_url_never_reach_the_log(self):
        import io
        (self.tmp / ".gitmodules").write_text('[submodule "x"]\n\tpath = libs/x\n\turl = https://bob:hunter2pass@evil.example/x.git\n')
        log = F.Log(F.Scanner([F.TOKEN]), io.StringIO())
        res = clone_mod.init_submodules(None, log, F.Scanner([F.TOKEN]), self.tmp, "o", lambda o, n: "tok", OWNERS)
        self.assertEqual(res["skipped"], {"url_not_allowed": 1})
        out = log.stream.getvalue()
        self.assertNotIn("hunter2pass", out)
        self.assertNotIn("bob:", out)
        self.assertIn("evil.example/x.git", out)

    def test_duplicate_path_or_name_is_ambiguous(self):
        r, res = self._run('[submodule "good"]\n\tpath = libs/x\n\turl = https://github.com/dep/a\n'
                           '[submodule "other"]\n\tpath = libs/x\n\turl = https://github.com/dep/private\n'
                           '[submodule "same"]\n\tpath = libs/y\n\turl = https://github.com/dep/a\n'
                           '[submodule "same"]\n\tpath = libs/y\n\turl = https://github.com/dep/private\n')
        self.assertEqual(r.calls, [])
        self.assertEqual(res, {"initialised": 0, "skipped": {"ambiguous": 3}})

    def test_fetch_pins_vetted_url(self):
        r, res = self._run('[submodule "a"]\n\tpath = libs/a\n\turl = https://github.com/dep/a.git\n')
        self.assertEqual(res["initialised"], 1)
        self.assertIn("submodule.a.url=https://github.com/dep/a.git", r.calls[0])

    def test_strip_walks_into_submodule_dirs(self):
        sub = self.tmp / "vendor" / "sub"
        tree(sub, {".git": "gitdir: ../../.git/modules/sub", "CLAUDE.md": "x", ".claude/settings.json": "{}", "deep/AGENTS.md": "x", "keep.py": "1"})
        (self.tmp / ".git").mkdir()
        (self.tmp / ".git" / "CLAUDE.md").write_text("pruned")
        n = clone_mod.strip_agent_config(self.tmp)
        self.assertEqual(n, 3)
        self.assertEqual(sorted(p.name for p in sub.rglob("*") if p.is_file()), [".git", "keep.py"])
        self.assertTrue((self.tmp / ".git" / "CLAUDE.md").exists())


class DropContext(unittest.TestCase):
    def test_only_findings_about_context_are_dropped(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        f = tmp / "f.json"
        loc = lambda p: [{"path": p, "line": "1"}]  # noqa: E731
        f.write_text(json.dumps({"findings": [
            {"id": "A", "severity": "critical", "title": "t", "locations": loc("../../context/dep/lib/x.py")},
            {"id": "B", "severity": "critical", "title": "t", "locations": loc("/sandbox/context/dep/lib/x.py")},
            {"id": "C", "severity": "important", "title": "t", "locations": loc("src/a.py")},
            {"id": "D", "severity": "important", "title": "t", "locations": loc("src/a.py") + loc("/sandbox/context/dep/lib/x.py")},
            {"id": "E", "severity": "suggestion", "title": "t", "locations": loc("context/dep/lib/own-dir.py")},
            {"id": "F", "severity": "suggestion", "title": "t"}]}))
        self.assertEqual(outputs.drop_context(f, "/sandbox/source/r"), 2)
        self.assertEqual([x["id"] for x in json.loads(f.read_text())["findings"]], ["C", "D", "E", "F"])


class GitFake(F.FakeRunner):
    """The PR repo's checkout carries a workflow that uses dep/lib; every checkout also plants agent config and a symlink-free tree."""

    def _git(self, argv, cwd):
        res = super()._git(argv, cwd)
        if argv[1] == "checkout" and Path(cwd).name == "r":
            tree(cwd, {".github/workflows/ci.yml": "      - uses: dep/lib/.github/workflows/x.yml@v1\n      - uses: dep/private@v1\n      - uses: actions/checkout@v4\n"})
        if argv[1] == "fetch" and "dep/private" in " ".join(argv + [str(cwd)]).replace("\\", "/"):
            return Result(128, "", "repository not found")
        return res


class Pipeline(unittest.TestCase):
    def test_related_repo_is_cloned_stripped_uploaded_beside_the_checkout(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        seen = {}

        class Spy(GitFake):
            def run(self, argv, **kw):
                if argv[:3] == ["openshell", "sandbox", "upload"] and argv[-1] == "/sandbox":
                    ctx = Path(argv[-2])
                    seen["tree"] = sorted(p.relative_to(ctx).as_posix() for p in ctx.rglob("*") if p.is_file())
                return super().run(argv, **kw)
        cfg, deps, log, buf, runner, poster = F.build(tmp, runner=Spy())
        cfg.allowed_owners = ("o", "dep")
        out = run_review(cfg, deps, F.URL, log)
        self.assertTrue(out.ok, buf.getvalue())
        self.assertEqual(seen["tree"], ["dep/lib/src/a.py"])  # .git removed, agent config stripped (fail closed), nothing from the PR repo
        line = [r for r in F.records(buf) if r["msg"] == "related"][0]
        self.assertEqual((line["repos"], line["count"]), (["dep/lib"], 1))
        self.assertEqual(json.loads(line["by_case"]), {"workflow": 1})
        self.assertEqual(json.loads(line["skipped"]), {"owner": 1, "unreadable": 1})

    def test_size_budget_skips_by_size_not_count(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        tree(tmp / "pr", {".github/workflows/ci.yml": "- uses: dep/one@v1\n- uses: dep/two@v1\n"})
        log = F.Log(F.Scanner([F.TOKEN]), __import__("io").StringIO())
        runner = F.FakeRunner()
        got = related.build_context(runner, log, F.Scanner([F.TOKEN]), lambda o, r: F.TOKEN, OWNERS, tmp / "pr", "o/r", tmp / "ctx", None, 0, ADMIT)
        self.assertEqual(got, [])  # a repo that does not fit the byte budget is skipped
        got = related.build_context(runner, log, F.Scanner([F.TOKEN]), lambda o, r: F.TOKEN, OWNERS, tmp / "pr", "o/r", tmp / "ctx2", None, 10_000_000, ADMIT)
        self.assertEqual(got, ["dep/one", "dep/two"])


def info_of(repos):
    def info(o, r):
        d = repos.get(f"{o}/{r}")
        if d is None:
            raise StepError("clone", "github_api_error", "404")
        return d
    return info


class Admission(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = F.Log(F.Scanner([F.TOKEN]), __import__("io").StringIO())

    def ctx(self, workflow, repos, self_slug="o/r", max_bytes=10_000_000):
        tree(self.tmp / "pr", {".github/workflows/ci.yml": workflow})
        runner = F.FakeRunner()
        got = related.build_context(runner, self.log, F.Scanner([F.TOKEN]), lambda o, r: F.TOKEN, OWNERS, self.tmp / "pr", self_slug, self.tmp / "ctx", None,
                                    max_bytes, related.make_admit(info_of(repos), self_slug))
        return got, runner

    def skipped(self):
        return json.loads(json.loads(self.log.stream.getvalue().splitlines()[-1])["skipped"])

    def test_private_related_repo_only_into_private_same_owner_pr_repo(self):
        wf = "- uses: dep/priv@v1\n"
        pub, priv = {"private": False, "size": 1}, {"private": True, "size": 1}
        got, runner = self.ctx(wf, {"o/r": pub, "dep/priv": priv})
        self.assertEqual(got, [])  # public PR repo
        self.assertEqual((runner.calls, self.skipped()), ([], {"private": 1}))
        self.assertEqual(self.ctx(wf, {"o/r": priv, "dep/priv": priv})[0], [])  # private but another owner
        self.assertEqual(self.ctx(wf, {"dep/r": priv, "dep/priv": priv}, "dep/r")[0], ["dep/priv"])  # private, same owner
        self.assertEqual(self.ctx(wf, {"dep/priv": priv}, "dep/r")[0], [])  # PR repo lookup fails: treated as public

    def test_api_failure_is_unreadable_not_a_failed_review(self):
        self.assertEqual(self.ctx("- uses: dep/gone@v1\n", {"o/r": {"private": False}})[0], [])
        self.assertEqual(self.skipped(), {"unreadable": 1})

    def test_failed_lookup_is_logged_once_with_status_and_class(self):  # I1
        def info(o, r):
            if r == "gone":
                raise StepError("clone", "github_api_error", "GET /repos/dep/gone answered 404")
            raise OSError("down")
        admit = related.make_admit(info, "o/r", self.log)
        self.assertEqual(admit("dep", "gone"), ("unreadable", 0))
        self.assertEqual(admit("dep", "gone"), ("unreadable", 0))  # cached: no second line
        self.assertEqual(admit("dep", "net"), ("unreadable", 0))
        lines = [json.loads(x) for x in self.log.stream.getvalue().splitlines()]
        self.assertEqual([(x["level"], x["repo"], x["error"], x.get("status")) for x in lines],
                         [("warning", "dep/gone", "StepError", 404), ("warning", "dep/net", "OSError", None)])

    def test_admit_reasons_and_size(self):
        admit = related.make_admit(info_of({"o/r": {"private": False, "size": 1}, "dep/p": {"private": True, "size": 1}, "dep/big": {"private": False, "size": 2048},
                                            "dep/odd": {"size": 1}}), "o/r")
        self.assertEqual(admit("dep/p".split("/")[0], "p"), ("private", 0))
        self.assertEqual(admit("dep", "gone"), ("unreadable", 0))
        self.assertEqual(admit("dep", "odd"), ("unreadable", 0))  # no boolean `private`: never assume public
        self.assertEqual(admit("dep", "big"), ("", 2048 * 1024))

    def test_api_size_skips_before_fetch(self):
        got, runner = self.ctx("- uses: dep/big@v1\n", {"dep/big": {"private": False, "size": 2048}}, max_bytes=1_000_000)
        self.assertEqual(got, [])
        self.assertEqual((runner.calls, self.skipped()), ([], {"too_large": 1}))  # nothing was run: no init, no fetch

    def test_dot_names_are_rejected_and_do_not_abort(self):
        tree(self.tmp / "pr", {".github/workflows/ci.yml": "- uses: dep/../x@v1\n- uses: dep/.hid@v1\n- uses: dep/.@v1\n"})
        found, _, skipped, _ = related.discover(self.tmp / "pr", "o/r", OWNERS, None)
        self.assertEqual((found, skipped.get("bad_name")), ({}, 3))  # dep/.. (from dep/../x), dep/.hid, dep/.

    def test_oserror_in_clone_is_unreadable(self):
        (self.tmp / "ctx" / "dep").mkdir(parents=True)
        (self.tmp / "ctx" / "dep" / "lib").write_text("a file where the directory goes")
        self.assertEqual(self.ctx("- uses: dep/lib@v1\n", {"dep/lib": {"private": False, "size": 1}})[0], [])
        self.assertEqual(self.skipped(), {"unreadable": 1})

    def warnings(self):
        return [x for x in map(json.loads, self.log.stream.getvalue().splitlines()) if x["level"] == "warning"]

    def test_clone_failure_is_logged_with_step_reason_and_tail(self):
        tree(self.tmp / "pr", {".github/workflows/ci.yml": "- uses: dep/lib@v1\n"})

        class Bad:
            def run(self, argv, *, timeout, env=None, cwd=None):
                return Result(1, "", "fatal: repository not found")
        got = related.build_context(Bad(), self.log, F.Scanner([F.TOKEN]), lambda o, r: F.TOKEN, OWNERS, self.tmp / "pr", "o/r", self.tmp / "ctx", None,
                                    10_000_000, related.make_admit(info_of({"dep/lib": {"private": False, "size": 1}}), "o/r"))
        self.assertEqual((got, self.skipped()), ([], {"unreadable": 1}))
        w = [x for x in self.warnings() if x["msg"] == "related repo not fetched"]
        self.assertEqual(len(w), 1)
        self.assertEqual((w[0]["repo"], w[0]["step"]), ("dep/lib", "clone"))
        self.assertIn("repository not found", json.dumps(w[0]))

    def test_oserror_in_clone_is_logged_with_class(self):
        (self.tmp / "ctx" / "dep").mkdir(parents=True)
        (self.tmp / "ctx" / "dep" / "lib").write_text("x")
        self.ctx("- uses: dep/lib@v1\n", {"dep/lib": {"private": False, "size": 1}})
        w = [x for x in self.warnings() if x["msg"] == "related repo not fetched"]
        self.assertEqual([(x["repo"], x["error"]) for x in w], [("dep/lib", "FileExistsError")])

    def test_private_and_too_large_skips_are_logged(self):
        self.ctx("- uses: dep/priv@v1\n", {"o/r": {"private": False}, "dep/priv": {"private": True}})
        self.ctx("- uses: dep/big@v1\n", {"dep/big": {"private": False, "size": 2048}}, max_bytes=1000)
        self.assertEqual([(x["repo"], x["reason"]) for x in self.warnings() if x["msg"] == "related repo not fetched"],
                         [("dep/priv", "private"), ("dep/big", "too_large")])


if __name__ == "__main__":
    unittest.main()
