# ContextAgent: from a one-line epic to draft pull requests in several repositories

Status: built and tested on dummy repositories. Review it before pointing it at real ones (see [What still needs a person](#what-still-needs-a-person)).

The epic agent turns one sentence into approved requirements, an impact map with evidence, a plan in waves and one small
**context pack** per repository. The existing Developer agent (DevAgent) then works on one pack at a time. Nothing is merged or
deployed by any agent.

## Flow

```mermaid
flowchart TD
  E[Epic: one sentence or a Jira key] --> P[Planner: intent and draft actions]
  P --> C[ContextAgent: vocabulary, code, contracts, runtime]
  C --> R[Refine: EARS, child tasks, waves, risk tiers]
  R --> G1{{Product owner approves the requirements}}
  G1 --> G2{{Tech lead approves the plan}}
  G2 --> G3{{Architect approves high-risk tasks}}
  G3 --> K[Context packs and one umbrella Jira issue]
  K --> F[epic fanout: one wave at a time]
  F --> D[DevAgent, one run per pack]
  D --> G4{{A person approves the diff}}
  G4 --> PR[Draft pull request]
  PR --> H{{People review and merge}}
  H --> F
  G1 -. revise .-> P
  G2 -. revise .-> P
```

## What exists and where the new parts attach

| Part | Where | Attached to |
|---|---|---|
| Planner, ContextAgent, refine, approvals, packs | `libs/epic` (`hapm_epic`), run by `agents/epic.yaml` | The platform's plugin and gate steps, like the `arch` and `nfr` agents |
| Facts, graph, NFR rules, ELK | `libs/archnfr`, almost unchanged (`build_world(save=False)`, `signal` is public) | `hapm_epic.context.build` |
| DevAgent verify mode | `services/developer/src/hapm_developer/epic_pack.py` | One-line hooks at the top of `intake`, `gate_request`, `plan`, `implement` and `open_pr` in `steps.py`, for `mode: context_pack` only |
| Draft pull requests and reviewers | `connectors/github` | Optional `draft` and `reviewers` arguments; new read tool `github_pull_request_status` |
| Fan-out and tracker | `epic fanout`, `epic decide`, `epic report` (`fanout.py`, `tracker.py`) | `POST /v1/tasks` and `GET /v1/runs/{id}` of the orchestrator |
| Vocabulary | `vocab/` | Read by the ContextAgent |
| Settings | `config/epic.example.yaml`, `config/epic/context_ranking.yaml` | |

The epic's state (`EpicState`) is one file, `workspace/epics/<EPIC>/state.json`. The LangGraph checkpoint stays in Postgres as
for every other agent.

## Where the request and the repository differ

| The request says | The repository has | What was done |
|---|---|---|
| Reuse the existing PlannerAgent | No PlannerAgent on any branch | A small planner (`planner.py`) that finds intent and actions without a model. A real planner can replace it: pass its result as `intent` in the task input |
| DevAgent has gates 1 to 8 with requirements.md, design.md and tasks.md | Three human gates (tickets, plan, pull request) and one sandbox loop | The eight checks are mapped onto the existing steps (table below) |
| `agents/context_agent.py` | Agents are YAML files; code lives in libraries | `agents/epic.yaml` with `hapm_epic.agent_steps` |
| `Send()` one DevAgent run per child task in one graph | One run handles one approval at a time, and a wave can wait days for reviews | One platform run per child task, started by `epic fanout`. Each has its own audit trail, budget and approvals |
| "Revise" goes back to the planner | Steps of an agent run in one direction | The approver writes a comment in `revise`. Nothing is published, and the next run of the same epic applies it |
| `vocab_version` is a Git SHA | The container has no Git folder | A hash of the vocabulary files, which changes exactly when they do |
| `impact.py` style names | `feat/developer-uses-graph` adds `hapm_developer/impact.py` (not merged) | New code is in `epic_pack.py`, and `context_pack()` in `steps.py` keeps its meaning (the Sentinel pack) |
| ELK log templates feed the vocabulary | The ELK client never reads message text | Candidates come from code names and from a text file you export; not from ELK |

The NFR agent hands at most one repository's fixes to DevAgent at a time. That rule stays for NFR tickets. Epic runs use up to
four repositories in parallel, as this request asks, because every repository has its own approved pack.

## Modules of `libs/epic`

| Module | Does |
|---|---|
| `model.py` | Settings, the epic's state and its types |
| `vocab.py` | Loads the vocabulary, matches words, writes candidates, records approvals |
| `locate.py` | Finds the code behind a concept and follows links one step |
| `context.py` | Builds the impact map: places, evidence, confidence, contracts, open questions |
| `planner.py` | Intent, EARS requirements, child tasks, risk tiers and waves |
| `pack.py` | Builds, validates and publishes context packs (`schemas/context_pack.schema.json`); path guard |
| `contracts.py` | Compares the contracts of a repository before and after a change |
| `agent_steps.py` | The steps and approvals of `agents/epic.yaml` |
| `fanout.py` | Starts DevAgent runs wave by wave and records decisions |
| `tracker.py`, `replay.py` | Reports and traceability; accuracy on finished epics |
| `cli.py` | The `epic` command ([runbook](runbook.md#epic-agent-contextagent-and-fan-out)) |

Files per epic, all in the git-ignored workspace: `epics/<EPIC>/` with `impact_map.json`, `impact_map.md`, `requirements.md`, `plan.json`,
`plan.md`, `open_questions.md`, `packs/`, `state.json` and `fanout.json`; `reports/<EPIC>/run_report.md`; `traceability/epic_matrix.csv`.

## DevAgent checks in verify mode

`USE_CONTEXT_PACK` is off by default. With it off, DevAgent behaves as before and refuses packs.

| Check | What happens |
|---|---|
| 1 Eligibility | The pack matches the schema, is at most 8 KB, equals the copy published after approval, and its tier is in `enabled_tiers` |
| 2 Brief | `requirements.md` is written from the pack word for word |
| 3 Scope | Every target must exist at the current commit. If not, a search in this repository only; the run records `fallback: true` and a person confirms the plan |
| Path guard | A change outside `allowed_paths` is rejected before any test runs |
| 4, 5 Tests and contracts | Sandbox tests, the existing secret and denied-path checks, and a before/after comparison of routes, topics, shared functions and tables |
| 6 Correction | At most three attempts; each gets the reason the last one failed |
| 7 Pull request | A person approves the diff, then a **draft** pull request opens with requirements, evidence, tests, contracts and a rollback note |
| 8 After deployment | Not part of this: no agent deploys |

A contract change in a `low` or `medium` task is always blocked, also when it only adds something. In a `high` task it needs the
architect's recorded approval. A contract the comparison cannot read is shown to the reviewer as "not checked"; it never counts
as passed.

## Decisions worth knowing

- **Confidence.** Concepts are either about the business (order submission) or about quality (timeout). When an epic names both,
  a place counts only if a rule found the quality problem in code that belongs to the business concept.
- **Waves.** Providers come before consumers. Each task that changes a contract gets a wave of its own. If repositories depend on
  each other in a circle, the weakest link (table, then topic, then HTTP route) is ignored for ordering and the plan says so.
- **Plan approval.** The tech lead approved the plan, so DevAgent does not ask again, unless it had to fall back.
- **No approval, no pull request.** DevAgent without a passed eval skips its gates. It used to open a pull request in that
  case; now every mode needs the recorded approval of the diff.
- **Packs cannot be forged.** DevAgent compares the pack it receives with the published one and reads approvals from the epic's
  state, not from the task input. Anyone who can write to `workspace/` could change both, so protect that folder.

## What still needs a person

The request has a STOP after each stage. All stages were built in one go on dummy repositories, so the software keeps the stops
instead: draft concepts are never used, plans need approval, and only `low` tasks are enabled.

| Stop | Needed before real use |
|---|---|
| A, design | Review of this page |
| B, vocabulary | Owners approve concepts for one domain (`epic vocab approve`). `vocab/concepts.yaml` has only drafts |
| C, accuracy | Three real finished epics in the replay file. The committed ones are made up and prove nothing about your code |
| D, plan | Names for product owner, tech lead and architect in `config/epic.yaml` |
| E, DevAgent | `USE_CONTEXT_PACK=true` with `low` tasks in 5 to 10 repositories |
| F, fan-out | Agreement on who watches the waves, and on the limits (4 in parallel, 20 tasks) |
