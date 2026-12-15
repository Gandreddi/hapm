"""Client of the pricing service: timeout plus retries with backoff and jitter."""

import httpx
from tenacity import retry, stop_after_attempt, wait_random_exponential

PRICING_URL = "http://pricing-ml:8000"


@retry(stop=stop_after_attempt(3), wait=wait_random_exponential(max=2))
def current_price(sku: str) -> float:
    resp = httpx.get(f"{PRICING_URL}/price/{sku}", timeout=2)
    resp.raise_for_status()
    return float(resp.json()["price"])
