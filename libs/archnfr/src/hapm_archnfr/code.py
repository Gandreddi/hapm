"""One repository's parsed code: syntax trees, functions, Sentinel facts and the calls between functions."""

import re
from collections import defaultdict
from dataclasses import dataclass, field
from functools import cached_property

import tree_sitter_python
import tree_sitter_typescript
from hapm_codeintel import csharp
from hapm_codeintel.csharp import Node, ancestor, end_of, line_of, text_of, walk
from hapm_codeintel.snapshot import Snapshot
from hapm_sentinel.facts import RepoFacts, repo_facts
from hapm_sentinel.facts_cs import CsRepo, enclosing_symbol, endpoints_of
from tree_sitter import Language, Parser

LANGUAGES = {
    "csharp": csharp.LANGUAGE,
    "python": Language(tree_sitter_python.language()),
    "typescript": Language(tree_sitter_typescript.language_typescript()),
    "tsx": Language(tree_sitter_typescript.language_tsx()),
}
SUFFIXES = {".cs": "csharp", ".py": "python", ".ts": "typescript", ".tsx": "tsx", ".js": "tsx", ".jsx": "tsx"}
FUNCTIONS = {
    "python": ("function_definition",),
    "typescript": ("function_declaration", "method_definition"),
    "tsx": ("function_declaration", "method_definition"),
}
TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|[\w.]+\.(unit)?tests?)/|(^|/)test_|_test\.py$|\.(spec|test)\.[jt]sx?$|Tests?\.cs$", re.I
)


def language_of(path: str) -> str | None:
    return next((lang for suffix, lang in SUFFIXES.items() if path.endswith(suffix)), None)


def is_test(path: str) -> bool:
    return bool(TEST_PATH.search(path))


@dataclass
class Function:
    file: str
    symbol: str
    line: int
    end: int
    node: Node
    language: str
    calls: list[tuple[str, int]] = field(default_factory=list)  # (symbol in the same repository, line)

    @property
    def text(self) -> str:
        return text_of(self.node)


class RepoCode:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.name = snapshot.repo
        # Test code is not production behaviour: it would add false endpoints, calls and findings.
        self.files = {p: t for p, t in snapshot.files.items() if not is_test(p)}

    @cached_property
    def facts(self) -> RepoFacts:
        facts = repo_facts(self.files)
        for rows in (facts.http_calls, facts.topics, facts.tables):
            for row in rows:
                if not row.get("symbol"):
                    fn = self.function_at(row["file"], row["line"])
                    row["symbol"] = fn.symbol if fn else row["file"]
        return facts

    @cached_property
    def cs(self) -> CsRepo:
        return CsRepo(self.files)

    @cached_property
    def trees(self) -> dict[str, tuple[str, Node]]:
        out: dict[str, tuple[str, Node]] = {}
        for path, text in self.files.items():
            lang = language_of(path)
            if lang == "csharp":
                out[path] = (lang, self.cs.files[path].root)
            elif lang:
                out[path] = (lang, Parser(LANGUAGES[lang]).parse(text.encode("utf-8")).root_node)
        return out

    @cached_property
    def functions(self) -> list[Function]:
        out: list[Function] = []
        for path, (lang, root) in self.trees.items():
            if lang == "csharp":
                f = self.cs.files[path]
                for _, m in f.members():
                    out.append(Function(path, m.symbol, m.line, m.end, m.node, lang))
                for ep in endpoints_of(path, f):
                    if ep["framework"] == "minimal-api":
                        node = next(c.node for c in (f.top_level.calls if f.top_level else []) if c.line == ep["line"])
                        out.append(Function(path, ep["symbol"], ep["line"], ep["line_end"], node, lang))
                continue
            for node in walk(root):
                if node.type in FUNCTIONS[lang]:
                    out.append(Function(path, self._qualname(node), line_of(node), end_of(node), node, lang))
                elif node.type == "variable_declarator" and lang != "python":
                    value = node.child_by_field_name("value")
                    if value is not None and value.type in ("arrow_function", "function_expression"):
                        name = text_of(node.child_by_field_name("name"))
                        out.append(Function(path, name, line_of(node), end_of(node), node, lang))
        return out

    @staticmethod
    def _qualname(node: Node) -> str:
        names = [text_of(node.child_by_field_name("name"))]
        outer = ancestor(node, ("class_definition", "class_declaration", "function_definition"))
        while outer is not None:
            names.append(text_of(outer.child_by_field_name("name")))
            outer = ancestor(outer, ("class_definition", "class_declaration", "function_definition"))
        return ".".join(reversed(names))

    def function_at(self, path: str, line: int) -> Function | None:
        inside = [f for f in self.functions if f.file == path and f.line <= line <= f.end]
        return min(inside, key=lambda f: f.end - f.line) if inside else None

    def symbol_at(self, path: str, line: int) -> str:
        fn = self.function_at(path, line)
        return fn.symbol if fn else path

    @cached_property
    def by_symbol(self) -> dict[str, list[Function]]:
        out: dict[str, list[Function]] = defaultdict(list)
        for f in self.functions:
            out[f.symbol].append(f)
        return out

    @cached_property
    def call_graph(self) -> dict[str, list[tuple[str, str, int]]]:
        """symbol -> [(called symbol, file, line)]. A name that could mean several functions is left out."""
        out: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
        short: dict[str, set[str]] = defaultdict(set)
        for f in self.functions:
            if f.language != "csharp":
                short[f.symbol.split(".")[-1]].add(f.symbol)
        for path, f in self.cs.files.items():
            eps = endpoints_of(path, f)
            for cls, member in f.members():
                for call in member.calls:
                    from hapm_sentinel.facts_cs import receiver_type

                    kind = receiver_type(member, call.receiver, cls) if call.receiver else member.cls
                    target = f"{self.cs.resolve_type(kind)}.{call.name}"
                    if target in self.by_symbol and target != member.symbol:
                        out[enclosing_symbol(member, call.line, eps, path)].append((target, path, call.line))
        for path, (lang, root) in self.trees.items():
            if lang == "csharp":
                continue
            for node in walk(root):
                if node.type not in ("call", "call_expression"):
                    continue
                name = text_of(node.child_by_field_name("function"))
                name = re.sub(r"\.remote$", "", name)  # Ray: f.remote(...) runs f
                targets = short.get(name.split(".")[-1], set())
                caller = self.symbol_at(path, line_of(node))
                if len(targets) == 1 and caller not in targets:
                    out[caller].append((next(iter(targets)), path, line_of(node)))
        return dict(out)

    def reachable(self, symbol: str, depth: int = 3) -> list[str]:
        """The symbol and everything it calls inside this repository, up to `depth` calls away."""
        seen, frontier = [symbol], [symbol]
        for _ in range(depth):
            frontier = [t for s in frontier for t, _, _ in self.call_graph.get(s, []) if t not in seen]
            seen += list(dict.fromkeys(frontier))
        return seen

    def text_reachable(self, symbol: str, depth: int = 3) -> str:
        return "\n".join(f.text for s in self.reachable(symbol, depth) for f in self.by_symbol.get(s, []))
