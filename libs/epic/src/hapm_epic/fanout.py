"""DevFanout: start one DevAgent run per context pack, wave by wave, and keep track of the draft pull requests.

`advance` does one round and returns; call it again (or use --watch) as runs finish and people review. Nothing here
approves anything: approvals in HAPM and reviews on GitHub are made by people.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from hapm_epic import pack
from hapm_epic.model import EpicSettings, EpicState, load_state, now, save_state, write_json

DONE = ("approved", "skipped")  # the next wave may start
DECISIONS = ("approved", "changes", "skipped")


class Platform(Protocol):
    def submit(self, task_input: dict[str, Any]) -> str: ...  # run id

    def run(self, run_id: str) -> dict[str, Any]: ...  # {"state", "output", "error", "approvals"}

    def pull_request(self, repo: str, number: int) -> dict[str, Any]: ...


@dataclass
class Round:
    """What one call of `advance` did, for the person watching."""

    wave: int | None
    started: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)  # "EPIC-1-T2: running -> draft"
    waiting: list[str] = field(default_factory=list)  # what a person has to do now
    finished: bool = False


def _load(settings: EpicSettings, epic: EpicState) -> dict[str, dict[str, Any]]:
    path = settings.epic_dir(epic.epic_id) / "fanout.json"
    if path.exists():
        return dict(json.loads(path.read_text(encoding="utf-8")))
    return {
        t.task_id: {"status": epic.pr_status.get(t.task_id, "blocked"), "repo": t.repo, "wave": t.wave, "runs": []}
        for t in epic.plan
    }


def load_tasks(settings: EpicSettings, epic: EpicState) -> dict[str, dict[str, Any]]:
    return _load(settings, epic)


def _save(settings: EpicSettings, epic: EpicState, tasks: dict[str, dict[str, Any]]) -> None:
    write_json(settings.epic_dir(epic.epic_id) / "fanout.json", tasks)
    epic.pr_status = {k: v["status"] for k, v in tasks.items()}
    save_state(settings, epic)


def _refresh(task_id: str, t: dict[str, Any], platform: Platform, out: Round) -> None:
    """Follow a running DevAgent run, then its pull request."""
    before = t["status"]
    if before == "running":
        run = platform.run(t["runs"][-1]["run_id"])
        result = run.get("output") or {}
        steps = result.get("outputs") or {}
        intake, impl, pr = (steps.get(s) or {} for s in ("intake", "implement", "open_pr"))
        if run["state"] == "succeeded" and pr.get("status") == "ok":
            t["status"], t["pr"] = "draft", pr["pull_request"]
        elif run["state"] in ("succeeded", "failed", "rejected", "cancelled"):
            t["status"] = "blocked"
            skipped = pr.get("skipped") or f"the pull request step ended as {pr.get('status', 'not run')}"
            t["reason"] = str(run.get("error") or (skipped if run["state"] == "succeeded" else run["state"]))[:400]
        elif pending := [a for a in run.get("approvals", []) if a["status"] == "pending"]:
            out.waiting.append(f"{task_id}: approve or reject `{pending[0]['what']}` in the portal")
        if t["status"] != "running":
            t["runs"][-1] |= {
                "ended": now(),
                "attempts": len(impl.get("attempts", [])),
                "tokens": impl.get("tokens", 0),
                "cost_usd": result.get("cost_usd", 0.0),
                "fallback": bool(intake.get("fallback")),
                "result": t["status"],
            }
    elif before in ("draft", "changes") and not t.get("decided_by"):
        seen = platform.pull_request(t["repo"], t["pr"]["number"])
        if seen["review"] == "approved" or seen["merged"]:
            t["status"], t["decided_by"] = "approved", "review on the pull request"
        elif seen["review"] == "changes":
            t["status"] = "changes"
        elif seen["state"] == "closed":
            t["status"], t["reason"] = "blocked", "the pull request was closed without a merge"
        else:
            t["status"] = "draft"
    if t["status"] != before:
        out.changed.append(f"{task_id}: {before} -> {t['status']}" + (f" ({t['reason']})" if t["status"] == "blocked" else ""))  # fmt: skip


def advance(epic_id: str, settings: EpicSettings, platform: Platform) -> Round:
    """One round: refresh, then start what may start in the current wave."""
    epic = load_state(settings, epic_id)
    if not epic.context_packs:
        raise PermissionError(f"{epic_id} has no published context packs: its plan is not approved")
    tasks = _load(settings, epic)
    out = Round(wave=None)
    for task_id, t in tasks.items():
        _refresh(task_id, t, platform, out)
    _save(settings, epic, tasks)  # runs already started are never lost, also when a later call fails
    open_waves = [t["wave"] for t in tasks.values() if t["status"] not in DONE]
    out.wave = min(open_waves, default=None)
    out.finished = out.wave is None
    running = sum(t["status"] == "running" for t in tasks.values())
    opened = sum(len(t["runs"]) for t in tasks.values())
    for task_id, t in tasks.items():
        if t["wave"] != out.wave:
            continue
        if t["status"] == "pending" and running < settings.max_parallel:
            if opened >= settings.max_draft_prs:
                out.waiting.append(f"{task_id}: the limit of {settings.max_draft_prs} runs for this epic is used up")
                continue
            given = epic.context_packs[task_id]
            if reason := pack.published(epic, given):
                t["status"], t["reason"] = "blocked", reason
                out.changed.append(f"{task_id}: pending -> blocked ({reason})")
                continue
            task_input: dict[str, Any] = {"mode": "context_pack", "repo": t["repo"], "context_pack": given}
            if t.get("comment"):
                task_input["review_comment"] = t["comment"]
            run_id = platform.submit(task_input)
            t["status"] = "running"
            t["runs"].append({"run_id": run_id, "started": now()})
            running, opened = running + 1, opened + 1
            out.started.append(f"{task_id}: run {run_id}")
            _save(settings, epic, tasks)
    for task_id, t in tasks.items():
        if t["wave"] != out.wave:
            continue
        if t["status"] == "draft":
            out.waiting.append(f"{task_id}: review {t['pr']['url']}")
        elif t["status"] == "changes":
            out.waiting.append(f"{task_id}: changes were asked for; `epic decide {epic_id} {task_id} changes --comment ...` starts DevAgent again")  # fmt: skip
        elif t["status"] == "blocked":
            owner = epic.task(task_id).owner
            out.waiting.append(f"{task_id}: BLOCKED, owner {owner}: {t.get('reason', 'see open_questions.md')}. Fix it by hand, then skip it or retry it")  # fmt: skip
    _save(settings, epic, tasks)
    return out


def decide(epic_id: str, task_id: str, decision: str, by: str, comment: str, settings: EpicSettings) -> list[str]:
    """Record what a person decided about a task. Returns the tasks that were waiting for it."""
    if decision not in DECISIONS:
        raise ValueError(f"decision must be one of {', '.join(DECISIONS)}")
    if not by.strip():
        raise ValueError("say who decided")
    epic = load_state(settings, epic_id)
    tasks = _load(settings, epic)
    t = tasks.get(task_id)
    if t is None:
        raise KeyError(f"{epic_id} has no task {task_id}")
    if t["status"] == "running":
        raise ValueError(f"{task_id} is still running")
    if decision == "approved" and "pr" not in t:
        raise ValueError(f"{task_id} has no pull request to approve; use `skipped` to go on without it")
    if decision == "changes":
        if not comment.strip():
            raise ValueError("say what has to change")
        if task_id not in epic.context_packs:
            raise ValueError(f"{task_id} has no approved context pack")
        t["comment"], t["status"] = comment.strip()[:2000], "pending"  # a new run and a new draft pull request
        if old := t.pop("pr", None):
            t.setdefault("replaced", []).append(old["url"])
        t.pop("decided_by", None)
        t.pop("reason", None)
    else:
        t["status"], t["decided_by"] = decision, by
    t.setdefault("decisions", []).append({"decision": decision, "by": by, "at": now(), "comment": comment})
    _save(settings, epic, tasks)
    return [u.task_id for u in epic.plan if task_id in u.depends_on]


def seconds_between(start: str, end: str) -> float:
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


class HttpPlatform:
    """The running HAPM stack. `token` belongs to the person who starts the fan-out."""

    def __init__(self, api_url: str, github_mcp_url: str, token: Callable[[], str]) -> None:
        self.api, self.github, self.token = api_url.rstrip("/"), github_mcp_url, token

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token()}"}

    def submit(self, task_input: dict[str, Any]) -> str:
        import httpx

        body = {"agent_id": "developer", "input": task_input}
        resp = httpx.post(f"{self.api}/v1/tasks", json=body, headers=self._headers(), timeout=30)
        resp.raise_for_status()
        return str(resp.json()["run_id"])

    def run(self, run_id: str) -> dict[str, Any]:
        import httpx

        resp = httpx.get(f"{self.api}/v1/runs/{run_id}", headers=self._headers(), timeout=30)
        resp.raise_for_status()
        return dict(resp.json())

    def pull_request(self, repo: str, number: int) -> dict[str, Any]:
        import asyncio

        from hapm_mcp_client.client import mcp_transport

        args = {"repo": repo, "number": number}
        _, output = asyncio.run(mcp_transport(self.github, "github_pull_request_status", args, 30))
        return dict(output)
