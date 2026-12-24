"""Cooperative cancellation of one in-flight review: a per-PR token the watcher sets and run_review / Sandbox.wait check."""
import threading


class Cancelled(Exception):
    """Raised at a checkpoint when the token is set. Not a StepError: it is no failure and has no place in the closed reason set."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


class CancelToken:
    def __init__(self):
        self.why = ""
        self.committed = False  # the post step began: the review is no longer cancellable
        self._lock = threading.Lock()

    def cancel(self, why: str) -> bool:
        """True only if this call set the token (not already set, not committed)."""
        with self._lock:
            if self.why or self.committed:
                return False
            self.why = why
            return True

    def check(self) -> None:
        if self.why:
            raise Cancelled(self.why)

    def commit(self) -> None:
        """Called as the post step begins: raises if cancelled so far, else makes later cancels no-ops (the post is the point of no return)."""
        with self._lock:
            self.check()
            self.committed = True
