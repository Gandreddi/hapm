"""EARS requirements from the NFR catalog, and risk = severity x path criticality x runtime signal."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field

from hapm_archnfr.elk import Runtime
from hapm_archnfr.graph import RequestPath, SystemGraph
from hapm_archnfr.model import OWNER_TBD, Finding, Nfr, Strict, rules_dir


class Agreed(Strict):
    value: str
    agreed_by: str
    on: str


class Requirement(Strict):
    id: str
    name: str
    ears: str  # {service} and {limit} are filled in
    metric: str
    limit_unit: str | None = None  # None when the requirement has no number
    observed: Literal["p95_ms", "requests"] | None = None
    agreed: dict[str, Agreed] = Field(default_factory=dict)  # service -> value set by its owner


class NfrEntry(Strict):
    owner: str = OWNER_TBD
    detectability: str
    runtime_signals: list[str]
    tactics: list[str]
    requirements: list[Requirement]


class Catalog(Strict):
    version: int
    nfrs: dict[Nfr, NfrEntry]

    def requirement(self, req_id: str) -> Requirement:
        return next(r for n in self.nfrs.values() for r in n.requirements if r.id == req_id)


class Thresholds(Strict):
    error_rate: float
    timeouts_per_10k: float


class Ranking(Strict):
    version: int
    severity: dict[str, float]
    path_criticality: dict[str, float]
    runtime_signal: dict[str, float]
    elevated: Thresholds
    failing: Thresholds


def load_catalog_file(path: Path | None = None) -> Catalog:
    path = path or rules_dir() / "nfr_catalog.yaml"
    return Catalog.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def load_ranking(path: Path | None = None) -> Ranking:
    path = path or rules_dir() / "ranking.yaml"
    return Ranking.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


@dataclass
class EarsDraft:
    service: str
    requirement: str
    text: str
    status: str  # OWNER-TBD | agreed | no number needed
    observed: str  # "observed, not agreed" suggestion, or ''


def ears(req: Requirement, service: str, runtime: Runtime) -> EarsDraft:
    agreed = req.agreed.get(service)
    limit = agreed.value if agreed else f"{OWNER_TBD} {req.limit_unit or ''}".strip()
    observed = ""
    seen = runtime.services.get(service)
    if seen and not agreed and req.observed == "p95_ms" and seen.p95_ms is not None:
        observed = f"current p95 {seen.p95_ms:.0f} ms over {runtime.days} days (observed, not agreed)"
    elif seen and not agreed and req.observed == "requests" and seen.requests:
        observed = f"{seen.requests} requests over {runtime.days} days (observed, not agreed)"
    status = "no number needed" if req.limit_unit is None else ("agreed" if agreed else OWNER_TBD)
    return EarsDraft(service, req.id, req.ears.format(service=service, limit=limit), status, observed)


def _paths_of(finding: Finding, paths: list[RequestPath]) -> list[RequestPath]:
    services = {s.removeprefix("service:") for s in finding.symbols if s.startswith("service:")}
    if services:
        return [p for p in paths if services & set(p.repos)]
    if "*" in finding.symbols:
        return [p for p in paths if finding.repo in p.repos]
    wanted = {(finding.repo, s) for s in finding.symbols}
    return [p for p in paths if wanted & p.symbols]


def _signal(service: str, runtime: Runtime, ranking: Ranking, target_ms: float | None) -> tuple[str, str]:
    seen = runtime.services.get(service)
    if seen is None:
        return "static_only", "static only"
    per_10k = 10_000 * seen.timeouts / seen.requests if seen.requests else float(seen.timeouts)
    late = target_ms is not None and seen.p95_ms is not None and seen.p95_ms > target_ms
    if late or seen.error_rate >= ranking.failing.error_rate or per_10k >= ranking.failing.timeouts_per_10k:
        level = "failing"
    elif seen.error_rate >= ranking.elevated.error_rate or per_10k >= ranking.elevated.timeouts_per_10k:
        level = "elevated"
    else:
        level = "healthy"
    return level, f"{seen.describe(runtime.days)} ({level})"


def rank(
    findings: list[Finding],
    graph: SystemGraph,
    paths: list[RequestPath],
    runtime: Runtime,
    catalog: Catalog,
    cfg: Ranking,
) -> list[Finding]:
    order = list(cfg.path_criticality)  # most critical first
    service_of = {s.repo: s.name for s in graph.services}
    for f in findings:
        on = _paths_of(f, paths)
        f.paths = [p.id for p in on]
        levels = [p.criticality if p.criticality != "unknown" else "on_path" for p in on] or ["off_path"]
        f.criticality = min(levels, key=order.index)
        named = next((s.removeprefix("service:") for s in f.symbols if s.startswith("service:")), None)
        service = named or service_of.get(f.repo, f.repo)
        agreed = catalog.requirement(f.requirement).agreed.get(service)
        ms = re.match(r"\s*([\d.]+)\s*ms", agreed.value) if agreed else None
        level, f.runtime = _signal(service, runtime, cfg, float(ms.group(1)) if ms else None)
        f.owner = graph.owner(service if any(s.repo == service for s in graph.services) else f.repo)
        f.risk = round(cfg.severity[f.severity] * cfg.path_criticality[f.criticality] * cfg.runtime_signal[level], 2)
    return sorted(findings, key=lambda f: (-f.risk, f.repo, f.rule, f.file, f.line))
