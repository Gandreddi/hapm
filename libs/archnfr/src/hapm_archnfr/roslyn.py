"""Roslyn as a second opinion on tree-sitter findings in C#.

Roslyn confirms or disagrees; it never adds or removes a finding. A disagreement is shown to the reviewer.
"""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from hapm_archnfr.code import RepoCode
from hapm_archnfr.model import ROOT, Finding
from hapm_archnfr.runlog import RunLog

IMAGE = "hapm-archnfr-roslyn:1"
DLL = ROOT / "deploy" / "archnfr" / "roslyn" / "bin" / "Release" / "net8.0" / "roslyn-analyzer.dll"
RULES = ("STAB-NET-001", "STAB-NET-006")


class RoslynError(RuntimeError):
    pass


def _files(code: RepoCode) -> dict[str, str]:
    return {p: t for p, t in code.files.items() if p.endswith((".cs", ".csproj"))}


def run_dotnet(files: dict[str, str], dll: Path | None = None) -> dict[str, Any]:
    dll = dll or Path(os.environ.get("HAPM_ROSLYN_DLL", str(DLL)))
    dotnet = shutil.which("dotnet")
    if not dotnet or not dll.is_file():
        raise RoslynError(
            f"dotnet or {dll.name} is missing; build it with: dotnet build -c Release deploy/archnfr/roslyn"
        )
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        for name, text in files.items():
            target = (base / name).resolve()
            if not target.is_relative_to(base):
                raise RoslynError(f"unsafe path {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        # The analyser only parses the sources; nothing from the repository is built or executed.
        done = subprocess.run([dotnet, str(dll), str(base)], capture_output=True, timeout=600)  # noqa: S603
    if done.returncode != 0:
        raise RoslynError(done.stderr.decode("utf-8", "replace").strip()[:300])
    return dict(json.loads(done.stdout.decode("utf-8")))


def run_sandbox(files: dict[str, str]) -> dict[str, Any]:
    from hapm_config.models import SentinelEngines
    from hapm_sentinel.engines.runner import SandboxRunner

    command = "dotnet /opt/roslyn-analyzer/roslyn-analyzer.dll . > roslyn.json"
    result = SandboxRunner(SentinelEngines())._run(IMAGE, command, files, "roslyn.json", 600, 2048)
    if result.status != "ok" or result.data is None:
        raise RoslynError(f"{result.status}: {result.error}")
    return result.data


def apply(findings: list[Finding], answer: dict[str, Any]) -> tuple[int, int]:
    """(confirmed, disagreed) after marking the findings of one repository."""
    agrees = {(r["rule"], r["file"], r["line"]) for r in answer["findings"]}
    looked_at = {(r["rule"], r["file"], r["line"]) for r in answer["checked"]}
    confirmed = disagreed = 0
    for f in findings:
        key = (f.rule, f.file, f.line)
        if key in agrees:
            f.confirmed_by = ["tree-sitter", "roslyn"]
            confirmed += 1
        elif key in looked_at:
            f.confirmed_by = ["tree-sitter", "roslyn disagrees"]
            disagreed += 1
    return confirmed, disagreed


def confirm(findings: list[Finding], codes: dict[str, RepoCode], mode: str, log: RunLog) -> None:
    for repo, code in codes.items():
        mine = [f for f in findings if f.repo == repo and f.rule in RULES and f.file.endswith(".cs")]
        if not mine:
            continue
        try:
            with log.tool("roslyn", repo=repo, mode=mode) as info:
                answer = run_dotnet(_files(code)) if mode == "dotnet" else run_sandbox(_files(code))
                info["confirmed"], info["disagreed"] = apply(mine, answer)
        except (RoslynError, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
            continue  # logged with its error type; the findings stay, confirmed by tree-sitter only
