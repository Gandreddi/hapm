"""EpicTracker: traceability from the epic to every pull request, and one report per epic."""

from typing import Any

from hapm_archnfr.model import write_text
from hapm_archnfr.triage import read_csv, write_csv

from hapm_epic.context import cell, clean
from hapm_epic.fanout import load_tasks, seconds_between
from hapm_epic.model import TIERS, EpicSettings, EpicState

COLUMNS = ["epic", "requirement", "requirement_text", "concept", "repo", "place", "task", "pull_request", "status"]
NOT_MEASURED = "not measured"


def write_matrix(epic: EpicState, settings: EpicSettings) -> None:
    """One row per requirement, concept and place. Rows of other epics stay as they are."""
    path = settings.out / "traceability" / "epic_matrix.csv"
    rows: list[dict[str, Any]] = [dict(r) for r in read_csv(path) if r["epic"] != epic.epic_id]
    tasks = load_tasks(settings, epic)
    text = {r["id"]: r["text"] for r in epic.ears_requirements}
    for task in epic.plan:
        state = tasks.get(task.task_id, {})
        for req in task.requirement_ids:
            for target in task.targets:
                for concept in target.concept_ids:
                    rows.append(
                        {
                            "epic": epic.epic_id,
                            "requirement": req,
                            "requirement_text": text.get(req, ""),
                            "concept": concept,
                            "repo": task.repo,
                            "place": f"{target.file}#L{target.line or 1}",
                            "task": task.task_id,
                            "pull_request": (state.get("pr") or {}).get("url", ""),
                            "status": state.get("status", "planned"),
                        }
                    )
    write_csv(path, COLUMNS, rows)


def _share(part: int, whole: int) -> str:
    return f"{part} of {whole} ({part / whole:.0%})" if whole else NOT_MEASURED


def write_report(epic: EpicState, settings: EpicSettings) -> str:
    """Numbers come from the recorded runs and decisions. What nobody recorded says `not measured`."""
    tasks = load_tasks(settings, epic)
    runs = [r for t in tasks.values() for r in t["runs"]]
    ended = [r for r in runs if "ended" in r]
    reviewed = [t for t in epic.impact if t.review.get("verdict") in ("confirm", "reject", "unsure")]
    confirmed = sum(t.review["verdict"] == "confirm" for t in reviewed)
    lines = [f"# Run report for {epic.epic_id}", "", f"> {clean(epic.epic_text)}", ""]
    lines += ["| Task | Wave | Risk | Status | Pull request | Runs | Note |", "|---|---|---|---|---|---|---|"]
    for p in epic.plan:
        t = tasks[p.task_id]
        link = (t.get("pr") or {}).get("url", "")
        lines.append(f"| {p.task_id} {cell(p.title)} | {p.wave} | {p.risk_tier} | {t['status']} | {link} | {len(t['runs'])} | {cell(t.get('reason', ''))} |")  # fmt: skip
    rework = sum(d["decision"] == "changes" for t in tasks.values() for d in t.get("decisions", []))
    first = min((r["ended"] for t in tasks.values() for r in t["runs"] if r.get("result") == "draft"), default=None)
    lines += [
        "",
        "## Measures",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Places found | {len(epic.impact)}, and {len(epic.low_confidence)} below the confidence limit |",
        f"| Places confirmed by the model review | {_share(confirmed, len(reviewed))} |",
        f"| Runs that had to search again | {_share(sum(bool(r['fallback']) for r in ended), len(ended))} |",
        f"| Rework rounds | {rework} |",
        f"| Time from the plan to the first draft pull request | {f'{seconds_between(epic.created_at, first) / 60:.1f} minutes' if first else NOT_MEASURED} |",  # fmt: skip
    ]
    for tier in TIERS:
        mine = [tasks[p.task_id] for p in epic.plan if p.risk_tier == tier]
        opened = [t for t in mine if t.get("pr") or t.get("replaced")]
        lines.append(f"| Accepted pull requests, {tier} risk | {_share(sum(t['status'] == 'approved' for t in opened), len(opened))} |")  # fmt: skip
    lines += ["", "## Tokens, cost and time", "", "| Stage | Run | Tokens | Cost (USD) | Seconds |", "|---|---|---|---|---|"]  # fmt: skip
    for s in epic.run_log:
        lines.append(f"| {s['stage']} | {s['run_id']} | {s['tokens']} | {s['cost_usd']:.4f} | {s['seconds']} |")
    for task_id, t in tasks.items():
        for r in t["runs"]:
            if "ended" in r:
                lines.append(f"| DevAgent {task_id} | {r['run_id']} | {r['tokens']} | {r['cost_usd']:.4f} | {seconds_between(r['started'], r['ended']):.0f} |")  # fmt: skip
    blocked = [f"- {k}, owner {epic.task(k).owner}: {t.get('reason', 'see open questions')}" for k, t in tasks.items() if t["status"] == "blocked"]  # fmt: skip
    decided = [f"- {a['what']}: {a['who']}, {a['at']}" for a in epic.approvals]
    decided += [f"- {k} {d['decision']}: {d['by']}, {d['at']} {cell(d['comment'])}".rstrip() for k, t in tasks.items() for d in t.get("decisions", [])]  # fmt: skip
    lines += ["", "DevAgent time includes waiting for approvals.", "", "## Blocked", "", *(blocked or ["None."])]
    lines += ["", "## Decisions", "", *(decided or ["None."])]
    lines += ["", "## Open questions", "", *([f"- {clean(q)}" for q in epic.open_questions] or ["None."]), ""]
    text = "\n".join(lines)
    write_text(settings.out / "reports" / epic.epic_id / "run_report.md", text)
    return text
