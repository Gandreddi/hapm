"""HTTP client of the stock service."""

import httpx

from orders.config import STOCK_URL


def reserve_stock(sku: str, quantity: int) -> None:
    response = httpx.post(f"{STOCK_URL}/stock/{sku}/reservations", params={"quantity": quantity}, timeout=5)
    response.raise_for_status()
