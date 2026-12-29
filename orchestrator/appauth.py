"""GitHub App authentication: a short-lived installation token per owner, minted on demand.
Facts (docs.github.com, read 2026-12-24):
- JWT: RS256; claims iat (60 s in the past), exp (at most 10 minutes ahead), iss (client ID or App ID); sent as `Authorization: Bearer <jwt>`
  ("generating-a-json-web-token-jwt-for-a-github-app").
- POST /app/installations/{id}/access_tokens answers a token valid 1 hour plus `expires_at`; GET /repos/{owner}/{repo}/installation (JWT) finds the id;
  GET /app (JWT) returns the app's `slug` (REST "apps").
- GET /user is not available to installation tokens (progAccess serverToServer false); the bot's login is `<slug>[bot]`.
- git over https: the token is the password of user `x-access-token` (same basic-auth form clone.py already sends); `gh` takes it as GH_TOKEN.
The private key is only ever a file path in the openssl argv; its text is read here to register it with the secret scanner, never logged."""
import base64
import json
import re
import subprocess
import threading
import time
from pathlib import Path

from .errors import StepError
from .github import urllib_http

REFRESH_WITHIN_S = 600  # a token with less than this left is replaced before use (a review step never starts on a nearly-dead token)
JWT_BACKDATE_S, JWT_TTL_S = 60, 540  # iat 60 s back (clock drift), exp 9 minutes after now: 10 minutes after iat is the documented maximum
API = "https://api.github.com"
_UA = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "automated-review-orchestrator"}


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def openssl_signer(key_file: str, timeout: float = 20):
    """RS256 signer: `openssl dgst -sha256 -sign <key file>`, message on stdin, raw signature on stdout. Only the PATH is in argv (the Secret is
    already a file; no copy, no fd juggling). Raises RuntimeError with no openssl output (it could echo key material)."""
    def sign(message: bytes) -> bytes:
        try:
            r = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key_file], input=message, capture_output=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RuntimeError(f"openssl could not run ({type(e).__name__})")
        if r.returncode != 0 or not r.stdout:
            raise RuntimeError(f"openssl signing failed (exit {r.returncode}; key file unreadable or not an RSA private key)")
        return r.stdout
    return sign


class PatTokens:
    """The static fine-grained PAT (GITHUB_TOKEN): same interface, nothing to refresh."""
    expires_at = None

    def __init__(self, token: str):
        self._t = token

    def token(self, owner="", repo="", step="clone") -> str:
        return self._t

    def login(self, step="post"):
        return None  # the PAT's user comes from GET /user, as before

    def earliest_expiry(self):
        return None


class AppTokens:
    """Installation tokens for the allowlisted owners. token(owner, repo) is called at every use; the cache hands back the same token until
    REFRESH_WITHIN_S before expiry. installation_id: fixed id for every owner (single-owner deployments); empty = found per owner via the repo."""

    def __init__(self, app_id: str, key_file: str, installation_id: str = "", http=urllib_http, signer=None, clock=time.time,
                 scanner=None, api=API):
        self.app_id, self.key_file, self.fixed_id = str(app_id), key_file, str(installation_id or "")
        self._http, self._api, self._clock, self.scanner = http, api, clock, scanner
        self._sign = signer or openssl_signer(key_file)
        self._lock = threading.RLock()
        self._ids = {}       # owner (lower) -> installation id
        self._selection = {}  # owner (lower) -> repository_selection of that installation object ("all" / "selected"); absent with a fixed id
        self._tokens = {}    # owner (lower) -> (token, expires_at unix)
        self._login = ""
        self._short = {}     # JWT / installation token -> unix time it expires (registered with the scanner until then)
        self._key_seen = ""
        self.on_mint = lambda expires_at: None  # the watcher sets this: the expiry gauge follows every mint
        self.on_info = lambda msg, **fields: None  # the watcher sets this: one info line per mint, with the permissions GitHub granted

    def _seen(self, secret: str, until=None) -> None:
        """Register with the scanner. A secret given `until` (unix time it dies) is dropped again once dead, so a long-running watcher stays bounded."""
        if self.scanner is None or not secret:
            return
        self.scanner.add(secret)
        if until is not None:
            now = self._clock()
            with self._lock:
                for dead in [t for t, u in self._short.items() if u < now]:
                    del self._short[dead]
                    self.scanner.discard(dead)
                self._short[secret] = until

    def _register_key(self) -> None:
        """Every key text (and each of its base64 lines: a log might cut it) goes to the scanner; re-read each time so a rotated mount is covered."""
        try:
            text = Path(self.key_file).read_text(encoding="ascii", errors="replace")
        except OSError as e:
            raise RuntimeError(f"cannot read GITHUB_APP_PRIVATE_KEY_FILE ({type(e).__name__})")
        if text != self._key_seen:
            self._key_seen = text
            self._seen(text.strip())
            for line in text.splitlines():
                if line and not line.startswith("-----"):
                    self._seen(line.strip())

    def jwt(self) -> str:
        now = int(self._clock())
        head = _b64u(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
        claims = _b64u(json.dumps({"iat": now - JWT_BACKDATE_S, "exp": now + JWT_TTL_S, "iss": self.app_id}, separators=(",", ":")).encode())
        self._register_key()
        signing_input = f"{head}.{claims}"
        token = f"{signing_input}.{_b64u(self._sign(signing_input.encode()))}"
        self._seen(token, now + JWT_TTL_S)
        return token

    def _call(self, method, path, step, data=None):
        """One JWT-authenticated call: (status, parsed JSON). Failures are StepError(github_api_error) with detail text only."""
        what = f"{method} {re.sub(r'/[0-9]+(?=/|$)', '/<id>', path)}"
        try:
            status, body = self._http(self._api + path, {**_UA, "Authorization": f"Bearer {self.jwt()}"}, method if method != "GET" else None, data)
        except RuntimeError as e:
            raise StepError(step, "github_api_error", f"GitHub App JWT: {e}")
        except OSError as e:
            raise StepError(step, "github_api_error", f"{what} failed: {type(e).__name__}")
        try:
            doc = json.loads(body)
        except ValueError:
            doc = {}
        if status not in (200, 201):
            msg = " ".join(str(doc.get("message", "")).split())[:200] if isinstance(doc, dict) else ""
            raise StepError(step, "github_api_error", f"{what} answered {status}" + (f": {msg}" if msg else ""))
        return doc if isinstance(doc, dict) else {}

    def _installation(self, owner: str, repo, step: str) -> str:
        if self.fixed_id:
            return self.fixed_id
        key = owner.lower()
        if key not in self._ids:
            if repo:
                doc = self._call("GET", f"/repos/{owner}/{repo}/installation", step)
            else:  # no repository (search): the owner's own installation; an org first, a user account when that 404s
                try:
                    doc = self._call("GET", f"/orgs/{owner}/installation", step)
                except StepError as e:
                    if "answered 404" not in e.detail:
                        raise
                    doc = self._call("GET", f"/users/{owner}/installation", step)
            if not doc.get("id"):
                raise StepError(step, "github_api_error", "installation lookup returned no id (is the App installed on this repository?)")
            self._ids[key] = str(doc["id"])
            self._selection[key] = str(doc.get("repository_selection") or "")  # required on the installation object
        return self._ids[key]

    def selection(self, owner: str) -> str:
        """`repository_selection` read with the installation lookup; "" when unknown (fixed installation id: no lookup is made)."""
        with self._lock:
            return self._selection.get(owner.lower(), "")

    def token(self, owner: str, repo, step: str = "clone") -> str:
        key = owner.lower()
        with self._lock:
            have = self._tokens.get(key)
            if have and have[1] - self._clock() >= REFRESH_WITHIN_S:
                return have[0]
            try:
                doc = self._call("POST", f"/app/installations/{self._installation(owner, repo, step)}/access_tokens", step, {})
            except StepError:
                if have and have[1] > self._clock():  # early refresh failed: the cached token still works
                    return have[0]
                raise
            tok, exp = doc.get("token"), doc.get("expires_at")
            try:
                exp_ts = _parse_expires(str(exp))
            except ValueError:
                exp_ts = None
            if not isinstance(tok, str) or not tok or exp_ts is None:
                if have and have[1] > self._clock():
                    return have[0]
                raise StepError(step, "github_api_error", "access_tokens answered without a token or expires_at")
            self._seen(tok, exp_ts)
            self._tokens[key] = (tok, exp_ts)
            try:  # what GitHub really granted (not what the App page lists); never the token
                perms = doc.get("permissions")
                perms = {k: v for k, v in perms.items() if re.fullmatch(r"[a-z_]{1,50}", str(k)) and v in ("read", "write", "admin")} if isinstance(perms, dict) else {}
                self.on_info("installation token minted", owner=owner, installation_id=self._ids.get(key) or self.fixed_id, permissions=perms,
                             repository_selection=str(doc.get("repository_selection") or "")[:20])
            except Exception:  # noqa: BLE001 - logging never fails a request
                pass
            try:
                self.on_mint(self.earliest_expiry())
            except Exception:  # noqa: BLE001 - metrics never fail a request
                pass
            return tok

    def login(self, step: str = "post") -> str:
        """`<slug>[bot]`: the account the App's reviews are authored by (GET /app with the JWT; installation tokens cannot call /user)."""
        with self._lock:
            if not self._login:
                slug = str(self._call("GET", "/app", step).get("slug") or "")
                if not slug:
                    raise StepError(step, "github_api_error", "GET /app returned no slug")
                self._login = slug + "[bot]"
            return self._login

    def earliest_expiry(self):
        with self._lock:
            now = self._clock()  # an owner no longer reviewed keeps an expired entry: it must not pin the gauge in the past
            return min((e for _, e in self._tokens.values() if e > now), default=None)


def _parse_expires(text: str) -> float:
    """`2016-07-11T22:14:10Z` (the documented expires_at form)."""
    import calendar
    return float(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")))
