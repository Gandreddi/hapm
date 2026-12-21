"""The controlled vocabulary: which words in an epic and which names in the code mean the same thing.

Only `active` concepts are used. A draft that matches is reported as an open question, never applied.
"""

import hashlib
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

import yaml
from hapm_archnfr.model import ROOT, Strict, write_text
from pydantic import Field

from hapm_epic.model import Embed, EpicSettings

MAX_LEVELS = 3
MAX_RELATIONS = 15
QUALITY = "QUALITY"
STOP = set(
    "a an and any are as at be because been being but by can cannot could do does doing done each every for from get "
    "gets give given has have having how if in into is it its let may more most much must no nor not now of off on "
    "once one only onto or other our out over own per should shall so some such than that the their them then there "
    "these they this those through to too under until up upon us use used user users very was we were what when where "
    "whether which while who why will with within without would you your also after before again all always never "
    "new need needs make makes made want wants like able keep keeps sure service services system customer customers "
    "whole add change improve fix allow show way same them really second seconds minute minutes hour hours".split()
)


class Named(Protocol):
    """Parsed code, or only its function names from `epic scan`."""

    @property
    def functions(self) -> Sequence[Any]: ...


class AltLabels(Strict):
    requirements: list[str] = Field(default_factory=list)
    code: list[str] = Field(default_factory=list)
    logs: list[str] = Field(default_factory=list)
    rules: list[str] = Field(default_factory=list)  # NFR rule ids that find this quality problem


class Concept(Strict):
    id: str = Field(pattern=r"^[A-Z][A-Z0-9]*(-[A-Z0-9]+)+$")
    prefLabel: str = Field(min_length=1)  # noqa: N815 - SKOS names
    definition: str = ""
    altLabels: AltLabels = Field(default_factory=AltLabels)  # noqa: N815
    broader: str
    nfrRequirement: str | None = None  # noqa: N815
    sensitive: Literal["security", "safety"] | None = None
    owner: str = "OWNER-TBD"
    approvedBy: str | None = None  # noqa: N815
    approvedOn: date | None = None  # noqa: N815
    status: Literal["draft", "active", "deprecated"] = "draft"


class Group(Strict):
    id: str
    prefLabel: str  # noqa: N815
    broader: str | None = None


def tokens(text: str) -> list[str]:
    """Words of a phrase or a code name: `PlaceOrder`, `place_order` and `place order` give the same list."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return [w.lower() for w in re.findall(r"[A-Za-z0-9]+", spaced)]


def stem(word: str) -> str:
    """Crude on purpose: both sides are cut the same way, so only equality matters."""
    if len(word) > 4 and word.endswith("ies"):
        word = word[:-3] + "y"
    elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    for suffix in ("ing", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[: -len(suffix)]
            if word[-1] == word[-2] and word[-1] not in "ls":
                word = word[:-1]
            break
    return word[:-1] if len(word) > 3 and word.endswith("e") else word


def find_run(needle: Sequence[str], haystack: Sequence[str]) -> int:
    """Index of `needle` as consecutive items of `haystack`, or -1."""
    n = len(needle)
    return next((i for i in range(len(haystack) - n + 1) if haystack[i : i + n] == needle), -1) if n else -1


@dataclass
class Hit:
    concept: str
    text: str  # the words of the epic
    how: str  # exact | lemma | embedding <similarity>


@dataclass
class Match:
    hits: list[Hit] = field(default_factory=list)
    drafts: list[Hit] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)

    @property
    def concepts(self) -> list[str]:
        return list(dict.fromkeys(h.concept for h in self.hits))


class Vocabulary:
    def __init__(self, concepts: list[Concept], groups: list[Group], version: str = "") -> None:
        self.concepts = {c.id: c for c in concepts}
        self.groups = {g.id: g for g in groups}
        self.version = version
        for concept in self.concepts.values():
            if len(self.ancestors(concept.id)) >= MAX_LEVELS:
                raise ValueError(f"{concept.id}: more than {MAX_LEVELS} levels")
            if concept.status == "active" and not (concept.approvedBy or "").strip():
                raise ValueError(f"{concept.id}: active, but approvedBy is empty. Use `epic vocab approve`")

    def ancestors(self, concept_id: str) -> list[str]:
        out: list[str] = []
        parent: str | None = self.concepts[concept_id].broader
        while parent:
            if parent in out:
                raise ValueError(f"{concept_id}: {parent} is its own ancestor")
            node = self.groups.get(parent) or self.concepts.get(parent)
            if node is None:
                raise ValueError(f"{concept_id}: unknown broader term {parent}")
            out.append(parent)
            parent = node.broader
        return out

    def is_quality(self, concept_id: str) -> bool:
        return QUALITY in self.ancestors(concept_id)

    def match(self, text: str, embed: Embed | None = None, similarity: float = 0.8) -> Match:
        """Words of the epic to concepts: the same words, then the same stems, then similar meaning."""
        words = tokens(text)
        stems = [stem(w) for w in words]
        content = [i for i, w in enumerate(words) if w not in STOP]
        out = Match()
        covered: set[int] = set()
        usable = [c for c in self.concepts.values() if c.status != "deprecated"]
        labels = [(c, label) for c in usable for label in (c.prefLabel, *c.altLabels.requirements)]
        for how in ("exact", "lemma"):
            for concept, label in labels:
                if how == "exact":
                    at = find_run(tokens(label), words)
                    span = list(range(at, at + len(tokens(label)))) if at >= 0 else []
                else:  # stop words do not count: "placing an order" is "place order"
                    want = [stem(w) for w in tokens(label) if w not in STOP]
                    if len(want) < min(2, len(tokens(label))):
                        continue  # "log in" without its stop word would match every "logs"
                    at = find_run(want, [stems[i] for i in content])
                    span = content[at : at + len(want)] if at >= 0 else []
                if span:
                    self._add(out, concept, " ".join(words[span[0] : span[-1] + 1]), how)
                    covered |= set(span)
        rest = [i for i in content if i not in covered and len(words[i]) > 3]
        if embed and rest:
            active = [(c, label) for c, label in labels if c.status == "active"]
            vectors = embed([words[i] for i in rest] + [label for _, label in active])
            for n, i in enumerate(rest):
                near = [(_cosine(vectors[n], vectors[len(rest) + k]), c) for k, (c, _) in enumerate(active)]
                best = max(near, key=lambda s: s[0], default=None)
                if best and best[0] >= similarity:
                    self._add(out, best[1], words[i], f"embedding {best[0]:.2f}")
                    covered.add(i)
        known = {stem(w) for h in out.hits + out.drafts for w in tokens(h.text)}
        out.unmatched = list(dict.fromkeys(words[i] for i in rest if i not in covered and stems[i] not in known))
        return out

    @staticmethod
    def _add(out: Match, concept: Concept, text: str, how: str) -> None:
        target = out.hits if concept.status == "active" else out.drafts
        if not any(h.concept == concept.id for h in target):
            target.append(Hit(concept.id, text, how))


def _cosine(a: list[float], b: list[float]) -> float:
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / norm if norm else 0.0


def _path(value: str) -> Path:
    return Path(value) if Path(value).is_absolute() else ROOT / value


def load_vocabulary(settings: EpicSettings) -> Vocabulary:
    files = [_path(f) for f in settings.vocabulary]
    folder = ROOT / "vocab"
    taxonomy, relations = folder / "taxonomy.yaml", folder / "relations.yaml"
    merged: dict[str, Concept] = {}
    for path in files:
        seen: set[str] = set()
        for row in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
            concept = Concept.model_validate(row)
            if concept.id in seen:
                raise ValueError(f"{path.name}: {concept.id} is defined twice")
            seen.add(concept.id)
            merged[concept.id] = concept
    known = yaml.safe_load(relations.read_text(encoding="utf-8")) or []
    if len(known) > MAX_RELATIONS:
        raise ValueError(f"relations.yaml has {len(known)} relations; the limit is {MAX_RELATIONS}")
    groups = [Group.model_validate(g) for g in yaml.safe_load(taxonomy.read_text(encoding="utf-8"))]
    digest = hashlib.sha256()
    for path in [*files, taxonomy, relations]:
        digest.update(path.read_text(encoding="utf-8").replace("\r\n", "\n").encode())
    return Vocabulary(list(merged.values()), groups, digest.hexdigest()[:12])


def approve(path: Path, concept_id: str, by: str) -> None:
    """Set one concept to active. Only this block of the file changes, so comments and order survive."""
    if not by.strip() or not re.fullmatch(r"[^\n\"\\]{2,80}", by):
        raise ValueError("give the name of the person who approves")
    text = path.read_text(encoding="utf-8")
    block = re.search(rf"^- id: {re.escape(concept_id)}\s*$.*?(?=^- id: |\Z)", text, re.S | re.M)
    if block is None:
        raise KeyError(f"{concept_id} is not in {path}")
    body = block.group(0)
    if not re.search(r"^  status: draft\s*$", body, re.M):
        raise ValueError(f"{concept_id} is not a draft")
    body = re.sub(r"^  approved(By|On):.*\n", "", body, flags=re.M)
    today = datetime.now(UTC).date().isoformat()
    body = re.sub(
        r"^  status: draft", f'  approvedBy: "{by}"\n  approvedOn: {today}\n  status: active', body, flags=re.M
    )
    Concept.model_validate(yaml.safe_load(body)[0])
    write_text(path, text[: block.start()] + body + text[block.end() :])


def propose(
    vocab: Vocabulary, codes: Mapping[str, Named], texts: Iterable[str], limit: int = 40
) -> list[dict[str, Any]]:
    """Frequent phrases in code names and exported ticket text that no concept covers yet. Always drafts."""
    known = {
        " ".join(stem(w) for w in tokens(label))
        for c in vocab.concepts.values()
        for label in (c.prefLabel, *c.altLabels.requirements, *c.altLabels.code)
    }
    names: Counter[str] = Counter()
    where: dict[str, set[str]] = {}
    spelled: dict[str, str] = {}
    for repo, code in codes.items():
        for fn in code.functions:
            words = [w for w in tokens(fn.symbol.split(".")[-1]) if not w.isdigit()]
            for i in range(len(words) - 1):
                pair = words[i : i + 2]
                key = " ".join(stem(w) for w in pair)
                if not set(pair) & STOP:
                    names[key] += 1
                    where.setdefault(key, set()).add(f"{repo}/{fn.file}#L{fn.line}")
                    spelled.setdefault(key, " ".join(pair))
    for text in texts:
        words = tokens(text)
        for i in range(len(words) - 1):
            pair = words[i : i + 2]
            if not set(pair) & STOP and min(len(w) for w in pair) > 2:
                key = " ".join(stem(w) for w in pair)
                names[key] += 1
                where.setdefault(key, set()).add("ticket text")
                spelled.setdefault(key, " ".join(pair))
    out = []
    for key, count in sorted(names.items(), key=lambda kv: (-kv[1], kv[0])):
        if key in known:
            continue
        label = spelled[key]
        out.append(
            {
                "id": "NEW-" + re.sub(r"[^A-Z0-9]+", "-", label.upper()),
                "prefLabel": label,
                "definition": "",
                "altLabels": {"requirements": [], "code": [label]},
                "broader": "BUSINESS",
                "owner": "OWNER-TBD",
                "status": "draft",
                "seen": {"times": count, "where": sorted(where[key])[:5]},
            }
        )
    return out[:limit]
