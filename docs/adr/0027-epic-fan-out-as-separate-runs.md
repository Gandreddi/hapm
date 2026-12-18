# ADR-0027: One Developer run per child task, started outside the epic agent

- Status: accepted
- Date: 2026-12-18

## Context
An epic becomes child tasks in several repositories. They must run in waves, at most four at a time, and a wave may start
only after people have reviewed the previous one. Reviews can take days.

## Decision
- The epic agent ends after the approvals and publishes one context pack per task.
- `epic fanout` starts one normal Developer run per pack and can be stopped and continued at any time. Its state is a file
  in the workspace.
- The Developer agent accepts a pack only if it equals the published copy, and only while `USE_CONTEXT_PACK` is on.

## Options considered
- LangGraph `Send()` inside one run: a run handles one approval at a time, and one failure or budget limit would stop all tasks.
- Temporal child workflows: more robust for long waits, but it changes the orchestrator for one agent. It stays possible later.

## Consequences
- Every task has its own audit trail, cost, approvals and retry limit, and a blocked task does not stop the others in its wave.
- Somebody has to run the command, or keep it running with `--watch`.
- The workspace folder holds approvals, so write access to it must be limited.
