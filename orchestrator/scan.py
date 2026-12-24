"""Secret scan: one scanner for everything logged and everything posted. Never returns or logs the secret itself."""
import base64
import math
import re

SHAPES = re.compile(r"sk-ant-|ghp_|github_pat_|gho_|ghs_|ghu_|ghr_", re.I)
# Two readings of the same text: split at '/', '-' and '.' (so a long secret cannot hide behind a short path prefix), and unsplit with '-' and '/'
# kept (a url-safe or '/'-bearing secret is one run). Unsplit runs that look like paths (two or more '/') are not read as secrets.
CANDIDATE = re.compile(r"[A-Za-z0-9+_=]{32,}")
CANDIDATE_WHOLE = re.compile(r"[A-Za-z0-9+_=/-]{32,}")
PLAIN_ID = re.compile(r"^[0-9a-fA-F]+$")
MIN_SECRET_LEN = 8
ENTROPY_BITS = 4.2  # per char; random base64 is ~5.5, English identifiers ~3.5, a git sha is hex and skipped


def entropy(s: str) -> float:
    return -sum(s.count(c) / len(s) * math.log2(s.count(c) / len(s)) for c in set(s))


def b64_variants(raw: bytes) -> set:
    """base64 of raw as it appears at any of the three alignments inside a larger base64 stream, plus the url-safe forms."""
    out = set()
    for off, skip in ((0, 0), (1, 2), (2, 3)):
        n = off + len(raw)
        enc = base64.b64encode(b"\0" * off + raw).decode().rstrip("=")[skip:]
        if n % 3:
            enc = enc[:-1]  # the last char also carries bits of whatever follows
        if len(enc) >= MIN_SECRET_LEN:
            out.add(enc)
            out.add(enc.replace("+", "-").replace("/", "_"))
    return out


class Scanner:
    def __init__(self, secrets=()):
        self.needles = {}  # needle -> category; replaced whole on add (minted tokens arrive while reviews run: readers never see a dict change size)
        for s in secrets:
            if s and len(s) >= MIN_SECRET_LEN:
                self.add(s)

    @staticmethod
    def _forms(secret: str) -> set:
        raw = secret.encode()
        return {secret} | b64_variants(raw) | b64_variants(b"x-access-token:" + raw)

    def add(self, secret: str) -> None:
        new = {**self.needles, secret: "secret value"}
        for variant in self._forms(secret) - {secret}:
            new.setdefault(variant, "secret base64")
        self.needles = new

    def discard(self, secret: str) -> None:
        """Forget a secret that is dead (an expired token): the needle dict must not grow for the life of the process."""
        gone = self._forms(secret)
        self.needles = {k: v for k, v in self.needles.items() if k not in gone}

    def hit(self, text: str):
        """Category of the first hit, or None."""
        if not text:
            return None
        for needle, cat in self.needles.items():
            if needle in text:
                return cat
        if "extraheader" in text.lower():
            return "extraheader"
        if SHAPES.search(text):
            return "token shape"
        for m in CANDIDATE.finditer(text):
            tok = m.group(0)
            if not PLAIN_ID.match(tok) and entropy(tok) >= ENTROPY_BITS:
                return "high entropy"
        for m in CANDIDATE_WHOLE.finditer(text):
            tok = m.group(0)
            if tok.count("/") < 2 and not PLAIN_ID.match(tok.replace("-", "")) and entropy(tok) >= ENTROPY_BITS:
                return "high entropy"
        return None

    def line(self, text: str) -> str:
        return "[redacted]" if self.hit(text) else text


def tail_lines(text: str, scanner: Scanner, n: int = 15, width: int = 300) -> list:
    """The last n lines of tool output, each scanned whole (a hit replaces the line), then cut to width chars."""
    lines = (text or "").strip().splitlines()[-n:]
    return [scanner.line(ln)[:width] for ln in lines]  # scan the whole line, then cut: a secret straddling the cut must not leave a prefix
