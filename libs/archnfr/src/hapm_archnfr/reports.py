"""NFR reports in Markdown: one per repository and one summary per NFR."""

import re
from collections import Counter

from hapm_archnfr.elk import Runtime
from hapm_archnfr.graph import RequestPath
from hapm_archnfr.model import OWNER_TBD, Finding
from hapm_archnfr.ranking import Catalog, EarsDraft
from hapm_archnfr.rules import Rule

TOP = 20


def cell(value: object) -> str:
    """Safe inside a Markdown table: one line, no pipes, no HTML, no links from repository text."""
    text = " ".join(str(value).split())
    return text.replace("&", "&amp;").replace("<", "&lt;").replace("|", "\\|").replace("`", "'")


def code(value: str, limit: int = 110) -> str:
    text = " ".join(value.split()).replace("`", "'").replace("|", "\\|")
    return f"`{text[:limit]}{'…' if len(text) > limit else ''}`" if text else ""


def _banner(nfr: str, runtime: Runtime, override: str | None) -> list[str]:
    lines = []
    if override:
        lines += [f"> **Stage gate overridden:** {cell(override)}", ""]
    if runtime.source == "off":
        lines += ["> No runtime evidence: ELK is not connected, so every finding is **static only**.", ""]
    else:
        lines += [f"> Runtime evidence: {runtime.source}, last {runtime.days} days.", ""]
    if nfr == "scalability":
        lines += ["> Code shows anti-patterns only. Capacity needs metrics and a load test.", ""]
    return lines


def _row(f: Finding) -> str:
    paths = ", ".join(f.paths) or "none"
    return (
        f"| {f.id} | {f.rule} | {cell(f.cite)} | {code(f.evidence)} | {paths} ({f.criticality}) | {cell(f.runtime)} "
        f"| {f.severity} | {f.risk} | {f.requirement} | {cell(f.tactic)} |"
    )


HEADER = [
    "| Finding | Rule | Code | Evidence | Request paths | Runtime | Severity | Risk | Requirement | Suggested tactic |",
    "|---|---|---|---|---|---|---|---|---|---|",
]


def rejected(f: Finding) -> bool:
    return f.review.get("verdict") == "reject"


def repo_report(
    nfr: str, repo: str, sha: str, findings: list[Finding], drafts: list[EarsDraft], rules: dict[str, Rule],
    catalog: Catalog, runtime: Runtime, override: str | None,
) -> str:  # fmt: skip
    live = [f for f in findings if not rejected(f)]
    out = [f"# {nfr.capitalize()}: {repo}", "", f"Commit `{sha[:12]}`. {len(live)} findings, highest risk first.", ""]
    out += _banner(nfr, runtime, override)
    if not live:
        out += ["No rule matched. This does not prove that the service meets the requirement.", ""]
    else:
        out += ["## Findings", "", *HEADER, *(_row(f) for f in live), ""]
    out += ["## Draft requirements", "", "| Requirement | EARS draft | Value | Observed |", "|---|---|---|---|"]
    out += [f"| {d.requirement} | {cell(d.text)} | {d.status} | {cell(d.observed) or 'none'} |" for d in drafts]
    if any(d.status == OWNER_TBD for d in drafts):
        out += ["", f"⚠ OWNER INPUT NEEDED: set the {OWNER_TBD} values in `nfr_catalog.yaml`."]
    reviewed = [f for f in live if f.review]
    if reviewed:
        out += [
            "",
            "## Model review",
            "",
            "| Finding | Verdict | Reason | Impact | Evidence |",
            "|---|---|---|---|---|",
        ]
        for f in reviewed:
            r = f.review
            cites = " ".join(r.get("evidence", []))
            out.append(
                f"| {f.id} | {r['verdict']} | {cell(r['reason'])} | {cell(r.get('impact', ''))} | {cell(cites)} |"
            )
    out += _rejected_section([f for f in findings if rejected(f)])
    used = sorted({f.rule for f in findings})
    if used:
        out += ["", "## Rules used", "", "| Rule | Why it matters | Known false positives |", "|---|---|---|"]
        out += [
            f"| {r} v{rules[r].version} | {cell(rules[r].rationale)} | {cell(rules[r].false_positives)} |" for r in used
        ]
    return "\n".join(out) + "\n"


def _rejected_section(findings: list[Finding]) -> list[str]:
    if not findings:
        return []
    out = ["", "## Rejected by the model review", "", "A person can still accept these in the triage file.", ""]
    out += ["| Finding | Code | Reason |", "|---|---|---|"]
    return out + [f"| {f.id} | {cell(f.cite)} | {cell(f.review['reason'])} |" for f in findings]


def summary(
    nfr: str, findings: list[Finding], repos: dict[str, str], paths: list[RequestPath], rules: list[Rule],
    runtime: Runtime, override: str | None,
) -> str:  # fmt: skip
    live = [f for f in findings if not rejected(f)]
    out = [f"# {nfr.capitalize()} summary", "", f"{len(live)} findings in {len({f.repo for f in live})} of {len(repos)} repositories.", ""]  # fmt: skip
    out += _banner(nfr, runtime, override)
    out += [f"## Top {min(TOP, len(live))} risks", "", "| # | Risk | Repository | Finding | Problem | Code | Paths | Runtime | Owner |", "|---|---|---|---|---|---|---|---|---|"]  # fmt: skip
    for i, f in enumerate(live[:TOP], 1):
        out.append(f"| {i} | {f.risk} | {f.repo} | {f.id} | {cell(f.title)} | {cell(f.cite)} | {', '.join(f.paths) or 'none'} ({f.criticality}) | {cell(f.runtime)} | {cell(f.owner)} |")  # fmt: skip
    counts = Counter((f.repo, f.rule) for f in live)
    used = [r for r in rules if any(rule == r.id for _, rule in counts)]
    out += ["", "## Findings by repository and rule", ""]
    if used:
        out += ["| Repository | " + " | ".join(r.id for r in used) + " | Total |", "|---" * (len(used) + 2) + "|"]
        for repo in sorted(repos):
            row = [counts[(repo, r.id)] for r in used]
            out.append(f"| {repo} | " + " | ".join(str(n or "·") for n in row) + f" | {sum(row)} |")
        out += ["", *(f"- {r.id}: {cell(r.title)}" for r in used)]
    else:
        out.append("No rule matched.")
    out += ["", "## Request paths", "", "| Path | Entry | Repositories | Reaches | Criticality | Basis |", "|---|---|---|---|---|---|"]  # fmt: skip
    for p in paths:
        ends = ", ".join(
            sorted({re.sub(r"^table:", "table ", e.to.split(":POST")[0].split(":GET")[0]) for e in p.ends})
        )
        out.append(f"| {p.id} | {p.entry_repo} {cell(p.entry)} | {' → '.join(p.repos)} | {cell(ends) or 'nothing found'} | {p.criticality} | {cell(p.basis)} |")  # fmt: skip
    if all(p.criticality != "critical" for p in paths):
        out += ["", "⚠ OWNER INPUT NEEDED: which request paths are critical for the business? List them under `critical_journeys` in `config/archnfr.yaml`."]  # fmt: skip
    return "\n".join(out) + "\n"
