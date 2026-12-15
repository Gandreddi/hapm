"""Deterministic extractors: one repository snapshot -> facts with evidence. No model is involved.

Facts are cached by commit SHA and extractor version under facts/<repo>/facts.jsonl.
"""

import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from hapm_codeintel.csharp import STRINGS, text_of, walk
from hapm_sentinel.facts_cs import flatten_json
from hapm_sentinel.ids import normalise_route

from hapm_archnfr.clients import http_clients
from hapm_archnfr.code import RepoCode
from hapm_archnfr.model import Fact, read_jsonl, write_jsonl, write_text
from hapm_archnfr.sources import Source

VERSION = "1"
HEALTH_ROUTE = re.compile(r"/(health|healthz|ready|readyz|readiness|live|livez|liveness|ping)(/|$)", re.I)
Row = tuple[str, str, str, str | None, int | None, dict[str, Any]]  # from, edge, to, file, line, attrs

PACKAGE_ROLES: list[tuple[str, str, re.Pattern[str]]] = [
    ("logs_with", "logging", re.compile(r"^(serilog|nlog|log4net|structlog|loguru|winston|pino)")),
    ("traces_with", "tracing", re.compile(r"^(opentelemetry|microsoft\.applicationinsights|elastic\.apm|elastic-apm|ddtrace|@opentelemetry)")),
    ("measures_with", "metrics", re.compile(r"^(prometheus|app\.metrics)")),
    ("uses_database", "database", re.compile(r"(entityframework|^dapper|^npgsql|sqlclient|^sqlalchemy|^django$|^psycopg|^pymongo|mongodb\.driver|stackexchange\.redis|^redis$|oracle\.managed)")),
    ("uses_messaging", "messaging", re.compile(r"(rabbitmq|masstransit|nservicebus|^pika$|^aio-pika|^celery|kafka|servicebus)")),
    ("resilience_library", "resilience", re.compile(r"^(polly|microsoft\.extensions\.http\.(resilience|polly)|tenacity|backoff|stamina|pybreaker)")),
    ("authenticates_with", "auth", re.compile(r"(authentication|identity\.web|identitymodel|openid|owin\.security|python-jose|authlib|pyjwt|msal|oauth)")),
    ("ui_framework", "ui", re.compile(r"^(@angular/core|react|vue|next)$")),
    ("uses_ray", "ray", re.compile(r"^ray$")),
]  # fmt: skip


def _line(text: str, needle: str) -> int:
    return next((i for i, line in enumerate(text.splitlines(), 1) if needle.lower() in line.lower()), 1)


def inventory(code: RepoCode, src: Source) -> Iterator[Row]:
    repo = code.name
    for m in code.facts.manifests:
        yield repo, "has_project", m["name"], m["file"], 1, {"ecosystem": m["ecosystem"], "version": m["version"]}
        for dep in m["deps"]:
            line = m["dep_lines"].get(dep, 1)
            attrs = {"spec": m["dep_specs"].get(dep, ""), "ecosystem": m["ecosystem"]}
            yield repo, "depends_on", f"package:{dep}", m["file"], line, attrs
            for edge, _, pattern in PACKAGE_ROLES:
                if pattern.search(dep):
                    yield repo, edge, dep, m["file"], line, {}
    for path, text in code.files.items():
        name = path.rsplit("/", 1)[-1]
        if name.endswith((".csproj", ".vbproj")):
            for x in re.finditer(r"<(TargetFrameworks?|TargetFrameworkVersion)>([^<]+)<", text):
                legacy = x.group(1) == "TargetFrameworkVersion"
                framework = f".NET Framework {x.group(2).lstrip('v')}" if legacy else x.group(2)
                yield repo, "targets", framework, path, _line(text, x.group(0)), {"legacy": legacy}
            sdk = re.search(r'<Project\s+Sdk="([^"]+)"', text)
            if sdk:
                yield repo, "project_sdk", sdk.group(1), path, _line(text, sdk.group(0)), {}
        elif name.endswith((".sln", ".slnx")):
            for x in re.finditer(r'"([^"]+\.(?:cs|vb)proj)"', text):
                project = x.group(1).replace("\\", "/")
                yield repo, "solution_contains", project, path, _line(text, x.group(1)), {}
        elif name.startswith("Dockerfile"):
            for i, line in enumerate(text.splitlines(), 1):
                m2 = re.match(r"\s*(FROM|EXPOSE|ENTRYPOINT|CMD)\s+(.+)", line)
                if m2:
                    edge = {"FROM": "runs_on", "EXPOSE": "listens_on"}.get(m2.group(1), "entry_point")
                    yield repo, edge, m2.group(2).split(" AS ")[0].strip(), path, i, {}
    for path, f in code.cs.files.items():
        if f.top_level:
            yield repo, "entry_point", "Program.Main", path, f.top_level.line, {}


def apis(code: RepoCode, src: Source) -> Iterator[Row]:
    for e in code.facts.endpoints:
        route = normalise_route(e["path"])
        attrs = {"method": e["method"], "path": route, "framework": e["framework"]}
        yield e["symbol"] or e["file"], "exposes", f"{e['method']} {route}", e["file"], e["line"], attrs
        if HEALTH_ROUTE.search(route):
            yield code.name, "health_check", route, e["file"], e["line"], {}
    for path, text in code.files.items():
        if path.endswith(".proto"):
            service = ""
            for i, line in enumerate(text.splitlines(), 1):
                m = re.match(r"\s*service\s+(\w+)", line)
                service = m.group(1) if m else service
                rpc = re.match(r"\s*rpc\s+(\w+)\s*\(\s*(?:stream\s+)?([\w.]+)", line)
                if rpc:
                    attrs = {"method": "GRPC", "path": f"/{service}/{rpc.group(1)}", "framework": "grpc"}
                    yield service, "exposes", f"GRPC /{service}/{rpc.group(1)}", path, i, attrs
        elif path.endswith((".yaml", ".yml", ".json")) and re.search(r'^\s*"?(openapi|swagger)"?\s*:', text, re.M):
            try:
                spec = yaml.safe_load(text)
            except yaml.YAMLError:
                continue
            for route, item in ((spec or {}).get("paths") or {}).items():
                for verb in item if isinstance(item, dict) else {}:
                    if verb.lower() in ("get", "post", "put", "patch", "delete"):
                        yield code.name, "documents", f"{verb.upper()} {route}", path, _line(text, route), {}
        elif path.endswith((".svc", ".asmx")):  # legacy WCF and ASMX services
            yield code.name, "exposes", f"SOAP /{path}", path, 1, {"method": "SOAP", "path": f"/{path}", "framework": "legacy-soap"}  # fmt: skip


def resolve_constants(code: RepoCode, url: str, file: str) -> str:
    """Replace {NAME} with the constant of that name, from the same file first, then anywhere in the repository."""
    constants = code.facts.constants

    def value(m: re.Match[str]) -> str:
        name = m.group(1)
        if name in constants.get(file, {}):
            return constants[file][name]
        found = {c[name] for c in constants.values() if name in c}
        return next(iter(found)) if len(found) == 1 else m.group(0)

    return re.sub(r"\{([A-Za-z_]\w*)\}", value, url)


def integrations(code: RepoCode, src: Source) -> Iterator[Row]:
    for h in code.facts.http_calls:
        url = resolve_constants(code, h["url"], h["file"])
        m = re.match(r"https?://([^/:{}]+)(?::\d+)?(/.*)?$", url)
        host, path = (m.group(1), m.group(2) or "/") if m else ("", url)
        target = f"{host}:{h['method']} {path}" if host else f"unresolved:{h['method']} {url}"
        attrs = {"method": h["method"], "url": url, "host": host, "path": path}
        yield h["symbol"], "calls_http", target, h["file"], h["line"], attrs
    for t in code.facts.topics:
        edge = "publishes" if t["direction"] == "PUBLISHES" else "consumes"
        symbol = t["symbol"]
        line, file = t["line"], t["file"]
        handler = code.by_symbol.get(symbol, [])
        yield symbol, edge, f"topic:{t['topic']}", file, line, {"handler_line": handler[0].line if handler else line}
    for symbol, calls in code.call_graph.items():
        for target, file, line in calls:
            yield symbol, "calls", target, file, line, {}
    for c in http_clients(code):
        attrs = {
            "kind": c.kind,
            "timeout": c.timeout,
            "policies": c.policies,
            "circuit_breaker": c.breaker,
            "users": c.users,
        }
        yield c.symbol, "http_client", c.name, c.file, c.line, attrs


def data(code: RepoCode, src: Source) -> Iterator[Row]:
    for m in code.facts.data_models:
        yield m["symbol"], "maps_to", f"table:{m['table']}", m["file"], m["line"], {}
        owner = code.cs.classes.get(m["symbol"])
        if owner:
            for member in owner[1].members:
                if member.node.type == "property_declaration":
                    attrs = {"type": owner[1].fields.get(member.name, "")}
                    yield m["symbol"], "has_column", member.name, owner[0], member.line, attrs
    for path, (lang, root) in code.trees.items():
        if lang != "python":
            continue
        for node in walk(root):
            if node.type == "class_definition" and "__tablename__" in text_of(node):
                body = node.child_by_field_name("body")
                for item in body.named_children if body else []:
                    m2 = re.match(r"(\w+)\s*:\s*Mapped\[([^\]]+)\]", text_of(item))
                    if m2:
                        entity = text_of(node.child_by_field_name("name"))
                        line = item.start_point[0] + 1
                        yield entity, "has_column", m2.group(1), path, line, {"type": m2.group(2)}
    seen: set[tuple[str, str, str]] = set()
    for t in code.facts.tables:
        edge = "writes" if t["access"] == "WRITES" else "reads"
        key = (t["symbol"], edge, t["table"])
        if key not in seen:
            seen.add(key)
            yield t["symbol"], edge, f"table:{t['table']}", t["file"], t["line"], {}
    for path, text in code.files.items():
        name = path.rsplit("/", 1)[-1].lower()
        found: list[str] = []
        if name.startswith("appsettings") and name.endswith(".json"):
            found = [k.split(":", 1)[1] for k in flatten_json(text) if k.lower().startswith("connectionstrings:")]
        elif name in ("web.config", "app.config"):
            section = re.search(r"<connectionStrings>(.*?)</connectionStrings>", text, re.S | re.I)
            found = re.findall(r'name="([^"]+)"', section.group(1)) if section else []
        for db in found:  # the name only, never the value
            yield code.name, "connects_to", f"database:{db}", path, _line(text, f'"{db}"'), {}


def observability(code: RepoCode, src: Source) -> Iterator[Row]:
    for path, f in code.cs.files.items():
        for _, member in f.members():
            for call in member.calls:
                if call.name == "MapHealthChecks":
                    yield code.name, "health_check", code.cs.value(call.arg(0)) or "health", path, call.line, {}
                elif call.name in ("UseAuthentication", "AddJwtBearer", "AddMicrosoftIdentityWebApi"):
                    yield code.name, "authenticates_with", call.name, path, call.line, {}
        for cls in f.classes:
            names = [n for n, _ in cls.attributes]
            if "Authorize" in names:
                yield cls.name, "requires_auth", "Authorize", path, cls.line, {}


def resilience_config(code: RepoCode, src: Source) -> Iterator[Row]:
    """Effective timeout and retry settings from configuration files, with where they are set."""
    key = re.compile(r"(timeout|retry|retries|circuit|prefetch|poolsize|pool_size|maxreplicas)", re.I)
    for path, text in code.files.items():
        name = path.rsplit("/", 1)[-1].lower()
        if name.startswith("appsettings") and name.endswith(".json"):
            for k, v in flatten_json(text).items():
                if key.search(k):
                    yield code.name, "config_setting", f"{k}={v}", path, _line(text, f'"{k.split(":")[-1]}"'), {}
        elif name.endswith((".yaml", ".yml", ".env", ".config", ".ini")):
            for i, line in enumerate(text.splitlines(), 1):
                m = re.match(r"""\s*(?:<add\s+key=")?([\w.\-]+)["']?\s*(?:[:=]|"?\s+value=)\s*["']?([\w.\-]+)""", line)
                if m and key.search(m.group(1)):
                    yield code.name, "config_setting", f"{m.group(1)}={m.group(2)}", path, i, {}


def k8s_documents(code: RepoCode) -> Iterator[tuple[str, int, str]]:
    """(file, first line, text) of each YAML document; Helm templates are not valid YAML, so text is used."""
    for path, text in code.files.items():
        if path.endswith((".yaml", ".yml")) and re.search(r"^kind:\s*\w+", text, re.M):
            line = 1
            for doc in re.split(r"^---\s*$", text, flags=re.M):
                yield path, line, doc
                line += doc.count("\n")


def k8s_name(path: str, doc: str) -> str:
    """metadata.name; for a Helm template expression, the name of the chart folder."""
    m = re.search(r"^metadata:\s*\n(?:\s+.*\n)*?\s+name:\s*(\S+)", doc, re.M)
    name = m.group(1).strip("\"'") if m else ""
    if name and "{{" not in name:
        return name
    folders = path.split("/")[:-1]
    return folders[-2] if len(folders) > 1 and folders[-1] == "templates" else (folders[-1] if folders else "unknown")


def infrastructure(code: RepoCode, src: Source) -> Iterator[Row]:
    for path, first, doc in k8s_documents(code):
        kind = re.search(r"^kind:\s*(\w+)", doc, re.M)
        if not kind:
            continue
        line = first + doc[: kind.start()].count("\n")
        service = k8s_name(path, doc)
        if kind.group(1) in ("Deployment", "StatefulSet"):
            attrs = {"readiness": "readinessProbe" in doc, "liveness": "livenessProbe" in doc, "kind": kind.group(1)}
            yield code.name, "deploys", f"service:{service}", path, line, attrs
        elif kind.group(1) == "HorizontalPodAutoscaler":
            target = re.search(r"scaleTargetRef:.*?name:\s*([\w.\-]+)", doc, re.S)
            yield code.name, "autoscales", f"service:{target.group(1) if target else service}", path, line, {}
    for path, text in code.files.items():
        name = path.rsplit("/", 1)[-1]
        if path.endswith(".tf"):
            for i, line_text in enumerate(text.splitlines(), 1):
                m = re.match(r'resource\s+"(\w+)"\s+"(\w+)"', line_text)
                if m:
                    yield code.name, "provisions", f"{m.group(1)}.{m.group(2)}", path, i, {"tool": "terraform"}
        elif path.endswith(".bicep"):
            for i, line_text in enumerate(text.splitlines(), 1):
                m = re.match(r"resource\s+(\w+)\s+'([^'@]+)", line_text)
                if m:
                    yield code.name, "provisions", f"{m.group(2)}.{m.group(1)}", path, i, {"tool": "bicep"}
        elif re.match(r"(docker-)?compose.*\.ya?ml$", name):
            try:
                services = (yaml.safe_load(text) or {}).get("services") or {}
            except yaml.YAMLError:
                continue
            for service, body in services.items():
                attrs = {"image": (body or {}).get("image", ""), "kind": "compose", "readiness": None}
                yield code.name, "runs_container", f"service:{service}", path, _line(text, f"{service}:"), attrs
        elif re.search(
            r"(^|/)(\.github/workflows/.+\.ya?ml|azure-pipelines.*\.yml|Jenkinsfile|\.gitlab-ci\.yml)$", path
        ):
            yield code.name, "built_by", path, path, 1, {}


def ownership(code: RepoCode, src: Source) -> Iterator[Row]:
    for path in ("CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS"):
        for i, line in enumerate(src.snapshot.files.get(path, "").splitlines(), 1):
            parts = line.split("#")[0].split()
            if len(parts) >= 2:
                yield code.name, "owned_by", " ".join(parts[1:]), path, i, {"pattern": parts[0], "basis": "CODEOWNERS"}


def ray(code: RepoCode, src: Source) -> Iterator[Row]:
    """Ray tasks, actors and Serve deployments."""
    for path, (lang, root) in code.trees.items():
        if lang != "python" or "ray" not in code.files[path]:
            continue
        for node in walk(root):
            if node.type != "decorated_definition":
                continue
            target = node.child_by_field_name("definition")
            name = text_of(target.child_by_field_name("name")) if target else ""
            for deco in (c for c in node.children if c.type == "decorator"):
                text = text_of(deco)
                line = deco.start_point[0] + 1
                if text.startswith("@ray.remote"):
                    kind = "ray_actor" if target and target.type == "class_definition" else "ray_task"
                    yield name, kind, name, path, line, {"options": text.removeprefix("@ray.remote")}
                elif text.startswith("@serve.deployment"):
                    yield name, "ray_serve", name, path, line, {"options": text.removeprefix("@serve.deployment")}


def existing_docs(code: RepoCode, src: Source) -> Iterator[Row]:
    """Existing documents are low-trust hints: recorded, never used as evidence."""
    for path in src.snapshot.files:
        if re.search(r"(^|/)(README|ARCHITECTURE|HLD|LLD)[^/]*\.(md|txt)$", path, re.I):
            yield code.name, "has_document", path, path, 1, {"trust": "low"}


EXTRACTORS: dict[str, Callable[[RepoCode, Source], Iterator[Row]]] = {
    "inventory": inventory,
    "api": apis,
    "integration": integrations,
    "data": data,
    "observability": observability,
    "resilience": resilience_config,
    "infrastructure": infrastructure,
    "ownership": ownership,
    "ray": ray,
    "documents": existing_docs,
}
LOW_CONFIDENCE = {"has_document": 0.3}


def extract(code: RepoCode, src: Source) -> list[Fact]:
    now = datetime.now(UTC).isoformat(timespec="seconds")
    facts: list[Fact] = []
    for name, fn in EXTRACTORS.items():
        for from_, edge, to, file, line, attrs in fn(code, src):
            confidence = LOW_CONFIDENCE.get(edge, 0.5 if to.startswith("unresolved:") else 1.0)
            facts.append(Fact(code.name, src.snapshot.sha, from_, edge, to, file, line, name, confidence, attrs, now))
    if not any(f.edge == "owned_by" for f in facts) and src.authors:
        # Committers are people, not a confirmed owner, so the document still asks for one.
        attrs = {"basis": "recent committers", "names": src.authors}
        facts.append(Fact(code.name, src.snapshot.sha, code.name, "likely_owner", ", ".join(src.authors), None, None, "ownership", 0.5, attrs, now))  # fmt: skip
    return facts


def extract_cached(code: RepoCode, src: Source, out: Path) -> tuple[list[Fact], bool]:
    """(facts, came from cache). The key is the commit plus the extractor version."""
    folder = out / "facts" / code.name
    meta = folder / "meta.json"
    key = {"sha": src.snapshot.sha, "extractor_version": VERSION}
    if meta.exists():
        saved = json.loads(meta.read_text(encoding="utf-8"))
        if all(saved.get(k) == v for k, v in key.items()):
            return [Fact.from_dict(d) for d in read_jsonl(folder / "facts.jsonl")], True
    facts = extract(code, src)
    write_jsonl(folder / "facts.jsonl", (f.as_dict() for f in facts))
    info = {**key, "facts": len(facts), "redactions": src.redactions, "files": len(src.snapshot.files), "skipped": src.snapshot.skipped}  # fmt: skip
    write_text(meta, json.dumps(info, indent=1))
    return facts, False


__all__ = ["EXTRACTORS", "STRINGS", "VERSION", "extract", "extract_cached", "k8s_documents", "k8s_name"]
