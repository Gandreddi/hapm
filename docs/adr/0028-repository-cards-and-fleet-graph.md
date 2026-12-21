# ADR-0028: One card per repository, and a graph that chooses what an epic reads

- Status: proposed
- Date: 2026-12-20

## Context
The ContextAgent read every repository in full for every epic. With 110 dummy repositories that did not finish in ten
minutes and would have needed about 9 GB. People and DevAgent also need a short description of each repository: its
requirements, architecture, API, data, security and scaling rules, and who depends on it.

## Decision
- `epic scan` reads each repository once per commit and keeps two files: a short card for people and agents, and an index
  of names, interfaces and rule hits for searching. Unchanged repositories are skipped.
- The repositories are joined into one graph from the indexes. Its types are Sentinel's ontology plus six types in
  `config/epic/ontology.yaml`. Sentinel's own graph and ontology version stay as they are.
- With more repositories than `fleet.max_repos`, an epic searches the indexes and reads only the best matches in full.
  Everything it leaves out is named in the open questions.
- Graphify and SCIP results come from Sentinel (its database or a JSON export). The epic agent does not run them itself.
- DevAgent gets no work in a repository where it cannot check the result (`fleet.require_harness`).

## Options considered
- Run Graphify inside `epic scan`: a second pipeline for the same output, next to the one Sentinel already has.
- Put the new node types into `config/ontology.yaml`: every Sentinel graph would have to be built again.
- Read everything, with more memory: cost grows with every repository and every epic.
- Let a model write the cards: shorter sentences, but statements without a line to check, and company text sent out.

## Consequences
- A repository whose names do not match any concept of the epic is not read. The vocabulary decides how good the
  shortlist is, so `epic replay` on real finished epics stays necessary.
- The cards are as old as the last scan. An old scan is reported as an open question.
- Cards hold company information. They stay in the git-ignored workspace.
