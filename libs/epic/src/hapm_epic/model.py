"""State of one epic, and the settings of the epic agent."""

import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from hapm_archnfr.model import ROOT, ElkConfig, Settings, Strict, write_text
from hapm_codeintel.secrets import redact_secrets
from hapm_config.loader import config_dir
from pydantic import BaseModel, Field

Tier = Literal["low", "medium", "high"]
TIERS: tuple[Tier, ...] = ("low", "medium", "high")
ContractKind = Literal["http", "grpc", "topic", "db", "shared-lib"]
EPIC_ID = re.compile(r"^[A-Z][A-Z0-9]{0,19}-\d{1,9}$")
Embed = Callable[[list[str]], list[list[float]]]


def clean(text: str) -> str:
    """Secrets out, one line: everything that reaches a report, a ticket or a model goes through here."""
    return " ".join(redact_secrets(text)[0].split())


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class ImpactTarget(BaseModel):
    repo: str
    file: str
    line: int | None = None
    symbol: str | None = None
    config_key: str | None = None
    concept_ids: list[str]
    evidence: list[str]  # "repo/path#Lnn@sha", "elk:<signal>", "nfr:<finding id>"
    confidence: float = Field(ge=0, le=1)
    score: float = 0.0  # graph match x path criticality x runtime signal; orders the list
    runtime: str = "static-only"
    reason: str = ""  # why the place was found, in words
    linked: list[str] = Field(default_factory=list)  # symbols of the same repository that call it or that it calls
    review: dict[str, str] = Field(default_factory=dict)  # verdict and reason of the model, if it was asked

    @property
    def key(self) -> tuple[str, str, str]:
        return self.repo, self.file, self.symbol or self.config_key or str(self.line)

    @property
    def where(self) -> str:
        return f"{self.repo}/{self.file}" + (f"#L{self.line}" if self.line else "")


class Contract(BaseModel):
    id: str  # "shop-stock:POST /stock/{sku}/reservations", "topic:orders.created", "lib:shop-common"
    provider_repo: str
    consumer_repos: list[str]
    kind: ContractKind
    evidence: list[str] = Field(default_factory=list)
    provider_symbols: list[str] = Field(default_factory=list)  # code of the provider that defines it
    consumer_symbols: list[str] = Field(default_factory=list)  # "<repository>:<symbol>" that uses it


class ChildTask(BaseModel):
    task_id: str
    repo: str
    wave: int
    risk_tier: Tier
    requirement_ids: list[str]
    depends_on: list[str]
    title: str = ""
    tier_reason: str = ""
    concept_ids: list[str] = Field(default_factory=list)
    targets: list[ImpactTarget] = Field(default_factory=list)
    contracts: list[str] = Field(default_factory=list)  # contracts the targets touch
    changes_contract: bool = False
    allowed_paths: list[str] = Field(default_factory=list)
    owner: str = "OWNER-TBD"
    reviewers: list[str] = Field(default_factory=list)


class RepoInfo(BaseModel):
    """What the plan needs to know about a repository, so that it can be refined without reading the code again."""

    sha: str
    service: str
    owner: str
    test_paths: list[str] = Field(default_factory=list)
    is_library: bool = False
    context: dict[str, list[str]] = Field(default_factory=dict)  # short card: section -> lines, for the context pack
    harness_gaps: list[str] = Field(default_factory=list)  # why DevAgent cannot check its own work here


class EpicState(BaseModel):
    epic_id: str
    epic_text: str
    intent: dict[str, Any] | None = None
    ears_requirements: list[dict[str, Any]] = Field(default_factory=list)  # id, text, owner_tbd_fields, status
    concepts: list[str] = Field(default_factory=list)
    impact: list[ImpactTarget] = Field(default_factory=list)
    low_confidence: list[ImpactTarget] = Field(default_factory=list)  # shown to people, never planned
    contracts: list[Contract] = Field(default_factory=list)
    plan: list[ChildTask] = Field(default_factory=list)
    approvals: list[dict[str, Any]] = Field(default_factory=list)  # {who, what, tier, at, items}
    context_packs: dict[str, dict[str, Any]] = Field(default_factory=dict)  # task_id -> context pack
    pr_status: dict[str, str] = Field(default_factory=dict)  # task_id -> draft|changes|approved|blocked|skipped|...
    run_log: list[dict[str, Any]] = Field(default_factory=list)  # one row per stage: run_id, tokens, cost, seconds
    open_questions: list[str] = Field(default_factory=list)
    revisions: list[dict[str, str]] = Field(default_factory=list)  # {by, at, comment}
    repos: dict[str, RepoInfo] = Field(default_factory=dict)
    runtime: dict[str, Any] = Field(default_factory=dict)
    shortlist: list[dict[str, Any]] = Field(default_factory=list)  # {repo, score, why}; empty when all were read
    depends_on_impact: list[dict[str, Any]] = Field(default_factory=list)  # {repo, depth, via}: check, not planned
    vocab_version: str = ""
    graph_version: str = ""
    umbrella_issue: str | None = None
    created_at: str = Field(default_factory=now)

    def ask(self, question: str) -> None:
        if question not in self.open_questions:
            self.open_questions.append(question)

    def task(self, task_id: str) -> ChildTask:
        found = next((t for t in self.plan if t.task_id == task_id), None)
        if found is None:
            raise KeyError(f"{self.epic_id} has no task {task_id}")
        return found

    def approved(self, what: str, item: str) -> dict[str, Any] | None:
        """The recorded approval of one item (a task or requirement id), if there is one."""
        return next((a for a in self.approvals if a["what"] == what and item in a.get("items", [])), None)


class Approvers(Strict):
    product_owner: list[str] = Field(default_factory=lambda: ["approver", "admin"], min_length=1)
    tech_lead: list[str] = Field(default_factory=lambda: ["approver", "admin"], min_length=1)
    architect: list[str] = Field(default_factory=lambda: ["approver", "admin"], min_length=1)


class Reviewers(Strict):
    low: list[str] = Field(default_factory=list)
    medium: list[str] = Field(default_factory=lambda: ["code_owner"])
    high: list[str] = Field(default_factory=lambda: ["code_owner"])


class FleetSettings(Strict):
    """The repository cards and the graph that joins them (`epic scan`)."""

    max_repos: int = Field(default=15, ge=1)  # an epic reads at most this many repositories in full
    workers: int = Field(default=2, ge=1, le=16)
    max_age_hours: int = Field(default=24, ge=1)
    max_card_kb: int = Field(default=8, ge=2, le=32)
    sentinel: str = "off"  # off | store (its database) | path of a `sentinel export --format json` file
    require_harness: bool = True  # no context pack for a repository where DevAgent cannot check its work


class EpicSettings(Strict):
    """config/epic.yaml (falls back to config/epic.example.yaml)."""

    workspace: str = "workspace"
    repos_file: str = "config/epic_repos.txt"
    service_catalog: str = "config/service_catalog.yaml"
    vocabulary: list[str] = Field(default_factory=lambda: ["vocab/concepts.yaml"], min_length=1)
    embeddings: Literal["off", "gateway"] = "off"
    similarity: float = Field(default=0.80, gt=0, le=1)
    llm: Literal["off", "gateway"] = "off"
    review_alias: str = "smart"
    max_reviews: int = Field(default=30, ge=0)
    min_confidence: float = Field(default=0.5, ge=0, le=1)
    max_child_tasks: int = Field(default=20, ge=1, le=20)
    max_draft_prs: int = Field(default=20, ge=1, le=20)
    max_parallel: int = Field(default=4, ge=1, le=10)
    max_pack_kb: int = Field(default=8, ge=1, le=8)
    enabled_tiers: list[Tier] = Field(default=["low"])
    approvers: Approvers = Field(default_factory=Approvers)
    reviewers: Reviewers = Field(default_factory=Reviewers)
    jira_project: str = ""
    critical_journeys: list[str] = Field(default_factory=list)
    elk: ElkConfig = Field(default_factory=ElkConfig)
    fleet: FleetSettings = Field(default_factory=FleetSettings)

    @property
    def out(self) -> Path:
        p = Path(self.workspace)
        return p if p.is_absolute() else ROOT / p

    def epic_dir(self, epic_id: str) -> Path:
        if not EPIC_ID.match(epic_id):
            raise ValueError(f"epic id {epic_id!r} must look like EPIC-123")
        return self.out / "epics" / epic_id

    def archnfr(self) -> Settings:
        """The same repositories, catalog and ELK, in the form the shared fact extraction expects."""
        return Settings(
            workspace=self.workspace,
            repos_file=self.repos_file,
            service_catalog=self.service_catalog,
            llm=self.llm,
            review_alias=self.review_alias,
            critical_journeys=self.critical_journeys,
            elk=self.elk,
        )


def load_epic_settings(path: Path | None = None) -> EpicSettings:
    for candidate in [path] if path else [config_dir() / "epic.yaml", config_dir() / "epic.example.yaml"]:
        if candidate and candidate.exists():
            data = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            if workspace := os.environ.get("HAPM_ARCHNFR_WORKSPACE"):
                data["workspace"] = workspace
            return EpicSettings.model_validate(data)
    raise FileNotFoundError(f"no settings file: {path or config_dir() / 'epic.yaml'}")


def state_path(settings: EpicSettings, epic_id: str) -> Path:
    return settings.epic_dir(epic_id) / "state.json"


def load_state(settings: EpicSettings, epic_id: str) -> EpicState:
    path = state_path(settings, epic_id)
    if not path.exists():
        raise FileNotFoundError(f"{epic_id} has no state yet: run the epic agent or `epic plan` first")
    return EpicState.model_validate_json(path.read_text(encoding="utf-8"))


def save_state(settings: EpicSettings, state: EpicState) -> Path:
    path = state_path(settings, state.epic_id)
    part = path.with_suffix(".part")
    write_text(part, state.model_dump_json(indent=1))
    part.replace(path)  # a reader never sees half a file
    return path


def write_json(path: Path, data: Any) -> None:
    write_text(path, json.dumps(data, indent=1, ensure_ascii=False) + "\n")
