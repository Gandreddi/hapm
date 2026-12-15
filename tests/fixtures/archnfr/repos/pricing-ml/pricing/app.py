"""Price predictions served with Ray Serve."""

import ray
from fastapi import FastAPI
from ray import serve

api = FastAPI()


@ray.remote(max_retries=3)
def load_features(sku: str) -> list[float]:
    return [float(len(sku)), 1.0]


@ray.remote
class ModelActor:
    def predict(self, features: list[float]) -> float:
        return sum(features)


@serve.deployment(num_replicas=2)
@serve.ingress(api)
class PricingApp:
    def __init__(self) -> None:
        self.model = ModelActor.remote()

    @api.get("/price/{sku}")
    def price(self, sku: str) -> dict[str, float]:
        features = ray.get(load_features.remote(sku), timeout=1)
        return {"price": ray.get(self.model.predict.remote(features))}


app = PricingApp.bind()
