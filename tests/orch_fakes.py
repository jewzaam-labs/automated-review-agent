"""Fakes for the orchestrator tests: no network, no real git, no real openshell."""
import base64
import io
import json
import pathlib
import sys
import tarfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator.github import GitHub  # noqa: E402
from orchestrator.logs import Log  # noqa: E402
from orchestrator.proc import Result  # noqa: E402
from orchestrator.run import Config, Deps  # noqa: E402
from orchestrator.scan import Scanner  # noqa: E402

TOKEN = "zQ8vK2mP9xL4nR7tY1wB5cD3"
SHA = "a" * 40
URL = "https://github.com/o/r/pull/7"


def b64(s):
    return base64.b64encode(s.encode()).decode()


def make_tar(files, extra=None) -> bytes:
    """files: {name: text}; extra: list of (TarInfo, bytes-or-None) added as given."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for name, text in files.items():
            data = text.encode()
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
        for ti, data in extra or []:
            t.addfile(ti, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


FINDINGS = json.dumps({"findings": [{"id": "C0", "title": "t", "severity": "critical"}]})
GOOD_FILES = {"Findings-review-pr-7.json": FINDINGS, "Findings-review-pr-7.md": "#### C0: t\nbody\n", "03-apply.json": '{"verify": "PASS"}'}


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeRunner:
    """Plays git and openshell. `statuses` is the sequence the recipe status call answers; `log_text` is recipe.log."""

    def __init__(self, files=None, statuses=("running", "done 0"), log_text="", gateway_ok=True, create_ok=True,
                 plant_in_git_config="", tar=None, stats=None, threads=(), gh_fail=False, delete_ok=True, turns_tar=None):
        self.calls, self.envs, self.timeouts = [], [], []
        self.delete_ok = delete_ok
        self.files = GOOD_FILES if files is None else files
        self.statuses, self.log_text = list(statuses), log_text
        self.gateway_ok, self.create_ok, self.plant = gateway_ok, create_ok, plant_in_git_config
        self.tar = tar if tar is not None else make_tar(self.files)
        self.stats = stats
        ledger = {k: v for k, v in self.files.items() if k in ("turns.jsonl", "costs.json")}
        self.turns_tar = turns_tar if turns_tar is not None else make_tar(ledger)
        self.deleted = 0
        self.threads, self.gh_fail = list(threads), gh_fail  # GraphQL reviewThreads nodes
        self.replies = []  # (comment_id, body) of rebuttals posted through gh

    def run(self, argv, *, timeout, env=None, cwd=None):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        self.envs.append(env or {})
        self.timeouts.append(timeout)
        if argv[0] == "git":
            return self._git(argv, cwd)
        if argv[0] == "gh":
            return self._gh(argv)
        text = " ".join(argv)
        if argv[:3] == ["openshell", "sandbox", "list"]:
            return Result(0, "{}") if self.gateway_ok else Result(1, "", "connection refused")
        if argv[:3] == ["openshell", "sandbox", "delete"]:
            self.deleted += 1
            return Result(0) if self.delete_ok else Result(1, "", "not found")
        if argv[:3] == ["openshell", "sandbox", "create"]:
            return Result(0) if self.create_ok else Result(1, "", "boom")
        if argv[:3] == ["openshell", "sandbox", "upload"]:
            return Result(0)
        if "setsid" in text:
            return Result(0)
        if "kill -0" in text:
            return Result(0, (self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]) + "\n")
        if "/sandbox/run/recipe.log" in text and "tail -n" in text:
            return Result(0, self.log_text)
        if "out-stats.json" in text:
            return Result(0, self.stats or json.dumps({"files": len(self.files), "bytes": sum(len(v) for v in self.files.values())}))
        if "turns.jsonl costs.json" in text:  # fetch_turns: only the cost ledger, never the review outputs
            return Result(0, base64.b64encode(self.turns_tar).decode())
        if "tar -cf" in text:
            return Result(0, base64.b64encode(self.tar).decode())
        return Result(1, "", "unexpected: " + text[:80])

    def _gh(self, argv):
        if self.gh_fail:
            return Result(1, "", "gh: HTTP 502")
        if "graphql" in argv:
            nodes = {"reviewThreads": {"nodes": self.threads, "pageInfo": {"hasNextPage": False, "endCursor": None}}}
            return Result(0, json.dumps({"data": {"repository": {"pullRequest": nodes}}}))
        if "POST" in argv:
            self.replies.append((argv[4].split("/")[-2], [a for a in argv if a.startswith("body=")][0][5:]))
            return Result(0, json.dumps({"html_url": "https://github.com/o/r/pull/7#discussion_r1"}))
        return Result(1, "", "unexpected gh call")

    def _git(self, argv, cwd):
        cwd = pathlib.Path(cwd)
        sub = argv[1]
        if sub == "init":
            (cwd / ".git").mkdir(exist_ok=True)
            (cwd / ".git" / "config").write_text("[core]\n\tbare = false\n" + (f"[http]\n\textraheader = {self.plant}\n" if self.plant else ""))
        elif sub == "checkout":
            for rel in ("src/a.py", "CLAUDE.md", "src/AGENTS.md", "src/.claude/settings.json", ".cursor/rules"):
                (cwd / rel).parent.mkdir(parents=True, exist_ok=True)
                (cwd / rel).write_text("x")
        elif sub == "rev-parse":
            return Result(0, SHA + "\n")
        return Result(0)


class FakePoster:
    def __init__(self, payload=None):
        self.payload = payload or {"body": "Automated review ... jewzaam-reviews", "comments": []}
        self.build_calls, self.post_calls, self.token_seen = 0, 0, []
        self.timeouts = []
        self.findings_seen = []  # the findings file as post-review.py would read it

    def build(self, pr_url, sha, findings, token, cwd, timeout=300, log=None):
        self.build_calls += 1
        self.timeouts.append(timeout)
        self.findings_seen.append(json.loads(pathlib.Path(findings).read_text(encoding="utf-8")))
        self.token_seen.append(token)
        return self.payload

    def post(self, pr_url, sha, findings, token, cwd, timeout=300, log=None):
        self.post_calls += 1
        self.timeouts.append(timeout)


def make_http(state="open", reviews=None, head=SHA, repos=None):
    """repos: {"owner/repo": {"private": bool, "size": KB}} for GET /repos/{owner}/{repo}; any other repo is public and tiny."""
    def http(url, headers):
        path = url.split("api.github.com")[1]
        if path.endswith("/pulls/7"):
            return 200, json.dumps({"head": {"sha": head, "repo": {"full_name": "o/r"}}, "base": {"ref": "main"}, "title": "T\nitle",
                                    "body": "body", "state": state, "draft": False}).encode()
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "repos":
            d = (repos or {}).get(f"{parts[2]}/{parts[3]}", {"private": False, "size": 1})
            return (200, json.dumps(d).encode()) if d else (404, b"")
        if path == "/user":
            return 200, b'{"login": "bot"}'
        if "/reviews" in path:
            return 200, json.dumps(reviews or []).encode()
        return 404, b""
    return http


GOOD_REVIEW = [{"user": {"login": "bot"}, "commit_id": SHA, "state": "COMMENTED", "body": "using [jewzaam-reviews](x)"}]


def build(tmp, post=False, runner=None, poster=None, http=None, deadline_s=7200, token=TOKEN):
    clock = FakeClock()
    runner = runner or FakeRunner()
    poster = poster or FakePoster()
    scanner = Scanner([token])
    buf = io.StringIO()
    log = Log(scanner, buf)
    cfg = Config(token, pathlib.Path(tmp), "img", "prov", "pol.yaml", "gw", deadline_s, 50_000_000, 30, False, post, "/nonexistent")
    deps = Deps(runner, GitHub(token, http or make_http()), poster, scanner, clock.sleep, clock)
    return cfg, deps, log, buf, runner, poster


def records(buf):
    return [json.loads(ln) for ln in buf.getvalue().splitlines()]
