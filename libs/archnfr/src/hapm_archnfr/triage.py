"""Human decisions: the triage checklist, the traceability matrix, stage gates and the POC evaluation."""

import csv
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hapm_archnfr.model import NFRS, Finding, Nfr, Settings, write_text

TRIAGE_COLUMNS = [
    "id", "repo", "rule", "title", "source", "evidence", "risk", "runtime", "confirmed_by", "model_review", "decision", "reason",
    "reviewer", "decided_at",
]  # fmt: skip
MATRIX_COLUMNS = [
    "nfr", "requirement", "ears", "service", "finding", "rule", "source", "sha", "evidence", "runtime", "risk", "status",
]  # fmt: skip
DECISIONS = ("accept", "reject")


def _safe(value: Any) -> str:
    """Spreadsheets run cells that start like a formula."""
    text = " ".join(str(value).split())
    return f"'{text}" if text.startswith(("=", "+", "-", "@")) else text


def write_csv(path: Path, columns: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:  # the BOM lets Excel detect UTF-8
        writer = csv.DictWriter(fh, columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows({k: _safe(r.get(k, "")) for k in columns} for r in rows)


def read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def triage_path(out: Path, nfr: str) -> Path:
    return out / "triage" / f"{nfr}.csv"


def decisions(out: Path, nfr: str) -> dict[str, dict[str, str]]:
    rows = {r["id"]: r for r in read_csv(triage_path(out, nfr)) if r["decision"].strip()}
    for r in rows.values():
        r["decision"] = r["decision"].strip().lower()
        if r["decision"] not in DECISIONS:
            raise ValueError(f"triage/{nfr}.csv: {r['id']}: decision must be accept or reject, not {r['decision']!r}")
    return rows


def write_triage(out: Path, nfr: str, findings: list[Finding]) -> None:
    """Refresh the checklist. Earlier decisions are kept, including those on findings that are now gone."""
    old = decisions(out, nfr)
    rows = []
    for f in findings:
        row: dict[str, Any] = {
            "id": f.id,
            "repo": f.repo,
            "rule": f.rule,
            "title": f.title,
            "source": f"{f.file}#L{f.line}",
            "evidence": f.evidence,
            "risk": f.risk,
            "runtime": f.runtime,
            "confirmed_by": ", ".join(f.confirmed_by),
            "model_review": f.review.get("verdict", "not reviewed"),
        }
        kept = old.pop(f.id, {})
        rows.append(row | {k: kept.get(k, "") for k in ("decision", "reason", "reviewer", "decided_at")})
    write_csv(triage_path(out, nfr), TRIAGE_COLUMNS, rows + list(old.values()))


def decide(out: Path, finding_id: str, decision: str, reason: str, reviewer: str) -> None:
    if decision not in DECISIONS:
        raise ValueError("decision must be accept or reject")
    if not reason.strip() or not reviewer.strip():
        raise ValueError("a decision needs a reason and a reviewer")
    for nfr in NFRS:
        rows = read_csv(triage_path(out, nfr))
        for r in rows:
            if r["id"] == finding_id:
                r.update(decision=decision, reason=reason, reviewer=reviewer)
                r["decided_at"] = datetime.now(UTC).isoformat(timespec="seconds")
                write_csv(triage_path(out, nfr), TRIAGE_COLUMNS, [dict(x) for x in rows])
                return
    raise KeyError(f"no finding {finding_id} in the triage files")


def write_matrix(
    out: Path, nfr: str, findings: list[Finding], ears: dict[tuple[str, str], str], repos: set[str]
) -> None:
    """NFR -> EARS requirement -> service -> code -> evidence -> status. Other NFRs' rows are kept."""
    path = out / "traceability" / "nfr_matrix.csv"
    decided = decisions(out, nfr)
    previous = read_csv(path)
    current = {f.id for f in findings}
    rows: list[dict[str, Any]] = [r for r in previous if r["nfr"] != nfr]
    for f in findings:
        choice = decided.get(f.id, {}).get("decision")
        status = {"accept": "accepted", "reject": "rejected"}.get(choice or "", "open")
        rows.append(
            {
                "nfr": nfr,
                "requirement": f.requirement,
                "ears": ears[(f.requirement, f.repo)],
                "service": f.repo,
                "finding": f.id,
                "rule": f.rule,
                "source": f"{f.file}#L{f.line}",
                "sha": f.sha,
                "evidence": f.evidence,
                "runtime": f.runtime,
                "risk": f.risk,
                "status": status,
            }
        )
    for r in previous:  # analysed again and no longer detected
        if r["nfr"] == nfr and r["finding"] not in current:
            rows.append({**r, "status": "fixed"} if r["service"] in repos and r["status"] != "rejected" else r)
    write_csv(path, MATRIX_COLUMNS, rows)


def precision(out: Path, nfr: str) -> tuple[int, int, dict[str, tuple[int, int]]]:
    """(accepted, reviewed, rule -> (accepted, reviewed)) from human decisions only."""
    rules: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in decisions(out, nfr).values():
        rules[r["rule"]][1] += 1
        rules[r["rule"]][0] += r["decision"] == "accept"
    return (
        sum(a for a, _ in rules.values()),
        sum(n for _, n in rules.values()),
        {k: (a, n) for k, (a, n) in rules.items()},
    )


def ratings(out: Path) -> list[tuple[float, float]]:
    return [
        (float(r["hld"]), float(r["lld"]))
        for r in read_csv(out / "triage" / "doc_ratings.csv")
        if r["hld"] and r["lld"]
    ]


def stage_gate(settings: Settings, nfr: Nfr) -> tuple[bool, str]:
    """Stability runs first. Each later NFR needs the previous one to pass its precision gate."""
    position = NFRS.index(nfr)
    if position == 0:
        return True, "first stage"
    before = NFRS[position - 1]
    accepted, reviewed, _ = precision(settings.out, before)
    need = settings.gates
    if reviewed < need.min_reviewed:
        return False, f"{before} has {reviewed} reviewed findings; {need.min_reviewed} are needed"
    share = accepted / reviewed
    ok = share >= need.precision
    return ok, f"{before} precision is {share:.0%} on {reviewed} reviewed findings (needs {need.precision:.0%})"


def poc_eval(settings: Settings, runs: list[dict[str, Any]], coverage: dict[str, float], questions: int) -> Path:
    """reports/poc_eval.md. A metric nobody has measured is reported as not measured."""
    out, g = settings.out, settings.gates
    lines = [
        "# POC evaluation",
        "",
        f"Generated {datetime.now(UTC):%Y-%m-%d %H:%M} UTC. Human decisions come from `triage/`.",
        "",
    ]
    lines += ["## Precision", "", "| NFR | Accepted | Reviewed | Precision | Gate |", "|---|---|---|---|---|"]
    detail = []
    for nfr in NFRS:
        accepted, reviewed, rules = precision(out, nfr)
        if not reviewed:
            lines.append(f"| {nfr} | 0 | 0 | not measured | needs {g.min_reviewed} reviewed findings |")
            continue
        share = accepted / reviewed
        ok = share >= g.precision and reviewed >= g.min_reviewed
        lines.append(f"| {nfr} | {accepted} | {reviewed} | {share:.0%} | {'pass' if ok else 'not passed'} (≥ {g.precision:.0%}, {g.min_reviewed}+ reviewed) |")  # fmt: skip
        for rule, (a, n) in sorted(rules.items()):
            detail.append(f"| {rule} | {a} | {n} | {a / n:.0%} | {'keep' if a / n >= g.precision else 'fix or drop'} |")
    if detail:
        lines += ["", "| Rule | Accepted | Reviewed | Precision | Action |", "|---|---|---|---|---|", *detail]
    lines += ["", "## Recall on known incidents", ""]
    incidents = read_csv(out / "triage" / "incidents.csv")
    if incidents:
        found = {(r["repo"], r["rule"]) for n in NFRS for r in read_csv(triage_path(out, n))}
        hit = [i for i in incidents if (i["repo"], i["rule"]) in found]
        lines.append(f"{len(hit)} of {len(incidents)} known incidents have a finding with the same root pattern ({len(hit) / len(incidents):.0%}).")  # fmt: skip
        lines += [f"- missed: {i['incident']} ({i['repo']}, {i['rule']})" for i in incidents if i not in hit]
    else:
        lines.append("Not measured. Add `triage/incidents.csv` with the columns incident, repo, rule.")
    lines += ["", "## Time saved", ""]
    times = read_csv(out / "triage" / "baseline_hours.csv")
    if times:
        manual = sum(float(t["manual_hours"]) for t in times)
        agent = sum(float(t["agent_and_triage_hours"]) for t in times)
        lines.append(f"{manual - agent:.1f} hours on {len(times)} repositories ({manual:.1f} by hand, {agent:.1f} with the agent and triage).")  # fmt: skip
    else:
        lines.append("Not measured. Add `triage/baseline_hours.csv` with the columns repo, manual_hours, agent_and_triage_hours.")  # fmt: skip
    lines += ["", "## Documents", ""]
    rated = ratings(out)
    if rated:
        hld, lld = sum(h for h, _ in rated) / len(rated), sum(v for _, v in rated) / len(rated)
        ok = min(hld, lld) >= g.owner_rating
        lines.append(f"- Owner rating: HLD {hld:.1f}, LLD {lld:.1f} of 5 ({'pass' if ok else 'not passed'}, needs {g.owner_rating:.0f}).")  # fmt: skip
    else:
        lines.append(
            "- Owner rating: not measured. Add `triage/doc_ratings.csv` with the columns repo, hld, lld, rater."
        )
    if coverage:
        low = min(coverage.values())
        passed = "pass" if low >= g.evidence_coverage else "not passed"
        lines.append(f"- Evidence coverage: lowest document {low:.0%}, average {sum(coverage.values()) / len(coverage):.0%} ({passed}, needs {g.evidence_coverage:.0%}).")  # fmt: skip
        lines.append(f"- Open questions for owners: {questions}.")
    else:
        lines.append("- Evidence coverage: not measured. Run `archnfr arch` first.")
    lines += ["", "## Cost and run time", "", "| Run | Command | Seconds | Model calls | Tokens | Cost (USD) |", "|---|---|---|---|---|---|"]  # fmt: skip
    for r in runs[-10:]:
        lines.append(f"| {r['run_id']} | {r['command']} | {r['seconds']} | {r['llm_calls']} | {r['tokens']} | {r['cost_usd']} |")  # fmt: skip
    path = out / "reports" / "poc_eval.md"
    write_text(path, "\n".join(lines) + "\n")
    return path
