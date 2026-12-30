"""GitHub REST over urllib. The token is only ever an Authorization header, in memory."""
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .errors import StepError

PR_URL = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/(?!\.+/)([A-Za-z0-9_.-]+)/pull/(\d+)$")
DONE_STATES = ("COMMENTED", "CHANGES_REQUESTED", "APPROVED", "PENDING")
ERROR_BODY_CAP = 2000
STATE_PREFIX = "automated-review/"  # the hub's REVIEW_LABEL_PREFIX
STATES = ("pending", "reviewing", "ready", "findings", "error")  # the hub's ReviewLabel
# Colour of each state label (the hub and the org's repos use these); description is the same for all.
STATE_COLORS = {"pending": "fbca04", "reviewing": "0052cc", "ready": "0e8a16", "findings": "b60205", "error": "d93f0b",
                # `skipped` is set by others (the hub files it as ready), never by the orchestrator: not in STATES, so set_state never strips it.
                "skipped": "0e8a55"}
SKIP_LABEL = STATE_PREFIX + "skipped"  # "no automated review needed": never reviewed, never removed or replaced here
AGENT_PREFIX = "agent/"  # agent-state labels on an agent's PR, exactly one: working, question, done. No `agent/*` label = a human PR.
AGENT_WORKING, AGENT_QUESTION, AGENT_DONE = AGENT_PREFIX + "working", AGENT_PREFIX + "question", AGENT_PREFIX + "done"
_AGENT_WARNED = set()  # (ref, agent labels) already warned about: one warning per PR and label set, not one per tick
STATE_DESCRIPTION = "automated review state"
DEFAULT_COLOR = "ededed"  # what GitHub gives a label it creates implicitly on `POST .../issues/{n}/labels`
REPO_PATH = re.compile(r"^/repos/([^/?]+)/([^/?]+)")
MARKER = "jewzaam-reviews"  # in the body of every review the plugin posts


def bare_login(login) -> str:
    """The one comparable form of an account login: REST names a GitHub App's account `<slug>[bot]`, GraphQL `author.login` may omit the suffix
    (unverified, docs.github.com does not say), and logins are case-insensitive. Every login comparison goes through this
    (tools/pr-autoreview-threads.py has the same rule for the thread helper)."""
    s = str(login or "").strip().lower()
    return s[:-5] if s.endswith("[bot]") else s


def account_matches(term, login, kind) -> bool:
    """The one access-gating identity check. `term` is a configured login (discover.author_term form): `app/<name>` matches only the account
    `<name>[bot]` of type Bot; a plain login matches only that exact login with a type other than Bot (so user `foo` is not App `app/foo`).
    login and kind come from the REST `user` object (`login`, `type`); a missing type counts as not Bot."""
    t, who = str(term or "").strip().lower(), str(login or "").strip().lower()
    bot = str(kind or "").lower() == "bot"
    if t.startswith("app/"):
        return bot and len(t) > 4 and who == t[4:] + "[bot]"
    return not bot and bool(t) and who == t


class AppIdentity:
    """Who "we" are in App mode, one object built once (cli.py) and read at call time by `GitHub.me`, the poster's `--on-behalf-of` and the thread
    helper, so call order cannot change an answer. The bot account's login can differ from `<GET /app slug>[bot]` (live: `automated-review[bot]` vs
    `automated-review-bot[bot]`), so: an explicit ORCH_REVIEWER_LOGIN wins exactly; else the login learned from the review carrying OUR run tag
    (`learn`, once); else the slug login. Nothing else may set it: a foreign Bot's marker review proves nothing.
    shortcut: not persisted, so after a restart and before our first post the slug login is used unless ORCH_REVIEWER_LOGIN is set; upgrade by storing it."""

    def __init__(self, slug_login, explicit: str = ""):
        self._slug, self.explicit, self.observed, self.evidence = slug_login, (explicit or "").strip(), "", ""

    def slug_login(self, step: str = "post") -> str:
        return self._slug(step)

    def login(self, step: str = "post") -> str:
        return self.explicit or self.observed or self.slug_login(step)

    def learn(self, login: str, evidence: str) -> bool:
        """Remember the login verified by `evidence`; True only the first time (never replaces an explicit or an earlier verified login)."""
        if self.explicit or self.observed or not login:
            return False
        self.observed, self.evidence = str(login), evidence
        return True


def agent_labels(labels) -> list:
    return sorted(x for x in labels if x.startswith(AGENT_PREFIX))


def reviewable(labels, draft: bool, log=None, ref: str = "") -> bool:
    """The one gate on the PR's own state (open, archived, dismiss/skip/error labels are checked by the callers): an agent PR is reviewed when
    it has exactly `agent/done` (draft or ready); a PR with no `agent/*` label (human) when it is not draft. `agent/working`, `agent/question`,
    and several or unknown `agent/*` labels (one warning) are not reviewed."""
    a = agent_labels(labels)
    if not a:
        return not draft
    if a != [AGENT_DONE] and (len(a) > 1 or a[0] not in (AGENT_WORKING, AGENT_QUESTION, AGENT_DONE)) and log and (ref, tuple(a)) not in _AGENT_WARNED:
        _AGENT_WARNED.add((ref, tuple(a)))
        log.warning("unusable agent labels, treated as not reviewable", url=ref, labels=",".join(a))
    return a == [AGENT_DONE]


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
    labels: tuple = ()
    author: str = ""  # the PR author's login
    requested: tuple = ()  # logins of the users whose review is requested now
    node_id: str = ""  # the PR's GraphQL node id
    author_type: str = ""  # the PR author's account type (REST `user.type`: User, Bot, Organization)


def parse_pr_url(url: str):
    m = PR_URL.match((url or "").strip())
    if not m:
        raise ValueError("expected https://github.com/<owner>/<repo>/pull/<n>")
    return m.group(1), m.group(2), int(m.group(3))


class _SameHostHttps(urllib.request.HTTPRedirectHandler):
    """The bearer token must not leave the original https host: any other redirect target is refused (the 3xx then surfaces as an HTTPError)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if new.scheme != "https" or new.netloc.lower() != old.netloc.lower():
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SameHostHttps)


class Body(bytes):
    """The response body, carrying the response headers (`.headers`: rate limit, token expiry) so the (status, body) shape stays."""
    headers = None


def _body(data: bytes, headers) -> Body:
    b = Body(data)
    b.headers = headers
    return b


def urllib_http(url, headers, method=None, data=None, timeout=60):
    """GET by default; method + data (a JSON-able object) for the label writes. Returns (status, body); body.headers = the response headers."""
    if data is not None:
        headers = {**headers, "Content-Type": "application/json"}
        data = json.dumps(data).encode()
    req = urllib.request.Request(url, headers=headers, method=method, data=data)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, _body(r.read(), r.headers)
    except urllib.error.HTTPError as e:
        try:
            return e.code, _body(e.read(ERROR_BODY_CAP), e.headers)  # the message says rate limit, bad credentials or missing permission
        except OSError:
            return e.code, _body(b"", e.headers)


def _message(body) -> str:
    """The `message` of a GitHub error body (REST `message`, else the first GraphQL `errors[].message`), whitespace-collapsed and capped;
    the logger scans the whole line, so a secret in it redacts it."""
    try:
        d = json.loads(body)
        msg = d.get("message")
        errs = d.get("errors")
        if not msg and isinstance(errs, list) and errs and isinstance(errs[0], dict):
            msg = errs[0].get("message")
    except (ValueError, AttributeError, TypeError):
        return ""
    return ": " + " ".join(str(msg).split())[:200] if msg else ""


PERMIT_LINE = "/autoreview"


def permit_state(reviews, sha, logins) -> str:
    """"head" when a review by one of `logins` has a line that is exactly `/autoreview` (trimmed, any case) and `commit_id` == sha (GitHub sets it
    to the head at submission, so a later push is never covered); "other" when only reviews at another head have it; else "none"."""
    state = "none"
    for r in reviews:
        u = r.get("user") or {}
        if any(account_matches(x, u.get("login"), u.get("type")) for x in logins) and str(r.get("state")).upper() != "PENDING" \
                and any(ln.strip().lower() == PERMIT_LINE for ln in str(r.get("body") or "").splitlines()):
            if r.get("commit_id") == sha:
                return "head"
            state = "other"
    return state


COMMENT_PERMIT = re.compile(r"/autoreview\s+([0-9a-f]{12,40})")


def comment_permit_state(comments, sha, logins) -> str:
    """"head" when a PR conversation comment by one of `logins` has a line `/autoreview <hex>` (trimmed, any case, 12 to 40 hex chars; a 7-char prefix can be brute-forced by a hostile author) and `sha` starts
    with that hex; "other" when only comments naming another sha have it; else "none". A bare `/autoreview` comment permits nothing: a comment has no
    commit binding, so the sha must be named. The current body counts (an edited comment is read as edited)."""
    state, sha = "none", str(sha or "").lower()
    for c in comments:
        u = c.get("user") or {}
        if not any(account_matches(x, u.get("login"), u.get("type")) for x in logins):
            continue
        for ln in str(c.get("body") or "").splitlines():
            m = COMMENT_PERMIT.fullmatch(ln.strip().lower())
            if m:
                if sha.startswith(m.group(1)):
                    return "head"
                state = "other"
    return state


class GitHub:
    def __init__(self, token: str, http=urllib_http, api="https://api.github.com", tokens=None, identity=None):
        """tokens: an appauth provider (token(owner, repo, step), login()); without it `token` is the static PAT. Either way the Authorization
        header is built per call, so a token minted after an hour is the one used."""
        self._base = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "automated-review-orchestrator"}
        self._pat, self._tokens = token, tokens
        self._http, self._api = http, api
        self._me = ""
        self._recolored = set()  # (owner/repo, label) a colour fix was tried for in this process, success or not
        self.on_warn = lambda text: None  # the watcher sets this: a failed colour fix is a warning, never an error
        self.identity = identity or (AppIdentity(tokens.login) if tokens is not None else None)  # App mode only; PAT mode asks GET /user
        self.beat = lambda: None  # the watcher sets this: called after every GET (liveness)
        self.on_headers = lambda headers, read, owner="": None  # the watcher sets this: response headers of every call (metrics); read = a GET

    def _headers_for(self, path: str, step: str, owner: str = "") -> dict:
        if self._tokens is None:
            return {**self._base, "Authorization": f"Bearer {self._pat}"}
        if owner:  # a call with no repo in its path (search): the owner's own installation token
            return {**self._base, "Authorization": f"Bearer {self._tokens.token(owner, None, step)}"}
        m = REPO_PATH.match(path)
        if not m:
            raise StepError(step, "github_api_error", "no repository in the request path: cannot pick an installation token")
        return {**self._base, "Authorization": f"Bearer {self._tokens.token(m.group(1), m.group(2), step)}"}

    def installation_selection(self, owner: str) -> str:
        """The owner's installation `repository_selection` once a token for it was minted; "" in PAT mode or when unknown."""
        return self._tokens.selection(owner) if hasattr(self._tokens, "selection") else ""

    def _seen(self, body, read: bool, path: str, owner: str) -> None:
        try:
            m = REPO_PATH.match(path)  # PAT mode: one token, so no owner
            self.on_headers(getattr(body, "headers", None), read, (owner or (m.group(1) if m else "")) if self._tokens is not None else "")
        except Exception:  # noqa: BLE001 - metrics never fail a request
            pass

    def get(self, path: str, step: str, owner: str = ""):
        """owner: only for a path with no repository in it (App mode picks that owner's installation token; PAT mode ignores it)."""
        try:
            try:
                status, body = self._http(self._api + path, self._headers_for(path, step, owner))
                self._seen(body, True, path, owner)
            finally:
                self.beat()
            if status != 200:
                raise StepError(step, "github_api_error", f"GET {path.split('?')[0]} answered {status}{_message(body)}")
            return json.loads(body)
        except StepError:
            raise
        except (OSError, ValueError) as e:  # URLError, timeouts, bad JSON
            raise StepError(step, "github_api_error", f"GET {path.split('?')[0]} failed: {type(e).__name__}")

    def _write(self, method: str, path: str, data=None, owner: str = ""):
        """(status, body) of a write; a network error is status 0. Never raises: label calls must not change a review's outcome."""
        try:
            try:
                status, body = self._http(self._api + path, self._headers_for(path, "post", owner), method, data)
                self._seen(body, False, path, owner)
                return status, body
            finally:
                self.beat()
        except (OSError, ValueError, StepError) as e:  # a token that cannot be minted is a failed label write, like any other
            return 0, type(e).__name__.encode()

    def _recolor(self, owner: str, repo: str, state: str, target: str, body) -> None:
        """The add answered the issue's labels. If the one just added is GitHub's implicit default grey, it was created by that call: give it the
        spec colour (once per repo and label per process; PATCH needs Issues or Pull requests write). Any other colour is left alone. Never raises."""
        try:
            mark = (f"{owner}/{repo}".lower(), target)
            cur = next((x for x in json.loads(body) if isinstance(x, dict) and x.get("name") == target), None)
            if cur is None or str(cur.get("color") or "").lower() != DEFAULT_COLOR or mark in self._recolored:
                return
            self._recolored.add(mark)
            path = f"/repos/{owner}/{repo}/labels/{urllib.parse.quote(target, safe='')}"
            data = {"color": STATE_COLORS[state], **({} if cur.get("description") else {"description": STATE_DESCRIPTION})}
            status, resp = self._write("PATCH", path, data)
            if status != 200:
                self.on_warn(f"PATCH {path.rsplit('/', 1)[0]}/<label> answered {status}{_message(resp)}")
        except Exception as e:  # noqa: BLE001 - a bad body or a hook must not fail the label write
            self.on_warn(f"colour fix failed: {type(e).__name__}")

    def set_state(self, owner: str, repo: str, number: int, state: str, current=()):
        """Make `state` the PR's only automated-review/<state> label. current: the PR's labels as last read (no extra GET).
        Adds the target first (a missing label is created by GitHub, grey; then recoloured once), then removes the others (404 = already gone).
        Returns (labels after, failure text or ""): on a failure the labels are what is believed to be on the PR."""
        target = STATE_PREFIX + state
        base = f"/repos/{owner}/{repo}/issues/{number}/labels"
        have = list(current)
        if target not in have:
            status, body = self._write("POST", base, {"labels": [target]})
            if status not in (200, 201):
                return tuple(have), f"POST {base} answered {status}{_message(body)}"
            have.append(target)
            self._recolor(owner, repo, state, target, body)
        for name in [x for x in have if x.startswith(STATE_PREFIX) and x[len(STATE_PREFIX):] in STATES and x != target]:
            status, body = self._write("DELETE", f"{base}/{urllib.parse.quote(name, safe='')}")
            if status not in (200, 204, 404):
                return tuple(have), f"DELETE {base}/<label> answered {status}{_message(body)}"
            have.remove(name)
        return tuple(have), ""

    def set_status(self, owner: str, repo: str, sha: str, context: str, state: str, description: str = "") -> str:
        """Commit status `context` on sha (needs statuses: write). Returns "" or the failure text; never raises."""
        path = f"/repos/{owner}/{repo}/statuses/{sha}"
        status, body = self._write("POST", path, {"state": state, "context": context, "description": description[:140]})
        return "" if status in (200, 201) else f"POST {path.rsplit('/', 1)[0]}/<sha> answered {status}{_message(body)}"

    def has_status(self, owner: str, repo: str, sha: str, context: str, state: str, step: str = "clone") -> bool:
        """Whether the newest status of `context` on sha is `state` (combined status: one call). Raises StepError like get()."""
        d = self.get(f"/repos/{owner}/{repo}/commits/{sha}/status?per_page=100", step)
        return any(isinstance(x, dict) and x.get("context") == context and x.get("state") == state for x in (d.get("statuses") or []))

    def pr_meta(self, owner: str, repo: str, number: int, step: str = "clone") -> PRMeta:
        d = self.get(f"/repos/{owner}/{repo}/pulls/{number}", step)
        try:
            head = d["head"]
            return PRMeta(owner, repo, number, str(head["sha"]), str(d["base"]["ref"]), str(d.get("title") or ""),
                          str(d.get("body") or ""), str(d["state"]), bool(d.get("draft")),
                          str(((head.get("repo") or {}).get("full_name")) or ""), f"https://github.com/{owner}/{repo}/pull/{number}",
                          tuple(str(x.get("name")) for x in (d.get("labels") or []) if isinstance(x, dict)),
                          str((d.get("user") or {}).get("login") or ""),
                          tuple(str(x.get("login")) for x in (d.get("requested_reviewers") or []) if isinstance(x, dict)),
                          str(d.get("node_id") or ""), str((d.get("user") or {}).get("type") or ""))
        except (KeyError, TypeError, AttributeError):
            raise StepError(step, "github_api_error", "unexpected pull request JSON shape")

    def me(self, step: str = "post") -> str:
        """The account to name in `--on-behalf-of`: App mode, the AppIdentity's login; else GET /user (cached: the token's account does not change)."""
        if self.identity is not None:
            return self.identity.login(step)
        if not self._me:
            self._me = str(self.get("/user", step).get("login") or "")
        return self._me

    def reviewer(self, step: str = "clone") -> str:
        """What the thread helper compares authors with."""
        return self.me(step)

    def _reviews(self, owner, repo, number, step):
        page = 1
        while page <= 20:
            rows = self.get(f"/repos/{owner}/{repo}/pulls/{number}/reviews?per_page=100&page={page}", step)
            yield from rows
            if len(rows) < 100:
                return
            page += 1

    def read_comments(self, owner, repo, number, step: str = "clone") -> list:
        """All issue (conversation) comments of the PR, one GET per 100. Raises StepError like get()."""
        out, page = [], 1
        while page <= 20:
            rows = self.get(f"/repos/{owner}/{repo}/issues/{number}/comments?per_page=100&page={page}", step)
            out += rows
            if len(rows) < 100:
                break
            page += 1
        return out

    @staticmethod
    def _done_at(r, sha) -> bool:
        return r.get("commit_id") == sha and MARKER in str(r.get("body") or "") and str(r.get("state")).upper() in DONE_STATES

    def read_reviews(self, owner, repo, number, step: str = "clone") -> list:
        """All reviews of the PR (one GET per 100). Raises StepError like get()."""
        return list(self._reviews(owner, repo, number, step))

    def review_at_head(self, owner, repo, number, sha, step: str = "post", login: str = "", reviews=None):
        """The state of this account's automated review at sha, or None; no side effects. login: the reviewer account (default: `me`).
        Logins are compared exactly (bare form); a foreign Bot account's marker review is not ours. reviews: rows already read (no GET)."""
        me = bare_login(login or self.me(step))
        for r in (reviews if reviews is not None else self._reviews(owner, repo, number, step)):
            if bare_login((r.get("user") or {}).get("login")) == me and self._done_at(r, sha):
                return str(r["state"]).upper()
        return None

    def permit_state(self, owner, repo, number, sha, logins, step: str = "clone", reviews=None, comments=None) -> str:
        """`permit_state` of this PR's reviews, else `comment_permit_state` of its comments, for the maintainer logins: one GET per 100 reviews
        and per 100 comments (none for rows given; comments are read only when the reviews do not already permit the head). Raises StepError like get()."""
        state = permit_state(reviews if reviews is not None else self._reviews(owner, repo, number, step), sha, logins)
        if state == "head":
            return state
        by_comment = comment_permit_state(comments if comments is not None else self.read_comments(owner, repo, number, step), sha, logins)
        return "head" if by_comment == "head" else "other" if "other" in (state, by_comment) else "none"

    def reviewed_at(self, owner, repo, number, sha, login: str, step: str = "post") -> bool:
        """Whether `login` has any submitted review (approved, changes requested, commented) at sha (one GET per 100 reviews). Raises StepError like get()."""
        who = bare_login(login)
        return any(bare_login((r.get("user") or {}).get("login")) == who and r.get("commit_id") == sha and str(r.get("state")).upper() != "PENDING"
                   for r in self._reviews(owner, repo, number, step))

    def request_review(self, owner: str, repo: str, number: int, login: str) -> str:
        """Request a review from `login` (needs Pull requests: write; 201 on success). Returns "" or the failure text; never raises."""
        path = f"/repos/{owner}/{repo}/pulls/{number}/requested_reviewers"
        status, body = self._write("POST", path, {"reviewers": [login]})
        return "" if status in (200, 201) else f"POST /repos/{owner}/{repo}/pulls/<n>/requested_reviewers answered {status}{_message(body)}"

    def mark_ready(self, owner: str, node_id: str) -> str:
        """Mark a draft PR ready for review: GraphQL `markPullRequestReadyForReview` (the REST API has no such call). Returns "" or the failure
        text; never raises. GraphQL answers 200 with an `errors` array on a refused mutation."""
        query = "mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{isDraft}}}"
        status, body = self._write("POST", "/graphql", {"query": query, "variables": {"id": node_id}}, owner)
        try:
            errors = json.loads(body).get("errors") if status == 200 else None
        except (ValueError, AttributeError):
            errors = None
        if status == 200 and not errors:
            return ""
        need = ""
        try:  # GitHub names the permissions the endpoint wants; GraphQL may omit it
            need = " ".join(str(body.headers.get("X-Accepted-GitHub-Permissions") or "").split())[:200]
        except AttributeError:
            pass
        return f"POST /graphql markPullRequestReadyForReview answered {status}{_message(body)}" + (f" (X-Accepted-GitHub-Permissions: {need})" if need else "")

    def review_by_run(self, owner, repo, number, sha, tag: str, step: str = "post"):
        """(state, author login) of the Bot review at sha carrying the marker and OUR run tag (the plugin's `(run <run_id>)`), or None.
        This is the evidence the AppIdentity learns from; it reads only, the caller calls `identity.learn`."""
        for r in self._reviews(owner, repo, number, step):
            u = r.get("user") or {}
            if u.get("type") == "Bot" and u.get("login") and tag in str(r.get("body") or "") and self._done_at(r, sha):
                return str(r["state"]).upper(), str(u["login"])
        return None
