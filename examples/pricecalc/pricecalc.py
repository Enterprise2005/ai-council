"""Small deliberately broken fixture: quantity must affect the total."""


def total_cents(unit_cents: int, quantity: int) -> int:
    return unit_cents + quantity
