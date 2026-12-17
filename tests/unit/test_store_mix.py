from app.modules.storeorder.mix import mix_by_store


def _entries(spec: str) -> list[tuple[str, list[str]]]:
    # "a1 a2 b1 x1" -> product name + its store ("x" = an unlisted store)
    return [(name, [name[0]]) for name in spec.split()]


def test_listed_stores_lead_in_order_with_others_in_between() -> None:
    items = _entries("x1 a1 a2 a3 a4 b1 b2 x2 x3 x4 x5 c1")
    out = mix_by_store(items, order=["a", "b", "c"], run=2)
    assert out[:7] == ["a1", "a2", "b1", "b2", "c1", "x1", "x2"]  # a, b, c, then others
    assert out[7:] == ["a3", "a4", "x3", "x4", "x5"]  # next round; others last
    assert sorted(out) == sorted(n for n, _ in items)  # nothing lost or duplicated


def test_no_order_keeps_score_order() -> None:
    items = _entries("x1 y1 z1")
    assert mix_by_store(items, order=[]) == ["x1", "y1", "z1"]


def test_product_in_several_stores_uses_the_best_ranked() -> None:
    out = mix_by_store([("p", ["b", "a"]), ("q", ["b"])], order=["a", "b"], run=1)
    assert out == ["p", "q"]  # p counts for a (rank 0)


def test_featured_products_lead_inside_their_store() -> None:
    from app.modules.storeorder.mix import featured_first

    items = _entries("a1 a2 a3 b1 x1")
    entries = featured_first(items, ["a3", "b1"], key=lambda n: n)
    out = mix_by_store(entries, order=["a", "b"], run=2)
    assert out[:5] == ["a3", "a1", "b1", "x1", "a2"]  # a3 now first in store a
