from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import perf_counter


class RunTimings:
    def __init__(self):
        self._lock = Lock()
        self._seconds: dict[str, float] = {}
        self._counts: Counter[str] = Counter()

    def add(self, phase: str, seconds: float) -> None:
        with self._lock:
            self._seconds[phase] = self._seconds.get(phase, 0.0) + seconds

    def count(self, event: str) -> None:
        with self._lock:
            self._counts[event] += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {'stage_ms': {phase: round(seconds * 1000, 2) for phase, seconds in self._seconds.items()},
                    'counts': dict(self._counts)}


current_timings: ContextVar[RunTimings | None] = ContextVar('run_timings', default=None)


def count(event: str) -> None:
    if (timings := current_timings.get()) is not None:
        timings.count(event)


@contextmanager
def measure(phase: str):
    timings = current_timings.get()
    if timings is None:
        yield
        return
    started = perf_counter()
    try:
        yield
    finally:
        timings.add(phase, perf_counter() - started)
