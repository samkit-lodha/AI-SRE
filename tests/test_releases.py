import runpy
from pathlib import Path

import pytest

RELEASES = Path(__file__).resolve().parent.parent / "apps/shop/releases"


def price_for(release: str):
    return runpy.run_path(str(RELEASES / release / "pricing.py"))["price_for"]


def test_good_release_prices_every_sku():
    price = price_for("1.0.0")
    assert [price(sku, 2) for sku in ("mug", "shirt", "poster", "sticker")] == [24.0, 50.0, 18.0, 4.0]


def test_bad_release_fails_only_for_stickers():
    price = price_for("1.1.0")
    assert price("mug", 2) == 24.0
    assert price("mug", 10) == 108.0
    with pytest.raises(KeyError):
        price("sticker", 2)
