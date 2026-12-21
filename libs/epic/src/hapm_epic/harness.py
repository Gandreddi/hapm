"""The harness around the agents: can DevAgent check its own work in a repository, and do the agents have only the
tools, permissions, state and feedback that config/epic/harness.yaml declares."""

import os
import re
from typing import Any, Literal

import yaml
from hapm_archnfr.model import ROOT, Strict
from hapm_config import RepoConfig
from hapm_config.loader import config_dir
from hapm_config.models import SandboxConfig

from hapm_epic.model import EpicSettings

# First word of the test command -> language it can test.
RUNNERS = {
    "python": r"\b(python3?|pytest|uv|tox|nox)\b",
    "csharp": r"\b(dotnet|vstest|msbuild)\b",
    "typescript": r"\b(npm|pnpm|yarn|npx|node|jest|vitest|ng)\b",
}


def _check(name: str, ok: bool, detail: str, blocking: bool = False) -> dict[str, Any]:
    return {"check": name, "ok": ok, "detail": detail, "blocking": blocking}


def readiness(card: dict[str, Any], repo: RepoConfig | None, sandbox: SandboxConfig) -> list[dict[str, Any]]:
    """What DevAgent needs to prove a change works here. A failed blocking check means: no context pack."""
    h = card["harness"]
    name = card["repo"]
    out = [_check("registered", repo is not None, "known to the platform" if repo else f"config/repos/{name}.yaml is missing", True)]  # fmt: skip
    tests = h["test_files"]
    out.append(_check("tests exist", tests > 0, f"{tests} test files" if tests else "no test files were found, so nothing can prove a change works", True))  # fmt: skip
    if repo is not None:
        command = repo.test_command
        can = [lang for lang, pattern in RUNNERS.items() if re.search(pattern, command)]
        known = [lang for lang in h["languages"] if lang in RUNNERS]
        fits = not can or not known or bool(set(can) & set(known))
        detail = f"`{command}`" if fits else f"`{command}` cannot test {', '.join(known)} code"
        out.append(_check("test command", fits, detail, True))
        if h["needs_containers"]:
            out.append(_check("containers", False, "some tests start containers; the sandbox cannot, so only CI runs them"))  # fmt: skip
        if not sandbox.allowed_registries and not h["test_frameworks"]:
            out.append(_check("test framework", False, "no known test framework was found in the manifests"))
    if h["browser_tests"]:
        out.append(_check("browser", False, f"{', '.join(h['browser_tests'])} tests need a browser; only CI runs them"))
    if h["virtual_machine"]:
        out.append(_check("virtual machine", False, f"{h['virtual_machine'][0]} describes a machine; agents never start one"))  # fmt: skip
    out.append(_check("CI", bool(h["ci"]), h["ci"][0] if h["ci"] else "no pipeline file was found, so nothing checks the draft pull request"))  # fmt: skip
    return out


def gaps(checks: list[dict[str, Any]]) -> list[str]:
    return [f"{c['check']}: {c['detail']}" for c in checks if c["blocking"] and not c["ok"]]


class AgentHarness(Strict):
    file_system: Literal["read_only", "allowed_paths"]
    terminal: Literal["none", "sandbox"]
    virtual_machine: Literal["none"]
    browser: Literal["none"]
    external_tools: list[str]


class Feedback(Strict):
    max_attempts: int
    checks: list[str]


class Harness(Strict):
    agents: dict[str, AgentHarness]
    forbidden_tools: list[str]
    execution_state: dict[str, str]
    feedback: Feedback


def load_harness() -> Harness:
    path = config_dir() / "epic" / "harness.yaml"
    return Harness.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def verify(settings: EpicSettings, sandbox: SandboxConfig) -> list[dict[str, Any]]:
    """Compare the declaration with the settings that really decide. Nothing here grants a permission."""
    declared = load_harness()
    out = []
    for agent_id, spec in declared.agents.items():
        agent = yaml.safe_load((ROOT / "agents" / f"{agent_id}.yaml").read_text(encoding="utf-8"))
        real, wanted = set(agent["allowed_tools"]), set(spec.external_tools)
        extra = ", ".join(sorted(real - wanted)) or "none"
        out.append(_check(f"{agent_id}: tools", real == wanted, f"{len(real)} tools" if real == wanted else f"not declared: {extra}; declared but not allowed: {', '.join(sorted(wanted - real)) or 'none'}", True))  # fmt: skip
        bad = sorted(t for t in real for w in declared.forbidden_tools if re.search(rf"(^|_){w}(_|$)", t))
        out.append(_check(f"{agent_id}: forbidden tools", not bad, ", ".join(bad) or "none", True))
        autonomy = str(agent.get("autonomy"))
        out.append(_check(f"{agent_id}: a person approves writes", autonomy in ("suggest_only", "act_with_approval"), autonomy, True))  # fmt: skip
        if spec.terminal == "sandbox":
            out.append(_check(f"{agent_id}: terminal has no network", not sandbox.allowed_registries, ", ".join(sandbox.allowed_registries) or "no registry is allowed"))  # fmt: skip
    same = declared.feedback.max_attempts == sandbox.retry_limit
    out.append(_check("feedback: attempts", same, f"declared {declared.feedback.max_attempts}, sandbox {sandbox.retry_limit}", True))  # fmt: skip
    out.append(_check("feedback: denied paths", bool(sandbox.denied_paths), f"{len(sandbox.denied_paths)} patterns", True))  # fmt: skip
    inside = all(not p.startswith("/") and ".." not in p for p in declared.execution_state.values())
    writable = settings.out.exists() and os.access(settings.out, os.W_OK)
    out.append(_check("execution state: workspace", inside and writable, str(settings.out) if writable else f"{settings.out} does not exist yet or is not writable", True))  # fmt: skip
    return out
