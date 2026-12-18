"""HTTP API of the stock service."""

from fastapi import FastAPI

from stock.store import available, reserve

app = FastAPI()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/stock/{sku}")
def get_stock(sku: str) -> dict[str, int]:
    return {"available": available(sku)}


@app.post("/stock/{sku}/reservations")
def create_reservation(sku: str, quantity: int) -> dict[str, str]:
    reserve(sku, quantity)
    return {"status": "reserved"}
