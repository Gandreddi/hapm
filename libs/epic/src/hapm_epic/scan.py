"""`epic scan`: read every repository once per commit and keep a short card and a search index of each.

One repository is in memory at a time per worker. A repository whose commit, extractors and rules are unchanged is
skipped, so a stopped scan continues where it was and a daily refresh reads only what changed. Read-only.

  workspace/kg/repos/<repo>/card.json    the full card (what people and agents see is the shortened copy in cards/)
  workspace/kg/repos/<repo>/index.json   names, interface facts and rule hits, enough to search without the source
  workspace/kg/scan_state.json           result of each repository: the place to continue from
"""

import hashlib
import json
import multiprocessing
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hapm_archnfr import extract as extractors
from hapm_archnfr.code import RepoCode
from hapm_archnfr.model import Settings, rules_dir, write_text
from hapm_archnfr.rules import Context, load_rules, run_rules
from hapm_archnfr.sources import RepoRef, head, read_repos_file, read_source

from hapm_epic import card as cards
from hapm_epic.model import EpicSettings, clean, now

# Facts that connect repositories or that an epic can name. Calls inside a repository stay out: they are most of the
# volume, and the repositories that matter are read in full afterwards.
INTERFACE = {
    "exposes", "calls_http", "publishes", "consumes", "config_setting", "maps_to", "reads", "writes", "has_project",
    "depends_on", "owned_by", "authenticates_with", "connects_to", "deploys", "runs_container",
}  # fmt: skip


@dataclass
class Result:
    repo: str
    status: str  # scanned | unchanged | failed
    sha: str = ""
    seconds: float = 0.0
    error: str = ""


def folder(settings: EpicSettings) -> Path:
    return settings.out / "kg"


def version() -> str:
    """Changes when the extractors, the card or a rule changes: old cards are then made again."""
    digest = hashlib.sha256(f"{extractors.VERSION}:{cards.VERSION}".encode())
    for path in sorted(rules_dir().rglob("*.yaml")):
        digest.update(path.read_text(encoding="utf-8").replace("\r\n", "\n").encode())
    return digest.hexdigest()[:12]


PER_WORKER = 10  # repositories a worker process reads before it is replaced


def write_compact(path: Path, data: Any) -> None:
    part = path.with_suffix(".part")
    write_text(part, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    part.replace(path)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def scan_one(ref: RepoRef, archnfr: Settings, kg: Path, key: str, force: bool = False) -> Result:
    """Card and index of one repository. A failure is a result, never an exception: the other repositories go on."""
    start = time.monotonic()
    target = kg / "repos" / ref.name
    try:
        old = {} if force or not (target / "card.json").exists() else read_json(target / "index.json") or {}
        done = old["sha"] if old.get("version") == key else None
        if done and head(ref) == done:
            return Result(ref.name, "unchanged", done, round(time.monotonic() - start, 1))
        src = read_source(ref, archnfr.out / "clones")
        if src.snapshot.sha == done:  # a plain folder has no commit to ask for first
            return Result(ref.name, "unchanged", done, round(time.monotonic() - start, 1))
        code = RepoCode(src.snapshot)
        facts = extractors.extract(code, src)
        hits = Counter(f.rule for f in run_rules(load_rules(), Context(code, facts), src.snapshot.sha))
        write_compact(target / "card.json", cards.build_card(code, facts, src))
        index = {
            "version": key,
            "repo": ref.name,
            "sha": src.snapshot.sha,
            "functions": [[f.symbol, f.file, f.line] for f in code.functions],
            "facts": [f.as_dict() for f in facts if f.edge in INTERFACE],
            "rules": dict(sorted(hits.items())),
            "files": len(src.snapshot.files),
        }
        write_compact(target / "index.json", index)  # last: its presence means that the card is complete
        return Result(ref.name, "scanned", src.snapshot.sha, round(time.monotonic() - start, 1))
    except Exception as exc:
        seconds = round(time.monotonic() - start, 1)
        return Result(ref.name, "failed", "", seconds, clean(f"{type(exc).__name__}: {exc}")[:200])


def scan(
    settings: EpicSettings, *, force: bool = False, only: list[str] | None = None, workers: int | None = None, done: Callable[[Result, int, int], None] | None = None
) -> list[Result]:  # fmt: skip
    """Scan all repositories of the list. Each result is recorded at once, so an interrupted scan loses nothing."""
    archnfr, kg, key = settings.archnfr(), folder(settings), version()
    refs = read_repos_file(archnfr.path(settings.repos_file))
    if only:
        unknown = set(only) - {r.name for r in refs}
        if unknown:
            raise ValueError(f"not in {settings.repos_file}: {', '.join(sorted(unknown))}")
        refs = [r for r in refs if r.name in only]
    state_file = kg / "scan_state.json"
    state: dict[str, Any] = read_json(state_file) or {"repos": {}}
    results: list[Result] = []

    def record(result: Result) -> None:
        results.append(result)
        row = {"status": result.status, "sha": result.sha, "seconds": result.seconds, "error": result.error, "at": now()}  # fmt: skip
        state["repos"][result.repo] = row
        write_compact(state_file, state)
        if done:
            done(result, len(results), len(refs))

    count = min(workers or settings.fleet.workers, len(refs))
    if count <= 1:
        for ref in refs:
            record(scan_one(ref, archnfr, kg, key, force))
    else:
        lost: list[RepoRef] = []
        # New processes for every batch give the memory of the syntax trees back. The pool's own `max_tasks_per_child`
        # does the same but can hang forever when it replaces a worker (python/cpython#115634).
        size = count * PER_WORKER
        for batch in (refs[i : i + size] for i in range(0, len(refs), size)):
            with ProcessPoolExecutor(count, mp_context=multiprocessing.get_context("spawn")) as pool:
                jobs = {pool.submit(scan_one, ref, archnfr, kg, key, force): ref for ref in batch}
                for job in as_completed(jobs):
                    try:
                        record(job.result())
                    except Exception:  # a worker process died, for example out of memory, and took the others with it
                        lost.append(jobs[job])
        for ref in lost:  # one process each, so that only the repository that is too big fails
            with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as alone:
                try:
                    record(alone.submit(scan_one, ref, archnfr, kg, key, force).result())
                except Exception as exc:
                    record(Result(ref.name, "failed", error=f"{type(exc).__name__}: {str(exc)[:150]}"))
    if not only:
        state["finished_at"] = now()
        state["version"] = key
        write_compact(state_file, state)
    return sorted(results, key=lambda r: r.repo)
