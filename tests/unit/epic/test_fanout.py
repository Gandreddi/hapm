"""Waves, limits, human decisions, reports and the replay."""

import csv
from typing import Any

import pytest
from epic_kit import ORDER, ROOT, approve_epic
from hapm_epic import fanout, replay, tracker, vocab
from hapm_epic.model import EpicSettings, load_state


class Platform:
    def __init__(self) -> None:
        self.inputs: list[dict[str, Any]] = []
        self.states: dict[str, dict[str, Any]] = {}
        self.reviews: dict[tuple[str, int], str] = {}

    def submit(self, task_input: dict[str, Any]) -> str:
        self.inputs.append(task_input)
        run_id = f"run_{len(self.inputs)}"
        self.states[run_id] = {"state": "running", "approvals": []}
        return run_id

    def finish(self, number: int, failed: str = "") -> None:
        repo = self.inputs[number - 1]["repo"]
        outputs = {
            "intake": {"fallback": False},
            "implement": {"attempts": [{}], "tokens": 500},
            "open_pr": {"status": "ok", "pull_request": {"number": number, "url": f"mock://{repo}/pull/{number}"}},
        }
        ended = {"state": "succeeded", "output": {"outputs": outputs, "cost_usd": 0.1}}
        self.states[f"run_{number}"] = {"state": "failed", "error": failed} if failed else ended

    def run(self, run_id: str) -> dict[str, Any]:
        return self.states[run_id]

    def pull_request(self, repo: str, number: int) -> dict[str, Any]:
        return {"state": "open", "review": self.reviews.get((repo, number), "none"), "merged": False}


def test_waves_wait_for_people(settings: EpicSettings) -> None:
    approve_epic(settings, "SHOP-1", ORDER)
    p = Platform()
    assert fanout.advance("SHOP-1", settings, p).started == ["SHOP-1-T1: run run_1"]
    assert not fanout.advance("SHOP-1", settings, p).started  # still running
    p.finish(1)
    assert "review mock://shop-common/pull/1" in fanout.advance("SHOP-1", settings, p).waiting[0]
    p.reviews["shop-common", 1] = "approved"  # a review on the pull request itself
    assert fanout.advance("SHOP-1", settings, p).started == ["SHOP-1-T2: run run_2"]
    p.finish(2, failed="blocked after 3 attempts")
    stuck = fanout.advance("SHOP-1", settings, p)
    assert "BLOCKED, owner" in stuck.waiting[0] and not stuck.started
    fanout.decide("SHOP-1", "SHOP-1-T2", "skipped", "Ravi", "done by hand", settings)
    assert fanout.advance("SHOP-1", settings, p).started == ["SHOP-1-T3: run run_3"]
    p.finish(3)
    fanout.advance("SHOP-1", settings, p)
    fanout.decide("SHOP-1", "SHOP-1-T3", "changes", "Ravi", "rename the variable", settings)
    assert fanout.advance("SHOP-1", settings, p).started and p.inputs[3]["review_comment"] == "rename the variable"
    p.finish(4)
    fanout.advance("SHOP-1", settings, p)
    fanout.decide("SHOP-1", "SHOP-1-T3", "approved", "Ravi", "", settings)
    assert fanout.advance("SHOP-1", settings, p).finished
    epic = load_state(settings, "SHOP-1")
    assert list(epic.pr_status.values()) == ["approved", "skipped", "approved"]

    report = tracker.write_report(epic, settings)
    assert "| Rework rounds | 1 |" in report and "| Accepted pull requests, high risk | 2 of 2 (100%) |" in report
    assert "| Accepted pull requests, low risk | not measured |" in report and "by hand" in report
    tracker.write_matrix(epic, settings)
    tracker.write_matrix(epic, settings)  # twice: rows are replaced, not added
    with (settings.out / "traceability" / "epic_matrix.csv").open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert {r["task"] for r in rows} == {"SHOP-1-T1", "SHOP-1-T2", "SHOP-1-T3"}
    assert len(rows) == len({tuple(r.values()) for r in rows})
    assert all(r["requirement"] and r["concept"] and "#L" in r["place"] for r in rows)


def test_limits_and_wrong_decisions(settings: EpicSettings) -> None:
    approve_epic(settings, "SHOP-1", ORDER)
    out = fanout.advance("SHOP-1", settings.model_copy(update={"max_draft_prs": 0}), Platform())
    assert not out.started and "limit" in out.waiting[0]
    for decision, by in (("merged", "R"), ("skipped", " "), ("changes", "R"), ("approved", "R")):
        with pytest.raises(ValueError):
            fanout.decide("SHOP-1", "SHOP-1-T1", decision, by, "", settings)


def test_no_fan_out_without_approval(settings: EpicSettings) -> None:
    approve_epic(settings, "SHOP-1", ORDER, {"plan": {"revise": "too much"}})
    with pytest.raises(PermissionError):
        fanout.advance("SHOP-1", settings, Platform())


def test_parallel_limit(settings: EpicSettings) -> None:
    approve_epic(settings, "SHOP-1", ORDER)
    epic = load_state(settings, "SHOP-1")
    tasks = fanout.load_tasks(settings, epic)
    for t in tasks.values():
        t["wave"] = 1
    fanout._save(settings, epic, tasks)
    out = fanout.advance("SHOP-1", settings.model_copy(update={"max_parallel": 2}), Platform())
    assert len(out.started) == 2


def test_replay_of_past_epics(settings: EpicSettings) -> None:
    """Checks the measurement, not a target: the epics are made up."""
    history = replay.load_history(ROOT / replay.DEFAULT)
    v = vocab.load_vocabulary(settings)
    scores = replay.replay(history, settings, v)
    assert len(scores) == 3 and all(s.hits for s in scores)
    text = replay.report(history, scores, settings, v)
    assert "made up" in text and "not measured" in text
