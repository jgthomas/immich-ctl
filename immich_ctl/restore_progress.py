"""Periodic stderr updates for long restore phases."""

import sys
from collections.abc import Iterable, Iterator
from datetime import timedelta
from time import monotonic
from typing import TypeVar

T = TypeVar("T")


class Progress:
    def __init__(self, label: str, quiet: bool, total: int | None = None):
        self.label = label
        self.quiet = quiet
        self.total = total
        self.started = self.last_time = monotonic()
        self.last_count = 0

    def update(self, count: int, *, uploaded: int | None = None, final: bool = False) -> None:
        if self.quiet or count == self.last_count:
            return
        now = monotonic()
        if count - self.last_count < 1000 and now - self.last_time < 10:
            if not (self.last_count and (final or count == self.total)):
                return
        status = f"{self.label}: {count:,}"
        if self.total:
            status += f" / {self.total:,} ({count / self.total:.1%})"
        if uploaded is not None:
            status += f" ({uploaded:,} uploaded, {count - uploaded:,} reused)"
        elapsed = timedelta(seconds=int(now - self.started))
        print(f"{status}  elapsed {elapsed}", file=sys.stderr, flush=True)
        self.last_count, self.last_time = count, now

    def track(self, items: Iterable[T]) -> Iterator[T]:
        count = 0
        for count, item in enumerate(items, 1):
            yield item
            self.update(count)
        self.update(count, final=True)
