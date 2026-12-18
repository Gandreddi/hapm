"""The steps shared by the CLI and the agents: load -> extract -> link -> NFR analysis -> documents."""

import json
import shutil
from dataclasses import dataclass, field
from typing import Any

from hapm_archnfr import drafts as drafts_mod
from hapm_archnfr import triage
from hapm_archnfr.arch import ArchAgent, doc_facts
from hapm_archnfr.code import RepoCode
from hapm_archnfr.elk import Runtime, load_runtime
from hapm_archnfr.extract import extract_cached
from hapm_archnfr.graph import RequestPath, SystemGraph, draft_catalog, load_catalog, save_catalog
from hapm_archnfr.model import Fact, Finding, Nfr, Settings, read_jsonl, write_jsonl, write_text
from hapm_archnfr.ranking import EarsDraft, ears, load_catalog_file, load_ranking, rank
from hapm_archnfr.reports import repo_report, summary
from hapm_archnfr.review import Chat, gateway_chat, review
from hapm_archnfr.rules import Context, load_rules, run_rules
from hapm_archnfr.runlog import RunLog
from hapm_archnfr.sources import Source, read_repos_file, read_source
from hapm_archnfr.validate import DocReport, report_text, validate


class GateClosed(PermissionError):
    """An NFR stage was requested before the previous stage passed its gate."""


@dataclass
class World:
    """Everything known about the repositories of one run."""

    settings: Settings
    log: RunLog
    sources: dict[str, Source]
    codes: dict[str, RepoCode]
    facts: dict[str, list[Fact]]
    graph: SystemGraph
    paths: list[RequestPath]
    runtime: Runtime
    catalog_confirmed: bool
    failures: dict[str, str] = field(default_factory=dict)

    @property
    def shas(self) -> dict[str, str]:
        return {r: s.snapshot.sha for r, s in self.sources.items()}


def build_world(settings: Settings, log: RunLog, only: list[str] | None = None, save: bool = True) -> World:
    """`save=False` leaves the system graph and draft catalog of the last `archnfr` run untouched."""
    out = settings.out
    refs = read_repos_file(settings.path(settings.repos_file))
    if only:
        unknown = set(only) - {r.name for r in refs}
        if unknown:
            raise ValueError(f"not in {settings.repos_file}: {', '.join(sorted(unknown))}")
        refs = [r for r in refs if r.name in only]
    sources: dict[str, Source] = {}
    codes: dict[str, RepoCode] = {}
    facts: dict[str, list[Fact]] = {}
    failures: dict[str, str] = {}
    for ref in refs:
        try:  # one unreadable repository never stops the others
            with log.tool("read_source", repo=ref.name) as info:
                src = read_source(ref, out / "clones")
                info.update(sha=src.snapshot.sha, files=len(src.snapshot.files), redactions=src.redactions)
            with log.tool("extract", repo=ref.name) as info:
                code = RepoCode(src.snapshot)
                rows, cached = extract_cached(code, src, out)
                info.update(facts=len(rows), cached=cached)
        except Exception as exc:
            failures[ref.name] = f"{type(exc).__name__}: {str(exc)[:200]}"
            continue
        sources[ref.name], codes[ref.name], facts[ref.name] = src, code, rows
    if not facts:
        raise RuntimeError(f"no repository could be read: {failures}")
    with log.tool("elk", backend=settings.elk.backend) as info:
        runtime = load_runtime(settings)
        info["services"] = len(runtime.services)
    catalog = settings.path(settings.service_catalog)
    confirmed = False
    services = draft_catalog(facts)
    if catalog.exists():
        listed, confirmed = load_catalog(catalog)
        names = {s.repo for s in listed}
        services = [s for s in listed if s.repo in facts] + [s for s in services if s.repo not in names]
    graph = SystemGraph(facts, services)
    if save:
        save_catalog(out / "service_catalog.draft.yaml", services, confirmed)
        write_text(out / "facts" / "_system" / "graph.json", json.dumps(graph.as_dict(), indent=1, ensure_ascii=False))
    paths = graph.paths(settings.critical_journeys, runtime.traffic)
    return World(settings, log, sources, codes, facts, graph, paths, runtime, confirmed, failures)


def check_data_approval(aliases: list[str]) -> None:
    """Repository content goes to a model only when the office approval is recorded in config/providers.yaml."""
    from hapm_sentinel.llm import load_providers

    config = load_providers()
    kinds = {
        config["providers"][t["provider"]]["type"]
        for alias in aliases
        for t in config.get("aliases", {}).get(alias, {}).get("targets", [])
    }
    if kinds - {"fake"} and not str(config.get("data_approval") or "").strip():
        raise PermissionError("data_approval is empty in config/providers.yaml: code must not be sent to a model yet")


def pick_chat(settings: Settings, log: RunLog) -> Chat | None:
    if settings.llm == "off":
        return None
    check_data_approval([settings.review_alias, settings.summary_alias])
    return gateway_chat(log.run_id)


@dataclass
class NfrResult:
    nfr: Nfr
    findings: list[Finding]
    drafts: list[dict[str, Any]]
    gate: str


def run_nfr(world: World, nfr: Nfr, chat: Chat | None = None, override: str | None = None) -> NfrResult:
    s, out, log = world.settings, world.settings.out, world.log
    ok, why = triage.stage_gate(s, nfr)
    if nfr not in s.enabled_nfrs:
        ok, why = False, f"{nfr} is not in enabled_nfrs. {why[0].upper()}{why[1:]}"
    if not ok and not override:
        raise GateClosed(why)
    marker = f"{override} ({why})" if override and not ok else None
    log.write("gate", nfr, passed=ok, reason=why, override=override)
    catalog, ranking = load_catalog_file(), load_ranking()
    rules = load_rules(nfrs=[nfr])
    by_id = {r.id: r for r in rules}
    found: list[Finding] = []
    for repo, code in world.codes.items():
        with log.tool("rules", repo=repo, nfr=nfr) as info:
            rows = run_rules(rules, Context(code, world.facts[repo]), world.shas[repo])
            info["findings"] = len(rows)
            found += rows
    if s.roslyn != "off":
        from hapm_archnfr.roslyn import confirm

        confirm(found, world.codes, s.roslyn, log)
    found = rank(found, world.graph, world.paths, world.runtime, catalog, ranking)
    if chat:
        review(found, by_id, world.codes, world.graph, catalog, s, chat, log)
    reqs = catalog.nfrs[nfr].requirements
    drafts: dict[tuple[str, str], EarsDraft] = {(r.id, repo): ears(r, repo, world.runtime) for r in reqs for repo in world.facts}  # fmt: skip
    for repo in world.facts:
        mine = [f for f in found if f.repo == repo]
        path = out / "facts" / repo / "nfr_findings.jsonl"
        others = [r for r in read_jsonl(path) if r["nfr"] != nfr]
        write_jsonl(path, others + [f.as_dict() for f in mine])
        wanted = {f.requirement for f in mine}
        on_path = any(repo in p.repos for p in world.paths)
        shown = [drafts[(r.id, repo)] for r in reqs if r.id in wanted or on_path]
        text = repo_report(nfr, repo, world.shas[repo], mine, shown, by_id, catalog, world.runtime, marker)
        write_text(out / "reports" / "nfr" / nfr / f"{repo}.md", text)
    write_text(out / "reports" / "nfr" / nfr / "summary.md", summary(nfr, found, world.shas, world.paths, rules, world.runtime, marker))  # fmt: skip
    triage.write_triage(out, nfr, found)
    triage.write_matrix(out, nfr, found, {k: d.text for k, d in drafts.items()}, set(world.facts))
    dismissed = {i for i, d in triage.decisions(out, nfr).items() if d["decision"] == "reject"}
    made = drafts_mod.write_drafts(s, nfr, found, drafts, log.run_id, dismissed)
    log.write("output", "nfr", nfr=nfr, findings=len(found), drafts=len(made))
    return NfrResult(nfr, found, made, why)


def saved_findings(world: World) -> list[Finding]:
    """Findings of earlier NFR runs, when they were made on the same commit."""
    out: list[Finding] = []
    for repo, sha in world.shas.items():
        rows = read_jsonl(world.settings.out / "facts" / repo / "nfr_findings.jsonl")
        out += [Finding.from_dict(r) for r in rows if r["sha"] == sha]
    return sorted(out, key=lambda f: (-f.risk, f.id))


def run_arch(world: World, chat: Chat | None = None) -> list[DocReport]:
    s, log = world.settings, world.log
    findings = saved_findings(world)
    agent = ArchAgent(
        world.graph, world.paths, world.runtime, findings, world.shas, world.catalog_confirmed, s, chat, log
    )
    docs = s.out / "docs"
    files = {r: src.snapshot.files for r, src in world.sources.items()}
    facts = doc_facts(world.graph)
    reports: list[DocReport] = []
    pages = [(f"{repo}/{kind}.md", build(repo)) for repo in world.facts for kind, build in (("HLD", agent.hld), ("LLD", agent.lld))]  # fmt: skip
    pages.append(("_system/HLD.md", agent.system()))
    for name, doc in pages:
        text = doc.text()
        with log.tool("validate", document=name) as info:
            report = validate(name, text, files, facts, findings)
            info.update(coverage=round(report.coverage, 3), errors=len(report.errors))
        write_text(docs / name, text)
        reports.append(report)
    write_text(docs / "validation.md", report_text(reports))
    rows = [
        {"name": r.name, "coverage": r.coverage, "questions": r.questions, "errors": len(r.errors)} for r in reports
    ]
    write_text(docs / "validation.json", json.dumps(rows, indent=1))
    return reports


def finished_runs(settings: Settings) -> list[dict[str, Any]]:
    runs = []
    for path in sorted((settings.out / "runs").glob("*.jsonl")):
        rows = read_jsonl(path)
        done = next((r for r in rows if r["kind"] == "finish"), None)
        if done:
            runs.append({**done, "command": rows[0]["name"]})
    return sorted(runs, key=lambda r: r["ts"])


def run_eval(settings: Settings) -> Any:
    path = settings.out / "docs" / "validation.json"
    docs = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    coverage = {d["name"]: float(d["coverage"]) for d in docs}
    return triage.poc_eval(settings, finished_runs(settings), coverage, sum(int(d["questions"]) for d in docs))


def doctor(settings: Settings) -> list[tuple[str, bool, str]]:
    """Checks before a run: (name, ok, detail). Optional tools that are missing are reported, not fatal."""
    checks: list[tuple[str, bool, str]] = []
    repos = settings.path(settings.repos_file)
    try:
        refs = read_repos_file(repos)
        missing = [r.name for r in refs if not r.location.startswith(("https://", "ssh://", "git@")) and not settings.path(r.location).is_dir()]  # fmt: skip
        checks.append(("repositories", bool(refs) and not missing, f"{len(refs)} listed" + (f", missing: {', '.join(missing)}" if missing else "")))  # fmt: skip
    except (OSError, ValueError) as exc:
        checks.append(("repositories", False, str(exc)[:200]))
    try:
        catalog = load_catalog_file()
        load_ranking()
        rules = load_rules()
        for r in rules:
            catalog.requirement(r.requirement)
        checks.append(("rules and catalog", True, f"{len(rules)} rules"))
    except Exception as exc:
        checks.append(("rules and catalog", False, f"{type(exc).__name__}: {str(exc)[:200]}"))
    try:
        runtime = load_runtime(settings)
        checks.append(("ELK", True, "off: findings will be static only" if runtime.source == "off" else f"{len(runtime.services)} services"))  # fmt: skip
    except Exception as exc:
        checks.append(("ELK", False, str(exc)[:200]))
    path = settings.path(settings.service_catalog)
    confirmed = path.exists() and load_catalog(path)[1]
    checks.append(("service catalog", True, "confirmed" if confirmed else "draft: owners have not confirmed it"))
    checks.append(("model review", True, "through the gateway" if settings.llm == "gateway" else "off"))
    for tool, use in (
        ("git", "reads commits"),
        ("mmdc", "renders diagrams (optional)"),
        ("dotnet", "Roslyn (optional)"),
    ):
        found = shutil.which(tool) is not None
        checks.append((tool, found or tool != "git", f"{'found' if found else 'missing'}: {use}"))
    return checks
