"""GitHub App authentication: JWT shape, installation token cache and refresh, per-call use, scanner registration, PAT fallback, expiry gauge.
No network, no real key: a fake signer and a fake http."""
import base64
import calendar
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import orch_fakes as F
from orchestrator import cli
from orchestrator import worklist as W
from orchestrator.appauth import AppTokens, REFRESH_WITHIN_S, openssl_signer
from orchestrator.errors import StepError
from orchestrator.github import GitHub
from orchestrator.logs import Log
from orchestrator.post import Poster
from orchestrator.run import Config, run_review
from orchestrator.scan import Scanner
from orchestrator.threads import Threads

T0 = 1_800_000_000
EXPIRY = "autoreview_github_token_expiry_timestamp_seconds"
PEM = "-----BEGIN RSA PRIVATE KEY-----\nTESTKEYLINEONEabcdefghijklmnop\nTESTKEYLINETWOqrstuvwxyz012345\n-----END RSA PRIVATE KEY-----\n"


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Clock:
    def __init__(self):
        self.t = float(T0)

    def __call__(self):
        return self.t


class FakeApi:
    """api.github.com as the App endpoints answer: (url, headers, method, data) -> (status, body)."""

    def __init__(self, clock, slug="rev-bot", install_status=200, token_status=201):
        self.clock, self.slug, self.install_status, self.token_status = clock, slug, install_status, token_status
        self.calls, self.minted = [], 0

    def __call__(self, url, headers, method=None, data=None, timeout=60):
        path = url.split("api.github.com")[1]
        self.calls.append((method or "GET", path, headers.get("Authorization")))
        if path == "/app":
            return 200, json.dumps({"slug": self.slug}).encode()
        if path.endswith("/installation"):
            return self.install_status, json.dumps({"id": 42, "repository_selection": "selected"} if self.install_status == 200 else {"message": "Not Found"}).encode()
        if path.endswith("/access_tokens"):
            if self.token_status != 201:
                return self.token_status, json.dumps({"message": "A JSON web token could not be decoded"}).encode()
            self.minted += 1
            return 201, json.dumps({"token": f"ghs_minted{self.minted:02d}xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "expires_at": iso(self.clock.t + 3600)}).encode()
        return 404, b"{}"

    def paths(self):
        return [(m, p) for m, p, _ in self.calls]


def provider(clock=None, api=None, scanner=None, key_file="", **kw):
    clock = clock or Clock()
    api = api or FakeApi(clock)
    signer = lambda msg: b"fake-signature-" + str(len(msg)).encode()  # noqa: E731
    return AppTokens("12345", key_file or "/nonexistent-key", http=api, signer=signer, clock=clock, scanner=scanner, **kw), clock, api


class Jwt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key = os.path.join(self.tmp, "key.pem")
        with open(self.key, "w") as f:
            f.write(PEM)

    def test_claims_and_header(self):
        p, clock, _ = provider(key_file=self.key)
        head, claims, sig = p.jwt().split(".")
        self.assertEqual(json.loads(unb64(head)), {"alg": "RS256", "typ": "JWT"})
        c = json.loads(unb64(claims))
        self.assertEqual(c["iss"], "12345")
        self.assertEqual(c["iat"], T0 - 60)  # 60 s in the past, per the docs
        self.assertLessEqual(c["exp"] - c["iat"], 600)  # at most 10 minutes
        self.assertGreater(c["exp"], T0)
        self.assertTrue(sig)

    def test_jwt_and_key_reach_the_scanner(self):
        sc = Scanner([])
        p, *_ = provider(scanner=sc, key_file=self.key)
        jwt = p.jwt()
        self.assertEqual(sc.hit("log " + jwt), "secret value")
        self.assertIsNotNone(sc.hit("x TESTKEYLINEONEabcdefghijklmnop y"))
        self.assertIsNotNone(sc.hit(base64.b64encode(b"TESTKEYLINETWOqrstuvwxyz012345").decode()))

    def test_unreadable_key_is_a_github_api_error_without_path_or_text(self):
        p, *_ = provider(key_file=os.path.join(self.tmp, "missing.pem"))
        with self.assertRaises(StepError) as cm:
            p.token("o", "r")
        self.assertEqual(cm.exception.reason, "github_api_error")
        self.assertNotIn("missing.pem", cm.exception.detail)


class Tokens(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key = os.path.join(self.tmp, "key.pem")
        with open(self.key, "w") as f:
            f.write(PEM)

    def mk(self, **kw):
        return provider(key_file=self.key, **kw)

    def test_discovers_installation_then_mints_with_jwt(self):
        p, clock, api = self.mk()
        t = p.token("o", "r")
        self.assertTrue(t.startswith("ghs_minted01"))
        self.assertEqual(api.paths(), [("GET", "/repos/o/r/installation"), ("POST", "/app/installations/42/access_tokens")])
        self.assertTrue(all(a.startswith("Bearer eyJ") for _, _, a in api.calls) or all(a.startswith("Bearer ") for _, _, a in api.calls))

    def test_cached_until_ten_minutes_remain_then_refreshed(self):
        p, clock, api = self.mk()
        first = p.token("o", "r")
        clock.t = T0 + 3600 - REFRESH_WITHIN_S  # exactly 10 minutes left: still good
        self.assertEqual(p.token("o", "r"), first)
        self.assertEqual(api.minted, 1)
        clock.t += 1  # 599 s left: replaced
        second = p.token("o", "r")
        self.assertNotEqual(second, first)
        self.assertEqual(api.minted, 2)
        self.assertEqual([x for x in api.paths() if x[1].endswith("/installation")], [("GET", "/repos/o/r/installation")])  # id cached per owner

    def test_failed_refresh_inside_the_window_keeps_the_still_valid_token(self):
        p, clock, api = self.mk()
        first = p.token("o", "r")
        clock.t = T0 + 3600 - 60  # inside the refresh window, token still valid
        api.token_status = 500
        self.assertEqual(p.token("o", "r"), first)
        clock.t = T0 + 3600 + 1  # expired: the failure is real
        with self.assertRaises(StepError):
            p.token("o", "r")

    def test_installation_is_per_owner_and_a_fixed_id_skips_discovery(self):
        p, clock, api = self.mk()
        p.token("o", "r")
        p.token("o", "other")  # same owner: no second lookup, same token
        p.token("o2", "r")
        self.assertEqual([x for x in api.paths() if x[1].endswith("/installation")], [("GET", "/repos/o/r/installation"), ("GET", "/repos/o2/r/installation")])
        self.assertEqual(api.minted, 2)
        p2, _, api2 = self.mk(installation_id="7")
        p2.token("o", "r")
        self.assertEqual(api2.paths(), [("POST", "/app/installations/7/access_tokens")])

    def test_selection_comes_from_the_installation_object_and_is_empty_with_a_fixed_id(self):
        p, _, api = self.mk()
        self.assertEqual(p.selection("o"), "")  # nothing looked up yet
        p.token("o", None)
        self.assertEqual(p.selection("O"), "selected")
        p2, _, _ = self.mk(installation_id="7")
        p2.token("o", None)
        self.assertEqual(p2.selection("o"), "")

    def test_mint_logs_granted_permissions_never_the_token(self):
        class A(FakeApi):
            def __call__(self, url, headers, method=None, data=None, timeout=60):
                st, body = super().__call__(url, headers, method, data)
                if url.endswith("/access_tokens"):
                    d = json.loads(body)
                    d.update(permissions={"contents": "write", "pull_requests": "write", "bad key!": "write", "issues": "x"}, repository_selection="all")
                    body = json.dumps(d).encode()
                return st, body
        clock = Clock()
        p, _, _ = self.mk(clock=clock, api=A(clock))
        got = []
        p.on_info = lambda msg, **f: got.append((msg, f))
        tok = p.token("o", "r")
        self.assertEqual(got, [("installation token minted", {"owner": "o", "installation_id": "42", "repository_selection": "all",
                                                              "permissions": {"contents": "write", "pull_requests": "write"}})])
        self.assertNotIn(tok, json.dumps(got))

    def test_every_minted_token_is_registered_with_the_scanner(self):
        sc = Scanner([])
        p, clock, api = self.mk(scanner=sc)
        a = p.token("o", "r")
        clock.t += 3000
        b = p.token("o", "r")
        for t in (a, b):
            self.assertEqual(sc.hit("log " + t), "secret value")
            self.assertEqual(sc.hit(F.b64("x-access-token:" + t)), "secret base64")

    def test_expired_tokens_and_jwts_leave_the_scanner_so_it_stays_bounded(self):
        sc = Scanner([])
        p, clock, api = self.mk(scanner=sc)
        a = p.token("o", "r")
        j = p.jwt()
        base = len(sc.needles)
        for _ in range(5):
            clock.t += 3600  # past the hour of the previous token and the 10 minutes of the previous JWT
            p.token("o", "r")
            p.jwt()
        self.assertLessEqual(len(sc.needles), base + 60)  # a handful of live secrets, not one more dozen per mint
        self.assertNotIn(a, sc.needles)  # expired token dropped
        self.assertNotIn(j, sc.needles)

    def test_earliest_expiry_ignores_tokens_that_already_expired(self):
        p, clock, _ = self.mk()
        b = []
        p.on_mint = b.append
        p.token("b", "r")
        clock.t += 3700  # b's token is past its hour; owner a keeps refreshing
        p.token("a", "r")
        self.assertGreater(b[-1], clock.t)  # the gauge follows a, not b's past expiry
        self.assertGreater(p.earliest_expiry(), clock.t)

    def test_failures_are_github_api_error_with_detail_and_no_secret(self):
        for kw, text in (({"install_status": 404}, "installation answered 404"), ({"token_status": 401}, "access_tokens answered 401")):
            clock = Clock()
            p, *_ = provider(clock=clock, api=FakeApi(clock, **kw), key_file=self.key)
            with self.assertRaises(StepError) as cm:
                p.token("o", "r", "clone")
            self.assertEqual((cm.exception.step, cm.exception.reason), ("clone", "github_api_error"))
            self.assertIn(text, cm.exception.detail)
            self.assertNotIn("eyJ", cm.exception.detail)

    def test_login_is_slug_bot_from_get_app(self):
        p, _, api = self.mk()
        self.assertEqual(p.login(), "rev-bot[bot]")
        p.login()
        self.assertEqual(api.paths(), [("GET", "/app")])  # cached


class PerCallUse(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key = os.path.join(self.tmp, "key.pem")
        with open(self.key, "w") as f:
            f.write(PEM)

    def test_github_rest_uses_the_current_token_each_call_and_never_calls_user(self):
        p, clock, api = provider(key_file=self.key)
        seen = []

        def http(url, headers, method=None, data=None):
            path = url.split("api.github.com")[1]
            seen.append((path, headers["Authorization"]))
            return 200, json.dumps({"login": "x"}).encode() if path == "/user" else b"[]"
        gh = GitHub("", http, tokens=p)
        self.assertEqual(gh.me(), "rev-bot[bot]")
        gh.get("/repos/o/r/pulls/7/reviews", "post")
        clock.t += 3500  # an hour-long review later
        gh.get("/repos/o/r/pulls/7/reviews", "post")
        tokens = [a for _, a in seen]
        self.assertEqual(len(set(tokens)), 2)
        self.assertTrue(tokens[0].startswith("Bearer ghs_minted01") and tokens[1].startswith("Bearer ghs_minted02"))
        self.assertNotIn("/user", [x for x, _ in seen])

    def test_label_write_with_unmintable_token_fails_softly(self):
        clock = Clock()
        p, *_ = provider(clock=clock, api=FakeApi(clock, token_status=401), key_file=self.key)
        _, fail = GitHub("", lambda *a, **k: (200, b"{}"), tokens=p).set_state("o", "r", 7, "ready")
        self.assertTrue(fail)

    def test_threads_gh_env_follows_the_provider(self):
        p, clock, _ = provider(key_file=self.key)
        runner = F.FakeRunner()
        th = Threads(runner, Scanner([]), lambda: p.token("o", "r"), mock.Mock(cap=lambda s: s, expired=lambda: False), None)
        for _ in range(2):
            try:
                th._gh(["api", "x"])  # the fake runner answers exit 1: only the env matters here
            except Exception:  # noqa: BLE001
                pass
            clock.t += 3500
        gh_envs = [e for c, e in zip(runner.calls, runner.envs) if c[0] == "gh"]
        self.assertNotEqual(gh_envs[0]["GH_TOKEN"], gh_envs[1]["GH_TOKEN"])
        self.assertEqual(gh_envs[1]["GH_TOKEN"], gh_envs[1]["GITHUB_TOKEN"])

    def test_review_asks_the_provider_at_each_use(self):
        n = []

        class Rolling:
            def token(self, owner, repo, step="clone"):
                n.append(step)
                return f"rolling{len(n):02d}" + "Z" * 20

            def login(self, step="post"):
                return "bot[bot]"
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        reviews = [{"user": {"login": "bot[bot]"}, "commit_id": F.SHA, "state": "COMMENTED", "body": "jewzaam-reviews"}]
        cfg, deps, log, buf, runner, poster = F.build(tmp, post=True)
        cfg.token, cfg.tokens = "", Rolling()
        posted = []
        poster.post = lambda pr_url, sha, findings, token, cwd, **k: posted.append(token)
        deps.github = GitHub("", F.make_http(reviews=reviews), tokens=cfg.tokens)
        out = run_review(cfg, deps, F.URL, log)
        self.assertTrue(out.ok, out)
        self.assertEqual(len(posted), 1)
        self.assertNotIn(posted[0], poster.token_seen)  # the dry-run build and the post each asked for their own token
        git_tokens = {base64.b64decode(e["GIT_CONFIG_VALUE_0"].split()[-1]).decode() for c, e in zip(runner.calls, runner.envs) if c[0] == "git"}
        self.assertTrue(all(t.startswith("x-access-token:rolling") for t in git_tokens))
        self.assertTrue(all(t.startswith("rolling") for t in poster.token_seen))
        self.assertNotIn(F.TOKEN, poster.token_seen)

    def test_poster_passes_on_behalf_of_only_for_an_app(self):
        p = Poster(F.FakeRunner(), Scanner([]), "/x", on_behalf_of=lambda: "rev-bot[bot]")
        argv = p._argv("u", "s", "f", [])
        self.assertEqual(argv[argv.index("--on-behalf-of") + 1], "rev-bot[bot]")
        self.assertNotIn("--on-behalf-of", Poster(F.FakeRunner(), Scanner([]), "/x")._argv("u", "s", "f", []))


class SearchNeedsNoRepo(unittest.TestCase):
    """GET /search/issues has no repo in its path: App mode uses the queried owner's own installation token."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key = os.path.join(self.tmp, "app.key")
        with open(self.key, "w") as f:
            f.write(PEM)
        self.bad = set()  # owners whose search answers 500

    def _http(self, seen, org_404=()):
        def http(url, headers, method=None, data=None, timeout=60):
            path = url.split("api.github.com")[1]
            if path.startswith("/orgs/") and path.split("/")[2] in org_404:
                return 404, b'{"message": "Not Found"}'
            if path.endswith("/installation"):
                return 200, json.dumps({"id": {"a": 1, "b": 2}[path.split("/")[2]]}).encode()
            if path.endswith("/access_tokens"):
                n = path.split("/")[3]
                return 201, json.dumps({"token": f"ghs_tok{n}xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "expires_at": iso(T0 + 3600)}).encode()
            if path.startswith("/search/issues"):
                q = path.split("q=")[1].split("&")[0]
                owner = "a" if "user:a" in q else "b"
                seen.append((owner, headers["Authorization"]))
                if owner in self.bad:
                    return 500, b"{}"
                return 200, json.dumps({"items": [{"html_url": f"https://github.com/{owner}/r/pull/1", "pull_request": {}}]}).encode()
            raise AssertionError(path)
        return http

    def _disc(self, http, owners=("a", "b"), app=True):
        from orchestrator.discover import Discovery
        tokens = provider(clock=Clock(), api=http, key_file=self.key)[0] if app else None  # one fake serves the App and the REST calls
        return Discovery(GitHub("", http, tokens=tokens), owners, (), 120.0, clock=lambda: 0.0, permits=("rev",))

    def test_two_owners_each_use_their_own_installation_token(self):
        seen = []
        urls, err, _ = self._disc(self._http(seen)).urls()
        self.assertIsNone(err)
        self.assertEqual(urls, ["https://github.com/a/r/pull/1", "https://github.com/b/r/pull/1"])
        self.assertEqual(sorted(set(seen)), [("a", "Bearer ghs_tok1xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"), ("b", "Bearer ghs_tok2xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")])

    def test_user_account_owner_falls_back_to_the_users_installation_endpoint(self):
        calls = []
        inner = self._http([], org_404=("a",))

        def http(url, h, m=None, d=None, timeout=60):
            calls.append(url.split("api.github.com")[1])
            return inner(url, h, m, d)
        self.assertIsNone(self._disc(http, ("a",)).urls()[1])
        self.assertIn("/orgs/a/installation", calls)
        self.assertIn("/users/a/installation", calls)

    def test_one_owner_failing_keeps_the_other_and_reports_the_error(self):
        self.bad = {"a"}
        urls, err, _ = self._disc(self._http([])).urls()
        self.assertEqual(urls, ["https://github.com/b/r/pull/1"])
        self.assertEqual((err.step, err.reason), ("search", "github_api_error"))

    def test_pat_mode_is_unchanged(self):
        seen = []

        def http(url, headers, method=None, data=None, timeout=60):
            seen.append(headers["Authorization"])
            return 200, b'{"items": []}'
        urls, err, _ = self._disc(http, app=False).urls()
        self.assertEqual((urls, err, set(seen)), ([], None, {"Bearer "}))

    def test_a_pathless_get_without_owner_still_fails(self):
        p, _, _ = provider(key_file=self.key)
        with self.assertRaises(StepError):
            GitHub("", lambda *a, **k: (200, b"{}"), tokens=p).get("/search/issues?q=x", "search")


class Selection(unittest.TestCase):
    def run_cli(self, argv, env, deps=None):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            rc = cli.main(argv, deps=deps, stream=buf)
        return rc, buf

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key = os.path.join(self.tmp, "key.pem")
        with open(self.key, "w") as f:
            f.write(PEM)
        self.base = ["--pr", F.URL, "--work-dir", self.tmp, "--image", "i", "--provider", "p", "--policy", "q"]

    def test_pat_still_works_without_app_env(self):
        cfg, deps, *_ = F.build(self.tmp)
        rc, buf = self.run_cli(self.base, {"GITHUB_TOKEN": F.TOKEN}, deps)
        self.assertEqual(rc, 0, buf.getvalue())

    def test_app_env_needs_id_and_key_file_that_exists(self):
        for env in ({"GITHUB_APP_ID": "1"}, {"GITHUB_APP_PRIVATE_KEY_FILE": self.key}, {"GITHUB_APP_ID": "1", "GITHUB_APP_PRIVATE_KEY_FILE": "/no/such"}):
            rc, buf = self.run_cli(self.base, env)
            self.assertEqual(rc, 2)
            self.assertIn("GITHUB_APP", buf.getvalue())

    def test_app_wins_over_pat_and_no_token_is_required(self):
        cfg, deps, *_ = F.build(self.tmp)
        seen = {}
        orig = cli.run_review

        def spy(cfg, deps, pr, log):
            seen["tokens"], seen["token"] = cfg.tokens, cfg.token
            return orig(cfg, deps, pr, log)
        with mock.patch.object(cli, "run_review", spy):
            rc, buf = self.run_cli(self.base, {"GITHUB_APP_ID": "1", "GITHUB_APP_PRIVATE_KEY_FILE": self.key, "GITHUB_TOKEN": F.TOKEN}, deps)
        self.assertIsInstance(seen["tokens"], AppTokens)
        with mock.patch.object(cli, "run_review", spy):
            self.run_cli(self.base, {"GITHUB_APP_ID": "1", "GITHUB_APP_PRIVATE_KEY_FILE": self.key}, deps)
        self.assertIsInstance(seen["tokens"], AppTokens)  # accepted with no GITHUB_TOKEN at all
        self.assertEqual(seen["token"], "")

    def test_config_token_for_is_pat_without_provider(self):
        self.assertEqual(Config("pat", self.tmp, "i", "p", "q").token_for("o", "r"), "pat")


class Gauge(unittest.TestCase):
    def test_gauge_is_the_real_expires_at_of_minted_tokens(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        key = os.path.join(tmp, "k.pem")
        with open(key, "w") as f:
            f.write(PEM)
        p, clock, api = provider(key_file=key)
        cfg = Config("", __import__("pathlib").Path(tmp), "i", "p", "pol", post=True)
        cfg.tokens = p
        gh = mock.Mock()
        w = W.Watcher(cfg, type("D", (), {"github": gh})(), Log(Scanner([]), io.StringIO()), os.path.join(tmp, "prs.txt"), ("o",), 60, 2, 1.0, lambda *a: None,
                      lambda: 0, None)
        self.assertNotIn(EXPIRY + " ", w.metrics.render().split("TYPE " + EXPIRY)[1])
        p.token("o", "r")
        self.assertIn(f"{EXPIRY} {T0 + 3600}", w.metrics.render())
        clock.t += 3500
        p.token("o", "r")
        self.assertIn(f"{EXPIRY} {T0 + 3500 + 3600}", w.metrics.render())


@unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
class RealOpenssl(unittest.TestCase):
    def test_signature_verifies_and_key_is_not_in_argv(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        key, pub = os.path.join(tmp, "k.pem"), os.path.join(tmp, "p.pem")
        subprocess.run(["openssl", "genrsa", "-traditional", "-out", key, "2048"], capture_output=True, timeout=60) or None
        if not os.path.isfile(key) or os.path.getsize(key) == 0:
            subprocess.run(["openssl", "genrsa", "-out", key, "2048"], capture_output=True, timeout=60, check=True)
        subprocess.run(["openssl", "rsa", "-in", key, "-pubout", "-out", pub], capture_output=True, timeout=60, check=True)
        sc = Scanner([])
        p = AppTokens("1", key, http=None, scanner=sc)
        jwt = p.jwt()
        signing_input, sig = jwt.rsplit(".", 1)
        open(os.path.join(tmp, "m"), "wb").write(signing_input.encode())
        open(os.path.join(tmp, "s"), "wb").write(unb64(sig))
        r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", pub, "-signature", os.path.join(tmp, "s"), os.path.join(tmp, "m")], capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        with mock.patch("subprocess.run", wraps=subprocess.run) as spy:
            openssl_signer(key)(b"x")
        self.assertEqual(spy.call_args[0][0], ["openssl", "dgst", "-sha256", "-sign", key])  # the path only

    def test_bad_key_file_error_carries_no_openssl_output(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        bad = os.path.join(tmp, "bad.pem")
        open(bad, "w").write("not a key SECRETWORDSSECRETWORDS")
        with self.assertRaises(RuntimeError) as cm:
            openssl_signer(bad)(b"x")
        self.assertNotIn("SECRETWORDS", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
