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
        if isinstance(v, str):
            return v[:CAP]
        if isinstance(v, (list, tuple)):
            return [self._clean(x) for x in v]
        return v

    def emit(self, level: str, msg: str, **fields) -> None:
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "level": level, "msg": msg}
        rec.update({k: self._clean(v) for k, v in {**self.ctx, **fields}.items() if v is not None})
        line = json.dumps(rec, ensure_ascii=True)
        if self.scanner.hit(line):
            line = json.dumps({"ts": rec["ts"], "level": level, "msg": "[redacted]"})
        self.stream.write(line + "\n")
        self.stream.flush()

    def info(self, msg, **f): self.emit("info", msg, **f)
    def warning(self, msg, **f): self.emit("warning", msg, **f)
    def error(self, msg, **f): self.emit("error", msg, **f)
