import pytest

from app.modules.images.upgrade import MAX_CANDIDATES, generic_candidates, upgrade_candidates


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://cdn.shopify.com/s/files/1/shirt_200x200.jpg?v=12",
            ["https://cdn.shopify.com/s/files/1/shirt.jpg?v=12"],
        ),
        (
            "https://cdn.shopify.com/s/files/1/shirt_small@2x.png",
            ["https://cdn.shopify.com/s/files/1/shirt.png"],
        ),
        (
            "https://shop.pk/wp-content/uploads/shirt-150x150.jpg",
            ["https://shop.pk/wp-content/uploads/shirt.jpg"],
        ),
        (
            "https://img.cdn.pk/p/shirt.jpg?w=200&h=200&q=60",
            ["https://img.cdn.pk/p/shirt.jpg", "https://img.cdn.pk/p/shirt.jpg?w=2000&h=2000&q=60"],
        ),
        ("https://img.cdn.pk/p/shirt.jpg", []),
        ("https://img.cdn.pk/p/my-shirt-2024.jpg", []),  # no size pattern: nothing to try
    ],
)
def test_generic_rules(url: str, expected: list[str]) -> None:
    assert generic_candidates(url) == expected


def test_provider_rules_first_deduped_and_capped() -> None:
    url = "https://cdn.shopify.com/s/files/1/a_100x100.jpg?w=100"
    out = upgrade_candidates(
        url, ["https://cdn.shopify.com/s/files/1/a_2048x2048.jpg", url, "javascript:alert(1)"]
    )
    assert out[0] == "https://cdn.shopify.com/s/files/1/a_2048x2048.jpg"
    assert url not in out and all(u.startswith("https://") for u in out)
    assert len(out) <= MAX_CANDIDATES
