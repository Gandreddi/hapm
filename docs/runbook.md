# Runbook

## Prerequisites
- Docker Desktop (WSL2 backend) or Rancher Desktop in dockerd mode, GNU make, uv, Node LTS and pnpm.
- Check: `docker run --rm hello-world`, `make --version`, `uv --version`, `pnpm --version`.
- About 4 GB of free RAM for the stack (it uses roughly 2.5 GB when idle).

## First run
```bash
uv sync --all-packages
make check
make up
make demo
make verify
```
`make up` creates `.env` from `.env.example` if it is missing. All values in it are local
development values.

## Commands
| Command | What it does |
|---|---|
| `make up` | Build and start all containers (17 with the Sentinel connector); fails unless every service is healthy |
| `make demo` | Eval, submit a task as requester, wait at the gate, approve as approver, confirm the story |
| `make verify` | Assert exit checks (a) to (f); prints PASS or FAIL for each and exits 1 on any failure |
| `make check` | ruff, `mypy --strict` on libs, unit tests |
| `make integration` | Integration tests against the running stack |
| `make coverage` | Unit and integration tests with the 80% libs coverage floor |
| `make portal-check` / `make e2e` | Portal type check and lint / Playwright smoke tests |
| `make ps`, `make logs` | Status and last 100 log lines |
| `make down` / `make clean` | Stop / stop and delete all data |

## Local endpoints (bound to 127.0.0.1 only)
| Service | Address |
|---|---|
| Portal (OneView-lite and inbox) | http://127.0.0.1:3000 |
| Gateway | http://127.0.0.1:8001 |
| Orchestrator API | http://127.0.0.1:8002/docs |
| Audit | http://127.0.0.1:8003/v1/audit |
| Eval | http://127.0.0.1:8004/docs |
| OneView API | http://127.0.0.1:8005/docs |
| OIDC stub | http://127.0.0.1:8006/.well-known/openid-configuration |
| Mock tracker / repo MCP | http://127.0.0.1:8101/mcp, http://127.0.0.1:8102/mcp |
| Temporal UI | http://127.0.0.1:8233 |

Dev sign-in users (from `services/oidc_stub/users.yaml`): `requester`, `approver`, `approver2`,
`admin`, `viewer`; each password is the user name followed by `-dev`.

## Developer agent (Phase 1)
| Command | What it does |
|---|---|
| `make dev-demo` | Offline: fixture repo, mock Jira and GitHub, Fake model, real sandbox; approves three gates |
| `make dev-verify` | Checks (a) to (j): gates, rejections, self-approval, Jira intake, locations, sandbox isolation, no merge tool, injections, worker restarts |
| `make config-check` | Shows which features are live, mocked or missing |
| `make pilot` | Office only: refuses until every pilot value is present |
| `make pilot-report` | Writes docs/pilot-report.md from the database |

Extra local endpoints: Jira connector http://127.0.0.1:8103/mcp, GitHub connector
http://127.0.0.1:8104/mcp, sandbox http://127.0.0.1:8105.

## Sentinel context agent (Phase 2)
| Command | What it does |
|---|---|
| `make sentinel-engines` | Build the pinned graphify and SCIP images (needed only for `runner: sandbox` and `sentinel record`) |
| `make sentinel-demo` | Offline: build the five fixture repositories from recorded engine outputs, link, query, call the live connector, export docs/sentinel/graph.html |
| `make sentinel-verify` | `sentinel build --force` then validators 1-7 (docs/sentinel/verify-report.json) |
| `uv run python -m scripts.sentinel_perf` | Synthetic 50-repository fleet: build time, one-file refresh, query p95 |
| `uv run sentinel doctor` | Model health check when `llm` is not off |

Sentinel MCP connector: http://127.0.0.1:8106/mcp (read-only). From the host, Sentinel connects to
Postgres on 127.0.0.1 (not `localhost`: on Windows that name first tries IPv6 and took over two minutes).
Full guide: docs/sentinel.md.

## ArchAgent and NFR Agent
Design: [design.md](design.md). Everything below reads repositories and ELK, and writes only `workspace/`.

### Try it on the dummy repositories
```bash
uv sync --all-packages
uv run archnfr doctor
uv run archnfr run
```
Then read `workspace/reports/nfr/stability/summary.md`, `workspace/docs/_system/HLD.md` and
`workspace/docs/validation.md`. No Docker, model or network is needed. `make archnfr-agents` runs both agents through
the stack (`make up` first).

### Use your own ten repositories
1. Copy `config/archnfr.example.yaml` to `config/archnfr.yaml` and `config/repos.example.txt` to `config/repos.txt`.
   Both copies are git-ignored.
2. In `config/repos.txt`, put one clone URL or local path per line. Git uses the sign-in already set up on your machine.
   In `config/archnfr.yaml`, set `repos_file: config/repos.txt`.
3. Set `elk.backend: off`, or fill in the Elasticsearch settings. The key must be read-only. The example file holds
   made-up numbers, so never combine it with real repositories.
4. Run `uv run archnfr doctor`, then `uv run archnfr extract`.
5. Check `workspace/service_catalog.draft.yaml`: host names, owners and publishers. Copy it to
   `config/service_catalog.yaml` and set `confirmed: true`.
6. Choose `critical_journeys` and `jira_project`, then run `uv run archnfr run`.

### Triage and tickets
```bash
uv run archnfr triage list stability
uv run archnfr triage decide <finding> reject --reason "timeout is set in the mesh" --reviewer "Payments team"
uv run archnfr eval
uv run archnfr drafts list
uv run archnfr drafts approve <draft> --by "Name"
uv run archnfr specs <draft>
```
You can also edit `workspace/triage/stability.csv` in Excel. Decisions survive the next run.

To create Jira issues, run the `nfr` agent with input `{"mode": "tickets"}`. It shows the drafts you approved with the
command above and waits once more at its gate. For real repositories, do the analysis with `archnfr` on your machine and
use the agent only for this step: the containers have no Git sign-in and cannot see local paths.

Other stages: add `consistency` to `enabled_nfrs` after stability passes its gate.

### Optional parts
| Part | How to turn it on |
|---|---|
| Copilot models | Read ADR-0025. In `.env` set `COPILOT_GITHUB_TOKEN` and `HAPM_UV_ARGS=--extra copilot`; put `provider: copilot` first under `smart` and `fast` in `config/providers.yaml`, fill `data_approval`; run `make up`; set `llm: gateway` in `config/archnfr.yaml` |
| Roslyn | `dotnet build -c Release deploy/archnfr/roslyn` (.NET 8 SDK) and `roslyn: dotnet`, or `make archnfr-engines` and `roslyn: sandbox` |
| Rendered diagram check | `npm install -g @mermaid-js/mermaid-cli` |

### Change a rule
Edit `config/archnfr/rules/<nfr>/<rule>.yaml`, raise its `version`, add a line to `tests/fixtures/archnfr/truth.yaml`, and
run `uv run pytest tests/unit/archnfr`. Edit `config/archnfr/nfr_catalog.yaml` to replace `OWNER-TBD` with an agreed value.

## Epic agent (ContextAgent and fan-out)
Plans one epic across repositories and hands approved work to the Developer agent. How it works and why:
[context_agent_design.md](context_agent_design.md).

### Try it on the dummy repositories
Without Docker, up to the draft plan:

    uv run epic plan SHOP-1 "Placing an order must reserve stock, keep the reservation id with the order, and round the price to whole cents."

Read `workspace/epics/SHOP-1/`: `impact_map.md`, `requirements.md`, `plan.md`, `open_questions.md`.

With the stack, up to draft pull requests in the mock repositories: copy `config/epic.example.yaml` to `config/epic.yaml`,
set `enabled_tiers: [low, medium, high]`, put `USE_CONTEXT_PACK=true` in `.env`, then run `make up` and `make epic-demo`.

### Use it on your repositories
1. Copy `config/epic.example.yaml` to `config/epic.yaml` and `config/epic_repos.example.txt` to `config/epic_repos.txt`. Both
   are git-ignored. Every repository also needs a `config/repos/<name>.yaml` for the Developer agent.
2. Replace every value marked `<<...>>`, the approvers and the critical journeys. Remove the fixture file from `vocabulary`.
3. Vocabulary: `uv run epic vocab propose --text tickets.txt` writes candidates to the workspace. Copy the good ones into
   `vocab/concepts.yaml`. The owner of each concept runs `uv run epic vocab approve <ID> --by "<name>"`. Drafts are never used.
   This file is committed: keep company terms out of it while the repository is public, and list a git-ignored file instead.
4. Accuracy: put finished epics and the files they changed into a copy of `tests/fixtures/epic/history.yaml`, then
   `uv run epic replay --history <file>`. Agree on the target before using the agent.
5. Pass the eval suite `epic` once (Evals page, or `make epic-demo`). Until then the agent only suggests.
6. Keep `enabled_tiers: [low]` for the first epics.

### Scan all repositories (more than 15, or to read their cards)
An epic reads at most `fleet.max_repos` repositories in full. With a longer list, scan first; nothing is sent to a model:

    uv run epic scan                    # every repository in config/epic_repos.txt; the next run reads only changed ones
    uv run epic card order-service      # short context of one repository
    uv run epic impact order-service    # who depends on it, directly and through others
    uv run epic shortlist "Placing an order must reserve stock"   # what an epic would read, and why
    uv run epic graph --out workspace/kg/graph.html               # the graph in a browser
    uv run epic harness                 # the agents have only the tools and limits that are declared

1. Run `epic scan` every night, for example with Windows Task Scheduler or cron. A stopped scan continues where it was.
   A repository that cannot be read is reported, keeps its last card, and does not stop the others.
2. Put the host names of your services into `config/service_catalog.yaml`. Without them, HTTP calls to a name that differs
   from the repository name stay "external" and the impact is too small.
3. `kg/fleet.json` lists under `not_ready` where DevAgent cannot work yet, and why.
4. Graphify and SCIP: build them with `sentinel build` (see [sentinel.md](sentinel.md)), then set `fleet.sentinel: store`. Without
   access to its database, run `uv run sentinel export --format json --out workspace/sentinel.json` and set that path.

`uv run python -m scripts.fleet_perf` measures speed and memory on made-up repositories.

### One epic
1. Start the agent `epic` with input `epic` (for example `PAY-12`) and `text`. Without `text` the title and description of the Jira epic are used.
2. Approve in the portal: requirements, plan, and high-risk tasks when there are any. Edit the ids to remove an item. A comment
   in `revise` sends the plan back; start the agent again with the same epic to apply it. These words act on their own:
   `exclude <repository>`, `drop <requirement or task>`, `set <task> <tier>`. Everything else becomes an open question.
3. Start the work: `uv run epic fanout PAY-12 --watch 60`, with your token in `HAPM_TOKEN`. On Linux run it in the worker container
   (`docker exec`), which owns the workspace folder.
4. Approve each diff in the portal. Review the draft pull request. A review on GitHub counts; with the mock, or to go on
   without a task, record it: `uv run epic decide PAY-12 PAY-12-T1 approved --by "<name>"` (or `skipped`, or
   `changes --comment "..."`, which starts a new run and a new draft).
5. The next wave starts only after every task of the current wave is approved or skipped.
6. `uv run epic report PAY-12` writes `workspace/reports/PAY-12/run_report.md` and `workspace/traceability/epic_matrix.csv`.

Blocked tasks and their owners appear in the `fanout` output and the report. Nobody gets an email or chat message.

To stop: set `USE_CONTEXT_PACK=false` and restart the worker. Open runs then end as failed and open no pull request.

## Office setup (real repositories, Jira, GitHub and models)
1. Copy each `config/*.example.yaml` to the same name without `.example` (and
   `config/repos/payments-service.example.yaml` to one file per real repository). These real files are git-ignored.
2. Fill in values. Secrets are references only: `env:NAME` (put the value in `.env`) or `kv:NAME`
   (Azure Key Vault, mounted at /mnt/secrets in AKS). For example `JIRA_API_TOKEN`, `GITHUB_TOKEN`
   (or a GitHub App), `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`.
3. In `config/providers.yaml` put your Azure AI Foundry deployment names first under the `smart`, `fast`
   and `embed` aliases (`provider: azure-openai`; the model value is the deployment name, and the embedding
   deployment must return 1536 dimensions). Set `data_approval` to the approval reference for sending code
   to that provider. GitHub Models was retired on 2026-07-30 and is not supported (ADR-0020).
4. Run `make config-check` until MISSING is empty and the features you want show as LIVE.
5. `make up`, then try one repository: `uv run python -m scripts.pilot <repo-name>`. Approve gates in
   the portal inbox. Use a sandbox Jira project and repository first.
6. `make pilot-report`.

## Adding an agent
1. Add `agents/<id>.yaml` (schema: `schemas/agent.schema.json`). No code change.
2. Add `agents/evals/<id>.yaml` with at least five cases.
3. Run `hapm eval run <id> <id>` with an admin token in `HAPM_TOKEN`. Until a suite passes for the
   exact config, the agent runs as `suggest_only`.

## Troubleshooting
| Symptom | Cause and fix |
|---|---|
| Python client hangs talking to `localhost` | Windows may try IPv6 first; Docker ports are bound to 127.0.0.1. Use `127.0.0.1`. |
| A new workspace package cannot be imported | Run `uv sync --all-packages --reinstall-package <name>` (seen with uv on Windows). |
| Docker Desktop upgrade fails while reading settings | `%APPDATA%\Docker\settings.json` is full of zero bytes; rename it so the installer recreates it. |
| Run stuck in `running` | `make logs`; check `orchestrator-worker`. Temporal UI shows the workflow history. |
| `make verify` (f) fails | The worker kill test needs Docker CLI access from the host shell. |

## Verified toolchain (2026-11-07)
Docker 29.9.2, Docker Compose v5.6.1, make 4.4.1, uv 0.11, Python 3.12.13, Node 20.17 (portal image
uses Node 22.12), pnpm 9.15.0.
