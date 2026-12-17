"""Fair mixing of stores in browse lists (pure, unit-tested).

Results arrive best-first. Listed stores are served in the admin's order, a few products each
per round, with a few from every other store in between, so the first page shows several
stores instead of one store's whole catalog:

    round = [A x3, B x3, C x3, others x3]  repeated until everything is placed
"""

from collections import deque
from collections.abc import Callable, Sequence

RUN = 3


def featured_first[T](
    entries: Sequence[tuple[T, Sequence[str]]], featured_ids: Sequence[str], key: Callable[[T], str]
) -> list[tuple[T, Sequence[str]]]:
    """Move the admin's featured products to the front (in the order given); the rest keep score order."""
    position = {pid: i for i, pid in enumerate(featured_ids)}
    lead = sorted((e for e in entries if key(e[0]) in position), key=lambda e: position[key(e[0])])
    return [*lead, *(e for e in entries if key(e[0]) not in position)]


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
