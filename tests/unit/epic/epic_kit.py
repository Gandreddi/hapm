"""Helpers for the epic tests: the three dummy repositories, test doubles for the platform, and a full approval."""

import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from hapm_codeintel import Snapshot
from hapm_epic import agent_steps
from hapm_epic.model import EpicSettings, EpicState, load_state

ROOT = Path(__file__).resolve().parents[3]
REPOS = ROOT / "tests" / "fixtures" / "epic" / "repos"
ORDER = (
    "Placing an order must reserve stock, keep the reservation id with the order, and round the price to whole cents."
)
HANG = "Order submission hangs when the stock reservation does not answer; it must give up after 2 seconds and retry."


def files(repo: str) -> dict[str, str]:
    base = REPOS / repo
    return {
        p.relative_to(base).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(base.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


def snapshot(repo: str, sha: str = "a" * 40, changed: dict[str, str] | None = None) -> Snapshot:
    return Snapshot.build(repo, sha, {**files(repo), **(changed or {})}, [], 1_000_000)


class LocalSandbox:
    """Runs the repository's own tests in a temporary folder with this Python."""

    def __init__(self) -> None:
        self.runs = 0

    def run(self, image: str, command: str, content: dict[str, str], cfg: Any) -> dict[str, Any]:
        self.runs += 1
        with tempfile.TemporaryDirectory() as tmp:
            for path, text in content.items():
                target = Path(tmp) / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            cmd = [sys.executable, *command.split()[1:]]
            done = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, timeout=60)  # noqa: S603
        return {"exit_code": done.returncode, "output": done.stdout + done.stderr, "duration_ms": 1}


class Pctx:
    """What a plugin step gets from the orchestrator."""

    def __init__(self, gate: str = "", answers: list[str] | None = None, autonomy: str = "act_with_approval") -> None:
        self.config = {"gate": gate}
        self.autonomy = autonomy
        self.ctx = SimpleNamespace(run_id="run_abcdef123456", mode="live")
        self.deps = SimpleNamespace(extras={"sandbox": LocalSandbox()}, gateway_url="")
        self.answers = answers or []
        self.prompts: list[str] = []
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def call_tool(self, tool: str, args: dict[str, Any], **kw: Any) -> Any:
        self.calls.append((tool, args, kw))
        output = {
            "jira_create_issue": {"key": "PAY-900"},
            "jira_get_epic": {"summary": "Order safety", "description": "Placing an order must reserve stock."},
            "github_open_pull_request": {"number": 7, "url": "mock://repo/pull/7", "draft": True},
        }.get(tool, {})
        return SimpleNamespace(status="ok", output=output)

    def answer(self, prompt: str) -> str:
        return self.answers.pop(0)

    def chat_usage(self, prompt: str, alias: str, system: str) -> Any:
        self.prompts.append(prompt)
        return SimpleNamespace(text=self.answer(prompt), cost_usd=0.01, tokens_in=100, tokens_out=20, model="test")


def approve_epic(
    settings: EpicSettings, epic_id: str, text: str, edits: dict[str, dict[str, str]] | None = None
) -> tuple[EpicState, dict[str, Any], Pctx]:
    """Plan an epic and answer every gate. `edits` are the arguments an approver changed."""
    state: dict[str, Any] = {"input": {"epic": epic_id, "text": text}, "outputs": {}}
    pctx = Pctx()
    agent_steps.intake(pctx, state)
    agent_steps.build_impact(pctx, state)
    agent_steps.refine(pctx, state)
    for gate in ("requirements", "plan", "architecture"):
        pctx.config = {"gate": gate}
        asked = agent_steps.approve(pctx, state)
        decision: dict[str, Any] = {"decision": "skipped"}
        if asked:
            args = {**asked["proposed_action"]["args"], **(edits or {}).get(gate, {})}
            decision = {"decision": "approve", "decided_by": f"{gate} owner", "edited_args": args}
        state["outputs"][f"approve_{gate}"] = decision
    output = agent_steps.publish(pctx, state)["output"]
    return load_state(settings, epic_id), output, pctx
