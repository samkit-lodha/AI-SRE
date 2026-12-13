"""Pricing rules, release 1.1.0: adds bulk discounts."""

PRICES = {"mug": 12.0, "shirt": 25.0, "poster": 9.0, "sticker": 2.0}
BULK_QUANTITY = 10

# Deliberate defect: "sticker" is missing, so pricing it raises KeyError.
BULK_DISCOUNT = {"mug": 0.10, "shirt": 0.15, "poster": 0.05}


def price_for(sku: str, quantity: int) -> float:
    bulk_discount = BULK_DISCOUNT[sku]
    discount = bulk_discount if quantity >= BULK_QUANTITY else 0.0
    return round(PRICES[sku] * quantity * (1 - discount), 2)
