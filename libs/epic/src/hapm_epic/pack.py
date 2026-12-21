"""Context packs: what DevAgent gets for one child task. Pointers and evidence only, at most 8 KB."""

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from hapm_archnfr.model import ROOT
from jsonschema import Draft202012Validator

from hapm_epic.model import ChildTask, EpicSettings, EpicState, clean, write_json

SCHEMA = ROOT / "schemas" / "context_pack.schema.json"


class PackError(ValueError):
    """The pack must not reach DevAgent."""


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))


def size(pack: dict[str, Any]) -> int:
    return len(json.dumps(pack, ensure_ascii=False, separators=(",", ":")).encode())


def validate_pack(pack: Any, max_kb: int = 8) -> list[str]:
    """Reasons to reject the pack; empty when it is fine."""
    errors = [
        f"{'.'.join(str(p) for p in e.absolute_path) or 'pack'}: {e.message[:200]}"
        for e in sorted(_validator().iter_errors(pack), key=lambda e: list(map(str, e.absolute_path)))
    ]
    if not errors and not pack["task_id"].startswith(pack["epic_id"] + "-T"):
        errors.append("task_id does not belong to epic_id")
    if not errors and size(pack) > max_kb * 1024:
        errors.append(f"pack has {size(pack)} bytes; the limit is {max_kb} KB")
    return errors


def build_pack(state: EpicState, task: ChildTask, settings: EpicSettings) -> dict[str, Any]:
    contracts = set(task.contracts)
    if state.repos[task.repo].is_library:
        contracts |= {c.id for c in state.contracts if c.provider_repo == task.repo and c.kind == "shared-lib"}
    targets: list[dict[str, Any]] = []
    for t in task.targets:
        target = {"file": t.file, "line": t.line, "symbol": t.symbol, "config_key": t.config_key}
        findings = " ".join(e for e in t.evidence if e.startswith("nfr:"))
        evidence = f"{t.reason} {findings}".strip()[:300]
        targets.append({**{k: v for k, v in target.items() if v}, "evidence": evidence, "confidence": t.confidence})
    runtime = list(dict.fromkeys(e for t in task.targets for e in t.evidence if e.startswith("elk:")))
    places = [t.where for t in task.targets]
    pack = {
        "epic_id": state.epic_id,
        "task_id": task.task_id,
        "title": clean(task.title)[:200],
        "repo": task.repo,
        "base_sha": state.repos[task.repo].sha,
        "wave": task.wave,
        "risk_tier": task.risk_tier,
        "requirements": [
            {"id": r["id"], "text": r["text"][:600]} for r in state.ears_requirements if r["id"] in task.requirement_ids
        ],  # fmt: skip
        "concepts": task.concept_ids,
        "targets": targets,
        "allowed_paths": task.allowed_paths,
        "contracts_do_not_break": sorted(contracts),
        "depends_on": task.depends_on,
        "runtime_evidence": runtime,
        "open_questions": [q[:300] for q in state.open_questions if task.task_id in q or any(p in q for p in places)],
        "repo_context": state.repos[task.repo].context,
        "vocab_version": state.vocab_version,
        "graph_version": state.graph_version,
    }
    if size(pack) > settings.max_pack_kb * 1024:  # nice to have; places and requirements are not
        del pack["repo_context"]
    for shorten in (200, 100, 60):  # shorter explanations before giving up; never fewer targets
        if size(pack) <= settings.max_pack_kb * 1024:
            break
        for target in targets:
            target["evidence"] = str(target["evidence"])[:shorten]
        pack["open_questions"] = []
    errors = validate_pack(pack, settings.max_pack_kb)
    if errors:
        raise PackError(f"{task.task_id}: {'; '.join(errors[:3])}. Split the task or exclude files from it.")
    return pack


def pack_path(settings: EpicSettings, epic_id: str, task_id: str) -> Path:
    return settings.epic_dir(epic_id) / "packs" / f"{task_id}.json"


def publish(state: EpicState, settings: EpicSettings) -> list[str]:
    """Write one pack for every task the tech lead approved; high risk also needs the architect."""
    made = []
    for task in state.plan:
        if state.approved("plan", task.task_id) is None:
            state.pr_status[task.task_id] = "skipped"  # the tech lead took it out at the approval
            continue
        if task.risk_tier == "high" and state.approved("architecture", task.task_id) is None:
            state.pr_status[task.task_id] = "blocked"
            state.ask(f"{task.task_id} is high risk and no architect approved it. It stays blocked.")
            continue
        gaps = state.repos[task.repo].harness_gaps
        if gaps and settings.fleet.require_harness:
            state.pr_status[task.task_id] = "blocked"
            state.ask(
                f"{task.task_id} stays blocked: DevAgent cannot check its work in {task.repo} ({'; '.join(gaps)})."
            )
            continue
        try:
            state.context_packs[task.task_id] = build_pack(state, task, settings)
        except PackError as exc:
            state.pr_status[task.task_id] = "blocked"
            state.ask(str(exc))
            continue
        write_json(pack_path(settings, state.epic_id, task.task_id), state.context_packs[task.task_id])
        state.pr_status[task.task_id] = "pending"
        made.append(task.task_id)
    return made


def published(state: EpicState, pack: dict[str, Any]) -> str | None:
    """Why this pack is not the one that was approved, or None when it is."""
    task_id = str(pack.get("task_id"))
    if state.context_packs.get(task_id) != pack:
        return f"{task_id} is not the pack that was published for {state.epic_id}"
    if not any(a["what"] == "requirements" for a in state.approvals) or state.approved("plan", task_id) is None:
        return f"{task_id} has no recorded approval of its requirements and plan"
    if pack["risk_tier"] == "high" and state.approved("architecture", task_id) is None:
        return f"{task_id} is high risk and has no recorded architect approval"
    return None


def _pattern(pattern: str) -> re.Pattern[str]:
    out = ""
    for part in re.split(r"(\*\*/|\*\*|\*|\?)", pattern):
        out += {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}.get(part, re.escape(part))
    return re.compile(out)


def path_allowed(path: str, allowed: list[str]) -> bool:
    """`**` crosses folders, `*` does not. Anything that is not a plain relative path is refused."""
    parts = path.split("/")
    if not path or "\\" in path or ":" in path or any(p in ("", ".", "..") for p in parts):
        return False
    return any(_pattern(p).fullmatch(path) for p in allowed)
