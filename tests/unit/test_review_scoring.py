import pytest

from app.modules.reviews.scoring import auto_check, bayesian_average, display_name


def test_bayesian_average_rewards_confidence() -> None:
    one_perfect = bayesian_average(rating_sum=5, count=1, global_mean=4.0, prior_weight=10)
    many_great = bayesian_average(rating_sum=int(4.8 * 200), count=200, global_mean=4.0, prior_weight=10)
    assert one_perfect == pytest.approx(4.0909, abs=1e-3)
    assert many_great == pytest.approx(4.7619, abs=1e-3)
    assert many_great > one_perfect
    assert bayesian_average(0, 0, 4.0, 10) == 0.0


@pytest.mark.parametrize(
    ("body", "flag"),
    [
        ("Great product, buy it cheaper at www.cheapdeals.com today", "contains a link"),
        ("Contact me on 0300 1234567 for a better price", "contains contact details"),
        ("Email me at seller@example.com please", "contains contact details"),
        ("THIS IS THE WORST PRODUCT I HAVE EVER BOUGHT", "mostly uppercase"),
        ("Amazing!!!!!!!!!!!! would buy again", "repeated characters"),
        ("This is total scamword nonsense", "contains blocked words"),
    ],
)
def test_auto_check_flags(body: str, flag: str) -> None:
    assert flag in auto_check(None, body, ["scamword"]).flags


def test_clean_review_passes() -> None:
    assert auto_check("Solid", "Battery lasts two days and sound is clear.", ["scamword"]).clean


def test_display_name_never_exposes_more_than_initial() -> None:
    assert display_name("Ayesha Khan") == "Ayesha K."
    assert display_name("Ali") == "Ali"
    assert display_name(None) == "Customer"
