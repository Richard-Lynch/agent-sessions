"""How old a session is, as a list shows it. Stdlib only: a Tab press imports this, not `core`."""


def age_seconds(started_at_ms: int, now: float) -> int:
    return max(0, int(now - started_at_ms / 1000))


def format_age(seconds: int | None) -> str:
    """`42s`, `5m`, `3h`, `9d`, or `?`."""
    if seconds is None:
        return "?"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def age(started_at_ms: int | None, now: float) -> str:
    """`42s`, `5m`, `3h`, `9d`, or `?`."""
    return format_age(None if started_at_ms is None else age_seconds(started_at_ms, now))
