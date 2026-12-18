"""make epic-demo: one epic through the running stack (dummy repositories, mock Jira and GitHub, fake model).

Evals -> plan -> three approvals -> context packs and one umbrella issue -> one DevAgent run per pack, wave by wave
-> draft pull requests -> report. Needs USE_CONTEXT_PACK=true in .env and config/epic.yaml with all tiers enabled.
The people in this demo are test users of the local stack.
"""

import asyncio
import os
import re
import subprocess
import sys
import time
from typing import Any

from hapm_mcp_client.client import mcp_transport

from scripts import hapmctl
from scripts.archnfr_demo import JIRA_MCP, evaluate
from scripts.compose import compose_cmd, container_cli
from scripts.demo import wait_healthy

GITHUB_MCP = "http://127.0.0.1:8104/mcp"
TEXT = (
    "Placing an order must reserve stock, keep the reservation id with the order, and round the price to whole cents."
)
GATES = ("approve_requirements", "approve_plan", "approve_architecture")


def epic_cli(*args: str) -> str:
    """Run `epic` inside the worker: it owns the workspace folder."""
    worker = subprocess.run(compose_cmd("ps", "-q", "orchestrator-worker"), capture_output=True, text=True, check=True)  # noqa: S603
    cmd = [str(container_cli()), "exec", "-e", "HAPM_TOKEN", worker.stdout.strip(), "epic", *args]
    env = {**os.environ, "HAPM_TOKEN": hapmctl.token("requester")}
    done = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env)  # noqa: S603
    if done.returncode:
        raise RuntimeError(f"epic {' '.join(args)} failed:\n{done.stderr[-2500:]}{done.stdout[-500:]}")
    return done.stdout


def umbrella(epic: str) -> list[str]:
    args = {"project": "PAY", "labels": [epic.lower()], "limit": 10}
    _, output = asyncio.run(mcp_transport(JIRA_MCP, "jira_search_issues", args, 20))
    return [i["key"] for i in dict(output)["issues"]]


def plan(epic: str) -> str:
    return str(hapmctl.submit_task("requester", "epic", {"epic": epic, "text": TEXT})["run_id"])


def check(ok: bool, text: str) -> None:
    print(f"    {'ok' if ok else 'FAILED'}: {text}", flush=True)
    if not ok:
        raise SystemExit(1)


def one_wave(epic: str) -> list[str]:
    """Start the wave, approve each diff in HAPM, and return the tasks that now have a draft pull request."""
    started = re.findall(rf"started ({epic}-T\d+): run (\S+)", epic_cli("fanout", epic))
    for task, run_id in started:
        gate = hapmctl.pending_for_step(run_id, "approve_pr", 300)
        check("Tier: high] " in str(gate["proposed_action"]), f"{task}: {gate['what']}")
        hapmctl.decide(gate["id"], "approver", "approve").raise_for_status()
        hapmctl.wait_for(run_id, {"succeeded"}, 180)
    epic_cli("fanout", epic)
    return [task for task, _ in started]


def main() -> int:
    print("[1] Services and eval suites", flush=True)
    wait_healthy()
    check(all([evaluate("developer"), evaluate("epic")]), "both agents may act with approval")
    epic = f"SHOP-{int(time.time()) % 1_000_000_000}"

    print("[2] A reviewer sends the plan back: nothing is published", flush=True)
    run_id = plan(epic)
    gate = hapmctl.pending_for_step(run_id, GATES[0])
    edits = {"revise": "Keep the spelling as it is."}
    hapmctl.decide(gate["id"], "approver", "edit", "please change", edits).raise_for_status()
    result = hapmctl.wait_for(run_id, {"succeeded"}, 180)["output"]["outputs"]["publish"]
    check(result["status"] == "sent back" and not umbrella(epic), f"{epic} was sent back, no issue exists")

    print("[3] Second run: three approvals, then the packs", flush=True)
    run_id = plan(epic)
    for name in GATES:
        gate = hapmctl.pending_for_step(run_id, name)
        check(not umbrella(epic), f"no issue before approval of: {gate['what']}")
        hapmctl.decide(gate["id"], "approver", "approve").raise_for_status()
    final: dict[str, Any] = hapmctl.wait_for(run_id, {"succeeded"}, 180)["output"]["outputs"]["publish"]
    check(len(final["packs"]) == 3, f"context packs: {', '.join(final['packs'])}")
    check(umbrella(epic) == [final["umbrella_issue"]], f"one umbrella issue: {final['umbrella_issue']}")

    print("[4] Wave by wave", flush=True)
    seen: list[str] = []
    for wave in (1, 2, 3):
        tasks = one_wave(epic)
        check(tasks == [f"{epic}-T{wave}"], f"wave {wave} started only {', '.join(tasks) or 'nothing'}")
        check("started" not in epic_cli("fanout", epic), "the next wave waits for a person")
        for task in tasks:
            epic_cli("decide", epic, task, "approved", "--by", "demo reviewer")
        seen += tasks
    check("all tasks are done" in epic_cli("fanout", epic), f"{len(seen)} tasks finished")

    print("[5] Report", flush=True)
    report = epic_cli("report", epic)
    print(report)
    links = re.findall(r"mock://([\w-]+)/pull/(\d+)", report)
    check(
        {repo for repo, _ in links} == {"shop-common", "shop-stock", "shop-orders"}, "one pull request per repository"
    )
    for repo, number in links:
        args = {"repo": repo, "number": int(number)}
        _, pr = asyncio.run(mcp_transport(GITHUB_MCP, "github_pull_request_status", args, 20))
        check(dict(pr)["draft"] is True, f"{repo} pull request {number} is a draft")
    return 0


if __name__ == "__main__":
    sys.exit(main())
