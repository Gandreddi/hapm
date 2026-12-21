"""How long do `epic scan` and one epic take with many repositories? Uses made-up Git repositories in a temporary folder.

    uv run python -m scripts.fleet_perf --repos 150 --files 155 --workers 4

Half of the repositories are .NET, half Python. Each calls the next one over HTTP, every tenth uses one shared package.
The result depends on this machine and on how similar real repositories are, so measure again with real ones.
"""

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import yaml
from hapm_archnfr.model import ROOT
from hapm_archnfr.runlog import RunLog
from hapm_epic import context, fleet, planner, scan
from hapm_epic.model import EpicSettings, EpicState
from hapm_epic.vocab import load_vocabulary

EPIC = (
    "Placing an order must reserve stock, keep the reservation id with the order, and round the price to whole cents."
)


def name(i: int) -> str:
    return f"perf-{i:03d}"


def python_repo(i: int, count: int, files: int) -> dict[str, str]:
    out = {
        "pyproject.toml": f'[project]\nname = "{name(i)}"\nversion = "1.0.0"\ndependencies = ["fastapi", "httpx", "pytest"{", " + chr(34) + name(0) + chr(34) if i and i % 10 == 0 else ""}]\n',
        "svc/api.py": f'import httpx\nfrom fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/items/{{item_id}}")\ndef read_item(item_id: str) -> str:\n    return httpx.get(f"http://{name((i + 1) % count)}:8000/items/{{item_id}}", timeout=3).text\n',
        "tests/test_api.py": "import unittest\n",
        "README.md": f"# {name(i)}\n\nMade-up service number {i} for a speed test.\n",
    }
    for n in range(files - len(out)):
        body = "".join(f"\n\ndef task_{n}_{k}(value: int) -> int:\n    total = value + {k}\n    if total > {n}:\n        return task_{n}_{max(k - 1, 0)}(total - 1)\n    return total\n" for k in range(8))  # fmt: skip
        out[f"svc/part{n % 12}/module_{n}.py"] = f'"""Module {n}."""\n{body}'
    return out


def dotnet_repo(i: int, count: int, files: int) -> dict[str, str]:
    out = {
        "src/App.csproj": '<Project Sdk="Microsoft.NET.Sdk.Web">\n<PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>\n</Project>\n',
        "src/ItemsController.cs": f'using Microsoft.AspNetCore.Mvc;\n[Authorize]\n[Route("items")]\npublic class ItemsController : ControllerBase\n{{\n    private readonly HttpClient _http = new HttpClient();\n    [HttpGet("{{id}}")]\n    public async Task<string> Read(string id) {{ return await _http.GetStringAsync($"http://{name((i + 1) % count)}:8000/items/{{id}}"); }}\n}}\n',
        "tests/App.Tests/App.Tests.csproj": '<Project><PackageReference Include="xunit" Version="2.9.0" /></Project>\n',
        "README.md": f"# {name(i)}\n\nMade-up service number {i} for a speed test.\n",
    }
    for n in range(files - len(out)):
        body = "".join(f"    public int Step{n}_{k}(int value)\n    {{\n        var total = value + {k};\n        if (total > {n}) {{ return Step{n}_{max(k - 1, 0)}(total - 1); }}\n        return total;\n    }}\n" for k in range(8))  # fmt: skip
        out[f"src/Part{n % 12}/Worker{n}.cs"] = f"namespace App.Part{n % 12};\npublic class Worker{n}\n{{\n{body}}}\n"
    return out


def commit(folder: Path) -> None:
    git = ["git", "-C", str(folder), "-c", "user.name=perf", "-c", "user.email=perf@example.com", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false"]  # fmt: skip
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "state"]):
        subprocess.run([*git, *args], check=True, capture_output=True)  # noqa: S603


def make(base: Path, repos: int, files: int) -> Path:
    for i in range(repos):
        rows = dotnet_repo(i, repos, files) if i % 2 else python_repo(i, repos, files)
        for path, text in rows.items():
            target = base / name(i) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="\n")
        commit(base / name(i))
    shop = ROOT / "tests" / "fixtures" / "epic" / "repos"
    lines = [f"{name(i)} = {(base / name(i)).as_posix()}" for i in range(repos)]
    lines += [f"{p.name} = {p.as_posix()}" for p in sorted(shop.iterdir())]  # the repositories the epic is about
    listing = base / "repos.txt"
    listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return listing


class Peak:
    """Highest memory of this process and its workers, sampled twice a second. Needs psutil; without it: None."""

    def __init__(self) -> None:
        self.mb: int | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            import psutil
        except ImportError:
            return
        me = psutil.Process()
        while not self._stop.wait(0.5):
            total = 0
            for p in [me, *me.children(recursive=True)]:
                try:
                    total += p.memory_info().rss
                except psutil.Error:
                    continue
            self.mb = max(self.mb or 0, total // 1_048_576)

    def __enter__(self) -> "Peak":
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._stop.set()


def main() -> int:
    args = argparse.ArgumentParser()
    args.add_argument("--repos", type=int, default=150)
    args.add_argument("--files", type=int, default=155)
    args.add_argument("--workers", type=int, default=4)
    args.add_argument("--folder", type=Path, help="Keep the repositories here and use them again next time.")
    opt = args.parse_args()
    tmp = opt.folder or Path(tempfile.mkdtemp(prefix="fleet-perf-"))
    if (tmp / "ws").exists():
        shutil.rmtree(tmp / "ws")
    out: dict[str, Any] = {"repositories": opt.repos + 3, "files_each": opt.files, "workers": opt.workers, "cpus": os.cpu_count()}  # fmt: skip
    try:
        listing = tmp / "repos.txt"
        if not listing.exists():
            make(tmp, opt.repos, opt.files)
        data = yaml.safe_load((ROOT / "config" / "epic.example.yaml").read_text(encoding="utf-8"))
        settings = EpicSettings.model_validate({**data, "workspace": str(tmp / "ws"), "repos_file": str(listing)})

        def timed(label: str, run: Any) -> Any:
            start = time.monotonic()
            with Peak() as peak:
                result = run()
            out[label] = {"seconds": round(time.monotonic() - start, 1), "peak_mb": peak.mb}
            print(f"{label}: {out[label]}", flush=True)
            return result

        first = timed("first_scan", lambda: scan.scan(settings, workers=opt.workers))
        out["failed"] = [r.error for r in first if r.status == "failed"]
        summary = timed("cards_and_graph", lambda: fleet.publish(settings))
        out["graph"], out["links"] = summary["graph"], summary["links"]
        timed("refresh_nothing_changed", lambda: scan.scan(settings, workers=1))
        for i in range(3):
            (tmp / name(i) / "README.md").write_text(f"# {name(i)}\n\nChanged at {time.time()}.\n", encoding="utf-8")
            commit(tmp / name(i))
        again = timed("refresh_three_changed", lambda: scan.scan(settings, workers=1))
        out["read_again"] = sum(r.status == "scanned" for r in again)

        def plan() -> EpicState:
            vocab, log = load_vocabulary(settings), RunLog(settings.out / "epics", "perf")
            state = EpicState(epic_id="PERF-1", epic_text=EPIC, intent=planner.find_intent(EPIC))
            world, links = context.read_for(state, vocab, settings, log)
            context.build(state, world, vocab, settings, links=links)
            planner.refine(state, vocab, settings)
            return state

        state = timed("one_epic", plan)
        out["epic"] = {"read_in_full": sorted(state.repos), "planned": sorted({t.repo for t in state.plan})}
        sizes = [p.stat().st_size for p in (scan.folder(settings) / "cards").glob("*.json")]
        out["card_kb"] = {"largest": round(max(sizes) / 1024, 1), "average": round(sum(sizes) / len(sizes) / 1024, 1)}
        out["index_mb"] = round(sum(p.stat().st_size for p in (scan.folder(settings) / "repos").rglob("index.json")) / 1_048_576, 1)  # fmt: skip
    finally:
        if opt.folder is None:
            shutil.rmtree(tmp, onexc=lambda f, p, _: (os.chmod(p, stat.S_IWRITE), f(p)))  # Git objects are read-only
    print(json.dumps(out, indent=1))
    ok = not out["failed"] and out["epic"]["planned"] == ["shop-common", "shop-orders", "shop-stock"]
    return 0 if ok and out["read_again"] == 3 else 1


if __name__ == "__main__":
    sys.exit(main())
