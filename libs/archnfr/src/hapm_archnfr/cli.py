"""`archnfr`: ArchAgent and NFR Agent from the command line. Reads repositories and ELK, writes only the workspace."""

import sys
from pathlib import Path

import typer

from hapm_archnfr import drafts, pipeline, triage
from hapm_archnfr.model import NFRS, Nfr, Settings, load_settings
from hapm_archnfr.runlog import RunLog

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)
drafts_app = typer.Typer(no_args_is_help=True, help="Review draft tickets. No command here contacts Jira.")
triage_app = typer.Typer(no_args_is_help=True, help="Accept or reject findings.")
app.add_typer(drafts_app, name="drafts")
app.add_typer(triage_app, name="triage")

CONFIG = typer.Option(None, "--config", help="Settings file. Default: config/archnfr.yaml, then the example.")
REPOS = typer.Option(None, "--repo", help="Only this repository. Can be repeated.")


def _fail(message: str) -> None:
    typer.echo(message, err=True)
    raise typer.Exit(1)


def _nfr(value: str) -> Nfr:
    for n in NFRS:
        if n == value:
            return n
    raise typer.BadParameter(f"choose one of {', '.join(NFRS)}")


def _world(settings: Settings, command: str, repos: list[str] | None) -> pipeline.World:
    log = RunLog(settings.out, command)
    world = pipeline.build_world(settings, log, repos)
    for repo, why in world.failures.items():
        typer.echo(f"skipped {repo}: {why}", err=True)
    return world


@app.command()
def doctor(config: Path | None = CONFIG) -> None:
    """Check repositories, rules, ELK and tools before a run."""
    checks = pipeline.doctor(load_settings(config))
    for name, ok, detail in checks:
        typer.echo(f"{'ok  ' if ok else 'FAIL'} {name}: {detail}")
    if not all(ok for _, ok, _ in checks):
        raise typer.Exit(1)


@app.command()
def extract(repo: list[str] | None = REPOS, config: Path | None = CONFIG) -> None:
    """Read the repositories and write facts, the system graph and a draft service catalog."""
    settings = load_settings(config)
    world = _world(settings, "extract", repo)
    for name, facts in world.facts.items():
        typer.echo(f"{name}: {len(facts)} facts at {world.shas[name][:12]}")
    typer.echo(
        f"{len(world.graph.cross_repo)} links between repositories, {len(world.graph.unresolved)} unresolved calls"
    )
    typer.echo(f"Draft catalog: {settings.out / 'service_catalog.draft.yaml'}")
    world.log.finish(repos=len(world.facts))


def _run_nfr(world: pipeline.World, nfr: Nfr, override: str | None) -> None:
    settings = world.settings
    try:
        result = pipeline.run_nfr(world, nfr, pipeline.pick_chat(settings, world.log), override)
    except pipeline.GateClosed as exc:
        _fail(f'{nfr} did not run: {exc}. Use --override "reason" to run it anyway; the report will say so.')
        return
    typer.echo(f"{nfr}: {len(result.findings)} findings, {len(result.drafts)} draft tickets")
    typer.echo(f"Summary: {settings.out / 'reports' / 'nfr' / nfr / 'summary.md'}")


@app.command()
def nfr(
    name: str = typer.Argument("stability", help="stability, consistency or scalability"),
    override: str | None = typer.Option(None, help="Reason for running before the previous stage passed its gate."),
    repo: list[str] | None = REPOS,
    config: Path | None = CONFIG,
) -> None:
    """Detect, rank and report risks for one NFR, and draft tickets."""
    wanted = _nfr(name)
    world = _world(load_settings(config), f"nfr {name}", repo)
    _run_nfr(world, wanted, override)
    world.log.finish(repos=len(world.facts))


def _run_arch(world: pipeline.World) -> None:
    reports = pipeline.run_arch(world, pipeline.pick_chat(world.settings, world.log))
    errors = sum(len(r.errors) for r in reports)
    low = min(r.coverage for r in reports)
    typer.echo(f"{len(reports)} documents, lowest evidence coverage {low:.0%}, {errors} validation errors")
    typer.echo(f"Validation: {world.settings.out / 'docs' / 'validation.md'}")
    if errors:
        raise typer.Exit(1)


@app.command()
def arch(repo: list[str] | None = REPOS, config: Path | None = CONFIG) -> None:
    """Write HLD and LLD for each repository and the system HLD, then validate them."""
    world = _world(load_settings(config), "arch", repo)
    _run_arch(world)
    world.log.finish(repos=len(world.facts))


@app.command()
def run(config: Path | None = CONFIG) -> None:
    """Everything for the enabled NFRs: facts, NFR reports, documents and the evaluation."""
    settings = load_settings(config)
    world = _world(settings, "run", None)
    for name in settings.enabled_nfrs:
        _run_nfr(world, name, None)
    _run_arch(world)
    world.log.finish(repos=len(world.facts))
    typer.echo(f"Evaluation: {pipeline.run_eval(settings)}")


@app.command("eval")
def evaluate(config: Path | None = CONFIG) -> None:
    """Write reports/poc_eval.md from the triage decisions, ratings and run logs."""
    typer.echo(str(pipeline.run_eval(load_settings(config))))


@triage_app.command("decide")
def triage_decide(
    finding: str,
    decision: str = typer.Argument(help="accept or reject"),
    reason: str = typer.Option(..., help="Why; used to tune the rules."),
    reviewer: str = typer.Option(..., help="Your name or team."),
    config: Path | None = CONFIG,
) -> None:
    """Record one decision. Editing triage/<nfr>.csv in a spreadsheet works too."""
    try:
        triage.decide(load_settings(config).out, finding, decision, reason, reviewer)
    except (KeyError, ValueError) as exc:
        _fail(str(exc))
    typer.echo(f"{finding}: {decision}")


@triage_app.command("list")
def triage_list(name: str = typer.Argument("stability"), config: Path | None = CONFIG) -> None:
    """Show findings that still need a decision."""
    rows = triage.read_csv(triage.triage_path(load_settings(config).out, _nfr(name)))
    for r in (r for r in rows if not r["decision"]):
        typer.echo(f"{r['id']}  risk {r['risk']}  {r['repo']}/{r['source']}  {r['title']}")


@drafts_app.command("list")
def drafts_list(config: Path | None = CONFIG) -> None:
    """Show draft tickets, highest risk first."""
    for d in sorted(drafts.load_drafts(load_settings(config).out), key=lambda d: -d["risk"]):
        typer.echo(f"{d['id']}  {d['status']}  risk {d['risk']}  {d['title']}")


def _decide(draft: str, approve: bool, by: str, reason: str, config: Path | None) -> None:
    try:
        drafts.decide_draft(load_settings(config).out, draft, approve, by, reason)
    except (KeyError, ValueError) as exc:
        _fail(str(exc))
    typer.echo(f"{draft}: {'approved' if approve else 'rejected'} by {by}")


@drafts_app.command("approve")
def drafts_approve(
    draft: str, by: str = typer.Option(..., help="Person who approves."), reason: str = "", config: Path | None = CONFIG
) -> None:
    """Approve a draft. It stays local until the nfr agent creates the issue behind its own gate."""
    _decide(draft, True, by, reason, config)


@drafts_app.command("reject")
def drafts_reject(
    draft: str,
    by: str = typer.Option(..., help="Person who rejects."),
    reason: str = typer.Option(..., help="Why."),
    config: Path | None = CONFIG,
) -> None:
    """Reject a draft. It is not written again."""
    _decide(draft, False, by, reason, config)


@app.command()
def specs(
    draft: str = typer.Argument(help="Approved draft, or the repository name with --finish."),
    finish: bool = typer.Option(False, "--finish", help="The repository's fixes are done; another may start."),
    config: Path | None = CONFIG,
) -> None:
    """Write requirements.md, design.md and tasks.md for an approved draft. One repository at a time."""
    out = load_settings(config).out
    try:
        if finish:
            drafts.finish_repo(out, draft)
            typer.echo(f"{draft} is finished")
        else:
            typer.echo(str(drafts.write_specs(out, draft)))
    except (KeyError, ValueError, PermissionError) as exc:
        _fail(str(exc))


def main() -> None:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to a code page that lacks → and ⚠
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    app()


if __name__ == "__main__":
    main()
