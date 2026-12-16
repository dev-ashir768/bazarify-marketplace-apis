"""Round-robin merge of per-category result buckets (home Product Wise)."""

from typing import TypeVar

T = TypeVar("T")


def interleave_round_robin[T](buckets: list[list[T]], offset: int, limit: int) -> list[T]:
    """Take one item from each non-empty bucket in order, repeating, then slice [offset:offset+limit]."""
    if not buckets or limit <= 0:
        return []
    idxs = [0] * len(buckets)
    out: list[T] = []
    need = offset + limit
    while len(out) < need:
        progressed = False
        for i, bucket in enumerate(buckets):
            if idxs[i] < len(bucket):
                out.append(bucket[idxs[i]])
                idxs[i] += 1
                progressed = True
                if len(out) >= need:
                    break
        if not progressed:
            break
    return out[offset : offset + limit]
