"""Repository card: what one repository is, in a few kilobytes of JSON, with a file and line for every statement.

Built from code, configuration and documents at one commit, without a model. `trust` says where a line comes from:
`code` was read from source or configuration; `document` was written by people and may be out of date, so it is a hint.
A section without evidence stays empty and becomes a gap. Nothing is filled in.
"""

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from functools import lru_cache
from typing import Any

from hapm_archnfr.code import RepoCode, is_test, language_of
from hapm_archnfr.model import ROOT, Fact
from hapm_archnfr.sources import Source
from jsonschema import Draft202012Validator

from hapm_epic.model import clean

VERSION = "1"
SCHEMA = ROOT / "schemas" / "repo_card.schema.json"
SECTIONS = {
    "requirements": "requirements",
    "technical_spec": "technical specification",
    "architecture": "architecture",
    "security_policies": "security policy",
    "api_specifications": "API",
    "database": "database use",
    "schema": "database schema",
    "api_contracts": "contract with other systems",
    "authentication": "authentication",
    "scalability": "scalability setting",
    "security_constraints": "security constraint",
}
# Sections every repository should have; without them the card asks. The others are empty for good reasons.
EXPECTED = ("requirements", "architecture", "security_policies")
MAX_LINE = 160
MAX_DOC_LINES = 2_000
Row = tuple[str, str, int, str]  # text, file, line, trust

DOCUMENTS: list[tuple[str, re.Pattern[str]]] = [
    ("security_policies", re.compile(r"(^|/)[^/]*(security|threat.?model|privacy|data.?protection|compliance)[^/]*\.(md|txt|rst|adoc)$", re.I)),
    ("requirements", re.compile(r"((^|/)[^/]*(requirement|user.?stor|acceptance|\bprd\b|\bbrd\b|\bsrs\b)[^/]*\.(md|txt|rst|adoc)|\.feature)$", re.I)),
    ("architecture", re.compile(r"(^|/)(adrs?/[^/]+|[^/]*(architecture|hld|high.?level)[^/]*)\.(md|txt|rst|adoc)$", re.I)),
    ("technical_spec", re.compile(r"(^|/)[^/]*(spec|lld|low.?level|design|rfc)[^/]*\.(md|txt|rst|adoc)$", re.I)),
]  # fmt: skip
HEADINGS = [
    ("security_policies", re.compile(r"\bsecurity\b", re.I)),
    ("requirements", re.compile(r"\b(requirements?|features)\b", re.I)),
    ("architecture", re.compile(r"\barchitecture\b", re.I)),
]
NORMATIVE = re.compile(r"\b(must|shall|should|required to|may not|has to)\b", re.I)

# (section, label, pattern, file pattern). One line of evidence each; the label is ours, the quoted part is the code.
CODE = r"\.(cs|py|tsx?|jsx?)$"
YAML = r"\.(ya?ml|tpl)$"
SIGNALS: list[tuple[str, str, re.Pattern[str], re.Pattern[str]]] = [
    (section, label, re.compile(pattern), re.compile(files, re.I))
    for section, label, pattern, files in [
        ("authentication", "Protected", r"\[Authorize\b[^\]]*\]|\.RequireAuthorization\([^)]*\)", CODE),
        ("authentication", "Scheme", r"\bAdd(JwtBearer|OpenIdConnect|MicrosoftIdentityWebA(pi|pp)\w*|Negotiate|ApiKey\w*)\b", CODE),
        ("authentication", "Scheme", r"\b(OAuth2\w*Bearer|HTTPBearer|HTTPBasic|APIKey(Header|Cookie|Query))\b", CODE),
        ("authentication", "Protected", r"@login_required|\bIsAuthenticated\b|\bcanActivate\b|\bAuthGuard\b|\bMsalGuard\b", CODE),
        ("authentication", "Scheme", r"<authentication\s+mode=\"\w+\"", r"\.config$"),
        ("security_constraints", "Open without sign-in", r"\[AllowAnonymous\]|\.AllowAnonymous\(\)", CODE),
        ("security_constraints", "HTTPS only", r"\bUse(HttpsRedirection|Hsts)\b", CODE),
        ("security_constraints", "Cross-origin rule", r"\b(AddCors|UseCors|CORSMiddleware)\b", CODE),
        ("security_constraints", "Policy", r"\bAddPolicy\(\s*\"[^\"]+\"", CODE),
        ("security_constraints", "Request forgery check", r"\bValidateAntiForgeryToken\b|\bcsrf_protect\b", CODE),
        ("security_constraints", "Rate limit", r"\b(AddRateLimiter|EnableRateLimiting|RateLimiter|rateLimit)\b", CODE),
        ("security_constraints", "TLS check switched off", r"\bverify\s*=\s*False\b|DangerousAcceptAnyServerCertificate\w*|rejectUnauthorized:\s*false", CODE),
        ("security_constraints", "Container rule", r"\b(runAsNonRoot|readOnlyRootFilesystem|allowPrivilegeEscalation):\s*\w+", YAML),
        ("security_constraints", "Network policy", r"^kind:\s*NetworkPolicy\b", YAML),
        ("scalability", "Replicas", r"\b(replicas|minReplicas|maxReplicas|replicaCount):\s*\d+", YAML),
        ("scalability", "Container limit", r"^\s+(cpu|memory):\s*[\"']?\d[\w.]*", YAML),
        ("scalability", "Shared cache", r"\b(IDistributedCache|AddStackExchangeRedisCache|redis\.Redis)\b", CODE),
    ]
]  # fmt: skip

TEST_TOOLS = {
    "xunit": r"\bxunit\b", "nunit": r"\bnunit\b", "mstest": r"\bmstest\.testframework\b", "reqnroll": r"\breqnroll\b",
    "specflow": r"\bspecflow\b", "pytest": r"\bpytest\b", "jest": r"\"jest\"", "vitest": r"\"vitest\"",
    "karma": r"\"karma\"", "jasmine": r"\"jasmine(-core)?\"", "junit": r"\bjunit\b", "locust": r"\blocust\b",
    "playwright": r"playwright", "cypress": r"\"cypress\"", "selenium": r"\bselenium\b", "puppeteer": r"\"puppeteer\"",
    "testcontainers": r"\btestcontainers\b",
}  # fmt: skip
BROWSER_TOOLS = ("playwright", "cypress", "selenium", "puppeteer")
MANIFEST = re.compile(
    r"(\.(cs|vb)proj|packages\.config|Directory\.Packages\.props|package\.json|pyproject\.toml|requirements[^/]*\.txt|pom\.xml|build\.gradle(\.kts)?|go\.mod)$"
)
BUILD_TOOLS = [
    ("dotnet", r"\.(sln|slnx|csproj|vbproj)$"), ("npm", r"(^|/)package\.json$"), ("python", r"(^|/)(pyproject\.toml|requirements[^/]*\.txt)$"),
    ("maven", r"(^|/)pom\.xml$"), ("gradle", r"(^|/)build\.gradle"), ("go", r"(^|/)go\.mod$"), ("docker", r"(^|/)(Dockerfile[^/]*|(docker-)?compose[^/]*\.ya?ml)$"),
    ("helm", r"(^|/)Chart\.yaml$"), ("terraform", r"\.tf$"), ("bicep", r"\.bicep$"), ("make", r"(^|/)Makefile$"),
]  # fmt: skip
VIRTUAL_MACHINE = re.compile(r"(^|/)Vagrantfile$|\.pkr\.hcl$|(^|/)cloud-init[^/]*$|(^|/)\.devcontainer/")
CI_FILE = re.compile(r"(^|/)(\.github/workflows/.+\.ya?ml|azure-pipelines[^/]*\.ya?ml|Jenkinsfile|\.gitlab-ci\.yml)$")
CI_TEST = re.compile(r"((?:dotnet|npm|pnpm|yarn|go|mvn|gradle|uv run|python -m)\s+(?:run\s+)?[\w:.\-]*test[\w:.\-]*[^\n;&|]*|\bpytest\b[^\n;&|]*)")  # fmt: skip


def documents(src: Source) -> Iterator[tuple[str, Row]]:
    """Statements of requirement, specification, architecture and security documents: rules first, else the titles."""
    for path, text in src.snapshot.files.items():
        section = next((s for s, p in DOCUMENTS if p.search(path)), None)
        readme = re.search(r"(^|/)README[^/]*\.(md|txt|rst)$", path, re.I) is not None
        if section is None and not readme:
            continue
        rules: list[tuple[str, Row]] = []
        titles: list[tuple[str, Row]] = []
        for line, words, heading, at in _statements(text, section):
            row = (words, path, line, "document")
            if heading:
                if at:
                    titles.append((at, row))
            elif at and (NORMATIVE.search(words) or path.endswith(".feature")):
                rules.append((at, row))
        yield from rules or titles[:3]


def _statements(text: str, section: str | None) -> Iterator[tuple[int, str, bool, str | None]]:
    """(line, text, is a heading, section). Comments are skipped: nobody sees them when they read the page."""
    # Replace by the same number of line breaks, so that line numbers stay right.
    text = re.sub(r"<!--.*?(-->|\Z)", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    current, fenced = section, False
    for i, raw in enumerate(text.splitlines()[:MAX_DOC_LINES], 1):
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or not line:
            continue
        head = re.match(r"(?:#{1,6}\s+|(?:Feature|Scenario)(?: Outline)?:\s*)(.+)", line)
        if head:
            if section is None:
                current = next((s for s, p in HEADINGS if p.search(head.group(1))), None)
            scenario = line.startswith("Scenario")
            yield i, head.group(1), not scenario, current
            continue
        words = re.sub(r"^([-*+]|\d+[.)]|\|)\s*(\[[ x]\]\s*)?|\s*\|\s*$", "", line).replace("**", "").replace("`", "")
        if len(words) >= 15:
            yield i, words, False, current


def purpose(src: Source) -> dict[str, Any] | None:
    """The first paragraph line of the README."""
    path = next((p for p in sorted(src.snapshot.files, key=len) if re.match(r"README[^/]*$", p, re.I)), None)
    if path is None:
        return None
    for line, words, heading, _ in _statements(src.snapshot.files[path], "requirements"):
        if not heading:
            return item((words, path, line, "document"))
    return None


def _short(fact: Fact) -> str:
    symbol = fact.from_.rsplit("/", 1)[-1]
    return f" ({symbol})" if symbol != fact.repo else ""


def facts_rows(facts: list[Fact]) -> Iterator[tuple[str, Row]]:
    """The extracted facts, one line of text each, under the section they belong to."""
    simple = {
        "targets": ("technical_spec", "Targets"), "project_sdk": ("technical_spec", "Project type"),
        "entry_point": ("technical_spec", "Starts at"), "built_by": ("technical_spec", "Built by"),
        "ui_framework": ("technical_spec", "User interface"), "uses_ray": ("technical_spec", "Runs on"),
        "runs_on": ("architecture", "Runs on"), "listens_on": ("architecture", "Listens on"),
        "deploys": ("architecture", "Deploys"), "runs_container": ("architecture", "Runs"),
        "provisions": ("architecture", "Creates"), "uses_messaging": ("architecture", "Messaging with"),
        "connects_to": ("database", "Connects to"), "uses_database": ("database", "Library"),
        "authenticates_with": ("authentication", "Uses"), "autoscales": ("scalability", "Autoscales"),
        "health_check": ("scalability", "Health check"), "config_setting": ("scalability", "Setting"),
    }  # fmt: skip
    tables: dict[tuple[str, str], list[Fact]] = defaultdict(list)
    columns: dict[str, list[str]] = defaultdict(list)
    for f in facts:
        if f.edge == "has_column":
            columns[f.from_].append(f.to + (f" {f.attrs['type']}" if f.attrs.get("type") else ""))
        elif f.edge in ("reads", "writes"):
            tables[(f.edge, f.to)].append(f)
    for f in facts:
        at = (f.file or "", f.line or 1, "code")
        if f.edge in simple:
            section, label = simple[f.edge]
            yield section, (f"{label} {f.to.partition(':')[2] or f.to}" if f.edge in ("connects_to", "deploys", "runs_container", "autoscales") else f"{label} {f.to}", *at)  # fmt: skip
        elif f.edge == "exposes":
            yield "api_specifications", (f"{f.to}{_short(f)}", *at)
        elif f.edge == "documents":
            yield "api_specifications", (f"Documented: {f.to}", *at)
        elif f.edge == "maps_to":
            listed = ", ".join(columns[f.from_][:12]) or "columns not found"
            yield "schema", (f"{f.to.removeprefix('table:')} ({f.from_}): {listed}", *at)
        elif f.edge == "publishes":
            yield "api_contracts", (f"Publishes {f.to.removeprefix('topic:')}{_short(f)}", *at)
        elif f.edge == "consumes":
            yield "api_contracts", (f"Reads {f.to.removeprefix('topic:')}{_short(f)}", *at)
        elif f.edge == "calls_http":
            yield "api_contracts", (f"Calls {f.to}{_short(f)}", *at)
        elif f.edge == "has_project" and f.attrs.get("version"):
            yield "api_contracts", (f"Package {f.to} {f.attrs['version']}", *at)
        elif f.edge == "http_client" and not f.attrs.get("timeout"):
            yield "scalability", (f"No timeout found for the client {f.to}", *at)
        elif f.edge == "requires_auth":
            yield "authentication", (f"Protected: {f.from_}", *at)
    for (edge, table), rows in tables.items():
        first = rows[0]
        verb = "Writes" if edge == "writes" else "Reads"
        yield "database", (f"{verb} {table.removeprefix('table:')} ({len(rows)} {'place' if len(rows) == 1 else 'places'})", first.file or "", first.line or 1, "code")  # fmt: skip


def signals(code: RepoCode) -> Iterator[tuple[str, Row]]:
    for path, text in code.files.items():
        wanted = [s for s in SIGNALS if s[3].search(path)]
        if not wanted:
            continue
        whole = [s for s in wanted if s[2].search(text) or s[2].pattern.startswith("^")]
        if not whole:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            for section, label, pattern, _ in whole:
                m = pattern.search(line)
                if m:
                    yield section, (f"{label}: {m.group(0).strip()}", path, i, "code")


def item(row: Row) -> dict[str, Any]:
    text, file, line, trust = row
    words = clean(text)
    return {"text": words[: MAX_LINE - 1] + "…" if len(words) > MAX_LINE else words, "source": f"{file}#L{line}", "trust": trust}  # fmt: skip


def harness_profile(src: Source) -> dict[str, Any]:
    """What it takes to build, run and check this repository: tools, tests, environments and where CI does it."""
    files = src.snapshot.files
    manifests = "\n".join(text for path, text in files.items() if MANIFEST.search(path)).lower()
    tests = sorted(p for p in files if is_test(p) and language_of(p))
    found = [name for name, pattern in TEST_TOOLS.items() if re.search(pattern, manifests)]
    if "pytest" not in found and any(re.search(r"^\s*(import|from) unittest\b", files[p], re.M) for p in tests):
        found.append("unittest")
    ci = [p for p in files if CI_FILE.search(p)]
    commands = [clean(m) for p in ci for m in CI_TEST.findall(files[p])]
    languages = sorted({str(language_of(p)).replace("tsx", "typescript") for p in files if language_of(p)})
    return {
        "languages": languages,
        "build_tools": [name for name, pattern in BUILD_TOOLS if any(re.search(pattern, p) for p in files)],
        "test_frameworks": sorted(found),
        "test_files": len(tests),
        "browser_tests": sorted(set(found) & set(BROWSER_TOOLS)),
        "needs_containers": "testcontainers" in found,
        "virtual_machine": sorted(p for p in files if VIRTUAL_MACHINE.search(p))[:3],
        "ci": ci[:5],
        "ci_test_commands": list(dict.fromkeys(c[:120] for c in commands))[:3],
    }


def build_card(code: RepoCode, facts: list[Fact], src: Source) -> dict[str, Any]:
    """The card of one repository without the parts that depend on other repositories (see fleet.py)."""
    rows: dict[str, list[Row]] = {s: [] for s in SECTIONS}
    for section, row in facts_rows(facts):
        rows[section].append(row)
    explained = {(section, r[1], r[2]) for section, found in rows.items() for r in found}
    for section, row in [*signals(code), *documents(src)]:
        if (section, row[1], row[2]) not in explained:
            rows[section].append(row)
    sections: dict[str, dict[str, Any]] = {}
    for section, found in rows.items():
        items: dict[str, dict[str, Any]] = {}
        for row in found:
            made = item(row)
            items.setdefault(made["text"], made)
        sections[section] = {"items": list(items.values()), "more": 0}
    coded = {i["text"].partition(" (")[0] for i in sections["api_specifications"]["items"]}
    listed = [i["text"].removeprefix("Documented: ") for i in sections["api_specifications"]["items"] if i["text"].startswith("Documented: ")]  # fmt: skip
    missing = [r for r in listed if r not in coded]
    gaps = [f"No {SECTIONS[s]} found" for s in EXPECTED if not sections[s]["items"]]
    if missing and coded - {f"Documented: {r}" for r in listed}:
        gaps.append(clean(f"{len(missing)} documented routes were not found in code, for example {missing[0]}"))
    owner = next((f.to for f in facts if f.edge == "owned_by"), None)
    if owner is None:
        gaps.append("No owner: there is no CODEOWNERS entry")
    if any(i["text"].startswith("TLS check switched off") for i in sections["security_constraints"]["items"]):
        gaps.append("A TLS certificate check is switched off in code")
    return {
        "schema_version": VERSION,
        "repo": code.name,
        "sha": src.snapshot.sha,
        "owner": owner or "OWNER-TBD",
        "purpose": purpose(src),
        "sections": sections,
        "harness": harness_profile(src),
        "gaps": gaps,
    }


def size(card: dict[str, Any]) -> int:
    return len(json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode())


def shorten(card: dict[str, Any], max_kb: int) -> dict[str, Any]:
    """Keep the first items of each section until the card fits. `more` says how many were left out."""
    for keep in (12, 8, 5, 3, 2, 1):
        short = json.loads(json.dumps(card))
        for part in short["sections"].values():
            part["more"] = max(0, len(part["items"]) - keep)
            part["items"] = part["items"][:keep]
        links = short.get("cross_repo")
        if links:
            for side in ("uses", "used_by"):
                links[f"{side}_more"] = max(0, len(links[side]) - keep * 2)
                links[side] = links[side][: keep * 2]
        if size(short) <= max_kb * 1024:
            return dict(short)
    return dict(short)


def digest(card: dict[str, Any], max_bytes: int = 1_500) -> dict[str, list[str]]:
    """The few lines DevAgent gets with its task: rules first, then structure. Lines from documents are marked."""
    order = ("security_constraints", "authentication", "requirements", "security_policies", "schema", "database", "scalability", "architecture", "technical_spec")  # fmt: skip
    out: dict[str, list[str]] = {}
    h = card["harness"]
    if h["test_files"]:
        out["tests"] = [f"{', '.join(h['test_frameworks']) or 'unknown framework'}, {h['test_files']} test files"]
    for n in range(3):  # one line of every section before the second of any
        for section in order:
            items = card["sections"][section]["items"]
            if n < len(items):
                mark = "(document) " if items[n]["trust"] == "document" else ""
                trial = {**out, section: [*out.get(section, []), mark + items[n]["text"]]}
                if len(json.dumps(trial, ensure_ascii=False).encode()) <= max_bytes:
                    out = trial
    return out


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))


def problems(card: dict[str, Any]) -> list[str]:
    return [f"{'.'.join(str(p) for p in e.absolute_path) or 'card'}: {e.message[:200]}" for e in _validator().iter_errors(card)]  # fmt: skip


def markdown(card: dict[str, Any]) -> str:
    """The same card for people."""
    out = [f"# {card['repo']}", "", f"Commit {card['sha'][:12]}, owner {card['owner']}."]
    if card["purpose"]:
        out += ["", f"> {card['purpose']['text']}"]
    for section, title in SECTIONS.items():
        part = card["sections"][section]
        out += ["", f"## {section.replace('_', ' ').capitalize()}", ""]
        out += [f"- {i['text']} [{i['source']}]{' (document)' if i['trust'] == 'document' else ''}" for i in part["items"]] or [f"No {title} found."]  # fmt: skip
        if part["more"]:
            out.append(f"- and {part['more']} more")
    links = card.get("cross_repo") or {"uses": [], "used_by": [], "indirect": []}
    out += ["", "## Other repositories", ""]
    for side, verb in (("used_by", "is used by"), ("uses", "uses")):
        out += [f"- {verb} **{x['repo']}** ({x['kind']}: {x['via']}) [{x['source']}]" for x in links[side]]
    if links["indirect"]:
        out.append(f"- indirectly used by {', '.join(links['indirect'])}")
    if not links["uses"] and not links["used_by"]:
        out.append("No link to another scanned repository found.")
    h = card["harness"]
    out += ["", "## Harness", "", f"- Tools: {', '.join(h['build_tools']) or 'none found'}"]
    out.append(f"- Tests: {', '.join(h['test_frameworks']) or 'no framework found'}, {h['test_files']} files")
    out.append(f"- Browser tests: {', '.join(h['browser_tests']) or 'none'}")
    out += [f"- {'OK' if c['ok'] else 'GAP'} {c['check']}: {c['detail']}" for c in card.get("readiness", [])]
    if card["gaps"]:
        out += ["", "## Gaps", "", *(f"- [ ] {g}" for g in card["gaps"])]
    return "\n".join(out) + "\n"
