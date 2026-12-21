"""Planner: intent of an epic, then (after the ContextAgent) requirements, child tasks, waves and risk tiers.

Everything here is computed from the epic, the vocabulary and the impact map. No model writes requirements or
decides a tier. Numbers never come from the epic text or from us: they stay OWNER-TBD.
"""

import re
from typing import Any, cast

from hapm_archnfr.elk import Runtime, ServiceRuntime
from hapm_archnfr.model import OWNER_TBD, write_text
from hapm_archnfr.ranking import ears, load_catalog_file

from hapm_epic.context import cell, write_questions
from hapm_epic.model import TIERS, ChildTask, Contract, EpicSettings, EpicState, ImpactTarget, Tier, clean, write_json
from hapm_epic.vocab import Vocabulary

MODAL = re.compile(r"\b(?:must|should|shall|needs? to|has to|have to)\b", re.I)
SENSITIVE_PATH = re.compile(r"(auth|login|password|secret|security|permission|crypto|safety)", re.I)
# When repositories depend on each other in a circle, the weakest kind of dependency is ignored first.
STRENGTH = {"shared-lib": 4, "grpc": 3, "http": 3, "topic": 2, "db": 1}
MIN_REQUIREMENTS, MAX_REQUIREMENTS = 3, 10
NUMBER = re.compile(r"\b\d+(?:[.,]\d+)?\b")


def find_intent(text: str) -> dict[str, Any]:
    """What the epic asks for, in its own words. Replaceable by a full PlannerAgent (task input `intent`)."""
    text = " ".join(text.split()).rstrip(".")
    parts = MODAL.split(text, maxsplit=1)
    subject, rest = (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else ("", text)
    actions = [a.strip() for a in re.split(r",\s*(?:and\s+)?|;\s*", rest) if len(a.split()) > 1] or [rest]
    return {"summary": text, "subject": subject, "actions": actions, "draft_tasks": actions}


def _no_numbers(text: str) -> tuple[str, list[str]]:
    """Replace numbers: one sentence in an epic is not an agreed target."""
    return NUMBER.sub(OWNER_TBD, text), NUMBER.findall(text)


def draft_requirements(state: EpicState, vocab: Vocabulary) -> list[dict[str, Any]]:
    """3 to 10 EARS requirements. Each says which repositories it applies to."""
    rows: list[dict[str, Any]] = []

    def add(
        text: str, concepts: list[str], repos: list[str], observed: str = "", said: list[str] | None = None
    ) -> None:
        if repos and not any(r["text"] == text for r in rows):
            note = observed or (f"the epic says {', '.join(said)}: an owner has to agree" if said else "")
            fields = re.findall(rf"{OWNER_TBD}(?: \w+)?", text)
            status = OWNER_TBD if fields else "draft"
            rows.append({"text": text, "concepts": concepts, "repos": repos, "owner_tbd_fields": fields, "status": status, "note": note})  # fmt: skip

    def repos_of(concept: str) -> list[str]:
        """Best place first, so the first one is the service the sentence is about."""
        best: dict[str, tuple[float, float]] = {}
        for t in state.impact:
            if concept in t.concept_ids:
                best[t.repo] = max(best.get(t.repo, (0.0, 0.0)), (t.confidence, t.score))
        return sorted(best, key=lambda r: (*(-x for x in best[r]), r))

    def name(repo: str) -> str:
        return state.repos[repo].service

    runtime = Runtime(
        days=int(state.runtime.get("days", 0)),
        services={k: ServiceRuntime(**v) for k, v in state.runtime.get("services", {}).items()},
    )
    intent = state.intent or find_intent(state.epic_text)
    business = [c for c in state.concepts if not vocab.is_quality(c)]
    about = [c for c in vocab.match(str(intent.get("subject", ""))).concepts if c in business]
    when = f"{vocab.concepts[(about or business)[0]].prefLabel} happens" if business else "the changed code runs"
    catalog = load_catalog_file()
    for concept in (c for c in state.concepts if vocab.is_quality(c)):
        for repo in repos_of(concept):
            needed = vocab.concepts[concept].nfrRequirement
            if needed:
                draft = ears(catalog.requirement(needed), name(repo), runtime)
                add(draft.text, [concept], [repo], draft.observed)
    done: set[str] = {c for r in rows for c in r["concepts"]}
    if not done:
        for action in intent.get("actions", []):
            matched = [c for c in vocab.match(str(action)).concepts if c in business]
            repos = list(dict.fromkeys(r for c in matched for r in repos_of(c)))
            if repos:
                text, said = _no_numbers(clean(str(action)))
                add(f"WHEN {when}, THE {name(repos[0])} SHALL {text}.", matched, repos, said=said)
                done |= {*matched, *about}
        for concept in business:
            if concept not in done and repos_of(concept):
                text, said = _no_numbers(clean(state.epic_text).rstrip("."))
                label = vocab.concepts[concept].prefLabel
                add(f'WHEN {label} happens, THE {name(repos_of(concept)[0])} SHALL meet this part of the epic: "{text}".', [concept], repos_of(concept), said=said)  # fmt: skip
    numbers = _no_numbers(state.epic_text)[1]
    if numbers:
        state.ask(
            f"The epic names these numbers: {', '.join(numbers)}. Which limit do they set, and which owner agrees?"
        )
    planned = list(dict.fromkeys(t.repo for t in state.impact))
    for c in state.contracts:
        if c.provider_repo in planned and c.consumer_repos:
            uses = [r for r in planned if r in (c.provider_repo, *c.consumer_repos)]
            add(f"WHILE other repositories use {c.id}, THE {name(c.provider_repo)} SHALL keep every route, parameter and field they use valid.", [], uses)  # fmt: skip
    if not any(vocab.concepts[c].nfrRequirement == "NFR-STAB-04" for c in state.concepts):
        add("IF an operation changed for this epic fails, THEN THE changed service SHALL record the error with its correlation id and SHALL NOT report success to the caller.", [], planned)  # fmt: skip
    add("THE changed service SHALL pass all of its existing automated tests.", [], planned)
    add("THE changed service SHALL keep behaviour that the epic does not mention as it is.", [], planned)
    if len(rows) > MAX_REQUIREMENTS:
        state.ask(f"{len(rows) - MAX_REQUIREMENTS} drafted requirements were left out; the limit is {MAX_REQUIREMENTS}.")  # fmt: skip
    return [{"id": f"REQ-{i:02d}", **r} for i, r in enumerate(rows[:MAX_REQUIREMENTS], 1)]


def _groups(targets: list[ImpactTarget]) -> list[list[ImpactTarget]]:
    """One group per repository, split only when no concept, file or call connects the parts."""
    groups: list[list[ImpactTarget]] = []
    for t in targets:
        linked = [
            g for g in groups
            if g[0].repo == t.repo
            and any(o.file == t.file or o.symbol in t.linked or set(o.concept_ids) & set(t.concept_ids) for o in g)
        ]  # fmt: skip
        merged = [t, *(o for g in linked for o in g)]
        groups = [g for g in groups if g not in linked] + [merged]
    return groups


def _tier(task: ChildTask, state: EpicState, vocab: Vocabulary) -> tuple[Tier, str]:
    info = state.repos[task.repo]
    concepts = [vocab.concepts[c] for c in task.concept_ids]
    sensitive = next((c for c in concepts if c.sensitive), None)
    path = next((t.file for t in task.targets if SENSITIVE_PATH.search(t.file)), None)
    if sensitive or path:
        return "high", f"{sensitive.sensitive}: {sensitive.prefLabel}" if sensitive else f"security-related file {path}"
    if task.changes_contract:
        return "high", "touches code that provides a public API, message, table or shared function"
    quality = all(any(vocab.is_quality(c) for c in t.concept_ids) for t in task.targets)
    if quality and info.is_library:
        return "medium", "timeouts, retries or logging, but in a library that other repositories use"
    if quality:
        return "low", "timeouts, retries, logging or settings inside one service"
    return "medium", "business logic inside one service"


def _provides(t: ImpactTarget, contracts: list[Contract]) -> list[Contract]:
    return [c for c in contracts if c.provider_repo == t.repo and t.symbol in c.provider_symbols]


def _order_waves(tasks: list[ChildTask], contracts: list[Contract], state: EpicState) -> None:
    """Providers before consumers; each contract change alone in its wave. Fills `wave` and `depends_on`."""
    edges: dict[tuple[str, str], int] = {}  # (provider task, consumer task) -> strength
    names: dict[tuple[str, str], str] = {}
    for c in contracts:
        providers = [t for t in tasks if t.repo == c.provider_repo and c.id in t.contracts]
        consumers = [t for t in tasks if t.repo in c.consumer_repos and c.id in t.contracts]
        for p in providers:
            for u in consumers:
                key = (p.task_id, u.task_id)
                if STRENGTH[c.kind] > edges.get(key, 0):
                    edges[key], names[key] = STRENGTH[c.kind], c.id
    while cycle := _cycle(edges):
        weakest = min(cycle, key=lambda e: (edges[e], e))
        repos = {t.task_id: t.repo for t in tasks}
        state.ask(
            f"{repos[weakest[0]]} and {repos[weakest[1]]} depend on each other. The order ignores {names[weakest]}. "
            "Is that right?"
        )
        del edges[weakest]
    level = {t.task_id: 0 for t in tasks}
    for _ in tasks:  # the longest chain has at most one step per task
        for provider, user in edges:
            level[user] = max(level[user], level[provider] + 1)
    by_id = {t.task_id: t for t in tasks}
    for provider, user in sorted(edges):
        by_id[user].depends_on.append(provider)
    wave = 0
    for depth in sorted(set(level.values())):
        here = [t for t in tasks if level[t.task_id] == depth]
        here.sort(key=lambda t: (not state.repos[t.repo].is_library, t.repo, t.task_id))
        for t in (t for t in here if t.changes_contract):
            wave += 1
            t.wave = wave
        rest = [t for t in here if not t.changes_contract]
        wave += bool(rest)
        for t in rest:
            t.wave = wave


def _cycle(edges: dict[tuple[str, str], int]) -> list[tuple[str, str]]:
    """The edges of one circle, or nothing."""
    out: dict[str, list[str]] = {}
    for p, u in edges:
        out.setdefault(p, []).append(u)

    def walk(node: str, path: list[str]) -> list[str]:
        if node in path:
            return [*path[path.index(node) :], node]
        for nxt in sorted(out.get(node, [])):
            if found := walk(nxt, [*path, node]):
                return found
        return []

    for start in sorted(out):
        if ring := walk(start, []):
            return list(zip(ring, ring[1:], strict=False))
    return []


def apply_comments(state: EpicState) -> None:
    """Carry out the review comments a program can follow; keep the rest as open questions.

    drop REQ-02 | drop EPIC-1-T3 | exclude <repository> | exclude <repository>/<file> | set EPIC-1-T3 low|medium|high
    """
    for revision in state.revisions:
        for raw in re.split(r"[\n;]+", revision["comment"]):
            words = raw.strip().rstrip(".").split()
            done = False
            match [w.lower() for w in words[:1]], words[1:]:
                case [["drop"], [item]]:
                    reqs = [r for r in state.ears_requirements if r["id"] != item.upper()]
                    plan = [t for t in state.plan if t.task_id != item.upper()]
                    done = len(reqs) + len(plan) < len(state.ears_requirements) + len(state.plan)
                    state.ears_requirements, state.plan = reqs, plan
                case [["exclude"], [place]]:
                    for task in state.plan:
                        keep = [t for t in task.targets if place not in (t.repo, f"{t.repo}/{t.file}")]
                        done = done or len(keep) < len(task.targets)
                        task.targets = keep
                    state.plan = [t for t in state.plan if t.targets]
                case [["set"], [item, tier]] if tier.lower() in TIERS:
                    task_ = next((t for t in state.plan if t.task_id == item.upper()), None)
                    if task_ and task_.tier_reason.startswith("security"):
                        state.ask(f"{task_.task_id} stays high: security-related work cannot be lowered.")
                        done = True
                    elif task_:
                        task_.risk_tier, done = cast(Tier, tier.lower()), True
                        task_.tier_reason = f"set by {revision['by']}; it was: {task_.tier_reason}"
            if words and not done:
                state.ask(f"Comment from {revision['by']} that the agent cannot carry out by itself: {clean(raw)}")


def refine(state: EpicState, vocab: Vocabulary, settings: EpicSettings) -> EpicState:
    """Requirements and plan from the impact map. Uses the state only, so it can run again after comments."""
    contracts = {c.id: c for c in state.contracts}
    tasks: list[ChildTask] = []
    for group in _groups(state.impact):
        group.sort(key=lambda t: (-t.score, t.file, t.line or 0))
        repo = group[0].repo
        symbols = {t.symbol for t in group}
        mine = [
            c for c in contracts.values()
            if (c.provider_repo == repo and symbols & set(c.provider_symbols))
            or any(f"{repo}:{s}" in c.consumer_symbols for s in symbols)
        ]  # fmt: skip
        concepts = [c for c in state.concepts if any(c in t.concept_ids for t in group)]
        behaviour = [t for t in group if not any(vocab.is_quality(c) for c in t.concept_ids)]
        labels = ", ".join(vocab.concepts[c].prefLabel for c in concepts)
        tasks.append(
            ChildTask(
                task_id=f"{repo}:{group[0].file}:{group[0].symbol}",  # replaced below, once the order is known
                repo=repo,
                wave=0,
                risk_tier="medium",
                requirement_ids=[],
                depends_on=[],
                title=f"{state.repos[repo].service}: {labels}",
                concept_ids=concepts,
                targets=group,
                contracts=sorted(c.id for c in mine),
                changes_contract=any(_provides(t, mine) for t in behaviour),
                allowed_paths=sorted({t.file for t in group}) + state.repos[repo].test_paths,
                owner=state.repos[repo].owner,
            )
        )
    tasks.sort(key=lambda t: (-max(x.score for x in t.targets), t.repo, t.task_id))
    for task in tasks[settings.max_child_tasks :]:
        state.ask(f"{task.title} was left out: the limit is {settings.max_child_tasks} tasks per epic.")
    tasks = tasks[: settings.max_child_tasks]
    _order_waves(tasks, state.contracts, state)
    tasks.sort(key=lambda t: (t.wave, t.repo, t.task_id))
    ids = {t.task_id: f"{state.epic_id}-T{i}" for i, t in enumerate(tasks, 1)}
    for task in tasks:
        task.task_id = ids[task.task_id]
        task.depends_on = sorted(ids[d] for d in task.depends_on)
        task.risk_tier, task.tier_reason = _tier(task, state, vocab)
    state.ears_requirements = draft_requirements(state, vocab)
    state.plan = tasks
    apply_comments(state)
    _finish(state, settings)
    return state


def _finish(state: EpicState, settings: EpicSettings) -> None:
    """Tidy up after comments: close gaps in the waves, connect requirements and reviewers."""
    waves = {w: i for i, w in enumerate(sorted({t.wave for t in state.plan}), 1)}
    left = {t.task_id for t in state.plan}
    for task in state.plan:
        task.wave = waves[task.wave]
        for gone in [d for d in task.depends_on if d not in left]:
            task.depends_on.remove(gone)
            state.ask(f"{task.task_id} was planned after {gone}, which is no longer in the plan. Can it stand alone?")
        task.allowed_paths = sorted({t.file for t in task.targets}) + state.repos[task.repo].test_paths
        task.requirement_ids = [r["id"] for r in state.ears_requirements if task.repo in r["repos"]]
        wanted = getattr(settings.reviewers, task.risk_tier)
        owner = [] if task.owner == OWNER_TBD else task.owner.split()
        task.reviewers = list(dict.fromkeys(r for w in wanted for r in (owner if w == "code_owner" else [w])))
        if "code_owner" in wanted and not owner:
            state.ask(f"{task.repo} has no CODEOWNERS file. Who reviews {task.task_id}?")
    for task in [t for t in state.plan if not t.requirement_ids]:
        state.ask(f"{task.task_id} has no requirement left, so it was removed from the plan.")
        state.plan.remove(task)
    if 0 < len(state.ears_requirements) < MIN_REQUIREMENTS:
        state.ask(f"Only {len(state.ears_requirements)} requirements are left; an epic should have at least {MIN_REQUIREMENTS}.")  # fmt: skip


def write_outputs(state: EpicState, settings: EpicSettings) -> None:
    folder = settings.epic_dir(state.epic_id)
    write_text(folder / "requirements.md", requirements_markdown(state))
    write_text(folder / "plan.md", plan_markdown(state))
    write_json(
        folder / "plan.json",
        {
            "epic_id": state.epic_id,
            "requirements": state.ears_requirements,
            "tasks": [t.model_dump() for t in state.plan],
            "approvals": state.approvals,
        },
    )
    write_questions(state, settings)


def _approval_line(state: EpicState, what: str) -> str:
    found = [a for a in state.approvals if a["what"] == what]
    return "; ".join(f"approved by {a['who']} at {a['at']}" for a in found) or "not approved yet"


def requirements_markdown(state: EpicState) -> str:
    rows = [f"| {r['id']} | {cell(r['text'])} | {', '.join(r['repos'])} | {r['status']} | {cell(r['note'])} |" for r in state.ears_requirements]  # fmt: skip
    return (
        f"# Requirements for {state.epic_id}\n\n> {clean(state.epic_text)}\n\n"
        f"Status: {_approval_line(state, 'requirements')}. Numbers stay {OWNER_TBD} until an owner sets them.\n\n"
        "| Id | Requirement | Repositories | Status | Note |\n|---|---|---|---|---|\n" + "\n".join(rows) + "\n"
    )


def plan_markdown(state: EpicState) -> str:
    lines = [f"# Plan for {state.epic_id}", "", f"> {clean(state.epic_text)}", ""]
    lines += [f"Status: {_approval_line(state, 'plan')}.", ""]
    for wave in sorted({t.wave for t in state.plan}):
        lines += [f"## Wave {wave}", ""]
        for t in (t for t in state.plan if t.wave == wave):
            lines += [f"### {t.task_id}: {t.title}", ""]
            lines += [f"- Repository: {t.repo}, owner {t.owner}", f"- Risk: {t.risk_tier} ({cell(t.tier_reason)})"]
            lines += [f"- Requirements: {', '.join(t.requirement_ids)}"]
            lines += [f"- After: {', '.join(t.depends_on) or 'nothing'}"]
            lines += [f"- Contracts touched: {', '.join(t.contracts) or 'none'}"]
            if t.changes_contract:
                lines += ["- A contract may change here. Add, never remove: a new route version, an extra field, or both old and new messages for a while"]  # fmt: skip
            lines += [f"- May change only: {', '.join(t.allowed_paths)}", "- Places:"]
            lines += [f"  - {x.where} {cell(x.symbol or x.config_key or '')} (confidence {x.confidence:.2f}): {cell(x.reason)}" for x in t.targets]  # fmt: skip
            lines.append("")
    if state.depends_on_impact:
        shown = ", ".join(f"{x['repo']} ({x['via']})" for x in state.depends_on_impact[:15])
        lines += ["## Not planned, but they depend on the changed repositories", "", cell(shown), ""]
    if not state.plan:
        lines += ["No task: see open_questions.md.", ""]
    if state.revisions:
        lines += ["## Review comments", ""] + [f"- {r['by']}: {cell(r['comment'])}" for r in state.revisions] + [""]
    return "\n".join(lines)
