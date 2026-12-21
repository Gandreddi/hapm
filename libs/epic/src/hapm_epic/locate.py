"""Find the code behind a concept: names, routes, topics, settings and tables, then one hop along the graph.

Works on one repository or many, so DevAgent can repeat the search in its own repository when a target moved.
"""

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import yaml
from hapm_archnfr.code import RepoCode
from hapm_archnfr.graph import SystemGraph
from hapm_archnfr.model import Fact, Finding, Strict
from hapm_archnfr.ranking import Ranking
from hapm_config.loader import config_dir
from pydantic import Field

from hapm_epic.vocab import Concept, Vocabulary, find_run, stem, tokens

STRONG = 0.8  # weaker matches are not followed to their neighbours


class MatchWeights(Strict):
    exact: float
    name: float
    one_word: float
    class_: float = Field(alias="class")
    hop_other_repo: float
    hop_same_repo: float


class QualityWeights(Strict):
    base: float
    business: float
    without_business: float
    without_rule: float
    no_rule_at_all: float


class ContextRanking(Ranking):
    severity: dict[str, float] = Field(default_factory=dict)  # not used here
    match: MatchWeights
    quality: QualityWeights


def load_context_ranking() -> ContextRanking:
    path = config_dir() / "epic" / "context_ranking.yaml"
    return ContextRanking.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


@dataclass
class Candidate:
    repo: str
    file: str
    line: int
    symbol: str | None = None
    config_key: str | None = None
    weights: dict[str, float] = field(default_factory=dict)  # concept -> graph match
    why: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    confidence: float = 0.0

    def add(self, concept: str, weight: float, why: str) -> None:
        self.weights[concept] = max(weight, self.weights.get(concept, 0.0))
        if why not in self.why:
            self.why.append(why)


@dataclass(frozen=True)
class LibraryUse:
    """Code of one repository that calls a function of another repository's package."""

    repo: str
    symbol: str
    file: str
    line: int
    provider: str
    function: str


@lru_cache(maxsize=400_000)  # the fleet search asks for the same names once per label
def _stems(text: str) -> tuple[str, ...]:
    return tuple(stem(w) for w in tokens(text))


def _route(text: str) -> tuple[str, str]:
    """("POST", "/orders/{}") from "POST /orders/{id}"; the method is empty when the label has none."""
    method, _, path = text.strip().rpartition(" ")
    return method.upper(), re.sub(r"\{[^}]*\}", "{}", path).rstrip("/").lower()


class Locator:
    def __init__(
        self,
        codes: dict[str, RepoCode] | dict[str, Any],  # the fleet search passes names only, without source text
        facts: dict[str, list[Fact]],
        graph: SystemGraph,
        ranking: ContextRanking,
        library_uses: list[LibraryUse] | None = None,
    ) -> None:
        self.codes, self.facts, self.graph, self.ranking = codes, facts, graph, ranking
        self.found: dict[tuple[str, str, str], Candidate] = {}
        self.library_uses = self._library_uses() if library_uses is None else library_uses

    def _get(self, repo: str, file: str, line: int, symbol: str | None, config_key: str | None = None) -> Candidate:
        fns = self.codes[repo].by_symbol.get(symbol or "", [])
        if fns:
            file, line = fns[0].file, fns[0].line
        key = (repo, file, config_key or symbol or str(line))
        return self.found.setdefault(key, Candidate(repo, file, line, symbol, config_key))

    def find(self, vocab: Vocabulary, concepts: list[str], findings: list[Finding]) -> list[Candidate]:
        """Places for these concepts, best first. `findings` are rule hits for the quality concepts."""
        self.found = {}
        business = [vocab.concepts[c] for c in concepts if not vocab.is_quality(c)]
        quality = [vocab.concepts[c] for c in concepts if vocab.is_quality(c)]
        for concept in business if business else quality:
            for label in concept.altLabels.code:
                self._names(concept, label)
                self._facts(concept, label)
        if business:
            self._neighbours()
        self._quality(quality, findings)
        for cand in self.found.values():
            cand.confidence = round(self._confidence(cand, vocab, bool(business), bool(quality)), 2)
        return sorted(self.found.values(), key=lambda c: (-c.confidence, c.repo, c.file, c.line))

    def _names(self, concept: Concept, label: str) -> None:
        if "/" in label:
            return
        m, want = self.ranking.match, _stems(label)
        for repo, code in self.codes.items():
            for fn in code.functions:
                parts = fn.symbol.split(".")
                if parts[-1] == "__init__" or (len(parts) > 1 and parts[-1] == parts[-2]):
                    continue  # constructors only pass things on
                own, full = _stems(parts[-1]), _stems(fn.symbol)
                if want in (own, full):
                    weight = m.exact
                elif find_run(want, own) >= 0:
                    weight = m.name if len(want) > 1 else m.one_word
                elif find_run(want, full) >= 0:
                    weight = m.class_
                else:
                    continue
                cand = self._get(repo, fn.file, fn.line, fn.symbol)
                cand.add(concept.id, weight, f"{fn.symbol} matches the code label `{label}`")

    def _facts(self, concept: Concept, label: str) -> None:
        for repo, rows in self.facts.items():
            for f in rows:
                weight = self._fact_weight(f, label)
                if not weight or f.file is None:
                    continue
                key = f.to.split("=")[0] if f.edge == "config_setting" else None
                cand = self._get(repo, f.file, f.line or 1, None if key else f.from_, key)
                cand.add(concept.id, weight, f"{f.edge} {f.to} matches the code label `{label}`")

    def _fact_weight(self, f: Fact, label: str) -> float:
        m, want = self.ranking.match, _stems(label)
        if f.edge in ("exposes", "calls_http"):
            text = f"{f.attrs.get('method', '')} {f.attrs.get('path', '')}"
            if "/" not in label:
                return m.class_ if find_run(want, _stems(text)) >= 0 else 0.0
            (method, path), have = _route(label), _route(text)
            same = have[1].endswith(path) and method in ("", have[0])
            return (m.exact if f.edge == "exposes" else m.class_) if same else 0.0
        if "/" in label:
            return 0.0
        if f.edge in ("publishes", "consumes"):
            topic = _stems(f.to.removeprefix("topic:"))
            return m.exact if topic == want else (m.name if find_run(want, topic) >= 0 else 0.0)
        if f.edge == "config_setting":
            return m.name if find_run(want, _stems(f.to.split("=")[0])) >= 0 else 0.0
        if f.edge == "maps_to":
            return m.class_ if find_run(want, _stems(f"{f.from_} {f.to}")) >= 0 else 0.0
        return 0.0

    def _neighbours(self) -> None:
        """One hop from every strong match. Code in another repository counts as affected only if it depends on
        the match (it calls it, or reads its messages); what the match itself uses is shown, not planned."""
        m = self.ranking.match
        strong = {(c.repo, c.symbol): dict(c.weights) for c in self.found.values() if max(c.weights.values()) >= STRONG}
        hops = [((k.from_repo, k.from_symbol), (k.to_repo, k.to_symbol), k.kind) for k in self.graph.links]
        hops += [((u.repo, u.symbol), (u.provider, u.function), "library") for u in self.library_uses]
        for source, target, kind in hops:
            dependant = target if kind == "topic" else source
            for near, far in ((source, target), (target, source)):
                fns = self.codes[far[0]].by_symbol.get(far[1], []) if far[0] in self.codes else []
                if near not in strong or near == far or not fns:
                    continue
                cand = self._get(far[0], fns[0].file, fns[0].line, far[1])
                weight = m.hop_other_repo if near[0] != far[0] and far == dependant else m.hop_same_repo
                for concept in strong[near]:
                    cand.add(concept, weight, f"one {kind} link from {near[0]}:{near[1]}")

    def _quality(self, quality: list[Concept], findings: list[Finding]) -> None:
        business = [(c, dict(c.weights)) for c in self.found.values()]
        for concept in quality:
            for f in findings:
                if f.rule not in concept.altLabels.rules:
                    continue
                fn = self.codes[f.repo].function_at(f.file, f.line)
                symbol = fn.symbol if fn else f.symbol
                cand = self.found.setdefault(
                    (f.repo, f.file, symbol if fn else f"{symbol}:{f.line}"),
                    Candidate(f.repo, f.file, f.line, symbol),
                )
                cand.line = f.line  # more precise than the start of the function
                cand.findings.append(f)
                cand.add(concept.id, 1.0, f"rule {f.rule}: {f.title}")
                for other, weights in business:  # which business concepts the affected code belongs to
                    if other is not cand and other.repo == f.repo and other.symbol in {*f.symbols, f.symbol}:
                        for c, weight in weights.items():
                            cand.add(c, weight, f"affects {other.symbol}")

    def _confidence(self, cand: Candidate, vocab: Vocabulary, business: bool, quality: bool) -> float:
        q = self.ranking.quality
        match = max((w for c, w in cand.weights.items() if not vocab.is_quality(c)), default=0.0)
        hit = max((w for c, w in cand.weights.items() if vocab.is_quality(c)), default=0.0)
        if not (business and quality):
            return max(match, hit)
        if hit:
            return q.base + q.business * match if match else q.without_business
        both = any(len({vocab.is_quality(c) for c in o.weights}) == 2 for o in self.found.values())
        return match * (q.without_rule if both else q.no_rule_at_all)

    def _library_uses(self) -> list[LibraryUse]:
        out: dict[tuple[str, str, str, str], LibraryUse] = {}
        packages = {f.to: f.repo for f in self.graph.edges("has_project")}
        for dep in self.graph.edges("depends_on"):
            name = dep.to.removeprefix("package:")
            provider = packages.get(name)
            if provider is None or provider == dep.repo:
                continue
            module = "[._]?".join(re.escape(p) for p in re.split(r"[._\-]", name))
            imported = re.compile(rf"^\s*(?:from|import|using)\s+{module}\b", re.M | re.I)
            names = {fn.symbol.split(".")[-1]: fn.symbol for fn in self.codes[provider].functions}
            code = self.codes[dep.repo]
            for fn in code.functions:
                if not imported.search(code.files[fn.file]):
                    continue
                for short, symbol in names.items():
                    m = re.search(rf"\b{re.escape(short)}\s*\(", fn.text)
                    if m and fn.symbol.split(".")[-1] != short:
                        line = fn.line + fn.text[: m.start()].count("\n")
                        use = LibraryUse(dep.repo, fn.symbol, fn.file, line, provider, symbol)
                        out.setdefault((use.repo, use.symbol, use.provider, use.function), use)
        return list(out.values())
