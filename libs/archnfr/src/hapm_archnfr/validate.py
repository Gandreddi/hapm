"""Validator: re-reads the finished Markdown and checks it against the facts and the code at the recorded commit.

It does not trust the writer. Citations must resolve to a real line, diagram edges must match a cited fact,
and the text must hold no secret or e-mail address. Mermaid is rendered with `mmdc` when it is installed.
"""

import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from hapm_codeintel.secrets import contains_secret

from hapm_archnfr.arch import CITE
from hapm_archnfr.model import OWNER_INPUT, Fact, Finding

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")
FLOW_NODE = re.compile(r'^\s*(n\d+)(?:\[/"|\[\("|\(\["|\(\("|\[")(.+?)(?:"/\]|"\)\]|"\]\)|"\)\)|"\])\s*$')
FLOW_EDGE = re.compile(r'^\s*(n\d+) -->\|"(.*)"\| (n\d+)\s*$')
SEQ_HEAD = re.compile(r"^\s*participant (p\d+) as (.+)$")
SEQ_STEP = re.compile(r"^\s*(p\d+)->>(p\d+): (.*)$")


@dataclass
class DocReport:
    name: str
    statements: int = 0
    cited: int = 0
    questions: int = 0
    elements: int = 0  # diagram nodes and edges
    verified: int = 0
    rendered: int = 0
    diagrams: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def coverage(self) -> float:
        return self.cited / self.statements if self.statements else 1.0


def _diagrams(text: str) -> list[str]:
    return re.findall(r"^```mermaid\n(.*?)^```", text, re.S | re.M)


def _words(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Za-z0-9]+", text) if len(w) > 1}


def _supports(facts: list[Fact], label: str, targets: list[str]) -> bool:
    """The edge's label or target must come from a fact at the cited line."""
    for f in facts:
        known = _words(f"{f.from_} {f.to} {f.edge} {f.repo} {f.attrs.get('host', '')} {f.attrs.get('path', '')}")
        known |= {"calls"} if f.edge == "calls_http" else set()
        if _words(label) <= known or any(_words(t) and _words(t) <= known for t in targets):
            return True
    return False


def _check_diagram(body: str, facts: dict[str, list[Fact]], report: DocReport) -> None:
    cite, names = "", {}
    used: set[str] = set()
    for raw in body.splitlines()[1:]:
        line = raw.strip()
        if line.startswith("%%"):
            cite = line.removeprefix("%%").strip()
            if cite not in facts:
                report.errors.append(f"diagram cites {cite}, which no fact supports")
            continue
        head = FLOW_NODE.match(raw) or SEQ_HEAD.match(raw)
        edge, step = FLOW_EDGE.match(raw), SEQ_STEP.match(raw)
        if head:
            names[head.group(1)] = head.group(2)
        elif edge or step:
            a, b, label = (edge.group(1), edge.group(3), edge.group(2)) if edge else step.groups()  # type: ignore[union-attr]
            report.elements += 1
            if a not in names or b not in names:
                report.errors.append(f"diagram edge uses an undefined node: {line}")
            elif not _supports(facts.get(cite, []), label, [names[b]]):
                report.errors.append(f"diagram edge has no matching fact at {cite}: {line}")
            else:
                report.verified += 1
                used |= {a, b}
            cite = ""
        elif re.match(r"^\w+ (\{|\|\|)", line) and body.startswith("erDiagram"):
            report.elements += 1
            entity = line.split()[0]
            if any(f.from_ == entity for f in facts.get(cite, [])):
                report.verified += 1
            else:
                report.errors.append(f"entity {entity} has no fact at {cite}")
        elif body.startswith("erDiagram") and line not in ("}", ""):
            column = line.split()[-1]
            report.elements += 1
            if any(f.edge == "has_column" and f.to == column for rows in facts.values() for f in rows):
                report.verified += 1
            else:
                report.errors.append(f"column {column} has no fact")
    report.elements += len(names)
    report.verified += len(used & set(names))
    for loose in set(names) - used:
        report.errors.append(f"diagram node {names[loose]} has no verified edge")


def _render(diagram: str, mmdc: str) -> str | None:
    """None when the diagram renders, otherwise the error."""
    with tempfile.TemporaryDirectory() as tmp:
        source, target = Path(tmp) / "d.mmd", Path(tmp) / "d.svg"
        source.write_text(diagram, encoding="utf-8")
        done = subprocess.run([mmdc, "-q", "-i", str(source), "-o", str(target)], capture_output=True, timeout=120)  # noqa: S603
        if done.returncode == 0 and target.exists():
            return None
        return done.stderr.decode("utf-8", "replace").strip()[:200] or "mmdc failed"


def validate(
    name: str, text: str, files: dict[str, dict[str, str]], facts: dict[str, list[Fact]], findings: list[Finding],
    render: bool = True,
) -> DocReport:  # fmt: skip
    """files: repository -> path -> text at the recorded commit."""
    report = DocReport(name)
    known = set(facts) | {f.cite for f in findings}
    lengths: dict[tuple[str, str], int] = {}
    for cite in dict.fromkeys(CITE.findall(text)):
        repo, _, rest = cite[1:-1].partition("/")
        path, _, number = rest.rpartition("#L")
        if (repo, path) not in lengths:
            body = files.get(repo, {}).get(path)
            lengths[(repo, path)] = -1 if body is None else len(body.splitlines())
        if not 0 < int(number) <= max(lengths[(repo, path)], 1) or lengths[(repo, path)] < 0:
            report.errors.append(f"{cite} does not resolve")
        elif cite not in known:
            report.errors.append(f"{cite} is not the source of any fact or finding")
    prose = re.sub(r"^```.*?^```", "", text, flags=re.S | re.M)
    header = False
    for i, line in enumerate(prose.splitlines()):
        lines = prose.splitlines()
        if line.startswith("|"):
            follows = i + 1 < len(lines) and lines[i + 1].startswith("|---")
            header = follows or line.startswith("|---")
            if header:
                continue
        elif not line.startswith("- "):
            continue
        if OWNER_INPUT in line:
            report.questions += 1
            continue
        report.statements += 1
        report.cited += bool(CITE.search(line))
    if contains_secret(text):
        report.errors.append("the document contains a secret")
    if EMAIL.search(text):
        report.errors.append("the document contains an e-mail address")
    mmdc = shutil.which("mmdc") if render else None
    for diagram in _diagrams(text):
        report.diagrams += 1
        _check_diagram(diagram, facts, report)
        if mmdc:
            problem = _render(diagram, mmdc)
            if problem:
                report.errors.append(f"Mermaid does not render: {problem}")
            else:
                report.rendered += 1
    return report


def report_text(reports: list[DocReport]) -> str:
    out = ["# Document validation", "", "| Document | Evidence coverage | Diagram elements verified | Diagrams rendered | Owner questions | Errors |", "|---|---|---|---|---|---|"]  # fmt: skip
    for r in reports:
        rendered = f"{r.rendered} of {r.diagrams}" if r.rendered or not r.diagrams else "not checked (mmdc missing)"
        out.append(f"| {r.name} | {r.coverage:.0%} ({r.cited} of {r.statements}) | {r.verified} of {r.elements} | {rendered} | {r.questions} | {len(r.errors)} |")  # fmt: skip
    problems = [f"- {r.name}: {e}" for r in reports for e in r.errors]
    return "\n".join([*out, "", *(["## Errors", "", *problems] if problems else ["No errors."])]) + "\n"
