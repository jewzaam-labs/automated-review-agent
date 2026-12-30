"""PR discovery by GitHub search (ORCH_DISCOVERY=search|both): the candidate list the Watcher iterates each tick.

Rules, as in tools/pr-autoreview.ps1 and the design's "Detect": open, not archived, reviewable (`github.reviewable`: `agent/done`, draft or ready, or no `agent/*` label and not draft), in an allowed owner, not labelled
`review-dismissed`, and ANY of: authored by one of ORCH_AUTHOR_LOGINS, or with a review requested from, reviewed or commented on by one of ORCH_PERMIT_LOGINS (`review-requested:`, `reviewed-by:`, `commenter:`; the Watcher then
requires a review of theirs with a `/autoreview` line at the PR's current head, or a comment `/autoreview <sha>` naming it, so a later push needs a new one; a review request alone makes a PR a candidate, never a reviewed one: the permit gate still decides; GitHub search's `commenter:` index was seen to miss a fresh comment for over 90 minutes, and CODEOWNERS requests the maintainer on every PR). One search query per rule per owner (`GET /search/issues` with `advanced_search=true`, 100 per page), unioned and deduplicated. The per-PR decision
(already reviewed, failed, error label, ...) stays in worklist.Watcher; this module only produces URLs, bottom-of-stack first.

Search is rate limited (30 requests per minute, resource `search`), so results are cached for `interval_s` between ticks; a failed refresh keeps
the previous list and reports the error (the Watcher then does not advance last_poll_success). Stdlib only.

Query shape: `... user:<owner> <rule>`. In App mode, unless the installation's `repository_selection` is known to be "all" (taken from the
installation object, else from the listing response), the `user:` qualifier is replaced by one `(repo:<owner>/<name> OR repo:...)` group (advanced search ANDs bare repeated `repo:` qualifiers) for the installation's repositories, split into chunks so a
query stays at or under MAX_QUERY characters (one query per chunk per rule, results merged); no repositories means no search. An unknown
selection counts as "selected" (the listing is everything the installation can access). Selection "all" and PAT mode keep `user:<owner>`. Every result is still checked against the installation's repository list."""
import re
import time
import urllib.parse

from .errors import StepError
from .github import AGENT_DONE, AGENT_QUESTION, AGENT_WORKING, PR_URL, SKIP_LABEL, parse_pr_url, reviewable

DISMISS_LABEL = "review-dismissed"
PER_PAGE, MAX_PAGES = 100, 10  # the search API returns at most 1000 results per query
FAIL_RETRY_S = 30.0  # after a failed refresh, the next try is this soon at the earliest (or interval_s when that is smaller)
PULL_PAGES = 5  # open-PR pages read per repo for stack order
REPO_NAME = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")  # owner/name; nothing that could add a query qualifier
MAX_QUERY = 1500  # characters per search query (qualifiers do not count against GitHub's documented 256; the upper bound is undocumented)
LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")  # a GitHub user, org or app name; nothing that could add a query qualifier


def owner_ok(name: str) -> bool:
    return bool(LOGIN.match(name))


def author_term(login: str) -> str:
    """The `author:` value for a login. Apps are `app/<name>` in search (documented); their PRs show as `<name>[bot]` in results, so that
    form is accepted too. ValueError for anything that is not a plain login."""
    s = login.strip()
    if s.lower().startswith("app/"):
        name = s[4:]
    elif s.lower().endswith("[bot]"):
        name = s[:-5]
    else:
        if not owner_ok(s):
            raise ValueError(login)
        return s
    if not owner_ok(name):
        raise ValueError(login)
    return "app/" + name


def parse_logins(text: str, what: str, problems: list):
    """A comma list of logins -> normalised author terms; bad entries are added to `problems` (named by `what`), never raised."""
    out = []
    for raw in (text or "").split(","):
        if not raw.strip():
            continue
        try:
            out.append(author_term(raw))
        except ValueError:
            problems.append(f"{what} (not a GitHub login: {raw.strip()[:40]!r})")
    return list(dict.fromkeys(out))


class Discovery:
    def __init__(self, github, owners, authors=(), interval_s=120.0, clock=time.monotonic, log=None, app_mode=False, permits=()):
        self.app_mode = app_mode  # App mode: only repositories the owner's installation can access are listed
        self.gh, self.clock, self.log = github, clock, log
        self.owners = tuple(dict.fromkeys(o.strip() for o in owners if o.strip()))
        bad = [o for o in self.owners if not owner_ok(o)]
        if bad or not self.owners:
            raise ValueError(f"owners: {bad or 'none'}")
        self.authors = tuple(author_term(a) for a in authors)
        self.interval_s = float(interval_s)
        self.permits = tuple(author_term(a) for a in permits)  # maintainers whose `/autoreview` review or `/autoreview <sha>` comment permits a head (the Watcher checks it)
        self.rules = [("author", f"author:{a}") for a in self.authors] + [("reviewed", f"(review-requested:{b} OR reviewed-by:{b} OR commenter:{b})") for b in (a.removeprefix('app/') for a in self.permits)]
        if not self.rules and log:
            log.warning("discovery has no rules: nothing is found (ORCH_AUTHOR_LOGINS, ORCH_PERMIT_LOGINS)")
        self._urls, self._err, self._next = [], None, None
        self.updated = {}  # url.lower() -> `updated_at` the search returned for it (as of the last good refresh): lets the Watcher skip unchanged PRs
        self._ranks = {}  # repo -> (sorted (number, updated_at) of its candidates, stack rank): a lookup is reused while those are unchanged
        self.fallbacks = []  # (repo, StepError) of the last refresh whose stack lookup failed: the order degraded to PR numbers

    def urls(self):
        """(urls, error, fresh): the ordered candidate URLs; error = the StepError of the last refresh or None; fresh = this call did the
        queries (an error is counted once, not on every cached tick). After an error the previous list is returned."""
        now = self.clock()
        if self._next is not None and now < self._next:
            return list(self._urls), self._err, False
        try:
            self.fallbacks = []
            self._urls, self._err, self.updated = self._fetch()
            self._next = now + (self.interval_s if self._err is None else min(self.interval_s, FAIL_RETRY_S))
        except StepError as e:
            self._err = e
            self._next = now + min(self.interval_s, FAIL_RETRY_S)
        return list(self._urls), self._err, True

    def _search(self, q: str, owner: str):
        items = []
        for page in range(1, MAX_PAGES + 1):
            d = self.gh.get(f"/search/issues?q={urllib.parse.quote(q, safe=':')}&advanced_search=true&per_page={PER_PAGE}&page={page}", "search", owner)
            rows = d.get("items") if isinstance(d, dict) else None
            if not isinstance(rows, list):
                raise StepError("search", "github_api_error", "unexpected search JSON shape")
            if d.get("incomplete_results"):  # the query timed out on GitHub's side: the list may be missing PRs
                raise StepError("search", "github_api_error", "search answered incomplete_results")
            items += rows
            if len(rows) < PER_PAGE:
                return items
        if self.log:
            self.log.warning("search hit the 1000 result cap, later PRs are not listed", query=q[:120])
        return items

    def _installation_repos(self, owner: str):
        """(lower-cased full names of every repository the owner's installation can access, `repository_selection`) from
        `GET /installation/repositories` with the owner's token."""
        names, seen, selection = set(), 0, ""
        for page in range(1, MAX_PAGES + 1):
            d = self.gh.get(f"/installation/repositories?per_page={PER_PAGE}&page={page}", "search", owner)
            rows = d.get("repositories") if isinstance(d, dict) else None
            if not isinstance(rows, list):
                raise StepError("search", "github_api_error", "unexpected installation repositories JSON shape")
            try:
                names |= {str(r["full_name"]).lower() for r in rows}
            except (KeyError, TypeError):
                raise StepError("search", "github_api_error", "unexpected installation repositories JSON shape")
            seen += len(rows)
            selection = str(d.get("repository_selection") or selection)
            total = d.get("total_count")
            if len(rows) < PER_PAGE or (isinstance(total, int) and seen >= total):  # total_count: a full last page is complete, not "more"
                return names, selection
        raise StepError("search", "github_api_error", "installation lists more than 1000 repositories")  # never a partial set: it would hide PRs

    def _scopes(self, owner, repos, selection, room):
        """The query qualifier strings for an owner: `user:<owner>`, or chunks of `repo:` qualifiers (each at most `room` characters)."""
        if repos is None or selection == "all":
            return [f"user:{owner}"]
        def fmt(c):
            g = " OR ".join("repo:" + n for n in c)
            return f"({g})" if len(c) > 1 else g  # advanced search: bare repeated `repo:` qualifiers are ANDed, so OR them in a group
        scopes, cur = [], []
        for n in sorted(repos):
            if not REPO_NAME.match(n) or n.split("/")[0] != owner.lower():  # the owner part must be the owner searched
                continue
            if cur and len(fmt(cur + [n])) > room:
                scopes.append(fmt(cur))
                cur = []
            cur.append(n)
        return scopes + ([fmt(cur)] if cur else [])

    def _fetch(self):
        allowed = {o.lower() for o in self.owners}
        found, counts, err, upd, outside, installs = {}, {}, None, {}, 0, []
        for owner in self.owners:
            try:
                repos, selection = self._installation_repos(owner) if self.app_mode else (None, "")
                if repos is not None:  # the installation object (read when the token was minted) wins; the listing's field is the fallback
                    selection = self.gh.installation_selection(owner) or selection or "selected"
                    installs.append(f"{owner}:{selection}:{len(repos)}")
                base = f"is:pr is:open archived:false -label:{DISMISS_LABEL} -label:{SKIP_LABEL} "
                # agent/done PRs (draft or ready) or ready PRs, minus the ones an agent holds: one query via advanced search OR
                head = f"{base}-label:{AGENT_WORKING} -label:{AGENT_QUESTION} (draft:false OR label:{AGENT_DONE}) "
                scopes = self._scopes(owner, repos, selection, MAX_QUERY - len(head) - 1 - max((len(r) for _, r in self.rules), default=0))
                for name, rule in self.rules:
                    for it in (i for sc in scopes for i in self._search(f"{head}{sc} {rule}", owner)):
                        url = str((it or {}).get("html_url") or "").strip() if isinstance(it, dict) and it.get("pull_request") is not None else ""
                        if not PR_URL.match(url) or parse_pr_url(url)[0].lower() not in allowed:  # the allowlist bounds what reaches an agent
                            continue
                        names = [str(x.get("name")) for x in it.get("labels") or () if isinstance(x, dict)]
                        if not reviewable(names, bool(it.get("draft")), self.log, url):  # unknown or several agent/* labels pass the query
                            continue
                        if repos is not None and "/".join(parse_pr_url(url)[:2]).lower() not in repos:
                            outside += 1  # the same PR may be counted once per matching rule
                            continue
                        if found.setdefault(url.lower(), url) is url:
                            counts[name] = counts.get(name, 0) + 1
                        upd[url.lower()] = max(upd.get(url.lower(), ""), str(it.get("updated_at") or ""))
            except StepError as e:  # one owner failing keeps the others' results; its own PRs stay as last listed
                err = err or e
                for u in self._urls:
                    if parse_pr_url(u)[0].lower() == owner.lower():
                        found.setdefault(u.lower(), u)
                        upd[u.lower()] = self.updated.get(u.lower(), "")
        urls = self._order(list(found.values()), upd)
        if self.log:
            self.log.info("discovered", count=len(urls), **{f"by_{k}": v for k, v in sorted(counts.items())},
                          **({"outside_installation": outside, "installations": ",".join(installs)} if self.app_mode else {}))
        return urls, err, upd

    def _order(self, urls, upd):
        """Per repo, a stack stays together, bottom first (a PR whose base branch is another candidate's head branch goes after it); everything
        else by PR number. A repo with one candidate needs no lookup, and a repo whose candidates and their `updated_at` are unchanged reuses its last order; a failed lookup of a repo falls back to PR number order for it."""
        by_repo = {}
        for u in urls:
            o, r, n = parse_pr_url(u)
            by_repo.setdefault(f"{o}/{r}".lower(), []).append((n, u))
        out = []
        for repo in sorted(by_repo):
            prs = sorted(by_repo[repo])
            rank = {n: (n, 0) for n, _ in prs}
            sig = tuple((n, upd.get(u.lower(), "")) for n, u in prs)
            if len(prs) > 1 and self._ranks.get(repo, (None,))[0] == sig and all(t for _, t in sig):
                rank = self._ranks[repo][1]  # same candidates, none changed since: no pull listing
            elif len(prs) > 1:
                try:
                    rank = self._stack_rank(prs[0][1], {n for n, _ in prs})
                    self._ranks[repo] = (sig, rank)
                except StepError as e:
                    self.fallbacks.append((repo, e))
                    if self.log:
                        self.log.warning("stack order unavailable, PR number order", step=e.step, repo=repo, reason=e.reason, detail=e.detail)
            out += [u for _, u in sorted(prs, key=lambda p: (rank[p[0]], p[0]))]
        return out

    def _stack_rank(self, sample_url, nums):
        """{number: (root number of its chain, depth)} from the repo's open PRs: base branch == another candidate's head branch (same repo)."""
        owner, repo, _ = parse_pr_url(sample_url)
        head, base = {}, {}
        for page in range(1, PULL_PAGES + 1):
            rows = self.gh.get(f"/repos/{owner}/{repo}/pulls?state=open&per_page={PER_PAGE}&page={page}", "search")
            if not isinstance(rows, list):
                raise StepError("search", "github_api_error", "unexpected pull request list shape")
            for p in rows:
                try:
                    n = int(p["number"])
                    if n in nums:
                        base[n] = str(p["base"]["ref"])
                        if str(((p["head"].get("repo") or {}).get("full_name")) or "").lower() == f"{owner}/{repo}".lower():
                            head.setdefault(str(p["head"]["ref"]), []).append(n)  # a fork's branch is not a stack parent
                except (KeyError, TypeError, ValueError, AttributeError):
                    raise StepError("search", "github_api_error", "unexpected pull request list shape")
            if len(rows) < PER_PAGE:
                break
        parent = {}
        for n, b in base.items():
            cands = sorted(x for x in head.get(b, []) if x != n)
            if cands:
                parent[n] = cands[0]
        rank = {}
        for n in nums:
            depth, cur, seen = 0, n, {n}
            while cur in parent and parent[cur] not in seen:  # a cycle (A on B on A) ends at the first repeat
                cur = parent[cur]
                seen.add(cur)
                depth += 1
            rank[n] = (cur, depth)
        return rank
