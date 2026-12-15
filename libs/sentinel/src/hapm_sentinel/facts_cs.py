"""C# facts for the cross-repository linkers: endpoints, HTTP calls, topics, tables and data models.

Covers ASP.NET Core (controllers and minimal APIs), legacy Web API 2, typed HttpClients with base URLs from
configuration, WebRequest and WebClient, RabbitMQ.Client, MassTransit, EF Core and SQL in strings.
"""

import json
import re
from typing import Any

from hapm_codeintel.csharp import (
    STRINGS,
    Call,
    Class,
    CsFile,
    Member,
    base_type,
    end_of,
    line_of,
    parse_file,
    string_value,
    text_of,
    walk,
)

ROUTE_ATTRS = {"HttpGet": "GET", "HttpPost": "POST", "HttpPut": "PUT", "HttpDelete": "DELETE", "HttpPatch": "PATCH"}
MAP_CALLS = {"MapGet": "GET", "MapPost": "POST", "MapPut": "PUT", "MapDelete": "DELETE", "MapPatch": "PATCH"}
CLIENT_METHOD = re.compile(r"^(Get|Post|Put|Patch|Delete)(String|Stream|ByteArray|FromJson|AsJson|AsXml)?Async$")
WEBCLIENT_METHODS = {"DownloadString": "GET", "DownloadData": "GET", "UploadString": "POST", "UploadData": "POST"}
CONFIG_KEY = re.compile(r'\[\s*"([^"]+)"\s*\]')
TABLE_WRITES = ("Add", "AddAsync", "AddRange", "AddRangeAsync", "Update", "UpdateRange", "Remove", "RemoveRange")
TABLE_BULK_WRITES = ("ExecuteDelete", "ExecuteDeleteAsync", "ExecuteUpdate", "ExecuteUpdateAsync")


def flatten_json(text: str) -> dict[str, str]:
    """appsettings.json as {'Services:Payment': 'http://...'}; comments and trailing commas are tolerated."""
    cleaned = re.sub(r"^\s*//.*$", "", text, flags=re.M)
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    try:
        data = json.loads(cleaned.lstrip("﻿"))
    except ValueError:
        return {}
    out: dict[str, str] = {}

    def visit(value: Any, prefix: str) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                visit(v, f"{prefix}:{k}" if prefix else str(k))
        elif isinstance(value, list):
            for i, v in enumerate(value):
                visit(v, f"{prefix}:{i}")
        elif value is not None:
            out[prefix] = str(value)

    visit(data, "")
    return out


def config_values(files: dict[str, str]) -> dict[str, str]:
    """Effective settings: appsettings.json wins over environment variants; web.config and app.config for legacy."""
    values: dict[str, str] = {}
    for path, text in sorted(files.items()):
        name = path.rsplit("/", 1)[-1].lower()
        if name.startswith("appsettings") and name.endswith(".json"):
            for k, v in flatten_json(text).items():
                if name == "appsettings.json":
                    values[k] = v
                else:
                    values.setdefault(k, v)
        elif name in ("web.config", "app.config"):
            for m in re.finditer(r'<add\s+key\s*=\s*"([^"]+)"\s+value\s*=\s*"([^"]*)"', text, re.I):
                values[m.group(1)] = m.group(2)
    return values


def receiver_type(member: Member, receiver: str, cls: Class | None) -> str:
    """Declared type of a receiver such as `_http`, `this._http` or a parameter; '' when unknown."""
    name = receiver.removeprefix("this.").rstrip("!?")
    if name in member.types:
        return member.types[name]
    return base_type(cls.fields[name]) if cls and name in cls.fields else ""


class CsRepo:
    """All C# files of one repository, with the cross-file lookups the extractors need."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = {p: parse_file(p, t) for p, t in sorted(files.items()) if p.endswith(".cs")}
        self.config = config_values(files)
        self.constants = {k: v for f in self.files.values() for k, v in f.constants.items()}
        self.classes: dict[str, tuple[str, Class]] = {}
        for path, f in self.files.items():
            for cls in f.classes:
                self.classes.setdefault(cls.name, (path, cls))
        self.base_urls = self._base_urls()

    def value(self, node: Any) -> str | None:
        """A string literal, a constant, or a configuration lookup, joined across `+`."""
        if node is None:
            return None
        if node.type == "binary_expression":
            left, right = self.value(node.child_by_field_name("left")), self.value(node.child_by_field_name("right"))
            return (left or "{value}") + (right or "{value}") if left or right else None
        if node.type in ("postfix_unary_expression", "parenthesized_expression") and node.named_children:
            return self.value(node.named_children[0])
        literal = string_value(node)
        if literal is not None:
            return re.sub(r"\{(\w+)\}", lambda m: self.constants.get(m.group(1), m.group(0)), literal)
        text = text_of(node)
        if text.split(".")[-1] in self.constants:
            return self.constants[text.split(".")[-1]]
        key = CONFIG_KEY.search(text)
        if key:
            return self.config.get(key.group(1), "{" + key.group(1) + "}")
        return None

    def _base_urls(self) -> dict[str, str]:
        """Typed or named client -> BaseAddress, from AddHttpClient registrations."""
        out: dict[str, str] = {}
        for f in self.files.values():
            for _, member in f.members():
                for call in member.calls:
                    if call.name != "AddHttpClient":
                        continue
                    keys = [base_type(t) for t in call.type_args] or [self.value(call.arg(0)) or ""]
                    for node in walk(call.node):
                        if node.type != "assignment_expression":
                            continue
                        if not text_of(node.child_by_field_name("left")).endswith("BaseAddress"):
                            continue
                        made = next((n for n in walk(node) if n.type == "argument" and n.named_children), None)
                        url = self.value(made.named_children[-1]) if made else None
                        out.update({k: url for k in keys if k and url})
        return out

    def resolve_type(self, name: str) -> str:
        """An interface resolves to its only implementation in the repository."""
        if name in self.classes and self.classes[name][1].kind != "interface":
            return name
        found = [c for c, (_, cls) in self.classes.items() if name in [base_type(b) for b in cls.bases]]
        return found[0] if len(found) == 1 else name


def route_join(prefix: str, path: str) -> str:
    if path.startswith("~/"):
        return path[1:]
    joined = "/".join(p.strip("/") for p in (prefix, path) if p.strip("/"))
    return "/" + re.sub(r"\{\*?(\w+)[^}]*\}", r"{\1}", joined)


def _endpoint(path: str, line: int, end: int, symbol: str, verb: str, route: str, framework: str) -> dict[str, Any]:
    return {
        "file": path,
        "line": line,
        "line_end": end,
        "symbol": symbol,
        "method": verb,
        "path": route,
        "framework": framework,
    }


def endpoints_of(path: str, f: CsFile) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for cls in f.classes:
        attrs = {n: (v[0] if v else "") for n, v in cls.attributes}
        prefix = attrs.get("RoutePrefix", attrs.get("Route", ""))
        prefix = prefix.replace("[controller]", cls.name.removesuffix("Controller").lower())
        for m in cls.members:
            names = dict(m.attributes)
            for name, verb in ROUTE_ATTRS.items():
                if name in names:
                    template = (names[name] or names.get("Route") or [""])[0].replace("[action]", m.name.lower())
                    out.append(_endpoint(path, m.line, m.end, m.symbol, verb, route_join(prefix, template), "aspnet"))
    if f.top_level:
        groups = {}
        for node in walk(f.root):
            if node.type == "variable_declarator":
                found = re.search(r'=\s*\w+\.MapGroup\(\s*"([^"]+)"', text_of(node))
                if found:
                    groups[text_of(node.child_by_field_name("name"))] = found.group(1)
        for call in f.top_level.calls:
            pattern = string_value(call.arg(0)) if call.name in MAP_CALLS else None
            if pattern is not None:
                route, verb = route_join(groups.get(call.receiver, ""), pattern), MAP_CALLS[call.name]
                symbol = f"Program.{verb} {route}"
                out.append(_endpoint(path, call.line, end_of(call.node), symbol, verb, route, "minimal-api"))
    return out


def enclosing_symbol(member: Member, line: int, endpoints: list[dict[str, Any]], path: str) -> str:
    """Code inside a minimal API handler belongs to that endpoint, not to Program.Main."""
    if member.symbol == "Program.Main":
        for ep in endpoints:
            if ep["file"] == path and ep["framework"] == "minimal-api" and ep["line"] <= line <= ep["line_end"]:
                return str(ep["symbol"])
    return member.symbol


def _local_value(repo: CsRepo, member: Member, name: str) -> str | None:
    for node in walk(member.node):
        if node.type == "variable_declarator" and text_of(node.child_by_field_name("name")) == name:
            return repo.value(node.named_children[-1])
    return None


def http_call(repo: CsRepo, cls: Class | None, member: Member, call: Call) -> tuple[str, str] | None:
    """(method, url) when the call is an outbound HTTP request."""
    kind = receiver_type(member, call.receiver, cls)
    sent = CLIENT_METHOD.match(call.name)
    named_like_client = not kind and re.search(r"http|client", call.receiver, re.I)
    if sent and (kind == "HttpClient" or named_like_client):
        arg = call.arg(0)
        url = repo.value(arg)
        if url is None and arg is not None:
            url = _local_value(repo, member, text_of(arg))
        address = url or "{url}"
        base = repo.base_urls.get(member.cls, "")
        if address.startswith("/") and base:
            address = base.rstrip("/") + address
        return sent.group(1).upper(), address
    if call.name in ("Create", "CreateHttp") and call.receiver.split(".")[-1] in ("WebRequest", "HttpWebRequest"):
        verb = re.search(r'\.Method\s*=\s*"(\w+)"', text_of(member.node))
        arg = call.arg(0)
        url = repo.value(arg)
        if url is None and arg is not None:
            url = _local_value(repo, member, text_of(arg))
        return (verb.group(1).upper() if verb else "GET"), url or "{url}"
    if call.name in WEBCLIENT_METHODS and kind == "WebClient":
        return WEBCLIENT_METHODS[call.name], repo.value(call.arg(0)) or "{url}"
    return None


def _topic(path: str, line: int, symbol: str, topic: str, direction: str) -> dict[str, Any]:
    return {"file": path, "line": line, "symbol": symbol, "topic": topic, "direction": direction}


def message_topics(repo: CsRepo, f: CsFile) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    mass_transit = "MassTransit" in f.usings
    for cls, member in f.members():
        binds: dict[str, str] = {}
        for call in member.calls:
            if call.name in ("QueueBind", "QueueBindAsync"):
                queue, key = repo.value(call.arg(0, "queue")), repo.value(call.arg(2, "routingKey"))
                if queue and key:
                    binds[queue] = key
        for call in member.calls:
            topic, direction = None, "PUBLISHES"
            if call.name in ("BasicPublish", "BasicPublishAsync"):
                topic = repo.value(call.arg(1, "routingKey"))
            elif call.name in ("BasicConsume", "BasicConsumeAsync"):
                queue = repo.value(call.arg(0, "queue"))
                topic, direction = binds.get(queue or "", queue), "SUBSCRIBES"
            elif call.name in ("Publish", "Send") and mass_transit:
                made = call.arg(0)
                if call.type_args:
                    topic = base_type(call.type_args[0])
                elif made is not None and made.type == "object_creation_expression":
                    topic = base_type(text_of(made.child_by_field_name("type")))
            if topic:
                out.append(_topic(f.path, call.line, member.symbol, topic, direction))
        if cls and member.name == "Consume":
            for b in cls.bases:
                m = re.match(r"(?:\w+\.)*IConsumer<\s*([\w.]+)\s*>", b)
                if m:
                    out.append(_topic(f.path, member.line, member.symbol, base_type(m.group(1)), "SUBSCRIBES"))
    return out


def _entity_tables(repo: CsRepo, facts: Any) -> dict[str, str]:
    """DbSet property name -> table name, and one data model per entity."""
    tables: dict[str, str] = {}
    for path, f in repo.files.items():
        for cls in f.classes:
            if not any(base_type(b).endswith("DbContext") for b in cls.bases):
                continue
            for name, kind in cls.fields.items():
                m = re.match(r"DbSet<\s*([\w.]+)\s*>", kind)
                if m:
                    entity = base_type(m.group(1))
                    tables[name] = name.lower()
                    where, model = repo.classes.get(entity, (path, cls))
                    facts.data_models.append(
                        {"file": where, "line": model.line, "symbol": entity, "table": name.lower()}
                    )
    return tables


def cs_facts(files: dict[str, str], facts: Any, repo: CsRepo | None = None) -> CsRepo:
    """Add the C# facts of one repository to a RepoFacts."""
    from hapm_sentinel.facts import SQL_HINT, sql_tables

    repo = repo or CsRepo(files)
    tables = _entity_tables(repo, facts)
    for path, f in repo.files.items():
        endpoints = endpoints_of(path, f)
        facts.endpoints += endpoints
        facts.topics += message_topics(repo, f)
        if f.constants:
            facts.constants[path] = dict(f.constants)
        for cls, member in f.members():
            for call in member.calls:
                symbol = enclosing_symbol(member, call.line, endpoints, path)
                where = {"file": path, "line": call.line, "symbol": symbol}
                sent = http_call(repo, cls, member, call)
                if sent:
                    facts.http_calls.append({**where, "method": sent[0], "url": sent[1]})
                parts = call.receiver.split(".")
                if len(parts) >= 2 and parts[-1] in tables:
                    access = "WRITES" if call.name in TABLE_WRITES + TABLE_BULK_WRITES else "READS"
                    facts.tables.append({**where, "table": tables[parts[-1]], "access": access})
            for node in walk(member.node):
                if node.type in STRINGS:
                    sql = string_value(node) or ""
                    if SQL_HINT.search(sql) and " " in sql.strip():
                        line = line_of(node)
                        sql_tables(facts, path, line, enclosing_symbol(member, line, endpoints, path), sql)
    return repo
