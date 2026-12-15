# High-level design: ArchAgent and NFR Agent

- Status: describes the code on branch `Appala/ArchNFRAgent`
- Date: 2026-12-15
- Scope: the two agents, and how they use HAPM Core. The Core itself is described in [architecture.md](architecture.md).
- Details: [LLD.md](LLD.md). Design choices and differences from the request: [design.md](design.md).

## 1. Purpose

| Agent | Question it answers | Result |
|---|---|---|
| ArchAgent | How is each service built, and how do the services work together? | An HLD and an LLD per repository, and one system HLD |
| NFR Agent | Where does the code put stability, consistency or scalability at risk? | Ranked findings, a traceability matrix and draft tickets |

Both work from the same facts, taken from source code at one commit. Statements point to a file and line.
What the code cannot show, such as business purpose or a response time target, becomes a question for the owner.

## 2. System context

```mermaid
flowchart LR
  eng["Engineer"] -->|"runs, triages, approves"| sys["ArchAgent and NFR Agent"]
  owner["Service owner"] -->|"confirms catalog, sets limits"| sys
  git[("Git repositories")] -->|"files at one commit, read-only"| sys
  elk[("Elasticsearch")] -->|"aggregated numbers, read-only"| sys
  sys -->|"optional: redacted code excerpts"| gw["HAPM LLM gateway"]
  gw --> model["Model provider"]
  sys -->|"approved drafts only"| jira["Jira"]
  sys -->|"facts, documents, reports, drafts"| ws[("Private workspace folder")]
```

| External system | Access | When it is missing |
|---|---|---|
| Git repositories | Read-only. URLs are cloned under the workspace | That repository is skipped and named in the result |
| Elasticsearch | Read-only, one `_search` request per run, over HTTPS | If off, findings are labelled "static only". If it is on and fails, the run stops |
| Model provider | Through the gateway only, off by default | Everything still works; no model review or purpose text |
| Jira | Creates issues only, after approval | Drafts stay in the workspace |

## 3. Components

```mermaid
flowchart TB
  subgraph entry["Ways to start"]
    cli["archnfr command"]
    agents["HAPM agents: arch, nfr"]
  end
  subgraph core["libs/archnfr"]
    src["Source reader"] --> ext["Extractors"] --> graph1["System graph"]
    graph1 --> nfr["NFR analysis"]
    graph1 --> arch["ArchAgent writer"]
    arch --> val["Validator"]
    nfr --> out["Reports, triage, drafts"]
  end
  subgraph shared["Shared HAPM libraries"]
    ci["codeintel: parser, snapshot, secret redaction"]
    sen["sentinel: endpoint, HTTP, topic and table facts"]
  end
  cli --> src
  agents --> src
  src --> ci
  ext --> sen
  nfr -.->|"optional"| ros["Roslyn analyzer"]
  nfr -.->|"optional"| gw["LLM gateway"]
  arch -.->|"optional"| gw
```

| Component | Responsibility |
|---|---|
| Source reader | Reads files at one commit and removes detected secrets before anything else sees them |
| Extractors | Turn code and configuration into facts, cached by commit |
| System graph | Joins repositories through HTTP routes and message topics, and finds request paths |
| NFR analysis | Runs 30 rules and ranks the findings |
| ArchAgent writer | Writes documents from facts. A statement without a source is refused |
| Validator | Re-reads the finished documents and checks every reference and diagram |
| Reports, triage, drafts | Hold the results and the decisions people make |
| Roslyn analyzer | Second opinion on two .NET rules |

## 4. Main flow

```mermaid
sequenceDiagram
  autonumber
  actor E as Engineer
  participant A as archnfr
  participant G as Git
  participant K as Elasticsearch
  participant W as Workspace
  participant N as nfr agent
  participant J as Jira
  E->>A: archnfr run
  A->>G: read each repository at HEAD
  A->>K: aggregated numbers (when on)
  A->>A: facts, graph, rules, ranking
  A->>W: reports, matrix, triage list, draft tickets
  A->>A: write and validate documents
  A->>W: HLD and LLD files
  E->>W: accept or reject findings
  E->>W: approve drafts
  E->>N: start with mode "tickets"
  N-->>E: gate: these drafts become issues
  E->>N: approve, edit or reject
  N->>J: create the approved issues
```

## 5. Where it runs

| Way | Use it for | Reads repositories from |
|---|---|---|
| `archnfr` on an engineer's machine | Real repositories, triage, documents | Local paths, or URLs with that person's Git access |
| `arch` and `nfr` agents in HAPM | Creating Jira issues behind the gate; dummy runs | What the worker container can see |

The agents run as steps inside the existing Temporal workflow, in the `orchestrator-worker` container. Compose mounts the
same `workspace/` folder there, so both ways share drafts and decisions. The containers have no Git sign-in, so analyse
private repositories on the host. No new service or database table was added.

## 6. Security and privacy

| Risk | Control |
|---|---|
| Company data in a public repository | All output goes to `workspace/`, which Git ignores |
| Secrets in code | Detected values are removed when a file is read, again in prompts, and again in the gateway |
| Code sent to a model without permission | The run stops when `data_approval` is empty and the alias uses a real provider |
| Instructions hidden in repository text | Prompts mark it as untrusted; the model has no tools; answers must match a fixed schema |
| Invented findings or sources | The model cannot add findings, and an answer citing other lines is discarded |
| Unwanted Jira issues | An approval gate, and the agent only suggests until its eval suite passes |
| Changes to repositories | No code path writes to a source repository |
| Formula injection in CSV files | Cells that start like a formula are escaped |

Secret detection uses patterns, so an unusual secret can be missed. It does not replace rotating secrets found in code.

## 7. Quality goals

| Goal | How it is met | Measured so far |
|---|---|---|
| Traceable | Each fact, finding and statement has a commit, file and line | 100% evidence coverage on dummy repositories |
| Repeatable | No model is needed; facts are cached by commit | Repeated dummy runs gave the same 24 findings |
| Accurate | People triage findings; a rule below 70% precision is marked "fix or drop" | Not measured on real code |
| Fault tolerant | One unreadable repository does not stop the others | Covered by design, not by a load test |
| Fast | Parsing only, no builds | About 1 second for the ten small dummy repositories, with cached facts |
| Auditable | Each run writes a log of reads, engines, gates and model calls | In use |

## 8. Stages

```mermaid
flowchart LR
  s1["Stability"] -->|"70% precision on 10+ reviewed findings"| s2["Consistency"]
  s2 -->|"same gate"| s3["Scalability"]
```

A stage must also be listed in `enabled_nfrs`. It can run early with a written reason, which its report then shows.

## 9. Limits today

- Only dummy repositories have been analysed. Real ELK, real Jira and live Copilot answers are untested.
- The run is sequential and keeps all repositories in memory. Measure this on the first ten real repositories before
  growing to 160.
- gRPC clients, Kafka, Azure Service Bus and database migrations are not read.
- The Developer agent repairs Python only and does not read the generated spec files.

The full list is in [known-issues.md](known-issues.md).

## 10. Decisions

| Decision | Record |
|---|---|
| Remove secrets before text reaches a model provider | [ADR-0024](adr/0024-redact-secrets-before-the-provider.md) |
| GitHub Copilot as a gateway provider, off until approved | [ADR-0025](adr/0025-copilot-sdk-provider.md) |
| tree-sitter first, Roslyn as a second opinion | [ADR-0026](adr/0026-archnfr-extraction-engines.md) |
