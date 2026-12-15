"""Draft tickets and, after a person approves one, its requirements.md, design.md and tasks.md.

Nothing here talks to Jira. Approved drafts are created by the `nfr` agent, behind its own approval gate.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hapm_archnfr.model import OWNER_INPUT, OWNER_TBD, Finding, Settings, write_text
from hapm_archnfr.ranking import EarsDraft
from hapm_archnfr.reports import rejected


def folder(out: Path) -> Path:
    return out / "tickets" / "drafts"


def load_drafts(out: Path) -> list[dict[str, Any]]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder(out).glob("*.json"))]


def save_draft(out: Path, draft: dict[str, Any]) -> None:
    write_text(folder(out) / f"{draft['id']}.json", json.dumps(draft, indent=2, ensure_ascii=False) + "\n")


def write_drafts(
    settings: Settings, nfr: str, findings: list[Finding], ears: dict[tuple[str, str], EarsDraft], run_id: str,
    dismissed: set[str],
) -> list[dict[str, Any]]:  # fmt: skip
    """One draft per repository and rule, highest risk first, capped. Decided drafts are never changed."""
    out = settings.out
    existing = {d["id"]: d for d in load_drafts(out)}
    for d in existing.values():
        if d["nfr"] == nfr and d["status"] == "draft":
            (folder(out) / f"{d['id']}.json").unlink()
    groups: dict[str, list[Finding]] = {}
    for f in findings:
        if not rejected(f) and f.id not in dismissed:
            groups.setdefault(f"{f.rule}-{f.repo}", []).append(f)
    made: list[dict[str, Any]] = []
    for key, group in sorted(groups.items(), key=lambda kv: (-max(f.risk for f in kv[1]), kv[0])):
        if len(made) >= settings.max_drafts:
            break
        if existing.get(key, {}).get("status") in ("approved", "rejected", "created"):
            continue
        top = max(group, key=lambda f: f.risk)
        req = ears[(top.requirement, top.repo)]
        draft = {
            "id": key,
            "status": "draft",  # draft -> approved | rejected -> created (only by the approval-gated agent)
            "approved_by": None,
            "approved_at": None,
            "jira_key": None,
            "nfr": nfr,
            "repo": top.repo,
            "owner": top.owner or OWNER_TBD,
            "title": f"[{nfr}] {top.repo}: {top.title}",
            "labels": ["hapm-nfr", nfr, top.rule.lower()],
            "requirement": {"id": req.requirement, "ears": req.text, "value": req.status, "observed": req.observed},
            "acceptance_criteria": [
                req.text,
                f"Rule {top.rule} no longer reports the listed locations.",
                "A test shows the behaviour when the dependency fails or the condition occurs.",
            ],
            "evidence": [
                {
                    "finding": f.id,
                    "source": f.cite,
                    "sha": f.sha,
                    "code": f.evidence,
                    "symbol": f.symbol,
                    "runtime": f.runtime,
                }
                for f in group
            ],
            "suggested_tactic": top.tactic,
            "risk": top.risk,
            "risk_basis": f"severity {top.severity}, path {top.criticality}, runtime: {top.runtime}",
            "run_id": run_id,
        }
        save_draft(out, draft)
        made.append(draft)
    return made


def decide_draft(out: Path, draft_id: str, approve: bool, person: str, reason: str = "") -> dict[str, Any]:
    draft = next((d for d in load_drafts(out) if d["id"] == draft_id), None)
    if draft is None:
        raise KeyError(f"no draft {draft_id}")
    if not person.strip():
        raise ValueError("an approval needs the name of the person")
    if draft["status"] == "created":
        raise ValueError(f"{draft_id} already has the Jira issue {draft['jira_key']}")
    draft["status"] = "approved" if approve else "rejected"
    draft["approved_by"] = person if approve else None
    draft["approved_at"] = datetime.now(UTC).isoformat(timespec="seconds") if approve else None
    draft["decision_reason"] = reason
    save_draft(out, draft)
    return draft


def ticket_body(draft: dict[str, Any]) -> str:
    """The Jira description, in the layout the Developer agent reads."""
    places = "\n".join(f"- {e['source']} at {e['sha'][:12]}: {e['code']}" for e in draft["evidence"])
    criteria = "\n".join(f"- {c}" for c in draft["acceptance_criteria"])
    observed = f"\nObserved: {draft['requirement']['observed']}" if draft["requirement"]["observed"] else ""
    return (
        f"Repository: {draft['repo']}\nOwner: {draft['owner']}\n\n"
        f"Requirement {draft['requirement']['id']}\n{draft['requirement']['ears']}{observed}\n\n"
        f"Evidence\n{places}\n\nSuggested tactic\n{draft['suggested_tactic']}\n\n"
        f"Acceptance criteria\n{criteria}\n\nRisk {draft['risk']} ({draft['risk_basis']})\n"
    )


def active_repo(out: Path) -> str | None:
    path = out / "specs" / "active.json"
    return str(json.loads(path.read_text(encoding="utf-8"))["repo"]) if path.exists() else None


def finish_repo(out: Path, repo: str) -> None:
    if active_repo(out) != repo:
        raise ValueError(f"{repo} is not the repository in progress")
    (out / "specs" / "active.json").unlink()


def write_specs(out: Path, draft_id: str) -> Path:
    """requirements.md, design.md and tasks.md for one approved draft. One repository at a time."""
    draft = next((d for d in load_drafts(out) if d["id"] == draft_id), None)
    if draft is None:
        raise KeyError(f"no draft {draft_id}")
    if draft["status"] not in ("approved", "created"):
        raise PermissionError(f"{draft_id} is {draft['status']}: a person must approve it first")
    busy = active_repo(out)
    if busy and busy != draft["repo"]:
        raise PermissionError(f"{busy} is in progress: finish it before handing over {draft['repo']}")
    target = out / "specs" / draft_id
    req = draft["requirement"]
    places = "\n".join(
        f"- {e['source']} in `{e['symbol']}`: `{e['code'].replace('`', chr(39))}`" for e in draft["evidence"]
    )
    number = (
        f"\n{OWNER_INPUT}: what value replaces {OWNER_TBD} in {req['id']} for {draft['repo']}? "
        f"{('Evidence: ' + req['observed'] + '.') if req['observed'] else 'No runtime evidence is available.'}\n"
        if req["value"] == OWNER_TBD
        else ""
    )
    criteria = "\n".join(f"{i}. {c}" for i, c in enumerate(draft["acceptance_criteria"], 1))
    approved = f"Approved by {draft['approved_by']} on {draft['approved_at']}."
    write_text(
        target / "requirements.md",
        f"# Requirements: {draft['title']}\n\n{approved} Owner: {draft['owner']}. Risk {draft['risk']} "
        f"({draft['risk_basis']}).\n\n## Requirement {req['id']}\n\n{req['ears']}\n{number}\n"
        f"## Current behaviour\n\n{places}\n\n## Acceptance criteria\n\n{criteria}\n",
    )
    write_text(
        target / "design.md",
        f"# Design: {draft['title']}\n\nStarting point for the Developer agent's plan gate. It proposes the exact "
        f"change after reading the code.\n\n## Tactic\n\n{draft['suggested_tactic']}\n\n## Places to change\n\n{places}\n\n"
        f"## Constraints\n\n- Change only {draft['repo']}.\n- Read limits from configuration; do not hard-code them.\n"
        f"- Keep the public API unchanged.\n{number}",
    )
    tasks = [
        *([f"Get the agreed value for {req['id']} from {draft['owner']}."] if number else []),
        "Write a failing test that shows the current behaviour.",
        *(f"Change {e['source']} in `{e['symbol']}`." for e in draft["evidence"]),
        "Run the tests of the repository.",
        f"Run `archnfr nfr` again and check that {draft['id']} is marked fixed in the traceability matrix.",
    ]
    write_text(target / "tasks.md", f"# Tasks: {draft['title']}\n\n" + "\n".join(f"- [ ] {t}" for t in tasks) + "\n")
    write_text(out / "specs" / "active.json", json.dumps({"repo": draft["repo"], "draft": draft_id}) + "\n")
    return target
