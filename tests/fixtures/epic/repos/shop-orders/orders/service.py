"""Order rules."""

from shop_common.events import publish
from shop_common.money import to_cents

from orders.stock_client import reserve_stock


def place_order(sku: str, quantity: int, price: str) -> dict[str, int]:
    """Reserve stock, then return the total of the new order."""
    reserve_stock(sku, quantity)
    total = to_cents(price) * quantity
    publish("orders.created", {"sku": sku, "quantity": quantity})
    return {"total_cents": total}
