"""GitHub REST over urllib. The token is only ever an Authorization header, in memory."""
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass

from .errors import StepError

PR_URL = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/(?!\.+/)([A-Za-z0-9_.-]+)/pull/(\d+)$")
DONE_STATES = ("COMMENTED", "CHANGES_REQUESTED", "APPROVED", "PENDING")
MARKER = "jewzaam-reviews"  # in the body of every review the plugin posts


@dataclass
class PRMeta:
    owner: str
    repo: str
    number: int
    head_sha: str
    base_ref: str
    title: str
    body: str
    state: str
    draft: bool
    head_repo: str
    url: str


def parse_pr_url(url: str):
    m = PR_URL.match((url or "").strip())
    if not m:
        raise ValueError("expected https://github.com/<owner>/<repo>/pull/<n>")
    return m.group(1), m.group(2), int(m.group(3))


def urllib_http(url, headers, timeout=60):
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


class GitHub:
    def __init__(self, token: str, http=urllib_http, api="https://api.github.com"):
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "automated-review-orchestrator"}
        self._http, self._api = http, api

    def get(self, path: str, step: str):
        try:
            status, body = self._http(self._api + path, self._headers)
            if status != 200:
                raise StepError(step, "github_api_error", f"GET {path.split('?')[0]} answered {status}")
            return json.loads(body)
        except StepError:
            raise
        except (OSError, ValueError) as e:  # URLError, timeouts, bad JSON
            raise StepError(step, "github_api_error", f"GET {path.split('?')[0]} failed: {type(e).__name__}")

    def pr_meta(self, owner: str, repo: str, number: int, step: str = "clone") -> PRMeta:
        d = self.get(f"/repos/{owner}/{repo}/pulls/{number}", step)
        try:
            head = d["head"]
            return PRMeta(owner, repo, number, str(head["sha"]), str(d["base"]["ref"]), str(d.get("title") or ""),
                          str(d.get("body") or ""), str(d["state"]), bool(d.get("draft")),
                          str(((head.get("repo") or {}).get("full_name")) or ""), f"https://github.com/{owner}/{repo}/pull/{number}")
        except (KeyError, TypeError, AttributeError):
            raise StepError(step, "github_api_error", "unexpected pull request JSON shape")

    def me(self, step: str = "post") -> str:
        return str(self.get("/user", step).get("login") or "")

    def review_at_head(self, owner, repo, number, sha, step: str = "post"):
        """The state of this account's automated review at sha, or None."""
        me = self.me(step).lower()
        page = 1
        while page <= 20:
            rows = self.get(f"/repos/{owner}/{repo}/pulls/{number}/reviews?per_page=100&page={page}", step)
            for r in rows:
                if (str((r.get("user") or {}).get("login")).lower() == me and r.get("commit_id") == sha
                        and MARKER in str(r.get("body") or "") and str(r.get("state")).upper() in DONE_STATES):
                    return str(r["state"]).upper()
            if len(rows) < 100:
                return None
            page += 1
        return None
