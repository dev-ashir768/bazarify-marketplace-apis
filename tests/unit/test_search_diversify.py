from app.modules.search.diversify import interleave_round_robin


def test_interleave_round_robin_alternates_buckets() -> None:
    a = ["a1", "a2", "a3"]
    b = ["b1", "b2"]
    assert interleave_round_robin([a, b], 0, 5) == ["a1", "b1", "a2", "b2", "a3"]


def test_interleave_pagination_slice() -> None:
    a = ["a1", "a2", "a3", "a4"]
    b = ["b1", "b2", "b3"]
    assert interleave_round_robin([a, b], 2, 3) == ["a2", "b2", "a3"]


def test_interleave_uneven_and_empty() -> None:
    assert interleave_round_robin([["a1"], []], 0, 5) == ["a1"]
    assert interleave_round_robin([], 0, 5) == []
