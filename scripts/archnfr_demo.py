"""make archnfr-agents: both agents through the running stack (dummy repositories, mock Jira, no model).

Eval suites -> ArchAgent run -> NFR run -> gate (keep one draft) -> exactly one new issue in mock Jira.
"""

import asyncio
import sys
from typing import Any

import httpx
from hapm_mcp_client.client import mcp_transport

from scripts import hapmctl
from scripts.demo import wait_healthy

JIRA_MCP = "http://127.0.0.1:8103/mcp"


def issues() -> set[str]:
    args = {"project": "PAY", "labels": ["hapm-nfr"], "limit": 50}
    _, output = asyncio.run(mcp_transport(JIRA_MCP, "jira_search_issues", args, 20))
    return {i["key"] for i in dict(output)["issues"]}


def evaluate(agent: str) -> bool:
    body = {"agent_id": agent, "suite_id": agent}
    resp = httpx.post(f"{hapmctl.EVAL}/v1/evals/run", json=body, headers=hapmctl.auth("admin"), timeout=600)
    result: dict[str, Any] = resp.raise_for_status().json()
    print(f"    {agent}: {result['aggregate']} (threshold {result['threshold']}), passed={result['passed']}")
    for case in result["cases"]:
        failed = [c for c in case["checks"] if not c["passed"]]
        if failed or case.get("error"):
            print(f"      {case['id']}: {case.get('error') or failed}"[:600])
    return bool(result["passed"])


def main() -> int:
    print("[1] Services", flush=True)
    wait_healthy()
    print("[2] Eval suites (an agent only suggests until its suite passes)", flush=True)
    if not all([evaluate("arch"), evaluate("nfr")]):
        return 1

    print("[3] ArchAgent", flush=True)
    arch = hapmctl.wait_for(
        hapmctl.submit_task("requester", "arch", {"mode": "document"})["run_id"], {"succeeded"}, 180
    )
    docs = arch["output"]["outputs"]["document"]
    print(f"    {len(docs['documents'])} documents, lowest evidence coverage {docs['lowest_coverage']:.0%}")

    print("[4] NFR Agent: drafts wait at the gate", flush=True)
    before = issues()
    run_id = hapmctl.submit_task("requester", "nfr", {"mode": "analyse", "nfr": "stability"})["run_id"]
    gate = hapmctl.pending_for_step(run_id, "approve_drafts")
    lines = gate["preview"].splitlines()
    if issues() != before:
        print("    ERROR: an issue exists before approval")
        return 1
    keep = lines[0].split(" | ")[0]
    print(f"    {len(lines)} drafts, no issue created; the approver keeps only {keep}")
    hapmctl.decide(gate["id"], "approver", "edit", "only the top risk", {"draft_ids": keep}).raise_for_status()

    final = hapmctl.wait_for(run_id, {"succeeded"}, 180)
    made = final["output"]["outputs"]["create_issues"]["issues"]
    new = issues() - before
    print(f"[5] Result: {made}; new issues in mock Jira: {sorted(new)}")
    return 0 if [m["draft"] for m in made] == [keep] and len(new) == 1 else 1


if __name__ == "__main__":
    sys.exit(main())
