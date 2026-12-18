"""Vocabulary, impact map, requirements, waves, tiers and the three approvals, on the dummy repositories."""

from pathlib import Path

import pytest
import yaml
from epic_kit import HANG, ORDER, ROOT, Pctx, approve_epic
from hapm_epic import agent_steps, vocab
from hapm_epic.model import EpicSettings, load_state


def test_only_approved_concepts_match(settings: EpicSettings) -> None:
    v = vocab.load_vocabulary(settings)
    assert {h.concept for h in v.match("order submission hangs").hits} >= {"ORD-SUBMIT"}
    assert {h.concept for h in v.match("placing the orders").hits} == {"ORD-SUBMIT"}  # other word forms
    assert "ORD-LOGIN" not in {h.concept for h in v.match("the service logs every request").hits}  # "log in"
    draft = v.match("add a circuit breaker")
    assert not draft.hits and [d.concept for d in draft.drafts] == ["STAB-BREAKER"]
    assert v.match("robots sing").unmatched == ["robots", "sing"]


def test_a_person_approves_a_concept(tmp_path: Path) -> None:
    path = tmp_path / "concepts.yaml"
    path.write_text((ROOT / "vocab" / "concepts.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    drafts = [c["id"] for c in yaml.safe_load(path.read_text(encoding="utf-8"))]
    vocab.approve(path, drafts[0], "Asha")
    rows = {c["id"]: c for c in yaml.safe_load(path.read_text(encoding="utf-8"))}
    assert rows[drafts[0]]["status"] == "active" and "Asha" in str(rows[drafts[0]])
    assert all(rows[d]["status"] == "draft" for d in drafts[1:])


def test_committed_vocabulary_is_all_draft() -> None:
    rows = yaml.safe_load((ROOT / "vocab" / "concepts.yaml").read_text(encoding="utf-8"))
    assert rows and {r["status"] for r in rows} == {"draft"}


def test_epic_across_three_repositories(settings: EpicSettings) -> None:
    epic, output, pctx = approve_epic(settings, "SHOP-1", ORDER)
    assert [(t.repo, t.wave, t.risk_tier) for t in epic.plan] == [
        ("shop-common", 1, "high"),
        ("shop-stock", 2, "high"),
        ("shop-orders", 3, "high"),
    ]
    assert "SHOP-1-T2" in epic.plan[2].depends_on
    assert {c.id for c in epic.contracts} >= {"shop-stock:POST /stock/{sku}/reservations", "lib:shop-common"}
    assert output["packs"] == ["SHOP-1-T1", "SHOP-1-T2", "SHOP-1-T3"]
    assert [a["who"] for a in epic.approvals] == ["requirements owner", "plan owner", "architecture owner"]
    assert all(t.file and t.evidence for t in epic.impact)  # every place has a reference
    assert [c[0] for c in pctx.calls] == ["jira_create_issue"] and epic.umbrella_issue == "PAY-900"
    folder = settings.epic_dir("SHOP-1")
    for name in ("impact_map.json", "impact_map.md", "requirements.md", "plan.md", "plan.json", "open_questions.md"):
        assert (folder / name).is_file()


def test_numbers_are_never_invented(settings: EpicSettings) -> None:
    epic, _, _ = approve_epic(settings, "SHOP-2", HANG)
    assert [(t.repo, t.risk_tier) for t in epic.plan] == [("shop-orders", "low")]
    assert any("OWNER-TBD" in r["text"] for r in epic.ears_requirements)
    assert any("numbers" in q and "2" in q for q in epic.open_questions)
    assert [a["what"] for a in epic.approvals] == ["requirements", "plan"]  # no architect needed


def test_sent_back_publishes_nothing_and_the_next_run_applies_it(settings: EpicSettings) -> None:
    edits = {"requirements": {"revise": "exclude shop-common"}}
    epic, output, pctx = approve_epic(settings, "SHOP-3", ORDER, edits)
    assert output["status"] == "sent back" and not epic.context_packs and not epic.approvals and not pctx.calls
    epic, output, _ = approve_epic(settings, "SHOP-3", ORDER)
    assert output["status"] == "published" and {t.repo for t in epic.plan} == {"shop-stock", "shop-orders"}


def test_removed_tasks_and_missing_architect(settings: EpicSettings) -> None:
    edits = {"plan": {"task_ids": "SHOP-4-T1,SHOP-4-T2"}, "architecture": {"task_ids": "SHOP-4-T1"}}
    epic, output, _ = approve_epic(settings, "SHOP-4", ORDER, edits)
    assert output["packs"] == ["SHOP-4-T1"]
    assert epic.pr_status == {"SHOP-4-T1": "pending", "SHOP-4-T2": "blocked", "SHOP-4-T3": "skipped"}


def test_publish_needs_the_approvals(settings: EpicSettings) -> None:
    state = {"input": {"epic": "SHOP-5", "text": ORDER}, "outputs": {}}
    pctx = Pctx()
    for step in (agent_steps.intake, agent_steps.build_impact, agent_steps.refine):
        step(pctx, state)
    with pytest.raises(PermissionError):
        agent_steps.publish(pctx, state)
    suggest = Pctx("requirements", autonomy="suggest_only")
    assert agent_steps.approve(suggest, state) is None
    assert agent_steps.publish(suggest, state)["output"]["status"] == "suggested"
    assert not load_state(settings, "SHOP-5").context_packs and not pctx.calls


def test_epic_text_from_jira_uses_title_and_description(settings: EpicSettings) -> None:
    pctx = Pctx()
    agent_steps.intake(pctx, {"input": {"epic": "PAY-7"}, "outputs": {}})
    assert load_state(settings, "PAY-7").epic_text == "Order safety. Placing an order must reserve stock"
    assert pctx.calls[0][:2] == ("jira_get_epic", {"epic_key": "PAY-7"})
