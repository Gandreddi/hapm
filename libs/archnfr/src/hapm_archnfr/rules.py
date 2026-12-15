"""Versioned detection rules: YAML files that hold a tree-sitter query, or name a detector in detectors.py.

Rules are the only source of findings. The model can later confirm or reject a hit; it can never add one.
"""

import re
from functools import cached_property
from pathlib import Path
from typing import Literal

import yaml
from hapm_codeintel.csharp import ancestor, line_of, text_of
from pydantic import Field, model_validator
from tree_sitter import Query, QueryCursor

from hapm_archnfr.code import LANGUAGES, RepoCode, language_of
from hapm_archnfr.model import NFRS, Fact, Finding, Nfr, Strict, rules_dir


class Rule(Strict):
    id: str = Field(pattern=r"^[A-Z]+-[A-Z]+-\d{3}$")
    version: int = Field(ge=1)
    nfr: Nfr
    requirement: str  # id in nfr_catalog.yaml
    languages: list[Literal["csharp", "python", "typescript", "config"]]
    title: str
    severity: Literal["high", "medium", "low"]
    engine: Literal["tree-sitter", "detector"]
    query: str  # tree-sitter query with a @hit capture, or a detector name
    rationale: str
    tactic: str
    false_positives: str
    enabled: bool = True
    # tree-sitter only: regular expressions on the hit, its function, its file, or the whole repository.
    require: str | None = None
    unless: str | None = None
    require_scope: str | None = None
    unless_scope: str | None = None
    unless_repo: str | None = None

    @model_validator(mode="after")
    def check(self) -> "Rule":
        from hapm_archnfr.detectors import DETECTORS

        if self.engine == "detector" and self.query not in DETECTORS:
            raise ValueError(f"{self.id}: unknown detector {self.query}")
        for name in ("require", "unless", "require_scope", "unless_scope", "unless_repo"):
            if value := getattr(self, name):
                re.compile(value)
        if self.engine == "tree-sitter":
            if "@hit" not in self.query:
                raise ValueError(f"{self.id}: the query needs a @hit capture")
            for lang in self.grammars:
                Query(LANGUAGES[lang], self.query)  # raises on a bad query
        return self

    @property
    def grammars(self) -> list[str]:
        out: list[str] = [lang for lang in self.languages if lang in LANGUAGES]
        return [*out, "tsx"] if "typescript" in out else out


class Hit(Strict):
    file: str
    line: int
    symbol: str
    evidence: str = ""
    symbols: list[str] = Field(default_factory=list)


class Context:
    """What a rule may look at: the repository's code and its facts."""

    def __init__(self, code: RepoCode, facts: list[Fact]) -> None:
        self.code = code
        self.facts = facts

    def edges(self, *names: str) -> list[Fact]:
        return [f for f in self.facts if f.edge in names]

    @cached_property
    def repo_text(self) -> str:
        return "\n".join(self.code.files.values())

    def source_line(self, file: str, line: int) -> str:
        lines = self.code.files.get(file, "").splitlines()
        return lines[line - 1].strip()[:240] if 0 < line <= len(lines) else ""


def load_rules(folder: Path | None = None, nfrs: list[Nfr] | None = None) -> list[Rule]:
    folder = folder or rules_dir() / "rules"
    rules = [
        Rule.model_validate(yaml.safe_load(p.read_text(encoding="utf-8"))) for p in sorted(folder.glob("*/*.yaml"))
    ]
    ids = [r.id for r in rules]
    if len(ids) != len(set(ids)):
        raise ValueError("rule ids must be unique")
    wanted = nfrs or list(NFRS)
    return [r for r in rules if r.enabled and r.nfr in wanted]


def _query_hits(rule: Rule, ctx: Context) -> list[Hit]:
    if rule.unless_repo and re.search(rule.unless_repo, ctx.repo_text):
        return []
    out = []
    for lang in rule.grammars:
        cursor_query = Query(LANGUAGES[lang], rule.query)
        for path, (file_lang, root) in ctx.code.trees.items():
            if file_lang != lang:
                continue
            for _, captures in QueryCursor(cursor_query).matches(root):
                for node in captures.get("hit", []):
                    text = text_of(node)
                    if (rule.require and not re.search(rule.require, text)) or (
                        rule.unless and re.search(rule.unless, text)
                    ):
                        continue
                    fn = ctx.code.function_at(path, line_of(node))
                    scope = (
                        fn.text if fn else text_of(ancestor(node, ("class_declaration", "class_definition")) or root)
                    )
                    if rule.require_scope and not re.search(rule.require_scope, scope):
                        continue
                    if rule.unless_scope and re.search(rule.unless_scope, scope):
                        continue
                    out.append(Hit(file=path, line=line_of(node), symbol=fn.symbol if fn else path))
    return out


def run_rules(rules: list[Rule], ctx: Context, sha: str) -> list[Finding]:
    from hapm_archnfr.detectors import DETECTORS

    out: list[Finding] = []
    for rule in rules:
        hits = _query_hits(rule, ctx) if rule.engine == "tree-sitter" else list(DETECTORS[rule.query](ctx))
        seen: set[tuple[str, int]] = set()
        for hit in hits:
            lang = language_of(hit.file)
            if (hit.file, hit.line) in seen or (lang and lang not in rule.grammars):
                continue
            seen.add((hit.file, hit.line))
            out.append(
                Finding(
                    repo=ctx.code.name,
                    sha=sha,
                    rule=rule.id,
                    nfr=rule.nfr,
                    title=rule.title,
                    severity=rule.severity,
                    file=hit.file,
                    line=hit.line,
                    symbol=hit.symbol,
                    evidence=hit.evidence or ctx.source_line(hit.file, hit.line),
                    tactic=rule.tactic,
                    requirement=rule.requirement,
                    symbols=hit.symbols or [hit.symbol],
                )
            )
    return out
