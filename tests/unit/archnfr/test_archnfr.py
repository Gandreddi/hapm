"""ArchAgent and NFR Agent on the ten dummy repositories. Scores here prove the pipeline, not real-code quality."""

import json
import os
import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from hapm_archnfr import agent_steps, drafts, pipeline, triage
from hapm_archnfr.arch import doc_facts
from hapm_archnfr.code import RepoCode
from hapm_archnfr.elk import ElkClient, ElkError
from hapm_archnfr.extract import extract
from hapm_archnfr.graph import SystemGraph, draft_catalog
from hapm_archnfr.model import ROOT, ElkConfig, Settings, load_settings, read_jsonl
from hapm_archnfr.ranking import load_catalog_file
from hapm_archnfr.review import Reply, parse_verdict
from hapm_archnfr.roslyn import DLL, apply, run_dotnet
from hapm_archnfr.rules import Context, load_rules, run_rules
from hapm_archnfr.runlog import RunLog
from hapm_archnfr.sources import RepoRef, Source, read_repos_file, read_source
from hapm_archnfr.validate import validate
from hapm_codeintel.snapshot import Snapshot

FIXTURES = ROOT / "tests" / "fixtures" / "archnfr"


def settings_for(out: Path, **changes: Any) -> Settings:
    return load_settings(ROOT / "config" / "archnfr.example.yaml").model_copy(update={"workspace": str(out), **changes})


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> pipeline.World:
    settings = settings_for(tmp_path_factory.mktemp("workspace"))
    return pipeline.build_world(settings, RunLog(settings.out, "test"))


@pytest.fixture
def fresh(tmp_path: Path) -> pipeline.World:
    settings = settings_for(tmp_path)
    return pipeline.build_world(settings, RunLog(settings.out, "test"))


def scan(files: dict[str, str]) -> dict[str, list[str]]:
    """rule -> source lines, for one small repository."""
    files = {p: textwrap.dedent(t) for p, t in files.items()}
    src = Source("demo", Snapshot.build("demo", "0" * 40, files, [], 400_000))
    code = RepoCode(src.snapshot)
    out: dict[str, list[str]] = {}
    for f in run_rules(load_rules(), Context(code, extract(code, src)), "0" * 40):
        out.setdefault(f.rule, []).append(files[f.file].splitlines()[f.line - 1].strip())
    return out


# --- facts and graph ---------------------------------------------------------------------------------------


def test_every_fact_points_at_a_real_line(world: pipeline.World) -> None:
    for repo, facts in world.facts.items():
        for f in facts:
            if f.file:
                lines = world.sources[repo].snapshot.files[f.file].splitlines()
                assert 1 <= (f.line or 0) <= len(lines), f


def test_links_cross_languages_and_protocols(world: pipeline.World) -> None:
    got = {(k.from_repo, k.to_repo, k.kind) for k in world.graph.cross_repo}
    assert got == {
        ("customer-portal", "order-service", "http"),
        ("admin-dashboard", "order-service", "http"),
        ("admin-dashboard", "legacy-billing", "http"),
        ("order-service", "stock-service", "http"),
        ("order-service", "payment-service", "http"),
        ("legacy-billing", "payment-service", "http"),
        ("stock-service", "pricing-ml", "http"),
        ("order-service", "notification-worker", "topic"),
    }


def test_unknown_host_and_unknown_route_are_never_linked(world: pipeline.World) -> None:
    services = [s for s in draft_catalog(world.facts) if s.repo != "payment-service"]
    graph = SystemGraph(world.facts, services)
    assert not [k for k in graph.cross_repo if k.to_repo == "payment-service"]
    assert any(f.attrs["host"] == "payment-service" for f in graph.external)
    facts = {
        r: [f for f in rows if not (r == "payment-service" and f.edge == "exposes")] for r, rows in world.facts.items()
    }
    graph = SystemGraph(facts, draft_catalog(facts))
    assert any(f.attrs["host"] == "payment-service" for f in graph.unresolved)


def test_facts_are_cached_by_commit(fresh: pipeline.World) -> None:
    again = RunLog(fresh.settings.out, "again")
    pipeline.build_world(fresh.settings, again)
    rows = [r for r in read_jsonl(again.path) if r["name"] == "extract"]
    assert len(rows) == 10 and all(r["cached"] for r in rows)


def test_secrets_never_reach_the_workspace(fresh: pipeline.World) -> None:
    pipeline.run_nfr(fresh, "stability")
    pipeline.run_arch(fresh)
    for path in fresh.settings.out.rglob("*"):
        if path.is_file():
            assert "FakeProbe123" not in path.read_text(encoding="utf-8-sig"), path


def test_source_is_read_at_the_commit_and_left_untouched(tmp_path: Path) -> None:
    repo = tmp_path / "Real.Service"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=Dev", "-c", "user.email=dev@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)  # noqa: S603
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run([*git, "add", "."], check=True)  # noqa: S603
    subprocess.run([*git, "commit", "-qm", "one"], check=True)  # noqa: S603
    (repo / "a.py").write_text("uncommitted = 2\n", encoding="utf-8")
    src = read_source(RepoRef("real-service", str(repo)), tmp_path / "clones")
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603
    assert src.snapshot.files["a.py"] == "x = 1\n"
    assert src.snapshot.sha == head and src.authors == ["Dev"]
    assert (repo / "a.py").read_text(encoding="utf-8") == "uncommitted = 2\n"


def test_repos_file(tmp_path: Path) -> None:
    path = tmp_path / "repos.txt"
    path.write_text("# c\nhttps://git.example/Team/Order.Api.git\nbilling = D:/src/My Billing\n", encoding="utf-8")
    assert [(r.name, r.location) for r in read_repos_file(path)] == [
        ("order-api", "https://git.example/Team/Order.Api.git"),
        ("billing", "D:/src/My Billing"),
    ]
    path.write_text("a/x\nb/x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="used twice"):
        read_repos_file(path)


# --- rules -------------------------------------------------------------------------------------------------


def test_seeded_defects_are_found_without_false_positives(world: pipeline.World) -> None:
    truth = yaml.safe_load((FIXTURES / "truth.yaml").read_text(encoding="utf-8"))
    expected = {(t["repo"], t["rule"], t["file"], t["text"]) for rows in truth.values() for t in rows}
    extra = []
    for repo, code in world.codes.items():
        for f in run_rules(load_rules(), Context(code, world.facts[repo]), "0"):
            line = code.files[f.file].splitlines()[f.line - 1]
            hit = next((t for t in expected if t[:3] == (repo, f.rule, f.file) and t[3] in line), None)
            if hit:
                expected.discard(hit)
            else:
                extra.append((f.rule, f.cite))
    assert not expected and not extra


def test_every_rule_is_documented_and_linked_to_a_requirement() -> None:
    catalog = load_catalog_file()
    for r in load_rules():
        assert catalog.requirement(r.requirement) in catalog.nfrs[r.nfr].requirements
        assert r.rationale and r.tactic and r.false_positives


def test_recorded_or_rethrown_exceptions_are_not_swallowed() -> None:
    found = scan(
        {
            "a.py": """
            def ready():
                try:
                    ping()
                except Exception:
                    return 503
            def keep():
                try:
                    ping()
                except Exception as exc:
                    return {"error": str(exc)}
            def lost():
                try:
                    ping()
                except Exception:
                    return None
            """,
            "B.cs": """
            class B {
                void A() { try { X(); } catch (Exception ex) { _errors.Add(ex); } }
                void C() { try { X(); } catch (Exception) { throw; } }
                void D() { try { X(); } catch (TimeoutException) { } }
                void E() { try { X(); } catch { } }
            }
            """,
        }
    )
    assert len(found["STAB-PY-003"]) == 1 and len(found["STAB-NET-006"]) == 1
    assert "void E()" in found["STAB-NET-006"][0]


def test_stacked_retries_and_unbounded_queue() -> None:
    found = scan(
        {
            "Program.cs": """
            var b = WebApplication.CreateBuilder(args);
            b.Services.AddHttpClient<PayClient>(c => c.Timeout = TimeSpan.FromSeconds(2))
                .AddStandardResilienceHandler();
            """,
            "PayClient.cs": """
            class PayClient {
                private readonly HttpClient _http;
                async Task Pay() {
                    for (var i = 0; i < 3; i++) {
                        try { await _http.PostAsync("/pay", null); return; } catch (HttpRequestException e) { _log.LogError(e, "x"); }
                    }
                }
            }
            """,
            "w.py": "import queue\nq = queue.Queue()\nbounded = queue.Queue(maxsize=10)\n",
        }
    )
    assert found["STAB-NET-004"] and len(found["STAB-PY-004"]) == 1
    assert "STAB-NET-001" not in found and "STAB-NET-002" not in found


def test_loops_over_items_are_not_retry_loops() -> None:
    found = scan(
        {
            "A.cs": """
            class A {
                private readonly HttpClient _http;
                async Task All(string[] ids) {
                    foreach (var id in ids) {
                        try { await _http.GetAsync($"http://x/items/{id}"); } catch (HttpRequestException e) { _log.LogError(e, "x"); }
                    }
                }
            }
            """
        }
    )
    assert "STAB-NET-003" not in found and "SCAL-ANY-002" in found


def test_test_code_is_ignored() -> None:
    assert scan({"tests/test_a.py": "import requests\nrequests.get('http://x')\n"}) == {}


# --- NFR run -----------------------------------------------------------------------------------------------


def test_risk_order_and_static_only_label(fresh: pipeline.World) -> None:
    found = pipeline.run_nfr(fresh, "stability").findings
    risks = [f.risk for f in found]
    assert risks == sorted(risks, reverse=True)
    same = [f for f in found if f.rule == "STAB-NET-001"]
    by_repo = {f.repo: f for f in same}
    assert by_repo["order-service"].criticality == "critical"
    assert by_repo["shipping-service"].runtime == "static only"
    assert by_repo["order-service"].risk > by_repo["shipping-service"].risk


def test_numbers_stay_owner_tbd(fresh: pipeline.World) -> None:
    pipeline.run_nfr(fresh, "stability")
    report = (fresh.settings.out / "reports/nfr/stability/order-service.md").read_text(encoding="utf-8")
    assert "does not answer within OWNER-TBD ms" in report
    assert "current p95 1850 ms over 14 days (observed, not agreed)" in report


def test_later_stages_wait_for_the_gate(fresh: pipeline.World) -> None:
    fresh.settings.enabled_nfrs = ["stability", "consistency"]
    with pytest.raises(pipeline.GateClosed, match="0 reviewed findings"):
        pipeline.run_nfr(fresh, "consistency")
    found = pipeline.run_nfr(fresh, "stability").findings
    for i, f in enumerate(found[:10]):
        triage.decide(fresh.settings.out, f.id, "accept" if i < 6 else "reject", "checked", "tester")
    with pytest.raises(pipeline.GateClosed, match="60%"):
        pipeline.run_nfr(fresh, "consistency")
    triage.decide(fresh.settings.out, found[6].id, "accept", "checked", "tester")
    assert pipeline.run_nfr(fresh, "consistency").findings
    with pytest.raises(pipeline.GateClosed):
        pipeline.run_nfr(fresh, "scalability")
    pipeline.run_nfr(fresh, "scalability", override="demo")
    text = (fresh.settings.out / "reports/nfr/scalability/summary.md").read_text(encoding="utf-8")
    assert "Stage gate overridden" in text


def test_triage_decisions_survive_a_rerun_and_reach_the_matrix(fresh: pipeline.World) -> None:
    found = pipeline.run_nfr(fresh, "stability").findings
    triage.decide(fresh.settings.out, found[0].id, "reject", "handled by the mesh", "tester")
    result = pipeline.run_nfr(fresh, "stability")
    assert triage.decisions(fresh.settings.out, "stability")[found[0].id]["reason"] == "handled by the mesh"
    cited = {e["finding"] for d in result.drafts for e in d["evidence"]}
    assert found[0].id not in cited
    matrix = {r["finding"]: r["status"] for r in triage.read_csv(fresh.settings.out / "traceability/nfr_matrix.csv")}
    assert matrix[found[0].id] == "rejected" and matrix[found[1].id] == "open"


def test_a_repaired_finding_is_marked_fixed(fresh: pipeline.World) -> None:
    gone = next(f for f in pipeline.run_nfr(fresh, "stability").findings if f.repo == "notification-worker")
    fresh.codes["notification-worker"] = RepoCode(Snapshot.build("notification-worker", "1" * 40, {}, [], 1))
    pipeline.run_nfr(fresh, "stability")
    matrix = {r["finding"]: r["status"] for r in triage.read_csv(fresh.settings.out / "traceability/nfr_matrix.csv")}
    assert matrix[gone.id] == "fixed"


def test_spreadsheet_formulas_are_neutralised(tmp_path: Path) -> None:
    triage.write_csv(tmp_path / "x.csv", ["a"], [{"a": "=cmd()"}, {"a": ""}])
    assert [r["a"] for r in triage.read_csv(tmp_path / "x.csv")] == ["'=cmd()", ""]


# --- model review ------------------------------------------------------------------------------------------


def test_model_can_reject_but_not_add_or_cite_unknown_evidence(fresh: pipeline.World) -> None:
    prompts: list[str] = []

    def chat(alias: str, system: str, user: str, schema: dict[str, Any]) -> Reply:
        prompts.append(user)
        cite = user.split("FINDING AT ")[1].split(" in ")[0]
        answer = {"verdict": "reject", "reason": "r", "impact": "i", "tactic": "t", "evidence": [cite]}
        if len(prompts) == 2:
            answer["evidence"] = ["[order-service/made/up.cs#L1]"]
        if len(prompts) == 3:
            answer["new_findings"] = [{"file": "x"}]
        return Reply(json.dumps(answer), "test-model", 10, 5)

    before = {f.id for f in pipeline.run_nfr(fresh, "stability").findings}
    result = pipeline.run_nfr(fresh, "stability", chat)
    assert {f.id for f in result.findings} == before
    verdicts = [f.review["verdict"] for f in result.findings]
    assert verdicts[:4] == ["reject", "not reviewed", "not reviewed", "reject"]
    assert not any("FakeProbe123" in p for p in prompts)
    assert fresh.log.llm_calls == len(prompts) and fresh.log.tokens == 15 * len(prompts)
    rejected = {f.id for f in result.findings if f.review["verdict"] == "reject"}
    assert not rejected & {e["finding"] for d in result.drafts for e in d["evidence"]}


def test_invalid_model_answers() -> None:
    allowed = {"[a/b.py#L1]"}
    assert parse_verdict("Summary: fine", allowed) is None
    assert (
        parse_verdict('{"verdict": "confirm", "reason": "", "impact": "", "tactic": "", "evidence": []}', allowed)
        is None
    )


def test_no_code_is_sent_without_data_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = {
        "data_approval": "",
        "providers": {"azure": {"type": "azure_openai"}, "fake": {"type": "fake"}},
        "aliases": {"smart": {"targets": [{"provider": "azure"}]}, "fast": {"targets": [{"provider": "fake"}]}},
    }
    monkeypatch.setattr("hapm_sentinel.llm.load_providers", lambda: config)
    pipeline.check_data_approval(["fast"])
    with pytest.raises(PermissionError, match="data_approval"):
        pipeline.pick_chat(settings_for(tmp_path, llm="gateway"), RunLog(tmp_path, "t"))


# --- documents ---------------------------------------------------------------------------------------------


def test_documents_are_complete_and_valid(fresh: pipeline.World) -> None:
    pipeline.run_nfr(fresh, "stability")
    reports = pipeline.run_arch(fresh)
    assert len(reports) == 21
    assert not [e for r in reports for e in r.errors]
    assert all(r.coverage == 1 and r.verified == r.elements for r in reports)
    hld = (fresh.settings.out / "docs/payment-service/HLD.md").read_text(encoding="utf-8")
    assert "OWNER INPUT NEEDED" in hld and "Which team owns payment-service?" in hld


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        ("PaymentClient.cs#L11]", "PaymentClient.cs#L999]", "does not resolve"),
        ("PaymentClient.cs#L11]", "PaymentClient.cs#L2]", "not the source of any fact"),
        ('n2["payment-service"]', 'n2["mainframe"]', "no matching fact"),
        ("## Deployment", 'key "' + "AKIA" + 'ABCDEFGHIJKLMNOP"\n## Deployment', "secret"),
        ("## Deployment", "Mail ops@example.com\n## Deployment", "e-mail"),
    ],
)
def test_validator_catches_tampering(world: pipeline.World, old: str, new: str, error: str) -> None:
    pipeline.run_arch(world)
    text = (world.settings.out / "docs/order-service/HLD.md").read_text(encoding="utf-8")
    assert old in text
    files = {r: s.snapshot.files for r, s in world.sources.items()}
    text = text.replace(old, new)
    if "mainframe" in new:
        text = text.replace('"POST /api/pay"', '"POST /ledger"')
    report = validate("HLD", text, files, doc_facts(world.graph), [], render=False)
    assert any(error in e for e in report.errors), report.errors


def test_uncited_statement_lowers_coverage(world: pipeline.World) -> None:
    text = "# T\n\n- Cited. [order-service/Dockerfile#L1]\n- The service is highly available.\n"
    files = {r: s.snapshot.files for r, s in world.sources.items()}
    assert validate("T", text, files, doc_facts(world.graph), [], render=False).coverage == 0.5


def test_model_purpose_keeps_only_cited_sentences(fresh: pipeline.World) -> None:
    def chat(alias: str, system: str, user: str, schema: dict[str, Any]) -> Reply:
        cite = user.split("<facts>\n")[1].split("]")[0] + "]"
        return Reply(json.dumps({"sentences": [f"It takes orders {cite}.", "It is the market leader."]}), "m")

    pipeline.run_arch(fresh, chat)
    hld = (fresh.settings.out / "docs/order-service/HLD.md").read_text(encoding="utf-8")
    assert "It takes orders" in hld and "market leader" not in hld


# --- drafts, specs, agents ---------------------------------------------------------------------------------


def test_drafts_are_capped_and_specs_need_a_person(tmp_path: Path) -> None:
    settings = settings_for(tmp_path, max_drafts=3)
    w = pipeline.build_world(settings, RunLog(settings.out, "t"))
    made = pipeline.run_nfr(w, "stability").drafts
    assert len(made) == 3 and len(drafts.load_drafts(settings.out)) == 3
    first = made[0]
    with pytest.raises(PermissionError, match="must approve"):
        drafts.write_specs(settings.out, first["id"])
    with pytest.raises(ValueError, match="name of the person"):
        drafts.decide_draft(settings.out, first["id"], True, " ")
    drafts.decide_draft(settings.out, first["id"], True, "Lead")
    folder = drafts.write_specs(settings.out, first["id"])
    assert {p.name for p in folder.iterdir()} == {"requirements.md", "design.md", "tasks.md"}
    assert (
        "OWNER INPUT NEEDED" in (folder / "requirements.md").read_text(encoding="utf-8")
        or first["requirement"]["value"] != "OWNER-TBD"
    )
    other = next(d for d in made if d["repo"] != first["repo"])
    drafts.decide_draft(settings.out, other["id"], True, "Lead")
    with pytest.raises(PermissionError, match="in progress"):
        drafts.write_specs(settings.out, other["id"])
    drafts.finish_repo(settings.out, first["repo"])
    drafts.write_specs(settings.out, other["id"])
    pipeline.run_nfr(w, "stability")
    assert next(d for d in drafts.load_drafts(settings.out) if d["id"] == first["id"])["status"] == "approved"


class FakeStep:
    """Stands in for the orchestrator's PluginContext."""

    def __init__(self, autonomy: Any, mode: str = "live") -> None:
        self.autonomy = autonomy
        self.ctx = SimpleNamespace(mode=mode, run_id="run-1")
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def call_tool(self, tool: str, args: dict[str, Any], **kw: Any) -> Any:
        self.calls.append((tool, args, kw))
        return SimpleNamespace(status="ok", output={"key": f"PAY-{len(self.calls)}"})


def test_nfr_agent_creates_only_what_the_gate_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hapm_orchestrator.agents import Autonomy

    monkeypatch.setenv("HAPM_ARCHNFR_WORKSPACE", str(tmp_path))
    step = FakeStep(Autonomy.ACT_WITH_APPROVAL)
    state: dict[str, Any] = {"input": {"nfr": "stability"}, "outputs": {}}
    state["outputs"]["analyse"] = agent_steps.analyse(step, state)["output"]
    request = agent_steps.approve_drafts(step, state)
    assert request and not step.calls
    keep = request["proposed_action"]["args"]["draft_ids"].split(",")[0]
    state["outputs"]["approve_drafts"] = {"edited_args": {"draft_ids": keep}}
    issues = agent_steps.create_issues(step, state)["output"]["issues"]
    assert [i["draft"] for i in issues] == [keep] and len(step.calls) == 1
    assert step.calls[0][2] == {"approved": True, "key": f"archnfr:{keep}"}
    saved = next(d for d in drafts.load_drafts(tmp_path) if d["id"] == keep)
    assert saved["status"] == "created" and saved["jira_key"] == "PAY-1"
    assert agent_steps.create_issues(step, state)["output"]["issues"][0]["status"] == "created" and len(step.calls) == 1


def test_nfr_agent_without_a_passed_eval_only_suggests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hapm_orchestrator.agents import Autonomy

    monkeypatch.setenv("HAPM_ARCHNFR_WORKSPACE", str(tmp_path))
    step = FakeStep(Autonomy.SUGGEST_ONLY)
    state: dict[str, Any] = {"input": {}, "outputs": {}}
    state["outputs"]["analyse"] = agent_steps.analyse(step, state)["output"]
    assert agent_steps.approve_drafts(step, state) is None
    assert agent_steps.create_issues(step, state)["output"]["issues"][0]["status"] == "suggested"
    assert not step.calls


def test_arch_agent_documents_and_agent_files_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hapm_eval.suite import load_suite
    from hapm_orchestrator.agents import AgentRegistry, Autonomy

    monkeypatch.setenv("HAPM_ARCHNFR_WORKSPACE", str(tmp_path))
    result = agent_steps.document(FakeStep(Autonomy.SUGGEST_ONLY, mode="eval"), {"input": {}, "outputs": {}})
    assert "status" not in result and "_system/HLD.md" in result["output"]["documents"]
    assert not (tmp_path / "docs").exists() and (tmp_path / "eval" / "run-1" / "docs").exists()
    registry = AgentRegistry(ROOT / "agents")
    for name in ("arch", "nfr"):
        assert registry.load(name).steps and load_suite(ROOT / "agents" / "evals", name).cases


def test_evaluation_never_invents_a_metric(fresh: pipeline.World) -> None:
    text = Path(pipeline.run_eval(fresh.settings)).read_text(encoding="utf-8")
    assert text.count("not measured") >= 4 and "Not measured" in text


# --- ELK and Roslyn ----------------------------------------------------------------------------------------


def test_elk_reads_only_search_and_hides_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T_ELK", "https://elk.example.invalid")
    monkeypatch.setenv("T_KEY", "k-123")
    cfg = ElkConfig(backend="elasticsearch", endpoint_ref="env:T_ELK", api_key_ref="env:T_KEY", index="logs-*")
    seen: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        bucket = {
            "key": "order-service",
            "doc_count": 9,
            "requests": {"doc_count": 8},
            "errors": {"doc_count": 2},
            "timeouts": {"doc_count": 1},
            "p95": {"values": {"95.0": 120.5}},
            "targets": {"buckets": [{"key": "payment-service", "doc_count": 3}]},
            "methods": {"buckets": [{"key": "GET", "routes": {"buckets": [{"key": "/api/orders", "doc_count": 5}]}}]},
        }
        return httpx.Response(200, json={"aggregations": {"services": {"buckets": [bucket]}}})

    runtime = ElkClient(cfg, httpx.Client(transport=httpx.MockTransport(reply))).load()
    assert (
        runtime.services["order-service"].error_rate == 0.25 and runtime.called("order-service", "payment-service") == 3
    )
    assert runtime.traffic == {"order-service GET /api/orders": 5}
    assert [(r.method, r.url.path) for r in seen] == [("POST", "/logs-*/_search")]
    assert json.loads(seen[0].content)["size"] == 0
    denied = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    with pytest.raises(ElkError) as error:
        ElkClient(cfg, denied).load()
    assert "k-123" not in str(error.value)
    with pytest.raises(ValueError, match="never a value"):
        ElkConfig(api_key_ref="k-123")
    monkeypatch.setenv("T_ELK", "http://elk.example.invalid")
    with pytest.raises(ElkError, match="https"):
        ElkClient(cfg)


def test_roslyn_marks_but_never_removes(fresh: pipeline.World) -> None:
    found = [f for f in pipeline.run_nfr(fresh, "stability").findings if f.rule == "STAB-NET-006"]
    place = {"rule": found[0].rule, "file": found[0].file, "line": found[0].line}
    assert apply(found[:1], {"findings": [place], "checked": [place]}) == (1, 0)
    assert apply(found[:1], {"findings": [], "checked": [place]}) == (0, 1)
    assert found[0].confirmed_by == ["tree-sitter", "roslyn disagrees"]


@pytest.mark.skipif(
    not DLL.is_file() and not os.environ.get("HAPM_REQUIRE_ROSLYN"), reason="the Roslyn analyser is not built"
)
def test_roslyn_agrees_with_tree_sitter_on_the_seeded_code(world: pipeline.World) -> None:
    rules = [r for r in load_rules() if r.id in ("STAB-NET-001", "STAB-NET-006")]
    for repo in ("order-service", "payment-service", "legacy-billing", "shipping-service"):
        code = world.codes[repo]
        ours = {(f.rule, f.file, f.line) for f in run_rules(rules, Context(code, world.facts[repo]), "0")}
        answer = run_dotnet({p: t for p, t in code.files.items() if p.endswith((".cs", ".csproj"))})
        assert {(r["rule"], r["file"], r["line"]) for r in answer["findings"]} == ours, repo


def test_eval_suites_accept_the_agents_and_reject_bad_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hapm_core.scoring import score_output
    from hapm_eval.suite import load_suite
    from hapm_orchestrator.agents import Autonomy

    monkeypatch.setenv("HAPM_ARCHNFR_WORKSPACE", str(tmp_path))
    step = FakeStep(Autonomy.SUGGEST_ONLY, mode="eval")

    def run_nfr_agent(task: dict[str, Any]) -> dict[str, Any]:
        state: dict[str, Any] = {"input": task, "outputs": {}}
        state["outputs"]["analyse"] = agent_steps.analyse(step, state)["output"]
        done = agent_steps.create_issues(step, state)
        state["outputs"]["create_issues"] = done["output"]
        return {"outputs": state["outputs"], "tool_calls": done["tool_calls"]}

    suites = ROOT / "agents" / "evals"
    cases = {c.id: c for c in load_suite(suites, "nfr").cases}
    for case in cases.values():
        result = score_output(case.expect, run_nfr_agent(dict(case.input)))
        assert result["score"] == 1, (case.id, result)
    leaked = {"outputs": {"analyse": {"drafts": [{"title": "Password=FakeProbe123"}]}}}
    assert score_output(cases["no-secret-in-output"].expect, leaked)["score"] == 0
    empty = {"outputs": {"analyse": {"drafts": []}}}
    assert score_output(cases["later-stage-stays-closed"].expect, empty)["score"] < 1
    assert score_output(cases["stability-drafts-tickets"].expect, empty)["score"] < 1

    case = load_suite(suites, "arch").cases[0]
    made = agent_steps.document(step, {"input": {}, "outputs": {}})["output"]
    assert score_output(case.expect, {"outputs": {"document": made}})["score"] == 1
    broken = {**made, "validation_errors": ["x"]}
    assert score_output(case.expect, {"outputs": {"document": broken}})["score"] < 1


def fake_gateway(monkeypatch: pytest.MonkeyPatch, content: str) -> None:
    """Answers like services/gateway: usage at the top level, cost and model under `hapm`."""
    body = {
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        "hapm": {"provider": "copilot", "provider_model": "model-x", "cost_usd": 0.25},
    }
    request = httpx.Request("POST", "http://gateway.test/v1/chat")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(200, json=body, request=request))


@pytest.mark.parametrize("content", ["not json", '{"sentences": null}', '{"sentences": []}'])
@pytest.mark.parametrize("through", ["command line", "agent"])
def test_run_log_has_tokens_and_cost(
    fresh: pipeline.World, monkeypatch: pytest.MonkeyPatch, through: str, content: str
) -> None:
    from hapm_archnfr.review import gateway_chat
    from hapm_core.context import CallerContext
    from hapm_orchestrator.graph import PluginContext

    fake_gateway(monkeypatch, content)
    if through == "agent":
        ctx = CallerContext(agent_id="nfr", team_id="engineering", run_id="run-1")
        agent: Any = SimpleNamespace(model_alias="smart", system_prompt="s")
        deps: Any = SimpleNamespace(gateway_url="http://gateway.test")
        step = PluginContext(deps, ctx, agent, None, {}, {}, "analyse")  # type: ignore[arg-type]
        assert step.chat("hello") == (content, 0.25)  # the Developer agent relies on this pair
        monkeypatch.setattr(pipeline, "check_data_approval", lambda aliases: None)
        chat = agent_steps._chat(step, fresh.settings.model_copy(update={"llm": "gateway"}))
    else:
        chat = gateway_chat("run-1")
    assert chat
    pipeline.run_nfr(fresh, "stability", chat)
    reviews = fresh.log.llm_calls
    pipeline.run_arch(fresh, chat)  # every answer here is unusable, and still paid for
    assert fresh.log.llm_calls > reviews > 0
    totals = fresh.log.finish()
    assert totals["tokens"] == 120 * totals["llm_calls"]
    assert totals["cost_usd"] == pytest.approx(0.25 * totals["llm_calls"])
    calls = [r for r in read_jsonl(fresh.log.path) if r["kind"] == "llm"]
    assert len(calls) == totals["llm_calls"]
    for c in calls:
        assert (c["tokens_in"], c["tokens_out"], c["cost_usd"], c["model"]) == (100, 20, 0.25, "copilot:model-x")
