"""Steps of the `arch` and `nfr` agents (agents/arch.yaml, agents/nfr.yaml), run by the HAPM orchestrator.

The analysis is the same code as the CLI. The only external write is creating Jira issues, after the gate.
"""

from typing import Any

from hapm_archnfr import drafts, pipeline
from hapm_archnfr.model import NFRS, Settings, load_settings
from hapm_archnfr.review import Chat, Reply
from hapm_archnfr.runlog import RunLog


def _settings(pctx: Any) -> Settings:
    settings = load_settings()
    if pctx.ctx.mode == "eval":  # never touches real reports or drafts; cases run in parallel
        return settings.model_copy(update={"workspace": str(settings.out / "eval" / pctx.ctx.run_id)})
    return settings


def _chat(pctx: Any, settings: Settings) -> Chat | None:
    if settings.llm == "off":
        return None
    pipeline.check_data_approval([settings.review_alias, settings.summary_alias])

    def chat(alias: str, system: str, user: str, schema: dict[str, Any]) -> Reply:
        r = pctx.chat_usage(user, alias=alias, system=system)
        return Reply(r.text, r.model, r.tokens_in, r.tokens_out, r.cost_usd)

    return chat


def _world(pctx: Any, settings: Settings, command: str) -> pipeline.World:
    return pipeline.build_world(settings, RunLog(settings.out, command, run_id=pctx.ctx.run_id))


def document(pctx: Any, state: dict[str, Any]) -> dict[str, Any]:
    settings = _settings(pctx)
    world = _world(pctx, settings, "agent arch")
    reports = pipeline.run_arch(world, _chat(pctx, settings))
    totals = world.log.finish(repos=len(world.facts))
    errors = [f"{r.name}: {e}" for r in reports for e in r.errors]
    output = {
        "documents": [r.name for r in reports],
        "lowest_coverage": min(r.coverage for r in reports),
        "owner_questions": sum(r.questions for r in reports),
        "validation_errors": errors[:20],
        "skipped": world.failures,
        "folder": str(settings.out / "docs"),
    }
    return {"output": output, "cost_usd": totals["cost_usd"], **({"status": "failed"} if errors else {})}


def analyse(pctx: Any, state: dict[str, Any]) -> dict[str, Any]:
    """mode `analyse` runs the NFR analysis; mode `tickets` takes the drafts a person approved with the CLI."""
    settings = _settings(pctx)
    if state["input"].get("mode") == "tickets":
        chosen = [d for d in drafts.load_drafts(settings.out) if d["status"] == "approved"]
        return {"output": {"mode": "tickets", "drafts": [_brief(d) for d in chosen[: settings.max_drafts]]}}
    nfr = next((n for n in NFRS if n == state["input"].get("nfr", "stability")), None)
    if nfr is None:
        raise ValueError(f"nfr must be one of {', '.join(NFRS)}")
    world = _world(pctx, settings, f"agent nfr {nfr}")
    try:
        result = pipeline.run_nfr(world, nfr, _chat(pctx, settings))
    except pipeline.GateClosed as exc:
        return {"output": {"mode": "analyse", "nfr": nfr, "gate_closed": str(exc), "drafts": []}}
    totals = world.log.finish(repos=len(world.facts))
    output = {
        "mode": "analyse",
        "nfr": nfr,
        "findings": len(result.findings),
        "repositories": len(world.facts),
        "skipped": world.failures,
        "drafts": [_brief(d) for d in result.drafts],
        "report": str(settings.out / "reports" / "nfr" / nfr / "summary.md"),
    }
    return {"output": output, "cost_usd": totals["cost_usd"]}


def _brief(d: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": d["id"],
        "title": d["title"],
        "repo": d["repo"],
        "risk": d["risk"],
        "source": d["evidence"][0]["source"],
    }


def approve_drafts(pctx: Any, state: dict[str, Any]) -> dict[str, Any] | None:
    from hapm_config import load_project
    from hapm_orchestrator.agents import Autonomy

    if pctx.autonomy is Autonomy.SUGGEST_ONLY and pctx.ctx.mode != "eval":
        return None
    found = (state["outputs"].get("analyse") or {}).get("drafts", [])
    if not found:
        return None
    settings = _settings(pctx)
    lines = [f"{d['id']} | risk {d['risk']} | {d['source']} | {d['title']}" for d in found]
    return {
        "approvers": list(load_project().approvers.default.tickets),
        "approval_policy_id": "default_write",
        "what": f"Create {len(found)} Jira issues in {settings.jira_project or '(no project configured)'}",
        "why": "NFR findings from detection rules, each with an exact code location.",
        "proposed_action": {
            "tool": "jira_create_issue",
            "kind": "write",
            "args": {"draft_ids": ",".join(d["id"] for d in found)},
        },
        "risk": "low: creates issues only. Edit draft_ids to keep only the drafts you approve.",
        "preview": "\n".join(lines),
    }


def create_issues(pctx: Any, state: dict[str, Any]) -> dict[str, Any]:
    from hapm_orchestrator.agents import Autonomy

    settings = _settings(pctx)
    outputs = state["outputs"]
    wanted = [d["id"] for d in (outputs.get("analyse") or {}).get("drafts", [])]
    decision = outputs.get("approve_drafts") or {}
    edited = (decision.get("edited_args") or {}).get("draft_ids")
    if edited is not None:
        keep = {s.strip() for s in str(edited).split(",")}
        wanted = [i for i in wanted if i in keep]
    if pctx.autonomy is Autonomy.SUGGEST_ONLY and pctx.ctx.mode != "eval":
        return {"output": {"issues": [{"draft": i, "status": "suggested"} for i in wanted]}}
    if wanted and not settings.jira_project:
        raise ValueError("set jira_project in config/archnfr.yaml before creating issues")
    by_id = {d["id"]: d for d in drafts.load_drafts(settings.out)}
    calls, issues = [], []
    for draft_id in wanted[: settings.max_drafts]:
        draft = by_id[draft_id]
        if draft["status"] in ("rejected", "created"):
            issues.append({"draft": draft_id, "status": draft["status"], "key": draft["jira_key"]})
            continue
        args = {
            "project": settings.jira_project,
            "issue_type": "Task",
            "summary": draft["title"][:250],
            "description": drafts.ticket_body(draft),
            "labels": draft["labels"],
        }
        # The key is the draft, not the run: a second run returns the same issue instead of a duplicate.
        result = pctx.call_tool("jira_create_issue", args, approved=True, key=f"archnfr:{draft_id}")
        calls.append({"tool": "jira_create_issue", "status": result.status, "args": {"summary": args["summary"]}})
        key = (result.output or {}).get("key") if result.status == "ok" else None
        if key:
            draft.update(
                status="created", jira_key=key, approved_by=draft["approved_by"] or f"gate of run {pctx.ctx.run_id}"
            )
            drafts.save_draft(settings.out, draft)
        issues.append({"draft": draft_id, "status": result.status, "key": key})
    return {"output": {"issues": issues}, "tool_calls": calls}
