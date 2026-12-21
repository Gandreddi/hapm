"""All repositories together: how they depend on each other, what a change reaches, and which ones an epic concerns.

Works on the files of `epic scan` only, so 150 repositories cost seconds and no source code is read. Links come from
the same rules as the impact map (host in the service catalog and route, topic, package name). When Sentinel is
connected, its cross-repository links (graphify, SCIP) are added and keep their own confidence.
"""

import json
import time
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from hapm_archnfr.graph import Service, SystemGraph, draft_catalog, load_catalog
from hapm_archnfr.model import ROOT, Fact, write_text
from hapm_archnfr.sources import read_repos_file
from hapm_config import load_project
from hapm_config.loader import config_dir
from hapm_sentinel import ids
from hapm_sentinel.model import CONFIDENCE_RANK, Edge, Node
from hapm_sentinel.ontology import DEFAULT_PATH, Ontology

from hapm_epic import card as cards
from hapm_epic import harness
from hapm_epic.locate import Locator, load_context_ranking
from hapm_epic.model import Embed, EpicSettings, clean
from hapm_epic.scan import folder, read_json, version, write_compact
from hapm_epic.vocab import Vocabulary

MAX_DEPTH = 3
MIN_SHORTLIST = 0.3  # weaker name matches are not worth reading a repository for


class ScanNeeded(RuntimeError):
    """There are too many repositories to read in full and no usable scan."""


@dataclass(frozen=True)
class Link:
    """`repo` depends on `on`."""

    repo: str
    on: str
    kind: str  # http | topic | package | table | deploy | code
    via: str
    source: str  # "<repository>/<file>#Lnn"
    confidence: str = "EXTRACTED"
    found_by: str = "facts"


@dataclass(frozen=True)
class Name:
    symbol: str
    file: str
    line: int


@dataclass
class Names:
    """Function names of one repository: what the locator needs to search without source text."""

    functions: list[Name]
    by_symbol: dict[str, list[Name]] = field(default_factory=lambda: defaultdict(list))

    def __post_init__(self) -> None:
        for f in self.functions:
            self.by_symbol[f.symbol].append(f)


@dataclass
class Fleet:
    cards: dict[str, dict[str, Any]]
    names: dict[str, Names]
    facts: dict[str, list[Fact]]
    rules: dict[str, dict[str, int]]
    graph: SystemGraph
    links: list[Link]
    missing: dict[str, str]  # listed, but without a card: why
    old: dict[str, str]  # the card is kept from an earlier scan: why
    scanned_at: str = ""
    sentinel: dict[str, Any] = field(default_factory=dict)


def impact(links: Iterable[Link], repos: Iterable[str], depth: int = MAX_DEPTH) -> list[dict[str, Any]]:
    """Repositories that depend on these, nearest first, with the link that shows it.

    An ambiguous link (the same table name) counts for one step only; following guesses would reach everything.
    """
    users: dict[str, list[Link]] = defaultdict(list)
    for k in links:
        users[k.on].append(k)
    seen = set(repos)
    frontier, out = sorted(seen), []
    for level in range(1, depth + 1):
        found: dict[str, Link] = {}
        for repo in frontier:
            for k in sorted(users[repo], key=lambda k: (CONFIDENCE_RANK[k.confidence], k.repo)):
                if k.repo not in seen and (level == 1 or k.confidence != "AMBIGUOUS"):
                    found.setdefault(k.repo, k)
        for repo, k in sorted(found.items()):
            via = clean(f"{k.kind} {k.via} of {k.on}")
            out.append({"repo": repo, "depth": level, "via": via, "source": k.source, "confidence": k.confidence})
        seen |= set(found)
        frontier = [r for r, k in sorted(found.items()) if k.confidence != "AMBIGUOUS"]
    return out


# ---------------------------------------------------------------- loading and linking


def links_of(graph: SystemGraph) -> list[Link]:
    found: dict[tuple[str, str, str, str], Link] = {}

    def add(repo: str, on: str, kind: str, via: str, fact: Fact, confidence: str = "EXTRACTED") -> None:
        if repo != on:
            found.setdefault((repo, on, kind, via), Link(repo, on, kind, via, f"{fact.repo}/{fact.source}", confidence))

    for k in graph.links:
        if k.kind == "http":
            add(k.from_repo, k.to_repo, "http", k.label, k.fact)
    publishers = defaultdict(list)
    for f in graph.edges("publishes"):
        publishers[f.to].append(f)
    for f in graph.edges("consumes"):  # the reader depends on the repository that writes the message
        for p in publishers[f.to]:
            add(f.repo, p.repo, "topic", f.to.removeprefix("topic:"), f)
    packages = {f.to: f.repo for f in graph.edges("has_project")}
    for f in graph.edges("depends_on"):
        name = f.to.removeprefix("package:")
        if name in packages:
            add(f.repo, packages[name], "package", name, f)
    for edge in ("deploys", "runs_container"):  # an infrastructure repository that runs this one
        for f in graph.edges(edge):
            if (service := f.to.removeprefix("service:")) in graph.facts:
                add(f.repo, service, "deploy", service, f)
    owners = defaultdict(list)
    for f in graph.edges("maps_to"):
        owners[f.to].append(f)
    for edge in ("reads", "writes"):  # the same table name is a hint: it may be another database
        for f in graph.edges(edge):
            if f.repo not in {o.repo for o in owners[f.to]}:
                for o in owners[f.to]:
                    add(f.repo, o.repo, "table", f.to.removeprefix("table:"), f, "AMBIGUOUS")
    return sorted(found.values(), key=lambda k: (k.on, k.repo, k.kind, k.via))


def _catalog(settings: EpicSettings, facts: dict[str, list[Fact]]) -> list[Service]:
    services = draft_catalog(facts)
    path = settings.archnfr().path(settings.service_catalog)
    if path.exists():
        listed, _ = load_catalog(path)
        names = {s.repo for s in listed}
        services = [s for s in listed if s.repo in facts] + [s for s in services if s.repo not in names]
    return services


def sentinel_graph(settings: EpicSettings, repos: list[str]) -> tuple[dict[str, Node], list[Edge]]:
    """Sentinel's current graph, from its database or from a `sentinel export --format json` file."""
    where = settings.fleet.sentinel
    if where == "store":
        from hapm_core.db import make_engine
        from hapm_sentinel.cli import database_url
        from hapm_sentinel.store import SentinelStore

        return SentinelStore(make_engine(database_url())).current_graph(repos)
    path = Path(where) if Path(where).is_absolute() else ROOT / where
    data = json.loads(path.read_text(encoding="utf-8"))
    nodes = [Node(**n) for n in data["nodes"]]
    return {n.id: n for n in nodes}, [Edge(**e) for e in data["edges"]]


def add_sentinel(fleet: Fleet, nodes: dict[str, Node], edges: list[Edge]) -> None:
    """Graphify and SCIP results: cross-repository links, and the most connected modules of each repository."""
    known = {(k.repo, k.on) for k in fleet.links}
    links: dict[tuple[str, str, str], Link] = {}
    degree: Counter[str] = Counter()
    engines: dict[str, Counter[str]] = defaultdict(Counter)
    for e in edges:
        source, target = nodes.get(e.source), nodes.get(e.target)
        if source is None or target is None:
            continue
        for p in e.provenance:
            engines[source.repo][p.split(":")[0]] += 1
        if source.source_file != target.source_file:
            degree[e.source] += 1
            degree[e.target] += 1
        a, b = source.repo, target.repo
        if a == b or a not in fleet.cards or b not in fleet.cards or (a, b) in known:
            continue
        place = f"{e.repo}/{e.file}#L{e.line_start or 1}" if e.file else f"{a}/{source.source_file or ''}"
        by = ", ".join(sorted({p.split(":")[0] for p in e.provenance})) or "sentinel"
        link = Link(a, b, "code", f"{e.relation} {target.label}", place, e.confidence, by)
        old = links.get((a, b, link.via))
        if old is None or CONFIDENCE_RANK[e.confidence] < CONFIDENCE_RANK[old.confidence]:
            links[(a, b, link.via)] = link
    fleet.links = sorted([*fleet.links, *links.values()], key=lambda k: (k.on, k.repo, k.kind, k.via))
    central: dict[str, list[str]] = defaultdict(list)
    shas: dict[str, str] = {}
    for node_id, count in degree.most_common():
        n = nodes[node_id]
        if n.type in ("Module", "Class", "DataModel", "Service") and len(central[n.repo]) < 5:
            central[n.repo].append(f"{n.label} ({count} links)")
    for n in nodes.values():
        shas[n.repo] = n.sha
    for repo, card in fleet.cards.items():
        if repo in shas:
            card["code_graph"] = {
                "engines": dict(engines[repo].most_common(4)),
                "central": central[repo],
                "same_commit": shas[repo] == card["sha"],
            }
    fleet.sentinel = {"nodes": len(nodes), "edges": len(edges), "extra_links": len(links), "repos": len(shas)}


def load_fleet(settings: EpicSettings) -> Fleet:
    """Cards and indexes of every listed repository, linked. Reads files of the last scan, never source code."""
    kg = folder(settings)
    refs = [r.name for r in read_repos_file(settings.archnfr().path(settings.repos_file))]
    state = read_json(kg / "scan_state.json") or {"repos": {}}
    made, names, facts, rules = {}, {}, {}, {}
    missing: dict[str, str] = {}
    old: dict[str, str] = {}
    key = version()
    for repo in refs:
        index, card = read_json(kg / "repos" / repo / "index.json"), read_json(kg / "repos" / repo / "card.json")
        last = state["repos"].get(repo, {})
        if index is None or card is None:
            missing[repo] = last.get("error") or "not scanned yet"
            continue
        if last.get("status") == "failed":
            old[repo] = last["error"]
        elif index["version"] != key:
            old[repo] = "rules or extractors changed since"
        made[repo] = card
        names[repo] = Names([Name(*f) for f in index["functions"]])
        facts[repo] = [Fact.from_dict(f) for f in index["facts"]]
        rules[repo] = index["rules"]
    graph = SystemGraph(facts, _catalog(settings, facts))
    fleet = Fleet(made, names, facts, rules, graph, links_of(graph), missing, old, state.get("finished_at", ""))
    if settings.fleet.sentinel != "off" and made:
        add_sentinel(fleet, *sentinel_graph(settings, list(made)))
    return fleet


# ---------------------------------------------------------------- outputs


@lru_cache(maxsize=1)
def fleet_ontology() -> Ontology:
    """Sentinel's ontology plus the node types of the cards."""
    extra = yaml.safe_load((config_dir() / "epic" / "ontology.yaml").read_text(encoding="utf-8"))
    base = yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))
    both = set(base["node_types"]) & set(extra["node_types"]) | set(base["relations"]) & set(extra["relations"])
    if both:
        raise ValueError(f"config/epic/ontology.yaml redefines {', '.join(sorted(both))}")
    merged = {
        "version": f"{base['version']}+{extra['version']}",
        "node_types": base["node_types"] | extra["node_types"],
        "relations": base["relations"] | extra["relations"],
    }
    return Ontology.build(merged)


def finish_cards(fleet: Fleet, settings: EpicSettings) -> dict[str, dict[str, Any]]:
    """The published cards: links to other repositories and the harness check added, then shortened."""
    project = load_project()
    uses, used_by = defaultdict(list), defaultdict(list)
    for k in fleet.links:
        row = {"kind": k.kind, "via": clean(k.via)[:120], "source": k.source, "confidence": k.confidence}
        uses[k.repo].append({"repo": k.on, **row})
        used_by[k.on].append({"repo": k.repo, **row})
    out = {}
    for repo, card in fleet.cards.items():
        checks = harness.readiness(card, project.repos.get(repo), project.sandbox)
        full = {
            **card,
            "cross_repo": {
                "uses": uses[repo],
                "uses_more": 0,
                "used_by": used_by[repo],
                "used_by_more": 0,
                "indirect": [i["repo"] for i in impact(fleet.links, [repo]) if i["depth"] > 1],
            },
            "readiness": checks,
            "ready": all(c["ok"] for c in checks if c["blocking"]),
        }
        out[repo] = cards.shorten(full, settings.fleet.max_card_kb)
    return out


def ontology_graph(fleet: Fleet) -> tuple[dict[str, Node], list[Edge], Counter[str]]:
    """The cards as a knowledge graph with Sentinel's ids. Anything the ontology does not allow is dropped and counted."""
    nodes: dict[str, Node] = {}
    edges: dict[tuple[str, str, str], Edge] = {}
    where = "facts@" + cards.VERSION

    def node(node_id: str, kind: str, label: str, repo: str, source: str = "") -> str:
        file, _, line = source.rpartition("#L")
        n = Node(node_id, kind, label[:160], repo, fleet.cards[repo]["sha"], file or None, int(line) if file else None, provenance=[where])  # fmt: skip
        nodes.setdefault(node_id, n)
        return node_id

    def edge(a: str, b: str, relation: str, repo: str, source: str, confidence: str = "EXTRACTED", by: str = where, cross: bool = False) -> None:  # fmt: skip
        file, _, line = source.rpartition("#L")
        e = Edge(a, b, relation, confidence, repo, fleet.cards[repo]["sha"], file or None, int(line) if file else None, provenance=[by], cross_repo=cross)  # fmt: skip
        edges.setdefault(e.key, e)

    sections = {
        "requirements": ("Document", "DOCUMENTED_BY"), "technical_spec": ("Document", "DOCUMENTED_BY"),
        "architecture": ("Document", "DOCUMENTED_BY"), "security_policies": ("Document", "DOCUMENTED_BY"),
        "authentication": ("AuthScheme", "SECURED_BY"), "security_constraints": ("Constraint", "CONSTRAINED_BY"),
        "scalability": ("ScalingRule", "SCALED_BY"),
    }  # fmt: skip
    verbs = {
        "exposes": "EXPOSES", "publishes": "PUBLISHES", "consumes": "SUBSCRIBES", "reads": "READS", "writes": "WRITES",
    }  # fmt: skip
    for repo, card in fleet.cards.items():
        root, service = node(ids.repo_id(repo), "Repository", repo, repo), node(ids.service_id(repo), "Service", repo, repo)  # fmt: skip
        edge(root, service, "CONTAINS", repo, "")
        if card["owner"] != "OWNER-TBD":
            edge(root, node(f"team:{card['owner'].lower()}", "Team", card["owner"], repo), "OWNED_BY", repo, "")
        if card["harness"]["test_files"]:
            label = f"{', '.join(card['harness']['test_frameworks']) or 'tests'}: {card['harness']['test_files']} files"
            edge(root, node(f"{repo}:tests", "TestSuite", label, repo), "VERIFIED_BY", repo, "")
        for section, (kind, relation) in sections.items():
            for i in card["sections"][section]["items"]:
                file = i["source"].rpartition("#L")[0]
                if kind == "Document" and i["trust"] == "document":
                    edge(root, node(f"{repo}:doc/{file}", "Document", file, repo, f"{file}#L1"), relation, repo, i["source"])  # fmt: skip
                elif kind != "Document":
                    edge(service, node(f"{repo}:{section}/{i['text']}", kind, i["text"], repo, i["source"]), relation, repo, i["source"])  # fmt: skip
        for f in fleet.facts[repo]:
            if f.edge == "exposes":
                target = node(ids.endpoint_id(repo, f.attrs["method"], f.attrs["path"]), "ApiEndpoint", f.to, repo, f.source)  # fmt: skip
            elif f.edge in ("publishes", "consumes"):
                target = node(ids.topic_id(f.to.removeprefix("topic:")), "Topic", f.to.removeprefix("topic:"), repo)
            elif f.edge in ("reads", "writes"):
                target = node(ids.table_id(f.to.removeprefix("table:")), "Table", f.to.removeprefix("table:"), repo)
            else:
                continue
            edge(service, target, verbs[f.edge], repo, f.source)
    for f in fleet.graph.external:
        host = str(f.attrs["host"])
        edge(ids.service_id(f.repo), node(f"system:{host}", "ExternalSystem", host, f.repo), "CALLS_SYSTEM", f.repo, f.source)  # fmt: skip
    for k in fleet.links:
        source = k.source.partition("/")[2]
        edge(ids.repo_id(k.repo), ids.repo_id(k.on), "DEPENDS_ON", k.repo, source if "#L" in source else "", k.confidence, k.found_by, True)  # fmt: skip
        if k.kind == "http":
            method, _, path = k.via.partition(" ")
            edge(ids.service_id(k.repo), ids.endpoint_id(k.on, method, path), "CONSUMES", k.repo, source, cross=True)
    kept, rejected = fleet_ontology().conform(nodes, list(edges.values()))
    return nodes, kept, rejected


def publish(settings: EpicSettings) -> dict[str, Any]:
    """Write cards (JSON and Markdown), the fleet file and the graph; return a summary."""
    fleet = load_fleet(settings)
    kg = folder(settings)
    made = finish_cards(fleet, settings)
    broken = {repo: found for repo, card in made.items() if (found := cards.problems(card))}
    if broken:
        repo, found = next(iter(broken.items()))
        raise ValueError(f"{len(broken)} cards do not match the schema, for example {repo}: {found[0]}")
    current = {f"{repo}.{end}" for repo in made for end in ("json", "md")}
    for path in (kg / "cards").glob("*") if (kg / "cards").exists() else []:
        if path.name not in current:
            path.unlink()  # the repository left the list
    for repo, card in made.items():
        write_text(kg / "cards" / f"{repo}.json", json.dumps(card, indent=1, ensure_ascii=False) + "\n")
        write_text(kg / "cards" / f"{repo}.md", cards.markdown(card))
    nodes, edges, rejected = ontology_graph(fleet)
    write_compact(kg / "graph.json", {"ontology_version": fleet_ontology().version, "nodes": [n.as_dict() for n in nodes.values()], "edges": [e.as_dict() for e in edges]})  # fmt: skip
    summary = {
        "scanned_at": fleet.scanned_at,
        "repositories": len(made),
        "missing": fleet.missing,
        "kept_from_earlier_scan": fleet.old,
        "links": dict(Counter(k.kind for k in fleet.links)),
        "graph": {"nodes": len(nodes), "edges": len(edges), "rejected": dict(rejected)},
        "sentinel": fleet.sentinel or "off",
        "ready_for_dev_agent": sorted(r for r, c in made.items() if c["ready"]),
        "not_ready": {
            r: [x["detail"] for x in c["readiness"] if x["blocking"] and not x["ok"]]
            for r, c in made.items()
            if not c["ready"]
        },  # fmt: skip
    }
    write_compact(kg / "fleet.json", {**summary, "dependencies": [asdict(k) for k in fleet.links]})
    return summary


# ---------------------------------------------------------------- which repositories an epic concerns


@dataclass
class Shortlist:
    repos: list[dict[str, Any]]  # {repo, score, why}, best first
    left_out: list[dict[str, Any]]
    notes: list[str]
    seconds: float = 0.0

    @property
    def names(self) -> list[str]:
        return [r["repo"] for r in self.repos]


def shortlist(
    text: str, vocab: Vocabulary, settings: EpicSettings, fleet: Fleet, embed: Embed | None = None
) -> Shortlist:
    """Repositories whose names, routes, topics, tables or rule hits match the epic, then those linked to them."""
    start = time.monotonic()
    concepts = vocab.match(text, embed, settings.similarity).concepts
    business = [c for c in concepts if not vocab.is_quality(c)]
    found: dict[str, tuple[float, str]] = {}

    def offer(repo: str, score: float, why: str) -> None:
        if repo not in found or score > found[repo][0]:
            found[repo] = (round(score, 2), why)

    if business:
        ranking = load_context_ranking()
        names: dict[str, Any] = dict(fleet.names)
        for c in Locator(names, fleet.facts, fleet.graph, ranking, library_uses=[]).find(vocab, business, []):
            if c.confidence >= MIN_SHORTLIST:
                offer(c.repo, c.confidence, c.why[0])
    else:  # an epic about quality only, such as "no call without a timeout"
        wanted = {r for c in concepts for r in vocab.concepts[c].altLabels.rules}
        hits = {repo: sum(n for r, n in rules.items() if r in wanted) for repo, rules in fleet.rules.items()}
        most = max(hits.values(), default=0)
        for repo, n in hits.items():
            if n:
                offer(repo, 0.5 + 0.5 * n / most, f"{n} rule hits for {', '.join(concepts)}")
    direct = dict(found)
    for repo, (score, _) in direct.items():  # one step along the graph: users first, then what it uses
        for k in fleet.links:
            if k.on == repo:
                offer(k.repo, score * 0.6, f"uses {repo} ({k.kind} {k.via})")
            elif k.repo == repo:
                offer(k.on, score * 0.4, f"is used by {repo} ({k.kind} {k.via})")
    rows = [{"repo": r, "score": s, "why": clean(w)[:200]} for r, (s, w) in sorted(found.items(), key=lambda kv: (-kv[1][0], kv[0]))]  # fmt: skip
    keep, rest = rows[: settings.fleet.max_repos], rows[settings.fleet.max_repos :]
    notes = []
    if rest:
        shown = ", ".join(f"{r['repo']} ({r['score']})" for r in rest[:15])
        more = f" and {len(rest) - 15} more" if len(rest) > 15 else ""
        notes.append(f"{len(rest)} more repositories match but were not read (limit {settings.fleet.max_repos}): {shown}{more}. Split the epic or raise the limit?")  # fmt: skip
    if fleet.missing:
        notes.append(f"{len(fleet.missing)} repositories have no card, so the epic may also affect them: {', '.join(sorted(fleet.missing)[:15])}.")  # fmt: skip
    if fleet.old:
        notes.append(f"The last scan of {', '.join(sorted(fleet.old)[:15])} did not work; an older card was used.")
    return Shortlist(keep, rest, notes, round(time.monotonic() - start, 1))


def age_note(fleet: Fleet, settings: EpicSettings) -> str | None:
    if not fleet.scanned_at:
        return "The scan of all repositories has never finished. Run `uv run epic scan`."
    hours = (datetime.now(UTC) - datetime.fromisoformat(fleet.scanned_at)).total_seconds() / 3600
    if hours <= settings.fleet.max_age_hours:
        return None
    return f"The repositories were scanned {hours:.0f} hours ago. Code changed since then was not searched. Run `uv run epic scan` again?"  # fmt: skip


def choose(
    text: str, vocab: Vocabulary, settings: EpicSettings, embed: Embed | None = None
) -> tuple[Shortlist | None, Fleet | None]:
    """The repositories an epic reads in full. (None, None) when the list is short enough to read all of them."""
    refs = read_repos_file(settings.archnfr().path(settings.repos_file))
    if len(refs) <= settings.fleet.max_repos:
        return None, None
    if not (folder(settings) / "scan_state.json").exists():
        raise ScanNeeded(f"{len(refs)} repositories are listed and an epic reads at most {settings.fleet.max_repos} in full: run `uv run epic scan` first")  # fmt: skip
    fleet = load_fleet(settings)
    found = shortlist(text, vocab, settings, fleet, embed)
    if note := age_note(fleet, settings):
        found.notes.append(note)
    return found, fleet
