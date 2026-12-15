"""Read-only runtime evidence from Elasticsearch: error rate, timeouts, p95 latency, traffic and service calls.

The only request this module can make is `POST /<index>/_search` with size 0 or a few trace hits. Log message
text never leaves Elasticsearch: only counts, percentiles, service names and routes are read.
"""

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx
from hapm_config import resolve_ref

from hapm_archnfr.model import ElkConfig, Settings


@dataclass
class ServiceRuntime:
    service: str
    requests: int
    errors: int
    timeouts: int
    p95_ms: float | None

    @property
    def error_rate(self) -> float:
        return self.errors / self.requests if self.requests else 0.0

    def describe(self, days: int) -> str:
        p95 = f", p95 {self.p95_ms:.0f} ms" if self.p95_ms is not None else ""
        return f"ELK {days} d: {self.requests} requests, {self.error_rate:.1%} errors, {self.timeouts} timeouts{p95}"


@dataclass
class Runtime:
    """Empty when ELK is off: everything downstream is then labelled 'static only'."""

    source: str = "off"
    days: int = 0
    services: dict[str, ServiceRuntime] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)  # {"from", "to", "count"}
    traffic: dict[str, int] = field(default_factory=dict)  # "service METHOD route" -> requests

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def called(self, source: str, target: str) -> int:
        return sum(int(c["count"]) for c in self.calls if c["from"] == source and c["to"] == target)


class ElkError(RuntimeError):
    pass


class ElkClient:
    def __init__(self, cfg: ElkConfig, client: httpx.Client | None = None) -> None:
        endpoint = resolve_ref(cfg.endpoint_ref, required=False) if cfg.endpoint_ref else None
        key = resolve_ref(cfg.api_key_ref, required=False) if cfg.api_key_ref else None
        missing = [n for n, v in (("endpoint_ref", endpoint), ("api_key_ref", key), ("index", cfg.index)) if not v]
        if missing:
            raise ElkError(f"elk: {', '.join(missing)} not set (config/archnfr.yaml)")
        if not str(endpoint).startswith("https://"):
            raise ElkError("elk: the endpoint must use https")
        if not re.fullmatch(r"[A-Za-z0-9_.*,\-]+", str(cfg.index)):
            raise ElkError("elk: invalid index pattern")
        self.cfg = cfg
        self._url = f"{str(endpoint).rstrip('/')}/{cfg.index}/_search"
        self._headers = {"Authorization": f"ApiKey {key}"}
        self._client = client or httpx.Client(timeout=60)

    def search(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = self._client.post(self._url, json=body, headers=self._headers)
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ElkError(f"elk: search failed with status {exc.response.status_code}") from None
        except httpx.HTTPError as exc:
            raise ElkError(f"elk: {type(exc).__name__}") from None
        return dict(resp.json())

    def load(self) -> Runtime:
        f, cfg = self.cfg.fields, self.cfg
        data = self.search(
            {
                "size": 0,
                "query": {"bool": {"filter": [{"range": {f.timestamp: {"gte": f"now-{cfg.lookback_days}d"}}}]}},
                "aggs": {
                    "services": {
                        "terms": {"field": f.service, "size": 500},
                        "aggs": {
                            "requests": {"filter": {"exists": {"field": f.status}}},
                            "errors": {"filter": {"range": {f.status: {"gte": 500}}}},
                            "timeouts": {
                                "filter": {"query_string": {"default_field": f.message, "query": cfg.timeout_query}}
                            },
                            "p95": {"percentiles": {"field": f.duration_ms, "percents": [95]}},
                            "targets": {"terms": {"field": f.target, "size": 50}},
                            "methods": {
                                "terms": {"field": f.method, "size": 10},
                                "aggs": {"routes": {"terms": {"field": f.route, "size": 100}}},
                            },
                        },
                    }
                },
            }
        )
        out = Runtime("elasticsearch", cfg.lookback_days)
        for b in data.get("aggregations", {}).get("services", {}).get("buckets", []):
            name = str(b["key"])
            p95 = (b["p95"].get("values") or {}).get("95.0")
            counts = (b["requests"]["doc_count"], b["errors"]["doc_count"], b["timeouts"]["doc_count"])
            out.services[name] = ServiceRuntime(name, *counts, float(p95) if p95 is not None else None)
            out.calls += [{"from": name, "to": t["key"], "count": t["doc_count"]} for t in b["targets"]["buckets"]]
            for m in b["methods"]["buckets"]:
                for r in m["routes"]["buckets"]:
                    out.traffic[f"{name} {m['key']} {r['key']}"] = r["doc_count"]
        return out


def load_fixture(path: Path) -> Runtime:
    data = json.loads(path.read_text(encoding="utf-8"))
    services = {name: ServiceRuntime(name, **row) for name, row in data["services"].items()}
    return Runtime("fixture (made-up numbers)", int(data["days"]), services, data["calls"], data["traffic"])


def load_runtime(settings: Settings, client: httpx.Client | None = None) -> Runtime:
    cfg = settings.elk
    if cfg.backend == "off":
        return Runtime()
    if cfg.backend == "fixture":
        if not cfg.path:
            raise ElkError("elk: the fixture backend needs `path`")
        return load_fixture(settings.path(cfg.path))
    return ElkClient(cfg, client).load()
