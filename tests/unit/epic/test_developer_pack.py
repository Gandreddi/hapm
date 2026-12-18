"""DevAgent in verify mode: what it accepts, what it changes, and what it refuses."""

import json
from typing import Any

import pytest
from epic_kit import HANG, ORDER, Pctx, approve_epic, files, snapshot
from hapm_developer import epic_pack, steps
from hapm_epic.model import EpicSettings
from hapm_gateway.providers import PACK_EDIT_MARKER, fake_pack_edit

CLIENT = "orders/stock_client.py"


@pytest.fixture(autouse=True)
def platform(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The repository DevAgent reads; `changed` simulates commits made after the plan."""
    now: dict[str, Any] = {"changed": {}, "sha": "a" * 40}

    def fetch(pctx: Any, repo: Any, calls: Any, sha: str | None = None) -> Any:
        return snapshot(repo.name, sha or now["sha"], now["changed"])

    monkeypatch.setattr(steps, "fetch_snapshot", fetch)
    monkeypatch.setattr(steps, "record_sandbox_run", lambda *a: None)
    return now


def answer(path: str, old: str, new: str) -> str:
    text = files("shop-orders")[path]
    assert old in text
    return json.dumps({"edits": [{"path": path, "content": text.replace(old, new)}], "summary": "done"})


def task(given: dict[str, Any]) -> dict[str, Any]:
    return {"input": {"mode": "context_pack", "repo": given["repo"], "context_pack": given}, "outputs": {}}


def through_implement(pctx: Pctx, state: dict[str, Any]) -> dict[str, Any]:
    state["outputs"]["intake"] = steps.intake(pctx, state)["output"]
    state["outputs"]["plan_work"] = steps.plan(pctx, state)["output"]
    result = steps.implement(pctx, state)
    state["outputs"]["implement"] = result["output"]
    return result


def test_flag_tier_and_approval(settings: EpicSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    epic, _, _ = approve_epic(settings, "SHOP-1", HANG)
    given = epic.context_packs["SHOP-1-T1"]
    assert steps.intake(Pctx(), task(given)).get("status") != "failed"
    forged = {**given, "allowed_paths": ["orders/**", "deploy/**"]}
    assert "not the pack" in steps.intake(Pctx(), task(forged))["output"]["error"]
    other = settings.model_copy(update={"enabled_tiers": ["medium"]})
    monkeypatch.setattr(epic_pack, "load_epic_settings", lambda: other)
    assert "tier low is not enabled" in steps.intake(Pctx(), task(given))["output"]["error"]
    monkeypatch.delenv("USE_CONTEXT_PACK")
    assert "switched off" in steps.intake(Pctx(), task(given))["output"]["error"]


def test_one_task_to_a_draft_pull_request(settings: EpicSettings) -> None:
    epic, _, _ = approve_epic(settings, "SHOP-1", HANG)
    given = epic.context_packs["SHOP-1-T1"]
    state = task(given)
    pctx = Pctx("plan", [answer(CLIENT, "timeout=5", "timeout=(1, 5)")])
    out = through_implement(pctx, state)["output"]
    assert out["tests_passed"] and len(out["attempts"]) == 1 and out["tokens"] == 120
    documents = state["outputs"]["plan_work"]["documents"]
    assert all(r["text"] in documents["requirements.md"] for r in given["requirements"])
    assert steps.gate_request(pctx, state) is None  # the tech lead approved this plan already
    pctx.config = {"gate": "pull_request"}
    asked = steps.gate_request(pctx, state)
    assert asked and "draft" in asked["what"] and "timeout=(1, 5)" in asked["preview"]
    assert steps.open_pr(pctx, state)["output"] == {"skipped": "nobody approved the diff"} and not pctx.calls
    state["outputs"]["approve_pr"] = {"decision": "approve", "edited_args": None}
    assert steps.open_pr(pctx, state)["output"]["status"] == "ok"
    sent = {name: args for name, args, _ in pctx.calls}
    pr = sent["github_open_pull_request"]
    assert pr["draft"] is True and pr["title"].startswith("[SHOP-1][Tier: low] ")
    for part in ("## Requirements", "## Evidence", "## Tests", "## Contracts", "## Rollback", "REQ-01"):
        assert part in pr["body"]
    assert list(sent["github_push_branch"]["files"]) == [CLIENT]
    assert sent["jira_add_comment"]["issue_key"] == "PAY-900"


def test_rejected_edits_are_explained_to_the_model_then_blocked(settings: EpicSettings) -> None:
    epic, _, _ = approve_epic(settings, "SHOP-1", HANG)
    outside = json.dumps({"edits": [{"path": "deploy/main.tf", "content": "x"}]})
    failing = answer(CLIENT, "import httpx\n", "import httpx\n\nraise RuntimeError\n")
    pctx = Pctx(answers=["I cannot do that", outside, failing])
    result = through_implement(pctx, task(epic.context_packs["SHOP-1-T1"]))
    assert result["status"] == "failed" and len(result["output"]["attempts"]) == 3
    assert "blocked after 3 attempts" in result["output"]["error"]
    assert "outside the allowed paths" in pctx.prompts[2] and pctx.deps.extras["sandbox"].runs == 1


def test_breaking_a_contract_needs_the_architect(settings: EpicSettings) -> None:
    epic, _, _ = approve_epic(settings, "SHOP-1", ORDER)
    given = epic.context_packs["SHOP-1-T2"]
    edits: dict[str, str | None] = {
        "stock/api.py": files("shop-stock")["stock/api.py"].replace('{"status": "reserved"}', '{"id": "r-1"}')
    }
    cfg, snap = steps.project().sandbox, snapshot("shop-stock")
    _, report, reasons = epic_pack.check_edits(given, snap, edits, cfg, architect=False)
    assert any("loses field status" in r for r in reasons) and report.breaking
    assert not epic_pack.check_edits(given, snap, edits, cfg, architect=True)[2]
    medium = {**given, "risk_tier": "medium"}  # an approval does not help a task that is not high risk
    assert epic_pack.check_edits(medium, snap, edits, cfg, architect=True)[2]


def test_moved_and_missing_places(settings: EpicSettings, platform: dict[str, Any]) -> None:
    epic, _, _ = approve_epic(settings, "SHOP-1", HANG)
    given = epic.context_packs["SHOP-1-T1"]
    text = files("shop-orders")[CLIENT]
    platform.update(sha="b" * 40, changed={CLIENT: text.replace("import httpx\n", "import httpx\n\nLIMIT = 1\n")})
    moved = steps.intake(Pctx(), task(given))["output"]
    assert not moved["fallback"] and moved["targets"][0]["line"] > given["targets"][0]["line"]
    platform["changed"] = {CLIENT: text.replace("def reserve_stock(", "def hold_stock(")}
    found = steps.intake(Pctx(), task(given))["output"]
    assert found["fallback"] and "no longer in" in found["fallback_reasons"][0]
    assert all(t["file"].startswith("orders/") for t in found["targets"])  # this repository, allowed paths only


def test_places_found_again_need_a_person(settings: EpicSettings) -> None:
    epic, _, _ = approve_epic(settings, "SHOP-1", HANG)
    state = task(epic.context_packs["SHOP-1-T1"])
    state["outputs"]["intake"] = {
        **steps.intake(Pctx(), state)["output"],
        "fallback": True,
        "fallback_reasons": ["gone"],
    }
    state["outputs"]["plan_work"] = steps.plan(Pctx(), state)["output"]
    asked = steps.gate_request(Pctx("plan"), state)
    assert asked and "gone" in asked["why"]


def test_fake_model_edit_passes_every_check(settings: EpicSettings) -> None:
    class Fake(Pctx):
        def answer(self, prompt: str) -> str:
            return fake_pack_edit(prompt)

    assert epic_pack.EDIT_SYSTEM.startswith(PACK_EDIT_MARKER)
    epic, _, _ = approve_epic(settings, "SHOP-1", ORDER)
    for given in epic.context_packs.values():
        assert through_implement(Fake(), task(given))["output"].get("tests_passed"), given["repo"]
