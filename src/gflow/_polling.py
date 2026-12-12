"""Client-side polling delays. Each waiting operation owns one sequence."""
from collections.abc import Iterator

DEFAULT_POLL_INTERVAL = 10.0


def poll_delays(initial: float = DEFAULT_POLL_INTERVAL) -> Iterator[float]:
    delay = max(1.0, initial)
    ceiling = max(30.0, delay)
    while True:
        yield delay
        delay = min(ceiling, delay * 1.5)
