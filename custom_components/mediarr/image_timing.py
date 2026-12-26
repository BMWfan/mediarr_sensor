# Request-scoped library image timings in milliseconds.
from contextlib import contextmanager
from contextvars import ContextVar

_timings = ContextVar("mediarr_image_timings", default=None)


@contextmanager
def image_timings():
    values = {}
    handle = _timings.set(values)
    try:
        yield values
    finally:
        _timings.reset(handle)


def record(label, seconds):
    values = _timings.get()
    if values is not None:
        values[label] = values.get(label, 0) + seconds * 1000


def selected(route):
    values = _timings.get()
    if values is not None and route in ("lan", "direct", "relay", "manual", "configured"):
        values["via"] = route


def header(phases):
    allowed = {"lock", "disk_read", "queue", "route", "fetch", "headers", "body", "process"}
    via = f', mediarr_via;desc="{phases["via"]}"' if "via" in phases else ""
    return via + "".join(f", mediarr_{name};dur={ms:.1f}" for name, ms in phases.items()
                   if name in allowed)
