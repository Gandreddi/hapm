# Low-level design: ArchAgent and NFR Agent

- Status: describes the code on branch `Appala/ArchNFRAgent`
- Date: 2026-12-15
- Read [HLD.md](HLD.md) first. Code is in [libs/archnfr](../libs/archnfr/src/hapm_archnfr) unless a path says otherwise.

## 1. Modules

| Module | Main functions and classes | Responsibility |
|---|---|---|
| [cli.py](../libs/archnfr/src/hapm_archnfr/cli.py) | `doctor`, `extract`, `nfr`, `arch`, `run` | Command line |
| [agent_steps.py](../libs/archnfr/src/hapm_archnfr/agent_steps.py) | `document`, `analyse`, `approve_drafts`, `create_issues` | Steps of the two HAPM agents |
| [pipeline.py](../libs/archnfr/src/hapm_archnfr/pipeline.py) | `build_world`, `run_nfr`, `run_arch`, `run_eval` | Order of work, shared by both |
| [model.py](../libs/archnfr/src/hapm_archnfr/model.py) | `Fact`, `Finding`, `Settings` | Data types and settings |
| [sources.py](../libs/archnfr/src/hapm_archnfr/sources.py) | `read_repos_file`, `read_source` | Repository list, files at one commit |
| [code.py](../libs/archnfr/src/hapm_archnfr/code.py) | `RepoCode` | Syntax trees, functions, calls inside a repository |
| [clients.py](../libs/archnfr/src/hapm_archnfr/clients.py) | `http_clients` | Effective timeout and policies of each .NET HTTP client |
| [extract.py](../libs/archnfr/src/hapm_archnfr/extract.py) | `extract`, `extract_cached` | Facts |
| [graph.py](../libs/archnfr/src/hapm_archnfr/graph.py) | `SystemGraph`, `draft_catalog` | Links between repositories, request paths |
| [elk.py](../libs/archnfr/src/hapm_archnfr/elk.py) | `ElkClient`, `load_runtime` | Read-only runtime numbers |
| [rules.py](../libs/archnfr/src/hapm_archnfr/rules.py), [detectors.py](../libs/archnfr/src/hapm_archnfr/detectors.py) | `load_rules`, `run_rules` | Detection |
| [roslyn.py](../libs/archnfr/src/hapm_archnfr/roslyn.py) | `confirm` | Calls the analyzer in [deploy/archnfr/roslyn](../deploy/archnfr/roslyn/Program.cs) |
| [ranking.py](../libs/archnfr/src/hapm_archnfr/ranking.py) | `ears`, `rank` | Requirement text and risk |
| [review.py](../libs/archnfr/src/hapm_archnfr/review.py) | `review`, `parse_verdict` | Optional model review |
| [reports.py](../libs/archnfr/src/hapm_archnfr/reports.py) | `repo_report`, `summary` | Markdown reports |
| [triage.py](../libs/archnfr/src/hapm_archnfr/triage.py) | `write_triage`, `decide`, `write_matrix`, `stage_gate`, `poc_eval` | People's decisions and measurements |
| [drafts.py](../libs/archnfr/src/hapm_archnfr/drafts.py) | `write_drafts`, `decide_draft`, `write_specs` | Draft tickets and spec files |
| [arch.py](../libs/archnfr/src/hapm_archnfr/arch.py) | `ArchAgent`, `Doc` | HLD, LLD and system HLD |
| [validate.py](../libs/archnfr/src/hapm_archnfr/validate.py) | `validate` | Checks finished documents |
| [runlog.py](../libs/archnfr/src/hapm_archnfr/runlog.py) | `RunLog` | Audit log of one run |

## 2. Data types

```mermaid
classDiagram
  class World {
    settings
    sources
    codes
    facts
    paths
    runtime
    failures
  }
  class Fact {
    repo, sha
    from, edge, to
    file, line
    extractor, confidence
    attrs
  }
  class Finding {
    id
    rule, nfr, severity
    file, line, symbol
    evidence, requirement
    paths, criticality
    runtime, risk
    confirmed_by, review
  }
  class SystemGraph {
    links
    external
    unresolved
    paths()
  }
  class RequestPath {
    entry
    hops
    ends
    criticality
  }
  World "1" o-- "many" Fact
  World "1" o-- "1" SystemGraph
  SystemGraph "1" --> "many" RequestPath
  Finding "many" ..> "many" RequestPath : lies on
```

**Finding ID.** The rule ID plus 8 characters of a SHA-256 hash over repository, rule, file, symbol and code text. The
line number is left out, so moving code does not lose a triage decision. Changing the flagged line creates a new ID.

### Fact edges

| Extractor | Edges |
|---|---|
| inventory | `targets`, `depends_on`, `project_sdk`, `has_project`, `solution_contains`, `entry_point`, `runs_on`, `listens_on`, `ui_framework`, `resilience_library`, `uses_database`, `uses_messaging`, `uses_ray`, `logs_with`, `traces_with`, `authenticates_with` |
| api | `exposes`, `health_check` |
| integration | `calls`, `calls_http`, `http_client`, `publishes`, `consumes` |
| data | `connects_to`, `maps_to`, `has_column`, `reads`, `writes` |
| resilience | `config_setting` |
| observability | `health_check`, `requires_auth`, `authenticates_with` |
| infrastructure | `deploys`, `autoscales`, `runs_container`, `provisions` |
| ownership | `owned_by`, `likely_owner` |
| ray | `ray_task`, `ray_actor`, `ray_serve` |
| existing documents | `has_document` (confidence 0.3, never used as evidence) |

The table lists the edges found in the dummy repositories, plus `likely_owner` and `has_document`.

## 3. Building the world

`build_world` in [pipeline.py](../libs/archnfr/src/hapm_archnfr/pipeline.py) runs before every command that analyses code.

```mermaid
flowchart TD
  a["Read the repository list"] --> b["For each repository: read files at HEAD"]
  b --> c["Remove secrets, drop excluded and large files"]
  c --> d{"Same commit and extractor version?"}
  d -->|"yes"| e["Load facts.jsonl"]
  d -->|"no"| f["Run extractors, save facts.jsonl"]
  e --> g["Load runtime numbers"]
  f --> g
  g --> h["Service catalog: confirmed entries, then drafts"]
  h --> i["Link repositories, find request paths"]
```

- **Reading.** A Git repository is read with `git archive`, so uncommitted edits are ignored. URLs are cloned bare with a
  depth of 200 commits. A plain folder without Git gets an ID made from its content.
- **Limits.** Files over 400,000 bytes and generated folders such as `bin`, `obj`, `dist` and `node_modules` are skipped.
- **Failure.** An error in one repository is stored in `failures` and the run continues. If no repository can be read,
  the run stops.

## 4. Linking and request paths

| Fact | Linked when | Otherwise |
|---|---|---|
| `calls_http` | The host is in the catalog, and method and route match an endpoint in that repository | Unknown host: external. No host or no matching route: unresolved, and a question for the owner |
| `publishes` | Another function consumes the same topic | No link |
| `calls` | Always, inside one repository | |

A request path starts at each API operation except health routes, and at each consumer whose topic nobody in scope publishes.
It follows links breadth first and visits each function once, so cycles end.

| Criticality | Rule |
|---|---|
| critical | The entry is listed in `critical_journeys` |
| high-traffic | The entry is in the busiest fifth of routes in ELK |
| on_path | Any other path |
| off_path | The finding lies on no path |

## 5. NFR analysis

```mermaid
sequenceDiagram
  participant P as run_nfr
  participant T as triage
  participant R as rules
  participant X as Roslyn
  participant K as ranking
  participant M as review
  participant D as drafts
  P->>T: stage_gate
  alt gate closed and no override
    T-->>P: GateClosed
  else open
    P->>R: run_rules per repository
    opt roslyn is on
      P->>X: confirm
    end
    P->>K: rank
    opt llm is gateway
      P->>M: review the highest risks
    end
    P->>T: write triage list and matrix
    P->>D: write_drafts
  end
```

### Rules

A rule is a YAML file in [config/archnfr/rules](../config/archnfr/rules). It holds a tree-sitter query with a `@hit`
capture, or the name of a detector in `detectors.py`. Loading fails on an unknown field, a bad query or a duplicate ID.
Test files are ignored.

| Optional field | Meaning |
|---|---|
| `require`, `unless` | Pattern that must, or must not, match the hit |
| `require_scope`, `unless_scope` | The same for the surrounding function |
| `unless_repo` | Skip the rule when the pattern appears anywhere in the repository |

| Stability | Consistency | Scalability |
|---|---|---|
| STAB-ANY-001 no health check | CONS-ANY-002 write and publish without outbox | SCAL-ANY-002 remote call in a loop |
| STAB-CFG-001 no readiness probe | CONS-ANY-003 consumer without duplicate protection | SCAL-CFG-001 no autoscaling |
| STAB-MQ-001 no prefetch limit or dead-letter queue | CONS-ANY-004 POST without idempotency key | SCAL-NET-001 unbounded query |
| STAB-NET-001 no timeout | CONS-ANY-006 no compensation | SCAL-NET-002 state in process memory |
| STAB-NET-002 no resilience policy | CONS-NET-001 several saves without transaction | SCAL-PY-001 unbounded query |
| STAB-NET-003 retry without backoff | CONS-NET-005 no optimistic concurrency | SCAL-PY-003 no pool settings |
| STAB-NET-004 stacked retries | CONS-PY-005 read-modify-write without lock | SCAL-PY-004 dictionary as cache |
| STAB-NET-005 no circuit breaker | | |
| STAB-NET-006 swallowed exception | | |
| STAB-PY-001 no timeout | | |
| STAB-PY-002 no retries | | |
| STAB-PY-003 swallowed exception | | |
| STAB-PY-004 unbounded queue | | |
| STAB-PY-005 `ray.get` without timeout | | |
| STAB-TS-001 browser call without timeout | | |
| STAB-TS-002 empty catch block | | |

### Risk

`risk = severity × path criticality × runtime signal`, with weights from [ranking.yaml](../config/archnfr/ranking.yaml).

| Signal | Condition | Weight |
|---|---|---|
| failing | 5% errors, or 20 timeouts per 10,000 requests, or p95 above a limit the owner agreed | 2 |
| elevated | 1% errors, or 1 timeout per 10,000 requests | 1.5 |
| healthy | Seen in ELK, below those values | 1.2 |
| static only | Not seen in ELK | 1 |

Example from the dummy run: STAB-NET-001 in `order-service` is high (3), critical (3) and failing (2), so its risk is 18.

### Roslyn

It checks STAB-NET-001 and STAB-NET-006 again. `confirmed_by` becomes `tree-sitter, roslyn`, or
`tree-sitter, roslyn disagrees`. If Roslyn fails or cannot resolve a type, the finding stays as it was.

### Model review

- At most `max_reviews` findings per run, highest risk first, one per prompt.
- A prompt holds the rule, 15 lines before and 25 lines after the hit, and up to 12 graph links.
- The answer must be valid against the schema and cite at least one supplied line, and only supplied lines. Otherwise the
  finding is marked "not reviewed".
- A rejected finding gets no draft but stays in the triage list.

## 6. Documents

| Document | Sections |
|---|---|
| HLD | Purpose, Context, Deployment, Data stores, Security, Observability, NFR posture and risks, Ownership, Questions |
| LLD | Components, Key functions, API operations, Data model, Key sequences, Configuration and resilience settings, Error handling |
| System HLD | Repositories, Context, Calls between repositories, Request paths, Gaps, Questions |

`Doc.say` refuses a statement without a fact, and table rows and diagram edges carry the source of their fact. The validator
then checks the finished file without trusting the writer:

1. Each `[repo/path#Lnn]` exists at the commit and is the source of a fact or finding.
2. Each diagram edge matches a fact at the line cited above it, and each node has a verified edge.
3. Coverage is cited statements divided by all statements. Owner questions are counted separately.
4. No secret or e-mail address is present.
5. Each diagram renders with `mmdc`, or is reported as not checked.

## 7. Drafts, approval and tickets

```mermaid
stateDiagram-v2
  [*] --> draft: rule hits in one repository
  draft --> approved: archnfr drafts approve
  draft --> rejected: archnfr drafts reject
  approved --> rejected: archnfr drafts reject
  rejected --> approved: archnfr drafts approve
  draft --> created: kept at the agent gate
  approved --> created: kept at the agent gate
  created --> [*]
```

- A draft covers one rule in one repository. Its ID is `<rule>-<repository>`, so a later run does not duplicate it.
- A new run replaces undecided drafts and never changes decided ones.
- Findings rejected in triage or by the model are left out.

### Agent steps

| Agent | Step | Type | What it does |
|---|---|---|---|
| arch | `document` | plugin | Writes and validates documents. The step fails on any validation error |
| nfr | `analyse` | plugin | `mode: analyse` runs one NFR. `mode: tickets` loads drafts approved on the command line |
| nfr | `approve_drafts` | gate | Shows the drafts. The approver can shorten `draft_ids` to keep some |
| nfr | `create_issues` | plugin | Calls `jira_create_issue` for the kept drafts |

The idempotency key is `archnfr:<draft id>`, so repeating a run returns the same issue. In eval mode the steps write
under `workspace/eval/<run id>` and never touch real drafts.

### Spec files

`archnfr specs <draft>` needs an approved or created draft. It writes `requirements.md`, `design.md` and `tasks.md`, and
records the repository in `specs/active.json`. A second repository is refused until
`archnfr specs <repository> --finish` ends the first.

## 8. Workspace files

| Path under `workspace/` | Content |
|---|---|
| `facts/<repo>/facts.jsonl`, `meta.json` | Facts, and the cache key |
| `facts/<repo>/nfr_findings.jsonl` | Findings of the last runs |
| `facts/_system/graph.json` | Links, external and unresolved calls |
| `service_catalog.draft.yaml` | Hosts and owners to confirm |
| `docs/<repo>/HLD.md`, `LLD.md`, `docs/_system/HLD.md` | Generated documents |
| `docs/validation.md`, `validation.json` | Validator result |
| `reports/nfr/<nfr>/summary.md`, `<repo>.md` | NFR reports |
| `reports/poc_eval.md` | Precision, recall, ratings, cost and time |
| `triage/<nfr>.csv` | Findings with `accept` or `reject`, reason, reviewer |
| `triage/incidents.csv`, `baseline_hours.csv`, `doc_ratings.csv` | Filled in by people |
| `traceability/nfr_matrix.csv` | NFR, requirement, code, status: open, accepted, rejected or fixed |
| `tickets/drafts/<draft>.json` | Draft tickets |
| `specs/<draft>/` | Spec files |
| `runs/<run id>.jsonl` | Audit log |
| `clones/` | Bare clones of repositories given as URLs |

## 9. Configuration

Settings are read from `config/archnfr.yaml`, then
[config/archnfr.example.yaml](../config/archnfr.example.yaml). Unknown fields are an error.

| Setting | Default | Meaning |
|---|---|---|
| `workspace` | `workspace` | Output folder. `HAPM_ARCHNFR_WORKSPACE` overrides it |
| `repos_file` | `config/repos.txt` | Repository list |
| `service_catalog` | `config/service_catalog.yaml` | Confirmed hosts and owners |
| `enabled_nfrs` | `[stability]` | Stages allowed to run |
| `llm` | `off` | `gateway` turns on model review and purpose text |
| `review_alias`, `summary_alias` | `smart`, `fast` | Gateway aliases |
| `max_reviews`, `max_drafts` | 30, 20 | Limits per run |
| `roslyn` | `off` | `dotnet` or `sandbox` |
| `critical_journeys` | none | For example `order-service POST /api/orders` |
| `jira_project` | none | Needed before the agent can create issues |
| `elk.backend` | `off` | `fixture` or `elasticsearch` |
| `elk.lookback_days` | 14 | 1 to 90 |
| `gates` | 70%, 4 of 5, 80%, 10 | Precision, owner rating, coverage, smallest number of reviews |

ELK addresses and keys must be references such as `env:ELK_API_KEY`. A plain value is refused.

## 10. Errors

| Situation | Behaviour |
|---|---|
| One repository cannot be read | Recorded; the others continue |
| ELK is on but fails | The run stops. The message holds a status code, never the key |
| Model call fails, or its answer is invalid | The finding stays, marked "not reviewed" |
| Roslyn fails | Logged; the finding stays |
| Triage file holds another word than `accept` or `reject` | The run stops and names the row |
| Stage gate is closed | `GateClosed` with the reason. The agent reports it and creates nothing |
| `data_approval` is empty and the provider is real | The run stops before any code is sent |

**Usage in the audit log.** Each answered model call is logged with its model, tokens and cost, as reported by the gateway,
even when the answer is then discarded. The last line of a run holds the totals. The cost comes from `prices` in the gateway
configuration, so with Copilot it is not the billed amount.

## 11. Tests

| What | Where |
|---|---|
| Agents, rules, gates, validator, drafts, eval suites | [tests/unit/archnfr](../tests/unit/archnfr/test_archnfr.py) |
| Planted defects and their expected findings | [truth.yaml](../tests/fixtures/archnfr/truth.yaml) |
| Copilot provider, secret redaction | [tests/unit/gateway](../tests/unit/gateway) |
| Roslyn, rendered diagrams, both agents in the full stack, secret scan | [archnfr.yml](../.github/workflows/archnfr.yml) |

To add a rule, follow "Change a rule" in [runbook.md](runbook.md).
