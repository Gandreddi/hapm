"""Compare the contracts of one repository before and after a change: routes, messages, tables, shared functions.

A contract is a set of named members (parameters, fields, columns). Losing one, or asking callers for more, breaks
it. What the comparison cannot read is reported as unverified; it never counts as unchanged.
"""

import ast
import hashlib
import re
import textwrap
from dataclasses import dataclass, field

from hapm_archnfr.code import Function, RepoCode, is_test
from hapm_archnfr.extract import extract
from hapm_archnfr.model import Fact
from hapm_archnfr.sources import Source
from hapm_codeintel.snapshot import Snapshot

DDL = re.compile(
    r"\b(DROP\s+(?:TABLE|COLUMN)|ALTER\s+(?:TABLE|COLUMN)|RENAME\s+(?:TABLE|COLUMN|TO)|CREATE\s+TABLE)\b", re.I
)


@dataclass
class Surface:
    members: dict[str, str] = field(default_factory=dict)  # "param sku" -> "required str", "field status" -> ""
    unread: str = ""  # hash of the code whose effect on the contract could not be read


@dataclass
class Report:
    breaking: list[str] = field(default_factory=list)
    compatible: list[str] = field(default_factory=list)  # additions: allowed only where contracts may change
    unverified: list[str] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)

    def blocked(self, may_change: bool) -> list[str]:
        """`may_change`: the task is high risk and an architect approved it."""
        if may_change:
            return []
        return [f"breaks a contract: {b}" for b in self.breaking] + [
            f"changes a contract: {c}" for c in self.compatible
        ]


def _hash(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()[:12]


def _python(fn: Function) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    try:
        node = ast.parse(textwrap.dedent(fn.text)).body[0]
    except (SyntaxError, IndexError):
        return None
    return node if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) else None


def _params(node: ast.FunctionDef | ast.AsyncFunctionDef, prefix: str = "param ") -> dict[str, str]:
    args = node.args
    positional = [*args.posonlyargs, *args.args]
    optional = {a.arg for a in positional[len(positional) - len(args.defaults) :]} if args.defaults else set()
    optional |= {a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is not None}
    out = {}
    for a in [*positional, *args.kwonlyargs]:
        if a.arg not in ("self", "cls"):
            kind = ast.unparse(a.annotation) if a.annotation else "any"
            out[f"{prefix}{a.arg}"] = f"{'optional' if a.arg in optional else 'required'} {kind}"
    return out


def _dict_keys(node: ast.expr | None) -> list[str] | None:
    if isinstance(node, ast.Dict) and all(isinstance(k, ast.Constant) for k in node.keys):
        return [str(k.value) for k in node.keys if isinstance(k, ast.Constant)]
    return None


def _returned(code: RepoCode, node: ast.FunctionDef | ast.AsyncFunctionDef, depth: int = 2) -> list[str] | None:
    """Keys of the returned dictionary, following a call to one function of this repository."""
    keys: list[str] = []
    returns = [n for n in ast.walk(node) if isinstance(n, ast.Return) and n.value is not None]
    for r in returns:
        found = _dict_keys(r.value)
        if found is None and depth and isinstance(r.value, ast.Call):
            name = ast.unparse(r.value.func).split(".")[-1]
            targets = [f for f in code.functions if f.symbol.split(".")[-1] == name and f.language == "python"]
            inner = _python(targets[0]) if len(targets) == 1 else None
            found = _returned(code, inner, depth - 1) if inner else None
        if found is None:
            return None
        keys += found
    return sorted(set(keys))


def _handler(code: RepoCode, fact: Fact) -> Surface:
    fns = code.by_symbol.get(fact.from_, [])
    if not fns:
        return Surface(unread=_hash(code.snapshot.files.get(fact.file or "", "")))
    fn = fns[0]
    node = _python(fn) if fn.language == "python" else None
    if node is None:
        return Surface(_dotnet_members(code, fn) if fn.language == "csharp" else {}, unread=_hash(fn.text))
    members, keys = _params(node), _returned(code, node)
    if keys is None:
        return Surface(members, unread=_hash("".join(f.text for s in code.reachable(fn.symbol) for f in code.by_symbol.get(s, []))))  # fmt: skip
    return Surface({**members, **{f"field {k}": "" for k in keys}})


def _dotnet_members(code: RepoCode, fn: Function) -> dict[str, str]:
    """Parameters of a C# method, and the properties of the parameter types declared in this repository."""
    out: dict[str, str] = {}
    m = re.search(r"\(([^()]*(?:\([^()]*\)[^()]*)*)\)", fn.text)
    for raw in (m.group(1) if m else "").split(","):
        p = re.match(r"\s*(?:\[[^\]]*\]\s*)*([\w.<>?\[\]]+)\s+(\w+)\s*(=.*)?$", raw)
        if not p:
            continue
        out[f"param {p.group(2)}"] = f"{'optional' if p.group(3) else 'required'} {p.group(1)}"
        name = re.escape(p.group(1).rstrip("?"))
        for text in code.files.values():
            if record := re.search(rf"\brecord\s+(?:struct\s+)?{name}\s*\(([^)]*)\)", text):
                for prop in re.finditer(r"([\w.<>?\[\]]+)\s+(\w+)\s*(?:=[^,]*)?(?:,|$)", record.group(1)):
                    out[f"param {p.group(2)}.{prop.group(2)}"] = f"required {prop.group(1)}"
            if cls := re.search(rf"\bclass\s+{name}\b[^{{]*\{{(.*?)^\s*\}}", text, re.S | re.M):
                for prop in re.finditer(r"public\s+([\w.<>?\[\]]+)\s+(\w+)\s*\{\s*get", cls.group(1)):
                    out[f"param {p.group(2)}.{prop.group(2)}"] = f"optional {prop.group(1)}"
    return out


def _message(code: RepoCode, fact: Fact) -> Surface:
    fns = code.by_symbol.get(fact.from_, [])
    node = _python(fns[0]) if fns and fns[0].language == "python" else None
    topic = fact.to.removeprefix("topic:")
    for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)) if node else []:
        if any(isinstance(a, ast.Constant) and a.value == topic for a in call.args):
            for arg in [*call.args, *(k.value for k in call.keywords)]:
                if (keys := _dict_keys(arg)) is not None:
                    return Surface({f"field {k}": "" for k in keys})
    text = fns[0].text if fns else code.snapshot.files.get(fact.file or "", "")
    return Surface(unread=_hash(text))


def _library(code: RepoCode) -> Surface:
    """Every public function. Removing one breaks users we may not know about."""
    out, unread = Surface(), []
    for fn in code.functions:
        short = fn.symbol.split(".")[-1]
        if any(p.startswith("_") and p != "__init__" for p in fn.symbol.split(".")):
            continue
        if fn.language == "python":
            node = _python(fn)
            if node is None:
                unread.append(fn.text)
                continue
            out.members[f"function {fn.symbol}"] = ast.unparse(node.returns) if node.returns else ""
            out.members |= _params(node, f"param {fn.symbol}.")
        elif fn.language == "csharp" and re.search(r"\bpublic\b", fn.text.split("{")[0]):
            out.members[f"function {fn.symbol}"] = ""
            out.members |= {k.replace("param ", f"param {fn.symbol}."): v for k, v in _dotnet_members(code, fn).items()}
        elif fn.language not in ("python", "csharp") and short[:1] != "_":
            unread.append(fn.text)
    out.unread = _hash("".join(unread)) if unread else ""
    return out


def surfaces(repo: str, sha: str, files: dict[str, str], library: bool) -> tuple[dict[str, Surface], set[str]]:
    """(contract id -> surface, routes of other services this code calls)."""
    snapshot = Snapshot.build(repo, sha, {p: t for p, t in files.items() if not is_test(p)}, [], 2_000_000)
    code = RepoCode(snapshot)
    out: dict[str, Surface] = {}
    calls: set[str] = set()
    for f in extract(code, Source(repo, snapshot)):
        if f.edge == "exposes":
            out[f"{repo}:{f.to}"] = _handler(code, f)
        elif f.edge == "publishes":
            new, old = _message(code, f), out.get(f.to)
            if old:  # several places publish it: readers can rely only on what all of them send
                new = Surface({k: v for k, v in new.members.items() if k in old.members}, old.unread + new.unread)
            out[f.to] = new
        elif f.edge == "maps_to":
            out.setdefault(f"db:{repo}:{f.to.removeprefix('table:')}", Surface()).members[f"entity {f.from_}"] = ""
        elif f.edge == "has_project" and library:
            out[f"lib:{f.to}"] = _library(code)
        elif f.edge == "calls_http":
            calls.add(f.to)
    columns = [f for f in extract(code, Source(repo, snapshot)) if f.edge == "has_column"] if out else []
    for f in columns:
        for surface in out.values():
            if f"entity {f.from_}" in surface.members:
                surface.members[f"column {f.from_}.{f.to}"] = str(f.attrs.get("type", ""))
    for surface in out.values():  # the class may be renamed freely; the table and its columns may not
        entities = [k for k in surface.members if k.startswith("entity ")]
        for k in entities:
            del surface.members[k]
        if entities:
            surface.members = {k.split(" ")[0] + " " + k.rpartition(".")[2]: v for k, v in surface.members.items()}
    return out, calls


def compare(repo: str, sha: str, before: dict[str, str], after: dict[str, str], protected: list[str]) -> Report:
    """`protected` are the contracts named in the context pack; every other contract found is compared too."""
    report = Report()
    library = any(c.startswith("lib:") for c in protected)
    old, old_calls = surfaces(repo, sha, before, library)
    new, new_calls = surfaces(repo, sha, after, library)
    for cid, was in sorted(old.items()):
        now = new.get(cid)
        if now is None:
            report.breaking.append(f"{cid} is gone")
            continue
        report.checked.append(cid)
        _members(cid, was.members, now.members, report)
        if was.unread != now.unread:
            report.unverified.append(
                f"{cid}: part of this contract cannot be read from the code, and that code changed"
            )
    report.compatible += [f"{cid} is new" for cid in sorted(set(new) - set(old))]
    for path, text in sorted(after.items()):
        added = "\n".join(x for x in text.splitlines() if x not in before.get(path, "").splitlines())
        for statement in sorted({" ".join(m.group(1).upper().split()) for m in DDL.finditer(added)}):
            target = report.compatible if statement.startswith("CREATE") else report.breaking
            target.append(f"{path} contains a new {statement} statement")
    known = {c.split(":", 1)[0] for c in protected if not c.startswith(("topic:", "lib:", "db:"))}
    for call in sorted(new_calls - old_calls):
        if call.split(":")[0] in known:
            report.unverified.append(f"new call to {call}: check that this route exists")
    for cid in protected:
        if cid not in old and cid not in new and cid.startswith(("topic:", "lib:", "db:")) is False:
            provider = cid.split(":", 1)[0]
            if provider == repo:
                report.unverified.append(f"{cid} was not found in the code")
    return report


def _members(cid: str, was: dict[str, str], now: dict[str, str], report: Report) -> None:
    for name, value in was.items():
        if name not in now:
            report.breaking.append(f"{cid} loses {name}")
        elif now[name] != value:
            relaxed = value.startswith("required ") and now[name] == value.replace("required ", "optional ", 1)
            change = f"{cid}: {name} changes from {value or 'nothing'} to {now[name] or 'nothing'}"
            (report.compatible if relaxed else report.breaking).append(change)
    for name in sorted(set(now) - set(was)):
        # A new function brings its own parameters; only new demands on existing callers break them.
        owner = f"function {name.removeprefix('param ').rpartition('.')[0]}"
        demands = name.startswith("param ") and now[name].startswith("required ") and not (owner in now and owner not in was)  # fmt: skip
        (report.breaking if demands else report.compatible).append(
            f"{cid} gains {'the required ' if demands else ''}{name}"
        )
