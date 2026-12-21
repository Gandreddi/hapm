"""Read repositories at one commit, never writing to them.

A source is a local clone, a Git URL (cloned under the workspace) or a plain folder. Files come from
`git archive`, so uncommitted edits are ignored, nothing is truncated and the SHA is exact. Secrets are
redacted here, before any extractor, report or model sees the text.
"""

import io
import re
import subprocess
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

from hapm_codeintel.secrets import redact_secrets
from hapm_codeintel.snapshot import Snapshot
from hapm_sentinel.sources import fixture_head

from hapm_archnfr.model import ROOT

EXCLUDED = [
    ".git/*", "*/node_modules/*", "node_modules/*", "*/bin/*", "bin/*", "*/obj/*", "obj/*", "vendor/*", "*/vendor/*",
    "dist/*", "*/dist/*", "*.min.js", "*/wwwroot/lib/*", "*.designer.cs", "*.Designer.cs", "package-lock.json",
    "*/package-lock.json", ".venv/*",
]  # fmt: skip
MAX_BYTES = 400_000


@dataclass
class RepoRef:
    name: str
    location: str  # path or clone URL


@dataclass
class Source:
    name: str
    snapshot: Snapshot
    redactions: int = 0
    authors: list[str] = field(default_factory=list)  # recent committers, most active first


def repo_name(location: str) -> str:
    tail = re.split(r"[/\\:]", location.rstrip("/\\"))[-1].removesuffix(".git")
    return re.sub(r"[^a-z0-9\-]+", "-", tail.lower()).strip("-")


def read_repos_file(path: Path) -> list[RepoRef]:
    """One repository per line: `<path or URL>` or `<name> = <path or URL>`. `#` starts a comment."""
    refs: list[RepoRef] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split(" #")[0].strip()
        if not line or line.startswith("#"):
            continue
        name, sep, location = line.partition(" = ")
        ref = RepoRef(name.strip(), location.strip()) if sep else RepoRef(repo_name(line), line)
        if any(r.name == ref.name for r in refs):
            raise ValueError(f"{path.name}: repository name {ref.name} is used twice; write `<name> = <location>`")
        refs.append(ref)
    return refs


def _git(folder: Path, *args: str) -> bytes:
    # Fixed read-only subcommands; safe.directory is limited to this one call.
    # autocrlf off: on Windows `git archive` would otherwise rewrite line endings.
    cmd = ["git", "-c", "core.autocrlf=false", "-c", f"safe.directory={folder.as_posix()}", "-C", str(folder), *args]
    return subprocess.run(cmd, check=True, capture_output=True, timeout=600).stdout  # noqa: S603


def _is_url(location: str) -> bool:
    return bool(re.match(r"(https://|ssh://|git@)", location))


def _clone(ref: RepoRef, clones: Path) -> Path:
    if ref.location.startswith("-"):
        raise ValueError(f"invalid repository location {ref.location}")
    target = clones / ref.name
    if target.exists():
        _git(target, "fetch", "--quiet", "--depth", "200", "origin", "HEAD")
        _git(target, "update-ref", "HEAD", "FETCH_HEAD")
    else:
        clones.mkdir(parents=True, exist_ok=True)
        cmd = ["git", "clone", "--quiet", "--bare", "--depth", "200", "--", ref.location, str(target)]  # noqa: S607
        subprocess.run(cmd, check=True, capture_output=True, timeout=1800)  # noqa: S603
    return target


def head(ref: RepoRef) -> str | None:
    """The current commit without reading any file; None for a plain folder, which has none."""
    if _is_url(ref.location):
        cmd = ["git", "ls-remote", "--", ref.location, "HEAD"]  # noqa: S607
        return subprocess.run(cmd, check=True, capture_output=True, timeout=60).stdout.decode().split("\t")[0] or None  # noqa: S603
    folder = Path(ref.location) if Path(ref.location).is_absolute() else ROOT / ref.location
    if (folder / ".git").exists() or (folder / "HEAD").is_file():
        return _git(folder, "rev-parse", "HEAD").decode().strip()
    return None


def _archive(folder: Path, sha: str) -> dict[str, str]:
    files: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(_git(folder, "archive", "--format=tar", sha))) as tar:
        for member in tar:
            handle = tar.extractfile(member) if member.isfile() else None
            if handle is None:
                continue
            try:
                files[member.name] = handle.read().decode("utf-8-sig")
            except UnicodeDecodeError:
                continue
    return files


def _authors(folder: Path, sha: str) -> list[str]:
    names = _git(folder, "log", "-200", "--format=%an", sha).decode("utf-8", "replace").splitlines()
    return sorted(set(names), key=lambda n: (-names.count(n), n))[:3]


def read_source(ref: RepoRef, clones: Path) -> Source:
    folder = _clone(ref, clones) if _is_url(ref.location) else Path(ref.location)
    if not folder.is_absolute():
        folder = ROOT / folder
    if not folder.is_dir():
        raise FileNotFoundError(f"{ref.name}: {folder} does not exist")
    authors: list[str] = []
    if (folder / ".git").exists() or (folder / "HEAD").is_file():
        sha = _git(folder, "rev-parse", "HEAD").decode().strip()
        files, authors = _archive(folder, sha), _authors(folder, sha)
    else:
        files = {}
        for p in sorted(folder.rglob("*")):
            if p.is_file():
                try:
                    files[p.relative_to(folder).as_posix()] = p.read_text(encoding="utf-8-sig")
                except UnicodeDecodeError:
                    continue
        sha = fixture_head(files)
    redactions = 0
    for path, text in files.items():
        files[path], n = redact_secrets(text)
        redactions += n
    return Source(ref.name, Snapshot.build(ref.name, sha, files, EXCLUDED, MAX_BYTES), redactions, authors)
