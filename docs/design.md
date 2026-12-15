# Design: ArchAgent and NFR Agent

Status: **built on ten dummy repositories, waiting for your review.** The prompt asked for a stop after this
document. You then asked for a working agent on dummy repositories, so the design and the code were made
together. Anything you change here will be changed in the code.

Related: [discovery](discovery.md), [runbook](runbook.md), ADR-0024 (redaction), ADR-0025 (Copilot),
ADR-0026 (extraction engines).

## 1. Flow

```mermaid
flowchart LR
  R["Repositories, read at one commit"] --> X["Extractors"]
  X --> F["facts/<repo>/facts.jsonl"]
  F --> G["System graph and service catalog"]
  L["ELK, read-only"] --> N
  G --> A["ArchAgent"] --> V["Validator"] --> D["HLD and LLD"]
  G --> N["NFR Agent: rules, ranking, review"]
  N --> P["Reports, matrix, triage list"]
  N --> T["Draft tickets"] --> H{"A person approves"} --> J["Jira issue"]
  H --> S["requirements.md, design.md, tasks.md"] --> E["Developer agent, gates 1 to 3"]
```

Extraction, linking, detection, ranking and documents use no model. The whole run works with `llm: "off"`.

## 2. Where things are

| Part | Location |
|---|---|
| Code | `libs/archnfr`, with C# facts in `libs/sentinel` and the C# parser in `libs/codeintel` |
| Settings, repository list | `config/archnfr.yaml`, `config/repos.txt` (both git-ignored; `.example` files are committed) |
| NFR catalog, weights, rules | `config/archnfr/nfr_catalog.yaml`, `ranking.yaml`, `rules/<nfr>/<rule>.yaml` |
| Agents and eval suites | `agents/arch.yaml`, `agents/nfr.yaml`, `agents/evals/` |
| Output | `workspace/`, git-ignored because it holds company information |

## 3. Facts

```json
{"repo": "order-service", "sha": "353be18c…", "from": "PaymentClient.Pay", "edge": "calls_http",
 "to": "payment-service:POST /api/pay", "source": "src/OrderService/Clients/PaymentClient.cs#L11",
 "extractor": "integration", "confidence": 1.0, "attrs": {"method": "POST"}, "extracted_at": "…"}
```

- Files come from `git archive <sha>`, so uncommitted edits are ignored and line numbers are exact.
- Secrets are redacted as files are read, before any extractor, report or model sees them.
- The cache key is the commit plus the extractor version.
- `confidence` is 0.5 for a call whose address is unknown and 0.3 for an existing document. Existing documents are
  listed for the owner and never used as evidence.

| Extractor | Reads |
|---|---|
| inventory | `.csproj`, `packages.config`, `.sln`, `pyproject.toml`, `requirements*.txt`, `package.json`, Dockerfile, entry points |
| api | ASP.NET Core controllers and minimal APIs, Web API 2, FastAPI and Flask, `.proto`, OpenAPI, `.svc` and `.asmx` |
| integration | HttpClient with base URLs from configuration, WebRequest, requests, httpx, fetch, axios, Angular HttpClient, RabbitMQ.Client, MassTransit, pika; calls inside the repository |
| data | EF Core, SQLAlchemy, SQL in strings, connection names (never values) |
| resilience | Effective timeouts, policies and breakers per client; timeout and retry settings in configuration |
| observability, ownership, ray | Logging, tracing, health checks, authentication; CODEOWNERS, then committers; Ray tasks, actors and Serve |
| infrastructure | Kubernetes, Helm, HPA, docker-compose, Terraform, Bicep, pipelines |
| runtime | Elasticsearch aggregations: requests, errors, timeouts, p95, service calls, traffic per route |

**Linking.** A call joins another repository only when its host is in the service catalog **and** the route matches an
endpoint found in that repository. Otherwise it stays external or unresolved, and an unresolved call becomes a
question for the owner. The catalog is drafted to `workspace/service_catalog.draft.yaml`. After you check it, copy it
to `config/service_catalog.yaml` and set `confirmed: true`.

## 4. Rules

```yaml
id: STAB-PY-005
version: 1
nfr: stability
requirement: NFR-STAB-01
languages: [python]
title: ray.get without a timeout
severity: high
engine: tree-sitter            # or detector: a named function for checks that need more than one node
query: ((call function: (_) @fn) @hit (#eq? @fn "ray.get"))
unless: timeout\s*=
rationale: …
tactic: …
false_positives: …
```

There are 30 rules: 16 for stability, 7 for consistency, 7 for scalability. Roslyn gives a second opinion on two
stability rules (missing timeout, swallowed exception). It marks a finding as confirmed or disputed and never removes one.

## 5. Ranking

`risk = severity × path_criticality × runtime_signal`, with weights in `ranking.yaml`.

| Factor | Values |
|---|---|
| Severity | high 3, medium 2, low 1 |
| Request path | critical 3, high traffic 2.5, on a path 1.5, off every path 1 |
| Runtime signal | failing 2, elevated 1.5, healthy 1.2, static only 1 |

A path starts at an API operation, or at a message nobody in scope publishes, and follows the graph across
repositories. It is *critical* only when you list it in `critical_journeys`. The weights only order the list. They are
not service targets.

## 6. What the model may do

Two optional uses, both through the HAPM gateway: review one rule hit, and draft the purpose section of an HLD.

| Limit | How it is enforced |
|---|---|
| It cannot add findings | The answer schema has no field for one; an answer with extra fields is discarded |
| It must cite evidence | A reference outside the supplied lines discards the answer or the sentence |
| It cannot set numbers | Limits come only from `agreed` entries in the catalog |
| It gets no secrets | Redacted when read, again in the prompt, and again in the gateway |
| It needs permission | The run stops if `data_approval` is empty and the alias uses a real provider |

A finding the model rejects is not drafted, but stays in the triage list so a person can overrule it.

## 7. Tickets and the Developer agent

Draft states: `draft` → `approved` or `rejected` → `created`. One draft covers one rule in one repository, with at
most 20 drafts per run. The draft holds the title, EARS requirement, evidence with commit, tactic, risk and its basis,
owner and acceptance criteria.

1. The NFR Agent writes drafts. No analysis code can reach Jira.
2. The `nfr` agent shows the drafts at its approval gate. Only the drafts kept there become issues, and repeating a
   run returns the same issue instead of a duplicate.
3. `archnfr specs <draft>` writes `requirements.md`, `design.md` and `tasks.md` for an approved draft. It refuses a
   second repository until the first is finished.
4. The Developer agent picks up the issue through its Jira intake and runs its own gates: plan, then pull request.

**Not built:** the Developer agent does not read the three spec files automatically. Its repair code handles Python
only, so fixes to .NET repositories need a later change to that agent.

```mermaid
flowchart LR
  subgraph nfr
    a["analyse"] --> b{"approve_drafts"} --> c["create_issues"]
  end
  subgraph arch
    d["document"]
  end
```

Both run as LangGraph steps inside the existing Temporal workflow. `nfr` only suggests until its eval suite passes.

## 8. Gates between stages

Consistency starts when stability reaches 70% precision on at least 10 reviewed findings, and scalability waits for
consistency in the same way. `--override "reason"` runs a stage early and prints the reason on its report. Owner
ratings and evidence coverage appear in `reports/poc_eval.md`; they do not block a stage automatically.

## 9. Validator

It re-reads the finished Markdown and does not trust the writer:

- each `[repo/path#Lnn]` points to a real line at the commit and to a fact or finding there;
- each diagram edge carries a hidden citation and matches the fact at that place;
- no secret or e-mail address is present;
- each diagram renders with `mmdc`, or is reported as not checked when `mmdc` is missing.

Coverage is cited statements divided by all statements. The writer refuses to print a statement without a fact, so
100% is expected. It shows that statements are traceable, not that the document is complete or useful. Only the owner
rating measures that.

## 10. Growing to 160 repositories

Extraction is per repository and cached by commit, and one unreadable repository does not stop the others. Today the
run is sequential and holds all repositories in memory. Measure memory and time on the first ten real repositories
before stage D, then split by repository in Temporal as Sentinel does.

## 11. Differences from the prompt

| Prompt | Built | Reason |
|---|---|---|
| Graphify for the code graph | tree-sitter call graph; Graphify stays in Sentinel | Docker was not working here, so the Graphify image could not be tested |
| Syft for an SBOM | Package list from project files | Not needed by any rule |
| `rules/` and `facts/` at the top level | `config/archnfr/rules/` and `workspace/facts/` | Keeps editable input apart from private output |
| gRPC clients, Kafka, Service Bus, Alembic, alert rules | Not extracted | Not in the technology list you gave; add when a real repository needs them |
| Scalability rule for missing caching | Not built | Needs traffic data to be more than a guess |
