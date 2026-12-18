"""Public HTTP API."""

from fastapi import FastAPI

from orders.service import place_order

app = FastAPI()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/orders")
def create_order(sku: str, quantity: int, price: str) -> dict[str, int]:
    return place_order(sku, quantity, price)
