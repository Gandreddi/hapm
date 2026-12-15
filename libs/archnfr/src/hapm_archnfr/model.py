"""Facts, findings and settings. Every fact and finding carries repository, commit, file and line."""

import hashlib
import json
import os
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from hapm_config.loader import config_dir
from hapm_config.refs import is_ref
from pydantic import BaseModel, ConfigDict, Field, field_validator

ROOT = Path(__file__).resolve().parents[4]
OWNER_TBD = "OWNER-TBD"
OWNER_INPUT = "⚠ OWNER INPUT NEEDED"
Nfr = Literal["stability", "consistency", "scalability"]
NFRS: tuple[Nfr, ...] = ("stability", "consistency", "scalability")


@dataclass
class Fact:
    repo: str
    sha: str
    from_: str
    edge: str
    to: str
    file: str | None
    line: int | None
    extractor: str
    confidence: float = 1.0
    attrs: dict[str, Any] = field(default_factory=dict)
    extracted_at: str = ""

    @property
    def source(self) -> str:
        return f"{self.file}#L{self.line or 1}" if self.file else ""

    @property
    def cite(self) -> str:
        return f"[{self.repo}/{self.source}]" if self.file else ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "sha": self.sha,
            "from": self.from_,
            "edge": self.edge,
            "to": self.to,
            "source": self.source,
            "extractor": self.extractor,
            "confidence": self.confidence,
            "attrs": self.attrs,
            "extracted_at": self.extracted_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Fact":
        file, _, line = str(d["source"]).rpartition("#L")
        return cls(
            d["repo"],
            d["sha"],
            d["from"],
            d["edge"],
            d["to"],
            file or None,
            int(line) if file else None,
            d["extractor"],
            float(d["confidence"]),
            dict(d.get("attrs", {})),
            d.get("extracted_at", ""),
        )


@dataclass
class Finding:
    repo: str
    sha: str
    rule: str
    nfr: str
    title: str
    severity: str
    file: str
    line: int
    symbol: str
    evidence: str
    tactic: str
    requirement: str = ""  # id of the EARS requirement it violates
    symbols: list[str] = field(default_factory=list)  # code affected, when it differs from `symbol`
    paths: list[str] = field(default_factory=list)  # request paths through the affected code
    criticality: str = "unknown"
    runtime: str = "static only"
    risk: float = 0.0
    confirmed_by: list[str] = field(default_factory=lambda: ["tree-sitter"])
    review: dict[str, Any] = field(default_factory=dict)
    owner: str = ""

    @property
    def id(self) -> str:
        """Stable across commits that only move the code, so triage decisions survive."""
        key = "|".join((self.repo, self.rule, self.file, self.symbol, " ".join(self.evidence.split())))
        return f"{self.rule}-{hashlib.sha256(key.encode()).hexdigest()[:8]}"

    @property
    def cite(self) -> str:
        return f"[{self.repo}/{self.file}#L{self.line}]"

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "source": f"{self.file}#L{self.line}", "extractor": "rules", **asdict(self)}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Finding":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(r, ensure_ascii=False, sort_keys=False) + "\n" for r in rows)
    path.write_text(body, encoding="utf-8", newline="\n")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ElkFields(Strict):
    """Field names in the log index. They differ per company, so they are configuration."""

    timestamp: str = "@timestamp"
    service: str = "service.name"
    target: str = "destination.service.name"
    trace: str = "trace.id"
    route: str = "http.route"
    method: str = "http.request.method"
    status: str = "http.response.status_code"
    duration_ms: str = "duration_ms"
    message: str = "message"


class ElkConfig(Strict):
    backend: Literal["off", "fixture", "elasticsearch"] = "off"
    path: str | None = None  # fixture only
    endpoint_ref: str | None = None
    api_key_ref: str | None = None
    index: str | None = None
    lookback_days: int = Field(default=14, ge=1, le=90)
    timeout_query: str = "timeout OR timed out OR TaskCanceledException OR ReadTimeout"
    fields: ElkFields = Field(default_factory=ElkFields)

    @field_validator("endpoint_ref", "api_key_ref")
    @classmethod
    def refs(cls, v: str | None) -> str | None:
        if v is not None and not is_ref(v):
            raise ValueError("must be a reference such as env:NAME or kv:NAME, never a value")
        return v


class Gates(Strict):
    precision: float = Field(default=0.70, gt=0, le=1)
    owner_rating: float = Field(default=4.0, ge=1, le=5)
    evidence_coverage: float = Field(default=0.80, gt=0, le=1)
    min_reviewed: int = Field(default=10, ge=1)  # fewer decisions are too few to judge a stage


class Settings(Strict):
    """config/archnfr.yaml (falls back to config/archnfr.example.yaml)."""

    workspace: str = "workspace"
    repos_file: str = "config/repos.txt"
    service_catalog: str = "config/service_catalog.yaml"
    enabled_nfrs: list[Nfr] = Field(default_factory=lambda: [NFRS[0]])
    llm: Literal["off", "gateway"] = "off"
    review_alias: str = "smart"
    summary_alias: str = "fast"
    max_reviews: int = Field(default=30, ge=0)  # findings sent to the model per run, highest risk first
    jira_project: str = ""  # used only by the approval-gated nfr agent
    max_drafts: int = Field(default=20, ge=1, le=100)
    roslyn: Literal["off", "dotnet", "sandbox"] = "off"
    critical_journeys: list[str] = Field(default_factory=list)  # "order-service POST /api/orders"
    fallback_owner: str = ""
    elk: ElkConfig = Field(default_factory=ElkConfig)
    gates: Gates = Field(default_factory=Gates)

    def path(self, value: str) -> Path:
        p = Path(value)
        return p if p.is_absolute() else ROOT / p

    @property
    def out(self) -> Path:
        return self.path(self.workspace)


def load_settings(path: Path | None = None) -> Settings:
    for candidate in [path] if path else [config_dir() / "archnfr.yaml", config_dir() / "archnfr.example.yaml"]:
        if candidate and candidate.exists():
            data = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            if workspace := os.environ.get("HAPM_ARCHNFR_WORKSPACE"):
                data["workspace"] = workspace
            return Settings.model_validate(data)
    raise FileNotFoundError(f"no settings file: {path or config_dir() / 'archnfr.yaml'}")


def rules_dir() -> Path:
    return config_dir() / "archnfr"
