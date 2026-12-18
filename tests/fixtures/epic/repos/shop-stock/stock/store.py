"""Stock bookkeeping in memory; the real service has a database."""

STOCK: dict[str, int] = {"sku-1": 10}


def available(sku: str) -> int:
    return STOCK.get(sku, 0)


def reserve(sku: str, quantity: int) -> None:
    if available(sku) < quantity:
        raise ValueError("not enough stock")
    STOCK[sku] = available(sku) - quantity
