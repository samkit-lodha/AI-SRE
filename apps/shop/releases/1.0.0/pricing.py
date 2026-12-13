"""Pricing rules, release 1.0.0."""

PRICES = {"mug": 12.0, "shirt": 25.0, "poster": 9.0, "sticker": 2.0}


def price_for(sku: str, quantity: int) -> float:
    return round(PRICES[sku] * quantity, 2)
