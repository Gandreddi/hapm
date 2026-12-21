"""Steps of the `epic` agent (agents/epic.yaml): plan, three approvals, context packs and the umbrella issue.

Everything before the approvals only reads. A gate is answered in the portal by a person on the approver list, never
by the person who started the run. Writing a comment into `revise` publishes nothing; the next run of the same epic
applies it.
"""

import time
from typing import Any

from hapm_archnfr.pipeline import check_data_approval
from hapm_archnfr.review import Chat, Reply
from hapm_archnfr.runlog import RunLog

from hapm_epic import context, pack, planner, tracker
from hapm_epic.model import (
    EPIC_ID,
    Embed,
    EpicSettings,
    EpicState,
    clean,
    load_epic_settings,
    load_state,
    now,
    save_state,
)
from hapm_epic.vocab import load_vocabulary

MAX_TEXT = 2000


def _settings(pctx: Any) -> EpicSettings:
    settings = load_epic_settings()
    if pctx.ctx.mode == "eval":  # cases run in parallel and must not touch real epics
        return settings.model_copy(update={"workspace": str(settings.out / "eval" / pctx.ctx.run_id)})
    return settings


def _suggest_only(pctx: Any) -> bool:
    return str(pctx.autonomy) == "suggest_only" and pctx.ctx.mode != "eval"


def _epic_id(state: dict[str, Any]) -> str:
    epic_id = str(state["input"].get("epic", "")).strip().upper()
    if not EPIC_ID.match(epic_id):
        raise ValueError("input `epic` must look like EPIC-123")
    return epic_id


def _log(pctx: Any, settings: EpicSettings, epic_id: str, stage: str) -> RunLog:
    return RunLog(settings.epic_dir(epic_id), stage, run_id=pctx.ctx.run_id)


def _stage(epic: EpicState, log: RunLog, name: str, start: float) -> None:
    row = {"stage": name, "run_id": log.run_id, "at": now(), "seconds": round(time.monotonic() - start, 1)}
    epic.run_log.append({**row, "llm_calls": log.llm_calls, "tokens": log.tokens, "cost_usd": round(log.cost, 4)})


def _chat(pctx: Any, settings: EpicSettings) -> Chat | None:
    if settings.llm == "off":
        return None
    check_data_approval([settings.review_alias])

    def chat(alias: str, system: str, user: str, schema: dict[str, Any]) -> Reply:
        r = pctx.chat_usage(user, alias=alias, system=system)
        return Reply(r.text, r.model, r.tokens_in, r.tokens_out, r.cost_usd)

    return chat


def _embed(pctx: Any, settings: EpicSettings) -> Embed | None:
    if settings.embeddings == "off":
        return None
    from hapm_memory import GatewayEmbedder

    embedder = GatewayEmbedder(pctx.deps.gateway_url)
    return lambda texts: embedder.embed(pctx.ctx, texts)


def intake(pctx: Any, state: dict[str, Any]) -> dict[str, Any]:
    """Epic text from the task, or from Jira when only a key is given; then intent and draft actions."""
    start = time.monotonic()
    settings, epic_id = _settings(pctx), _epic_id(state)
    log = _log(pctx, settings, epic_id, "epic")
    calls: list[dict[str, Any]] = []
    text = str(state["input"].get("text") or "")
    if not text.strip():
        with log.tool("jira_get_epic", epic=epic_id) as info:
            result = pctx.call_tool("jira_get_epic", {"epic_key": epic_id})
            info["result"] = result.status
        calls.append({"tool": "jira_get_epic", "status": result.status, "args": {"epic_key": epic_id}})
        issue = result.output or {}  # the title alone is often only two or three words
        text = ". ".join(str(issue[k]).strip().rstrip(".") for k in ("summary", "description") if issue.get(k))
    text = clean(text)[:MAX_TEXT]
    if len(text.split()) < 3:
        raise ValueError(
            "the epic needs at least one sentence: pass it as `text` or use a Jira epic with a title and a description"
        )
    epic = EpicState(epic_id=epic_id, epic_text=text)
    try:
        old = load_state(settings, epic_id)
    except FileNotFoundError:
        old = None
    if old and (settings.epic_dir(epic_id) / "fanout.json").exists():
        raise ValueError(f"{epic_id} is already being worked on; use a new epic id for a new plan")
    if old and old.epic_text == text:
        epic.revisions = old.revisions  # comments from earlier approvals
        epic.run_log = old.run_log
    given = state["input"].get("intent")  # a full PlannerAgent can pass its result here
    epic.intent = given if isinstance(given, dict) and given.get("actions") else planner.find_intent(text)
    _stage(epic, log, "intent", start)
    save_state(settings, epic)
    output = {"epic": epic_id, "text": text, "intent": epic.intent, "comments": len(epic.revisions)}
    return {"output": output, "tool_calls": calls}


def build_impact(pctx: Any, state: dict[str, Any]) -> dict[str, Any]:
    start = time.monotonic()
    settings, epic_id = _settings(pctx), _epic_id(state)
    log = _log(pctx, settings, epic_id, "context")
    epic = load_state(settings, epic_id)
    vocab, embed = load_vocabulary(settings), _embed(pctx, settings)
    world, links = context.read_for(epic, vocab, settings, log, embed)
    context.build(epic, world, vocab, settings, embed, _chat(pctx, settings), links)
    context.write_outputs(epic, settings)
    _stage(epic, log, "context", start)
    save_state(settings, epic)
    output = {
        "concepts": epic.concepts,
        "places": [{"where": t.where, "confidence": t.confidence} for t in epic.impact],
        "repositories": sorted({t.repo for t in epic.impact}),
        "contracts": [c.id for c in epic.contracts],
        "read_in_full": sorted(epic.repos),
        "also_depend_on_it": [x["repo"] for x in epic.depends_on_impact],
        "open_questions": len(epic.open_questions),
    }
    return {"output": output, "cost_usd": log.cost}


def refine(pctx: Any, state: dict[str, Any]) -> dict[str, Any]:
    start = time.monotonic()
    settings, epic_id = _settings(pctx), _epic_id(state)
    log = _log(pctx, settings, epic_id, "refine")
    epic = load_state(settings, epic_id)
    planner.refine(epic, load_vocabulary(settings), settings)
    planner.write_outputs(epic, settings)
    _stage(epic, log, "refine", start)
    save_state(settings, epic)
    return {
        "output": {
            "requirements": [r["id"] for r in epic.ears_requirements],
            "tasks": [{"id": t.task_id, "repo": t.repo, "wave": t.wave, "tier": t.risk_tier} for t in epic.plan],
            "open_questions": epic.open_questions,
            "folder": str(settings.epic_dir(epic_id)),
        }
    }


# ---------------------------------------------------------------- approvals


def _revised(state: dict[str, Any]) -> tuple[str, str]:
    """(comment, who) when an approver asked for changes."""
    for gate in ("approve_requirements", "approve_plan"):
        decision = state["outputs"].get(gate) or {}
        comment = str((decision.get("edited_args") or {}).get("revise", "")).strip()
        if comment:
            return comment, str(decision.get("decided_by") or "approver")
    return "", ""


def approve(pctx: Any, state: dict[str, Any]) -> dict[str, Any] | None:
    """The three approvals; the gate name in the YAML says which one this is."""
    epic = load_state(_settings(pctx), _epic_id(state))
    settings = _settings(pctx)
    if _suggest_only(pctx) or not epic.plan or _revised(state)[0]:
        return None
    gate = pctx.config["gate"]
    edit = "Write what should change into `revise` to send it back; nothing is published then."
    if gate == "requirements":
        return {
            "approvers": settings.approvers.product_owner,
            "approval_policy_id": "default_write",
            "what": f"Requirements of {epic.epic_id}",
            "why": clean(epic.epic_text),
            "proposed_action": {
                "tool": "epic_requirements",
                "kind": "plan",
                "args": {"requirement_ids": ",".join(r["id"] for r in epic.ears_requirements), "revise": ""},
            },  # fmt: skip
            "risk": f"Work starts only after the plan is approved too. {edit}",
            "preview": f"{planner.requirements_markdown(epic)}\nOpen questions:\n"
            + "\n".join(f"- {q}" for q in epic.open_questions),  # fmt: skip
        }
    if gate == "plan":
        jira = f" One umbrella issue is created in {settings.jira_project}." if settings.jira_project else ""
        return {
            "approvers": settings.approvers.tech_lead,
            "approval_policy_id": "default_write",
            "what": f"Plan of {epic.epic_id}: {len(epic.plan)} tasks in {max(t.wave for t in epic.plan)} waves",
            "why": "Each task becomes one context pack. DevAgent works only inside the listed paths and opens drafts.",
            "proposed_action": {
                "tool": "epic_plan",
                "kind": "plan",
                "args": {"task_ids": ",".join(t.task_id for t in epic.plan), "revise": ""},
            },  # fmt: skip
            "risk": f"highest tier: {max((t.risk_tier for t in epic.plan), key=['low', 'medium', 'high'].index)}.{jira} {edit}",  # fmt: skip
            "preview": planner.plan_markdown(epic),
        }
    kept = _kept(state, "approve_plan", "task_ids", [t.task_id for t in epic.plan])
    high = [t for t in epic.plan if t.risk_tier == "high" and t.task_id in kept]
    if gate != "architecture" or not high:
        return None
    lines = [f"{t.task_id} {t.title}: {t.tier_reason}. Contracts: {', '.join(t.contracts) or 'none'}" for t in high]
    return {
        "approvers": settings.approvers.architect,
        "approval_policy_id": "default_write",
        "what": f"High-risk tasks of {epic.epic_id}",
        "why": "They may change public APIs, tables, messages, shared functions or security code.",
        "proposed_action": {
            "tool": "epic_architecture",
            "kind": "plan",
            "args": {"task_ids": ",".join(t.task_id for t in high)},
        },  # fmt: skip
        "risk": "high: approved tasks may change contracts. Remove a task id to keep that task blocked.",
        "preview": "\n".join(lines),
    }


def _kept(state: dict[str, Any], gate: str, arg: str, all_items: list[str]) -> list[str]:
    edited = ((state["outputs"].get(gate) or {}).get("edited_args") or {}).get(arg)
    if edited is None:
        return all_items
    wanted = {s.strip() for s in str(edited).split(",")}
    return [i for i in all_items if i in wanted]


def publish(pctx: Any, state: dict[str, Any]) -> dict[str, Any]:
    """Record who approved what, write the packs, then create the umbrella issue."""
    start = time.monotonic()
    settings, epic_id = _settings(pctx), _epic_id(state)
    epic = load_state(settings, epic_id)
    outputs = state["outputs"]
    if _suggest_only(pctx):
        return {"output": {"status": "suggested", "packs": [], "reason": "the epic agent has not passed its eval yet"}}
    if not epic.plan:
        return {"output": {"status": "nothing to plan", "packs": [], "open_questions": epic.open_questions}}
    comment, who = _revised(state)
    if comment:
        epic.revisions.append({"by": who, "at": now(), "comment": clean(comment)[:MAX_TEXT]})
        epic.approvals = []
        save_state(settings, epic)
        return {"output": {"status": "sent back", "packs": [], "comment": comment, "next": f"run the epic agent again for {epic_id}"}}  # fmt: skip
    log = _log(pctx, settings, epic_id, "publish")
    tiers = {t.task_id: t.risk_tier for t in epic.plan}
    requirements = _kept(state, "approve_requirements", "requirement_ids", [r["id"] for r in epic.ears_requirements])
    tasks = _kept(state, "approve_plan", "task_ids", list(tiers))
    if not requirements:
        raise ValueError("no requirement was approved")
    asked = [("requirements", "approve_requirements", requirements), ("plan", "approve_plan", tasks)]
    high = [t for t in tasks if tiers[t] == "high"]
    if high:
        asked.append(("architecture", "approve_architecture", _kept(state, "approve_architecture", "task_ids", high)))
    for what, gate, items in asked:
        decision = outputs.get(gate) or {}
        if decision.get("decision") not in ("approve", "eval_dry_run"):
            raise PermissionError(f"{gate} has no approval")
        tier = max((tiers[i] for i in items if i in tiers), key=["low", "medium", "high"].index, default="")
        person = decision.get("decided_by") or "eval"
        epic.approvals.append({"who": person, "what": what, "tier": tier, "at": now(), "items": items})
    epic.ears_requirements = [r for r in epic.ears_requirements if r["id"] in requirements]
    for r in epic.ears_requirements:
        r["status"] = "approved, OWNER-TBD open" if r["owner_tbd_fields"] else "approved"
    for task in epic.plan:
        task.requirement_ids = [r for r in task.requirement_ids if r in requirements]
    made = pack.publish(epic, settings)
    calls = _umbrella(pctx, epic, settings, log) if made and settings.jira_project else []
    _stage(epic, log, "publish", start)
    context.write_outputs(epic, settings)
    planner.write_outputs(epic, settings)
    save_state(settings, epic)
    tracker.write_matrix(epic, settings)
    tracker.write_report(epic, settings)
    output = {
        "status": "published",
        "packs": made,
        "not_published": {t: s for t, s in epic.pr_status.items() if t not in made},
        "umbrella_issue": epic.umbrella_issue,
        "next": f"uv run epic fanout {epic_id}",
    }
    return {"output": output, "tool_calls": calls}


def _umbrella(pctx: Any, epic: EpicState, settings: EpicSettings, log: RunLog) -> list[dict[str, Any]]:
    """One issue for the whole epic. The tech lead's approval named it, and the key makes it unique."""
    tasks = "\n".join(f"- {t.task_id} (wave {t.wave}, {t.risk_tier}): {t.title}" for t in epic.plan if t.task_id in epic.context_packs)  # fmt: skip
    reqs = "\n".join(f"- {r['id']}: {r['text']}" for r in epic.ears_requirements)
    who = "\n".join(f"- {a['what']}: {a['who']}" for a in epic.approvals)
    args = {
        "project": settings.jira_project,
        "issue_type": "Task",
        "summary": f"[{epic.epic_id}] {epic.epic_text}"[:250],
        "description": f"Umbrella issue of {epic.epic_id}.\n\nRequirements\n{reqs}\n\nTasks\n{tasks}\n\nApprovals\n{who}\n\nDraft pull requests are added as comments.",  # fmt: skip
        "labels": ["hapm-epic", epic.epic_id.lower()],
    }
    with log.tool("jira_create_issue") as info:
        key = f"epic:{epic.epic_id}:{epic.created_at}"
        result = pctx.call_tool("jira_create_issue", args, approved=True, key=key)
        info["result"] = result.status
    epic.umbrella_issue = (result.output or {}).get("key") if result.status == "ok" else None
    return [{"tool": "jira_create_issue", "status": result.status, "args": {"summary": args["summary"]}}]
