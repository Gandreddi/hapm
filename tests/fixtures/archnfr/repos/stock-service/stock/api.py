"""HTTP API of the stock service."""

from fastapi import FastAPI

from stock.pricing import current_price
from stock.store import add_reservation, all_items, bulk_prices

app = FastAPI()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/stock/{sku}/reservations")
def reserve(sku: str, quantity: int) -> dict[str, float]:
    add_reservation(sku, quantity)
    return {"price": current_price(sku)}


@app.get("/stock")
def list_stock() -> list[dict[str, str]]:
    return all_items()


@app.get("/stock/prices")
def prices() -> list[float]:
    return bulk_prices()
