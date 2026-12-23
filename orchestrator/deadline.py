"""Overall limit for one review; every step's timeout is capped by what is left."""
import time

from .errors import StepError


class Deadline:
    def __init__(self, seconds: float, clock=time.monotonic):
        self.clock, self.end = clock, clock() + seconds

    def remaining(self) -> float:
        return self.end - self.clock()

    def cap(self, seconds: float) -> float:
        left = self.remaining()
        if left <= 0:
            raise StepError("deadline", "deadline_exceeded", "the review ran out of time")
        return min(seconds, left)

    def expired(self) -> bool:
        return self.remaining() <= 0
