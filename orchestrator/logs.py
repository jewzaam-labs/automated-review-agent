"""One JSON object per line. Messages are fixed strings from the code; anything from outside goes in a capped, scanned field."""
import json
import sys
import time

CAP = 300


class Log:
    def __init__(self, scanner, stream=None, **ctx):
        self.scanner, self.stream, self.ctx = scanner, stream or sys.stdout, ctx

    def bind(self, **kw) -> "Log":
        return Log(self.scanner, self.stream, **{**self.ctx, **kw})

    def _clean(self, v):
        """Scan the whole raw value, replace it if it hits, and only then cut to CAP (a cut must never leave a secret's prefix)."""
        if isinstance(v, str):
            return "[redacted]" if self.scanner.hit(v) else v[:CAP]
        if isinstance(v, (list, tuple)):
            return [self._clean(x) for x in v]
        if v is None or isinstance(v, (bool, int, float)):
            return v
        return "[redacted]" if self.scanner.hit(json.dumps(v, default=str)) else v

    def emit(self, level: str, msg: str, **fields) -> None:
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "level": level, "msg": msg}
        rec.update({k: self._clean(v) for k, v in {**self.ctx, **fields}.items() if v is not None})
        line = json.dumps(rec, ensure_ascii=True, default=str)  # only the offending field is replaced: step, reason and run_id survive
        self.stream.write(line + "\n")
        self.stream.flush()

    def info(self, msg, **f): self.emit("info", msg, **f)
    def warning(self, msg, **f): self.emit("warning", msg, **f)
    def error(self, msg, **f): self.emit("error", msg, **f)
