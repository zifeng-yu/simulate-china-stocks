"""Exclusive process time for the scheduled workflow, without per-request disk writes."""

import time
from contextlib import contextmanager
from contextvars import ContextVar

_ACTIVE = ContextVar('evening_timing', default=None)


def _clocks():
    awake = time.monotonic()
    if hasattr(time, 'CLOCK_UPTIME_RAW'):
        return (time.clock_gettime(time.CLOCK_UPTIME_RAW),
                time.clock_gettime(time.CLOCK_MONOTONIC_RAW))
    return awake, awake


class _Meter:
    def __init__(self):
        self.last = _clocks()
        self.kind = 'local'
        self.seconds = dict.fromkeys(('local', 'source', 'model', 'sleep'), 0.0)

    def switch(self, kind):
        current = _clocks()
        awake = max(0, current[0] - self.last[0])
        elapsed = max(0, current[1] - self.last[1])
        self.seconds[self.kind] += awake
        self.seconds['sleep'] += max(0, elapsed - awake) if elapsed - awake > 1 else 0
        previous, self.kind, self.last = self.kind, kind, current
        return previous


@contextmanager
def measure_run():
    meter = _Meter()
    token = _ACTIVE.set(meter)
    try:
        yield meter.seconds
    finally:
        meter.switch('local')
        _ACTIVE.reset(token)


def measured_call(kind, callback, *args, **kwargs):
    meter = _ACTIVE.get()
    from .net_time import possible_transport
    with possible_transport("model" if kind == "model" else "market"):
        if meter is None:
            return callback(*args, **kwargs)
        previous = meter.switch(kind)
        try:
            return callback(*args, **kwargs)
        finally:
            meter.switch(previous)
