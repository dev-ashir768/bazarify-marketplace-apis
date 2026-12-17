"""Fair mixing of stores in browse lists (pure, unit-tested).

Results arrive best-first. Listed stores are served in the admin's order, a few products each
per round, with a few from every other store in between, so the first page shows several
stores instead of one store's whole catalog:

    round = [A x3, B x3, C x3, others x3]  repeated until everything is placed
"""

from collections import deque
from collections.abc import Sequence

RUN = 3


def mix_by_store[T](
    entries: Sequence[tuple[T, Sequence[str]]], order: Sequence[str], run: int = RUN
) -> list[T]:
    """`entries` are (item, store slugs selling it) in score order; `order` is the admin's store list."""
    rank = {slug: i for i, slug in enumerate(order)}
    queues: dict[int, deque[T]] = {i: deque() for i in range(len(order))}
    others: deque[T] = deque()
    for item, slugs in entries:
        best = min((rank[s] for s in slugs if s in rank), default=None)
        (queues[best] if best is not None else others).append(item)

    out: list[T] = []
    while any(queues.values()) or others:
        for i in range(len(order)):
            for _ in range(run):
                if queues[i]:
                    out.append(queues[i].popleft())
        for _ in range(run):
            if others:
                out.append(others.popleft())
    return out
