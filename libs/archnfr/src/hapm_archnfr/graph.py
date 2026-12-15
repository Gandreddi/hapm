"""The merged system graph: facts of every repository joined through HTTP routes and message topics.

A call is linked to another repository only when its host is in the service catalog and the route matches an
endpoint found in that repository's code. Anything else stays external or unresolved; nothing is guessed.
"""

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from hapm_sentinel.ids import route_pattern

from hapm_archnfr.model import OWNER_TBD, Fact


@dataclass
class Service:
    name: str
    repo: str
    owner: str = OWNER_TBD
    hosts: list[str] = field(default_factory=list)
    evidence: str = ""


@dataclass
class Link:
    """One hop between two code symbols, possibly in different repositories."""

    from_repo: str
    from_symbol: str
    to_repo: str
    to_symbol: str
    kind: str  # calls | http | topic
    label: str
    fact: Fact


@dataclass
class RequestPath:
    id: str
    entry_repo: str
    entry_symbol: str
    entry: str  # "POST /api/orders" or "topic:orders.created"
    hops: list[Link]
    ends: list[Fact]  # tables and external systems reached
    criticality: str = "unknown"  # critical | high-traffic | unknown
    basis: str = "not confirmed by an owner and no traffic evidence"

    @property
    def symbols(self) -> set[tuple[str, str]]:
        out = {(self.entry_repo, self.entry_symbol)}
        for h in self.hops:
            out |= {(h.from_repo, h.from_symbol), (h.to_repo, h.to_symbol)}
        return out

    @property
    def repos(self) -> list[str]:
        order = [self.entry_repo] + [h.to_repo for h in self.hops]
        return list(dict.fromkeys(order))


def draft_catalog(facts: dict[str, list[Fact]]) -> list[Service]:
    """Service name and host drafts. Owners come only from CODEOWNERS; everything else is OWNER-TBD."""
    out = []
    hosts_seen = {
        f.attrs["host"]: f for rows in facts.values() for f in rows if f.edge == "calls_http" and f.attrs["host"]
    }
    for repo, rows in sorted(facts.items()):
        owner = next((f.to for f in rows if f.edge == "owned_by"), OWNER_TBD)
        hosts = [repo] if repo in hosts_seen else []
        evidence = hosts_seen[repo].cite if hosts else ""
        out.append(Service(repo, repo, owner, hosts, evidence))
    return out


def save_catalog(path: Path, services: list[Service], confirmed: bool = False) -> None:
    body = {
        "confirmed": confirmed,
        "services": [
            {"service": s.name, "repo": s.repo, "owner": s.owner, "hosts": s.hosts, "evidence": s.evidence}
            for s in services
        ],
    }
    header = (
        "# Service catalog: which host name belongs to which repository, and who owns it.\n"
        "# Drafted from code. Check owners and hosts, then set `confirmed: true`.\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + yaml.safe_dump(body, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")


def load_catalog(path: Path) -> tuple[list[Service], bool]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    services = [
        Service(s["service"], s["repo"], s.get("owner") or OWNER_TBD, list(s.get("hosts") or []), s.get("evidence", ""))
        for s in data.get("services", [])
    ]
    return services, bool(data.get("confirmed"))


class SystemGraph:
    def __init__(self, facts: dict[str, list[Fact]], services: list[Service]) -> None:
        self.facts = facts
        self.services = services
        self.by_host = {h: s.repo for s in services for h in s.hosts}
        self.links: list[Link] = []
        self.external: list[Fact] = []
        self.unresolved: list[Fact] = []
        self._link()
        self.out: dict[tuple[str, str], list[Link]] = defaultdict(list)
        for link in self.links:
            self.out[(link.from_repo, link.from_symbol)].append(link)

    def edges(self, edge: str, repo: str | None = None) -> list[Fact]:
        rows = self.facts.get(repo, []) if repo else [f for r in self.facts.values() for f in r]
        return [f for f in rows if f.edge == edge]

    def owner(self, repo: str) -> str:
        return next((s.owner for s in self.services if s.repo == repo), OWNER_TBD)

    def _link(self) -> None:
        endpoints = {repo: self.edges("exposes", repo) for repo in self.facts}
        consumers = defaultdict(list)
        for f in self.edges("consumes"):
            consumers[f.to].append(f)
        for f in self.edges("calls"):
            self.links.append(Link(f.repo, f.from_, f.repo, f.to, "calls", f.to, f))
        for f in self.edges("calls_http"):
            repo = self.by_host.get(f.attrs["host"])
            if not f.attrs["host"]:
                self.unresolved.append(f)
            elif repo is None:
                self.external.append(f)
            else:
                path = re.sub(r"\?.*$", "", f.attrs["path"])
                match = next(
                    (e for e in endpoints.get(repo, [])
                     if e.attrs["method"] == f.attrs["method"] and route_pattern(e.attrs["path"]).match(path)),
                    None,
                )  # fmt: skip
                if match:
                    self.links.append(Link(f.repo, f.from_, repo, match.from_, "http", match.to, f))
                else:
                    self.unresolved.append(f)
        for f in self.edges("publishes"):
            for c in consumers.get(f.to, []):
                self.links.append(Link(f.repo, f.from_, c.repo, c.from_, "topic", f.to, f))

    @property
    def cross_repo(self) -> list[Link]:
        return [link for link in self.links if link.from_repo != link.to_repo]

    def paths(self, journeys: list[str], traffic: dict[str, int] | None = None) -> list[RequestPath]:
        """From every API entry point, and every consumer nobody in scope publishes to, down to data and externals."""
        fed = {(link.to_repo, link.to_symbol) for link in self.links if link.kind == "topic"}
        entries = [(f.repo, f.from_, f.to) for f in self.edges("exposes") if not self._health(f)]
        entries += [(f.repo, f.from_, f.to) for f in self.edges("consumes") if (f.repo, f.from_) not in fed]
        ends: dict[tuple[str, str], list[Fact]] = defaultdict(list)
        for edge in ("reads", "writes"):
            for f in self.edges(edge):
                ends[(f.repo, f.from_)].append(f)
        for f in self.external:
            ends[(f.repo, f.from_)].append(f)
        busiest = sorted((traffic or {}).items(), key=lambda kv: -kv[1])
        top = {k for k, v in busiest[: max(1, len(busiest) // 5)] if v > 0}
        out = []
        for i, (repo, symbol, entry) in enumerate(sorted(set(entries)), 1):
            hops, seen, frontier = [], {(repo, symbol)}, [(repo, symbol)]
            while frontier:
                node = frontier.pop(0)
                for link in self.out.get(node, []):
                    target = (link.to_repo, link.to_symbol)
                    hops.append(link)
                    if target not in seen:
                        seen.add(target)
                        frontier.append(target)
            path = RequestPath(f"P{i:02d}", repo, symbol, entry, hops, [f for n in sorted(seen) for f in ends[n]])
            key = f"{repo} {entry}"
            if key in journeys:
                path.criticality, path.basis = "critical", "listed as a critical journey"
            elif key in top:
                path.criticality = "high-traffic"
                path.basis = f"ELK: {(traffic or {})[key]} requests in the look-back period (observed)"
            out.append(path)
        return out

    @staticmethod
    def _health(f: Fact) -> bool:
        return bool(re.search(r"/(health|ready|live|ping)", str(f.attrs.get("path", "")), re.I))

    def as_dict(self) -> dict[str, Any]:
        return {
            "repositories": sorted(self.facts),
            "links": [
                {
                    "from": f"{link.from_repo}:{link.from_symbol}",
                    "to": f"{link.to_repo}:{link.to_symbol}",
                    "kind": link.kind,
                    "label": link.label,
                    "source": link.fact.cite,
                }
                for link in self.links
            ],
            "external": [{"from": f"{f.repo}:{f.from_}", "to": f.to, "source": f.cite} for f in self.external],
            "unresolved": [{"from": f"{f.repo}:{f.from_}", "to": f.to, "source": f.cite} for f in self.unresolved],
        }
