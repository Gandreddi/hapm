"""`epic`: plan an epic across repositories, run DevAgent wave by wave, and report. Approvals happen in the portal."""

import os
import sys
import time
from collections.abc import Mapping
from pathlib import Path

import typer
import yaml
from hapm_archnfr.model import ROOT, write_text
from hapm_archnfr.pipeline import pick_chat
from hapm_archnfr.runlog import RunLog
from hapm_config import load_project

from hapm_epic import context, fanout, fleet, harness, planner, replay, scan, tracker, vocab
from hapm_epic.model import EpicSettings, EpicState, clean, load_epic_settings, load_state, save_state

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)
vocab_app = typer.Typer(no_args_is_help=True, help="Check, propose and approve concepts.")
app.add_typer(vocab_app, name="vocab")

CONFIG = typer.Option(None, "--config", help="Settings file. Default: config/epic.yaml, then the example.")


def _fail(message: str) -> None:
    typer.echo(message, err=True)
    raise typer.Exit(1)


@vocab_app.command("check")
def vocab_check(config: Path | None = CONFIG) -> None:
    """Validate the vocabulary files and show what is approved."""
    v = vocab.load_vocabulary(load_epic_settings(config))
    for c in v.concepts.values():
        typer.echo(f"{c.status:<10} {c.id:<14} {c.prefLabel} (owner {c.owner})")
    typer.echo(f"Version {v.version}. Only active concepts are used.")


@vocab_app.command("propose")
def vocab_propose(
    text_file: list[Path] | None = typer.Option(None, "--text", help="Exported ticket text. Can be repeated."),
    config: Path | None = CONFIG,
) -> None:
    """Write candidate concepts from code names and ticket text. They are drafts until an owner approves them."""
    settings = load_epic_settings(config)
    names: Mapping[str, vocab.Named]
    if (scan.folder(settings) / "scan_state.json").exists():
        names = fleet.load_fleet(settings).names
    else:
        names = context.read_world(settings, RunLog(settings.out / "epics", "vocab propose")).codes
    texts = [p.read_text(encoding="utf-8") for p in text_file or []]
    rows = vocab.propose(vocab.load_vocabulary(settings), names, texts)
    path = settings.out / "vocab_candidates.yaml"
    head = "# Candidates, most frequent first. Copy the useful ones into vocab/concepts.yaml without `seen`,\n# fix the wording, set an owner, then run `epic vocab approve`.\n"  # fmt: skip
    write_text(path, head + yaml.safe_dump(rows, sort_keys=False, allow_unicode=True))
    typer.echo(f"{len(rows)} candidates: {path}")


@vocab_app.command("approve")
def vocab_approve(
    concept: str,
    by: str = typer.Option(..., "--by", help="Name of the owner who approves."),
    file: Path = typer.Option(ROOT / "vocab" / "concepts.yaml", "--file"),
) -> None:
    """Set one draft concept to active."""
    try:
        vocab.approve(file, concept, by)
    except (KeyError, ValueError) as exc:
        _fail(str(exc))
    typer.echo(f"{concept} is active, approved by {by}")


@app.command("scan")
def scan_command(
    repo: list[str] | None = typer.Option(None, "--repo", help="Only this repository. Can be repeated."),
    force: bool = typer.Option(False, "--force", help="Read every repository again, also unchanged ones."),
    workers: int | None = typer.Option(None, "--workers", help="Default: fleet.workers in the settings."),
    config: Path | None = CONFIG,
) -> None:
    """Read every repository once and write its card, then the graph of all repositories. Uses no model."""
    settings = load_epic_settings(config)
    start = time.monotonic()

    def show_one(r: scan.Result, number: int, total: int) -> None:
        typer.echo(f"{number}/{total} {r.repo}: {r.status} {r.seconds:.1f} s {r.error}".rstrip())

    try:
        results = scan.scan(settings, force=force, only=repo or None, workers=workers, done=show_one)
    except ValueError as exc:
        _fail(str(exc))
        return
    summary = fleet.publish(settings)
    failed = [r for r in results if r.status == "failed"]
    typer.echo(f"{summary['repositories']} cards, links {summary['links']}, graph {summary['graph']}, Sentinel {summary['sentinel']}")  # fmt: skip
    typer.echo(f"DevAgent can work in {len(summary['ready_for_dev_agent'])} of them. {time.monotonic() - start:.0f} s. Folder: {scan.folder(settings)}")  # fmt: skip
    if failed:
        _fail(
            f"{len(failed)} repositories could not be read. Run the command again to try only those and changed ones."
        )


@app.command("card")
def card_command(repo: str, config: Path | None = CONFIG) -> None:
    """Show the short context of one repository."""
    path = scan.folder(load_epic_settings(config)) / "cards" / f"{repo}.md"
    if not path.exists():
        _fail(f"{repo} has no card: run `uv run epic scan`")
    typer.echo(path.read_text(encoding="utf-8"))


@app.command("impact")
def impact_command(
    repo: str, depth: int = typer.Option(fleet.MAX_DEPTH, "--depth", min=1, max=10), config: Path | None = CONFIG
) -> None:
    """Which repositories depend on this one, directly or through others."""
    everything = fleet.load_fleet(load_epic_settings(config))
    if repo not in everything.cards:
        _fail(f"{repo} has no card: run `uv run epic scan`")
    rows = fleet.impact(everything.links, [repo], depth)
    for x in rows:
        typer.echo(f"{'  ' * (x['depth'] - 1)}{x['repo']}: {x['via']} [{x['source']}] {x['confidence']}")
    typer.echo(f"{len(rows)} of {len(everything.cards)} repositories depend on {repo}.")


@app.command("shortlist")
def shortlist_command(text: str, config: Path | None = CONFIG) -> None:
    """Which repositories an epic would read in full, and why. Reads the scan only."""
    settings = load_epic_settings(config)
    found = fleet.shortlist(text, vocab.load_vocabulary(settings), settings, fleet.load_fleet(settings))
    for r in found.repos:
        typer.echo(f"{r['score']:.2f} {r['repo']}: {r['why']}")
    for note in found.notes:
        typer.echo(f"? {note}")
    typer.echo(f"{len(found.repos)} repositories, {found.seconds} s")


@app.command("graph")
def graph_command(
    out: Path = typer.Option(..., "--out", help="File to write: .html, .graphml or .json."),
    config: Path | None = CONFIG,
) -> None:
    """Export the knowledge graph of all repositories. It holds company information: keep it out of Git."""
    from hapm_sentinel import export

    nodes, edges, _ = fleet.ontology_graph(fleet.load_fleet(load_epic_settings(config)))
    rows = list(nodes.values())
    if out.suffix == ".html":
        text = export.to_html(rows, edges, load_project().sentinel.export.html_node_limit, "Repositories")
    elif out.suffix == ".graphml":
        text = export.to_graphml(rows, edges)
    elif out.suffix == ".json":
        text = export.to_json(rows, edges)
    else:
        _fail("--out must end in .html, .graphml or .json")
        return
    write_text(out, text)
    typer.echo(f"{len(rows)} nodes, {len(edges)} edges: {out}")


@app.command("harness")
def harness_command(config: Path | None = CONFIG) -> None:
    """Check that the agents have only the tools, limits and feedback that config/epic/harness.yaml declares."""
    settings = load_epic_settings(config)
    settings.out.mkdir(parents=True, exist_ok=True)
    checks = harness.verify(settings, load_project().sandbox)
    for c in checks:
        typer.echo(f"{'ok  ' if c['ok'] else 'FAIL' if c['blocking'] else 'note'} {c['check']}: {c['detail']}")
    if harness.gaps(checks):
        raise typer.Exit(1)


@app.command()
def plan(epic_id: str, text: str, config: Path | None = CONFIG) -> None:
    """Draft impact map, requirements and plan on this machine. Creates no packs, issues or pull requests."""
    settings = load_epic_settings(config)
    if (settings.epic_dir(epic_id) / "state.json").exists() and load_state(settings, epic_id).approvals:
        _fail(f"{epic_id} already has an approved plan; use a new epic id")
    log = RunLog(settings.epic_dir(epic_id), "epic plan")
    state = EpicState(epic_id=epic_id, epic_text=clean(text))
    state.intent = planner.find_intent(state.epic_text)
    v = vocab.load_vocabulary(settings)
    try:
        world, links = context.read_for(state, v, settings, log)
    except fleet.ScanNeeded as exc:
        _fail(str(exc))
        return
    context.build(state, world, v, settings, chat=pick_chat(settings.archnfr(), log), links=links)
    planner.refine(state, v, settings)
    context.write_outputs(state, settings)
    planner.write_outputs(state, settings)
    save_state(settings, state)
    log.finish(repos=len(world.facts))
    for t in state.plan:
        typer.echo(f"wave {t.wave} {t.task_id} {t.risk_tier:<6} {t.title}")
    typer.echo(f"{len(state.impact)} places, {len(state.ears_requirements)} requirements, {len(state.open_questions)} open questions")  # fmt: skip
    typer.echo(f"Folder: {settings.epic_dir(epic_id)}. To get approvals and packs, run the epic agent in the portal.")


def _platform() -> fanout.HttpPlatform:
    token = os.environ.get("HAPM_TOKEN", "")
    if not token:
        _fail("set HAPM_TOKEN to your own access token for the orchestrator API")
    api = os.environ.get("HAPM_ORCHESTRATOR_URL", "http://127.0.0.1:8002")
    github = os.environ.get("HAPM_GITHUB_MCP_URL", "http://127.0.0.1:8104/mcp")
    return fanout.HttpPlatform(api, github, lambda: token)


def show(done: fanout.Round, epic_id: str) -> None:
    for line in (*done.changed, *(f"started {s}" for s in done.started)):
        typer.echo(line)
    for line in done.waiting:
        typer.echo(f"waiting for a person: {line}")
    typer.echo(f"{epic_id}: all tasks are done" if done.finished else f"{epic_id}: wave {done.wave}")


def refresh_reports(epic_id: str, settings: EpicSettings) -> None:
    state = load_state(settings, epic_id)
    tracker.write_matrix(state, settings)
    tracker.write_report(state, settings)


@app.command("fanout")
def fanout_command(
    epic_id: str,
    watch: int = typer.Option(0, "--watch", help="Repeat every so many seconds until all tasks are done."),
    config: Path | None = CONFIG,
) -> None:
    """Start the DevAgent runs of the current wave and follow them."""
    settings, platform = load_epic_settings(config), _platform()
    last: tuple[list[str], int | None] | None = None
    while True:
        done = fanout.advance(epic_id, settings, platform)
        refresh_reports(epic_id, settings)
        if done.changed or done.started or (done.waiting, done.wave) != last:
            show(done, epic_id)
        last = done.waiting, done.wave
        if done.finished or not watch:
            return
        time.sleep(max(watch, 10))


@app.command()
def decide(
    epic_id: str,
    task_id: str,
    decision: str = typer.Argument(..., help="approved, changes or skipped"),
    by: str = typer.Option(..., "--by", help="Who decided."),
    comment: str = typer.Option("", "--comment", help="Required for `changes`."),
    config: Path | None = CONFIG,
) -> None:
    """Record a person's decision about a task, for example to go on without a blocked one."""
    settings = load_epic_settings(config)
    try:
        after = fanout.decide(epic_id, task_id, decision, by, comment, settings)
    except (KeyError, ValueError, FileNotFoundError) as exc:
        _fail(str(exc.args[0]))
        return
    refresh_reports(epic_id, settings)
    typer.echo(f"{task_id}: {decision}")
    if decision == "skipped" and after:
        typer.echo(f"These tasks were planned after it and can start now: {', '.join(after)}")


@app.command()
def report(epic_id: str, config: Path | None = CONFIG) -> None:
    """Rewrite the traceability matrix and the run report."""
    settings = load_epic_settings(config)
    refresh_reports(epic_id, settings)
    typer.echo((settings.out / "reports" / epic_id / "run_report.md").read_text(encoding="utf-8"))


@app.command("replay")
def replay_command(
    history: str = typer.Option(
        replay.DEFAULT, "--history", help="File with finished epics and the files they changed."
    ),
    config: Path | None = CONFIG,
) -> None:
    """Compare impact maps with the files that finished epics really changed."""
    settings = load_epic_settings(config)
    past, v = replay.load_history(replay.history_path(history)), vocab.load_vocabulary(settings)
    typer.echo(replay.report(past, replay.replay(past, settings, v), settings, v))


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    app()


if __name__ == "__main__":
    main()
