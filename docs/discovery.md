# ArchAgent + NFR Agent: discovery (Step 1)

- Date: 2026-12-15
- Branch: `Appala/ArchNFRAgent`, cut from `phase2-sentinel` at `e92277a`
- Status: answered on 2026-12-15, see section 9. The design is in [design.md](design.md).

This document records what was checked before any agent code was written. "Checked" means a command was
run or the code was read on the development laptop; anything else is marked "not checked".

## 1. Summary

- **HAPM is a good base.** The orchestrator, gates, checkpointer, gateway, audit log, connectors and the
  Sentinel cross-repository graph can all be reused. Both agents fit the existing "YAML plus plugin steps" model.
- **.NET is the main gap.** Sentinel extracts no facts from C#, and drops `.csproj`, `.sln`, `Dockerfile`,
  `.proto`, `.tf`, `.bicep` and `CODEOWNERS` before any extractor sees them.
- **Secrets must be fixed before any real repository is read.** Connection strings pass the current filters,
  and the gateway sends prompts to the model unredacted (section 3).
- **This GitHub repository is public.** Output about company repositories must not be pushed here (question 3).
- **The prompt assumes things this repository does not have:** a Phase 3, and a developer agent whose gates
  are `requirements.md`, `design.md` and `tasks.md` (section 4).
- **The POC itself cannot run on this laptop.** There is no repository list, ELK access or model key here.

## 2. Access and tools

### Access

| Item | Result |
|---|---|
| 10 POC repositories | **Missing.** No `repos.txt`; only five small fixture repositories (Python and TypeScript, no C#) |
| ELK | **Missing.** No endpoint, key variable or index pattern; HAPM has no ELK connector |
| LLM | **Missing.** The Azure OpenAI and Anthropic entries in `.env` are empty; only the Fake provider works |
| Jira | Mock only. A real REST client exists but is unverified (known issue 8) |
| GitHub | Mock by default. A REST client exists but is unverified against real repositories |
| Azure DevOps | **Not supported.** `RepoConfig.backend` accepts only `mock` and `github` |

### Tools

| Tool | Result | Needed for |
|---|---|---|
| graphify | Not on the host; HAPM runs pinned 0.9.115 in a container. Docker was stopped, so its C# output is **not checked** | Code graph |
| tree-sitter | Not installed. Python, C# and TypeScript grammars resolve for this environment (dry run) | Detection rules |
| .NET SDK / Roslyn | **No SDK**, only runtimes 5.0 and 6.0 | Deeper C# semantics |
| mmdc | Not installed | Mermaid validation |
| gitleaks | Not installed | Secret scan of outputs |
| syft | Not installed | SBOM |
| Docker, Node 20, pnpm, uv, ripgrep | Installed (Docker Desktop not running) | Stack and sandbox |

graphify command: the prompt asks for `graphify extract . --code-only`. ADR-0021 pins
`graphify update . --force` with `GRAPHIFY_BACKEND=none`. Proposal: keep the pinned command unless you object.

## 3. Findings that affect the design

### 3.1 Secrets can reach facts, reports and the model (fix first)

Fake values were run through the two existing filters:

| Sample | Snapshot drops the file | Gateway redactor changes the text |
|---|---|---|
| SQL connection string with `Password=` | No | No |
| Service Bus `SharedAccessKey=` | No | No |
| `postgresql://user:password@host` | No | No |
| JSON `"Password": "..."` | No | No |

In addition, `services/gateway/src/hapm_gateway/main.py` passes the original messages to the provider and
applies `redact()` only to the copy it stores. `appsettings*.json` is a main source of facts here, so the
"redact before any LLM call" guardrail is not met today.

Proposal: redact values (keeping key names and line numbers) when the snapshot is built, and redact again in
the gateway **before** the provider call. This also affects the developer and Sentinel agents.

### 3.2 .NET support is close to zero

A synthetic ASP.NET repository was built in memory and passed through the real snapshot and fact code:

- Kept: `OrderController.cs`, `appsettings.json`, `openapi.yaml`.
- Dropped as "not text": `Api.csproj`, `App.sln`, `web.config`, `Dockerfile`, `pay.proto`, `main.tf`,
  `main.bicep`, `_h.tpl`, `CODEOWNERS`.
- Facts extracted: **none**, although the controller had one endpoint and one outbound HTTP call.

`repo_facts()` handles Python, TypeScript/JavaScript, SQL and four manifest types. There is no C# SCIP
indexer. The developer agent's analysers are Python only.

### 3.3 Large repositories may be read incompletely

`RestGithub.list_tree` does not check GitHub's `truncated` flag, so a very large repository could lose files
silently. Files are also fetched one request at a time. At 160+ repositories this needs a tarball or clone.

## 4. Fit with the existing framework

### Reuse

| Need | Existing part |
|---|---|
| Agent definition, graph, checkpoints, gates | `agents/*.yaml`, `hapm_orchestrator`, LangGraph inside Temporal (ADR-0006, ADR-0018) |
| Read-only source at a pinned SHA | GitHub connector, `hapm_sentinel.sources`, `hapm_codeintel.snapshot` |
| Cross-repository graph | `hapm_sentinel` linkers, store and ontology |
| Model calls, budgets, cost records | Gateway (`smart` and `fast` aliases) |
| Tool and model audit by run ID | `audit_log`, `llm_usage` |
| Draft approval, then Jira creation | Gate steps and the Jira connector |

### Build new

- C#, config, infrastructure, ownership and observability extractors, and the `facts.jsonl` writer
- Versioned rule engine (`rules/<nfr>/*.yaml` with tree-sitter queries) and the NFR catalog
- Critical paths, risk ranking, traceability matrix, reports and triage CLI
- HLD/LLD generator and its validator
- Read-only ELK connector
- .NET fixture repositories; none exist today

### Where the prompt and the code disagree

| The prompt says | The repository has |
|---|---|
| Phases 0 to 3 exist | Phases 0, 1 and 2. No Phase 3 code or documents on this branch |
| Developer agent gates: `requirements.md`, `design.md`, `tasks.md` | Gates: tickets, plan, pull request. No spec files |
| Approved tickets go straight to the developer agent | `jira_intake` links a ticket to code only if its own Python analysers found the same place. A C# NFR ticket would end as a request for clarification |
| `docs/<repo>/HLD.md` beside the code | `docs/` already holds HAPM's own documents, and real HLDs would be committed to this **public** repository |

## 5. Open questions

### Needed before design (Step 2)

1. **Spec gates.** Is there a Phase 3 or spec-driven developer agent in another branch or repository? If not,
   should this work add a spec intake, or stop at draft tickets for the POC? *Suggested: stop at draft tickets.*
2. **Source control.** GitHub Enterprise or Azure DevOps? *Azure DevOps needs a new connector.*
3. **Output location.** May HLDs, findings and tickets for company repositories be committed here?
   On 2026-12-15 `github.com/Gandreddi/hapm` answered an anonymous API request, so it is public.
   *Suggested: no. Write to a git-ignored `workspace/` folder and publish to an approved place.*
4. **Secrets fix.** May the shared snapshot filter and gateway be changed as in 3.1? *Suggested: yes, first.*
5. **C# depth.** Is tree-sitter enough for stability rules, or is Roslyn required?
   *Suggested: tree-sitter for Stage A; add Roslyn only for rules that miss the precision gate.*

### Needed before running on real repositories (Steps 3 to 7)

6. The candidate repositories: URL or path, language, on-prem or cloud, and which ones call each other.
7. ELK endpoint, **name** of the read-only key variable, index patterns, and the field names for service,
   trace ID, status and duration.
8. The approved model endpoint and deployment names. The existing approval covers code from the five earlier
   pilot repositories: does it extend to these 10, and to log extracts?
9. Jira project key, and the critical user journeys.
10. Known past incidents for the recall check, and two repositories for the manual-review baseline.
11. Path to existing HLD/LLD exports and the VM inventory or CMDB, if any.

### Values to confirm

These appear in the prompt as `<<...>>`. They will be used as written unless changed:

| Setting | Value |
|---|---|
| ELK look-back | 14 days |
| Draft tickets per run | 20 |
| Precision gate | 70% |
| HLD/LLD owner rating gate | 4 of 5 |
| Evidence coverage gate | 80% |
| Stage D size | 40 repositories |
| Cost per repository | **No value given** |

Thresholds inside EARS requirements stay `OWNER-TBD`, as the prompt requires.

## 6. Risks

- **Precision on C# without semantic analysis.** A timeout or Polly policy is often set in a different file
  from the call. Rules must resolve named and typed clients or they will over-report.
- **Base URLs resolved at deployment.** Cross-repository links will be missing where URLs come from a pipeline
  or key vault. `service_catalog.yaml` has to fill these gaps.
- **Uncorrelated logs.** Without trace IDs in ELK, sequence diagrams and runtime ranking stay "static only".
- **Parallel work.** `feat/developer-uses-graph` has uncommitted changes to the developer agent and Sentinel
  connector on this laptop. It was left untouched; expect a merge later.

## 7. How to verify

```bash
git log --oneline -1 e92277a
uv run python -c "from hapm_codeintel.snapshot import looks_secret; print(looks_secret('Server=db;User Id=sa;Password=FakeProbe123;'))"
uv run python -c "from hapm_codeintel.snapshot import Snapshot; print(Snapshot.build('p','x',{'A.csproj':'x','Dockerfile':'x'},[],1000).skipped)"
grep -n "redact(\|router.call" services/gateway/src/hapm_gateway/main.py
grep -n "Literal\[\"mock\"" libs/config/src/hapm_config/models.py
```

The second command prints `False` (not detected); the third lists both files as "not text".

## 8. Next step

After questions 1 to 5 are answered: `docs/design.md` (Step 2), then stop again for approval. Extractors and
rules (Step 4) can be built and tested on fixtures without office access; Steps 5 to 7 need it.

## 9. Answers from the owner (2026-12-15)

| Question | Answer |
|---|---|
| Spec gates | No separate Phase 3; build on `phase2-sentinel`. Spec files are written at the end for approved drafts |
| Source control | GitHub. Models through GitHub Copilot |
| Output location | A git-ignored local folder, never this repository |
| Secrets fix | Yes, first (ADR-0024) |
| C# depth | Both tree-sitter and Roslyn (ADR-0026). .NET support is required |
| Repositories | Dummy names for now. The mix: Angular, React, .NET Core, legacy .NET, Python, RabbitMQ, Ray |

Questions 7 to 11 are still open and are needed before a run on real repositories.
