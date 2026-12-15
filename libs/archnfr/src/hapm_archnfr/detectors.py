"""Detectors for rules that need more than one syntax node: registrations, call graphs, configuration files.

Each returns hits with a file and line. When a name cannot be resolved the detector stays silent.
"""

import re
from collections.abc import Callable, Iterator

from hapm_codeintel.csharp import Node, ancestor, line_of, text_of, walk

from hapm_archnfr.clients import INFINITE, RETRY, http_clients
from hapm_archnfr.extract import k8s_documents, k8s_name
from hapm_archnfr.rules import Context, Hit

BACKOFF = re.compile(r"Math\.Pow|Exponential|Decorrelated|Jitter|Random|\*\*|2\s*<<|random", re.I)
WAIT = re.compile(r"\b(Task\.Delay|Thread\.Sleep|time\.sleep|asyncio\.sleep)\b")
PY_VERBS = "(get|post|put|patch|delete|head|request)"
PY_HTTP = re.compile(rf"^(requests|httpx)\.{PY_VERBS}$")
PY_RETRY = re.compile(r"@\s*(\w+\.)*(retry|backoff|on_exception|stamina)\b|HTTPAdapter|Retrying\b|Retry\(")
TS_HTTP = re.compile(r"^(?:this\.)?(\w+)\.(get|post|put|patch|delete|request)$")
DEDUP = re.compile(
    r"idempot|dedup|already_?processed|processed_?(messages|events|ids)|message_?id|inbox|exactly.?once", re.I
)
COMPENSATE = re.compile(r"compensat|saga|rollback|refund|release_?reservation|cancel(reservation|payment|order)", re.I)
LOOPS = ("for_statement", "foreach_statement", "while_statement", "do_statement", "for_in_statement")


def _rabbit_calls(ctx: Context, *names: str) -> Iterator[tuple[str, int]]:
    for path, (_, root) in ctx.code.trees.items():
        for node in walk(root):
            if node.type in ("call", "invocation_expression"):
                name = text_of(node.child_by_field_name("function")).split(".")[-1]
                if name in names:
                    yield path, line_of(node)


# --- stability -------------------------------------------------------------------------------------------


def http_client_without_timeout(ctx: Context) -> Iterator[Hit]:
    for c in http_clients(ctx.code):
        if not c.timeout_ok:
            why = "infinite timeout" if c.timeout else "no explicit timeout"
            text = f"{ctx.source_line(c.file, c.line)}  ({why})"
            yield Hit(file=c.file, line=c.line, symbol=c.symbol, evidence=text, symbols=c.users or [c.symbol])


def http_client_without_resilience(ctx: Context) -> Iterator[Hit]:
    for c in http_clients(ctx.code):
        if not c.policies:
            yield Hit(file=c.file, line=c.line, symbol=c.symbol, symbols=c.users or [c.symbol])


def http_client_without_breaker(ctx: Context) -> Iterator[Hit]:
    """Only clients that do have a policy; a client with no policy at all is the previous rule."""
    for c in http_clients(ctx.code):
        if c.policies and not c.breaker and "inline policy" not in c.policies:
            yield Hit(file=c.file, line=c.line, symbol=c.symbol, symbols=c.users or [c.symbol])


def _retry_loops(ctx: Context) -> Iterator[tuple[str, Node, str]]:
    """C# counting loops that catch a failure and try a remote call again: (file, loop, symbol).

    foreach is left out: catching a failure there moves on to the next item, it does not retry.
    """
    sent = {(h["file"], h["line"]) for h in ctx.code.facts.http_calls}
    for path, (lang, root) in ctx.code.trees.items():
        if lang != "csharp":
            continue
        for node in walk(root):
            if node.type not in LOOPS or node.type == "foreach_statement" or "catch" not in text_of(node):
                continue
            if any(f == path and line_of(node) <= n <= node.end_point[0] + 1 for f, n in sent):
                yield path, node, ctx.code.symbol_at(path, line_of(node))


def retry_without_backoff(ctx: Context) -> Iterator[Hit]:
    for path, loop, symbol in _retry_loops(ctx):
        text = text_of(loop)
        if not (WAIT.search(text) and BACKOFF.search(text)):
            yield Hit(file=path, line=line_of(loop), symbol=symbol)
    for path, f in ctx.code.cs.files.items():
        for _, member in f.members():
            for call in member.calls:
                args = " ".join(text_of(a.node) for a in call.args)
                if RETRY.match(f"{call.name}(") and not BACKOFF.search(args) and "Retry" in call.name:
                    names = [c.users for c in http_clients(ctx.code) if c.file == path and c.line <= call.line]
                    users = names[-1] if names else []
                    yield Hit(file=path, line=call.line, symbol=member.symbol, symbols=users or [member.symbol])


SWALLOW_OK = re.compile(
    r"\b(throw|raise)\b|log|warn|print|track|capture|report|\b5\d\d\b|unhealthy|not.?ready|unready", re.I
)


def swallowed_exception(ctx: Context) -> Iterator[Hit]:
    """Catch-all handlers that neither rethrow, log, use the exception, nor answer with a server error."""
    for path, (lang, root) in ctx.code.trees.items():
        if lang not in ("csharp", "python"):
            continue
        for node in walk(root):
            if node.type not in ("catch_clause", "except_clause"):
                continue
            text = text_of(node)
            head = re.match(
                r"catch\s*(?:\(\s*(?:System\.)?Exception\b\s*(\w+)?\s*\)\s*)?(?:when\b[^{]*)?\{", text
            ) or re.match(r"except(?:\s+\(?(?:Exception|BaseException)\b[^:]*?(?:\bas\s+(\w+))?)?\s*:", text)
            if not head:
                continue
            body = text[head.end() :]
            body = re.sub(r"(//|#).*", "", body)
            used = head.group(1) and re.search(rf"\b{head.group(1)}\b", body)
            if not used and not SWALLOW_OK.search(body):
                yield Hit(file=path, line=line_of(node), symbol=ctx.code.symbol_at(path, line_of(node)))


def stacked_retries(ctx: Context) -> Iterator[Hit]:
    """Two retry layers on one client multiply the load on a service that is already failing."""
    loops = {symbol.split(".")[0] for _, _, symbol in _retry_loops(ctx)}
    for c in http_clients(ctx.code):
        if c.retries > 1 or (c.retries == 1 and c.name in loops):
            yield Hit(file=c.file, line=c.line, symbol=c.symbol, symbols=c.users or [c.symbol])


def _py_http_calls(ctx: Context) -> Iterator[tuple[str, Node]]:
    for path, (lang, root) in ctx.code.trees.items():
        if lang == "python":
            for node in walk(root):
                if node.type == "call" and PY_HTTP.match(text_of(node.child_by_field_name("function"))):
                    yield path, node


def python_http_without_timeout(ctx: Context) -> Iterator[Hit]:
    """requests never times out by default; httpx uses 5 s, so it only counts when the timeout is turned off."""
    for path, node in _py_http_calls(ctx):
        text = text_of(node)
        explicit = re.search(r"\btimeout\s*=\s*([^,)]+)", text)
        off = explicit is not None and explicit.group(1).strip() == "None"
        if off or (explicit is None and text.startswith("requests.") and "**" not in text):
            yield Hit(file=path, line=line_of(node), symbol=ctx.code.symbol_at(path, line_of(node)))


def python_http_without_retry(ctx: Context) -> Iterator[Hit]:
    for path, node in _py_http_calls(ctx):
        outer = ancestor(node, ("decorated_definition", "function_definition"))
        while outer is not None and outer.type == "function_definition" and outer.parent is not None:
            if outer.parent.type != "decorated_definition":
                break
            outer = outer.parent
        loop = ancestor(node, LOOPS)
        retried = outer is not None and PY_RETRY.search(text_of(outer))
        if not retried and loop is None and not re.search(r"HTTPAdapter|Retrying\b", ctx.code.files[path]):
            yield Hit(file=path, line=line_of(node), symbol=ctx.code.symbol_at(path, line_of(node)))


def browser_http_without_timeout(ctx: Context) -> Iterator[Hit]:
    """fetch without a signal, axios without a timeout, Angular HttpClient without the RxJS timeout operator."""
    trees = {p: (lang, r) for p, (lang, r) in ctx.code.trees.items() if lang in ("typescript", "tsx")}
    if any("HttpInterceptor" in ctx.code.files[p] and "timeout(" in ctx.code.files[p] for p in trees):
        return  # one interceptor covers every Angular request
    for path, (_, root) in trees.items():
        source = ctx.code.files[path]
        angular = "@angular/common/http" in source
        axios_clients = {
            m.group(1): m.group(2)
            for m in re.finditer(r"(\w+)\s*=\s*axios\.create\((.*?)\)\s*;?\s*$", source, re.S | re.M)
        }
        for node in walk(root):
            if node.type != "call_expression":
                continue
            name = text_of(node.child_by_field_name("function"))
            args = text_of(node.child_by_field_name("arguments"))
            m = TS_HTTP.match(re.sub(r"<.*", "", name))
            missing = False
            if name in ("fetch", "window.fetch"):
                missing = not re.search(r"\bsignal\b", args)
            elif m and m.group(1) == "axios":
                missing = "timeout" not in args and "axios.defaults.timeout" not in source
            elif m and m.group(1) in axios_clients:
                missing = "timeout" not in args + axios_clients[m.group(1)] and "signal" not in args
            elif m and angular and m.group(1) in ("http", "httpClient"):
                outer = ancestor(node, ("return_statement", "expression_statement", "lexical_declaration"))
                missing = not re.search(r"\btimeout\s*\(", text_of(outer or node))
            if missing:
                yield Hit(file=path, line=line_of(node), symbol=ctx.code.symbol_at(path, line_of(node)))


def api_without_health_check(ctx: Context) -> Iterator[Hit]:
    exposed = sorted(ctx.edges("exposes"), key=lambda f: (f.file or "", f.line or 0))
    if exposed and not ctx.edges("health_check"):
        first = exposed[0]
        yield Hit(file=first.file or "", line=first.line or 1, symbol=first.from_, symbols=["*"])


def consumer_without_limits(ctx: Context) -> Iterator[Hit]:
    if re.search(r"basic_qos|BasicQos|prefetch", ctx.repo_text, re.I) or "x-dead-letter" in ctx.repo_text:
        return
    handlers = {(f.file, f.line): f.from_ for f in ctx.edges("consumes")}
    for path, line in _rabbit_calls(ctx, "basic_consume", "BasicConsume", "BasicConsumeAsync"):
        symbol = ctx.code.symbol_at(path, line)
        yield Hit(file=path, line=line, symbol=symbol, symbols=[handlers.get((path, line), symbol)])


def deployment_without_probe(ctx: Context) -> Iterator[Hit]:
    for path, first, doc in k8s_documents(ctx.code):
        kind = re.search(r"^kind:\s*(Deployment|StatefulSet)\b", doc, re.M)
        if kind and "readinessProbe" not in doc:
            line = first + doc[: kind.start()].count("\n")
            yield Hit(file=path, line=line, symbol=f"service:{k8s_name(path, doc)}")


# --- consistency -----------------------------------------------------------------------------------------


def _writes(ctx: Context, symbols: list[str]) -> bool:
    if any(f.from_ in symbols for f in ctx.edges("writes")):
        return True
    text = "\n".join(fn.text for s in symbols for fn in ctx.code.by_symbol.get(s, []))
    return bool(re.search(r"\bSaveChanges(Async)?\s*\(|\bsession\.commit\s*\(|\.save\(\)", text))


def _entry_points(ctx: Context) -> list[tuple[str, str, int, str]]:
    """(symbol, file, line, method) of endpoints and message handlers."""
    out = [(f.from_, f.file or "", f.line or 1, str(f.attrs.get("method", ""))) for f in ctx.edges("exposes")]
    out += [(f.from_, f.file or "", int(f.attrs["handler_line"]), "MESSAGE") for f in ctx.edges("consumes")]
    return out


def dual_write(ctx: Context) -> Iterator[Hit]:
    if re.search(r"outbox", ctx.repo_text, re.I):
        return
    publishers = {f.from_ for f in ctx.edges("publishes")}
    for symbol, file, line, _ in _entry_points(ctx):
        reach = ctx.code.reachable(symbol)
        if publishers & set(reach) and _writes(ctx, reach):
            yield Hit(file=file, line=line, symbol=symbol)


def consumer_not_idempotent(ctx: Context) -> Iterator[Hit]:
    remote = {f.from_ for f in ctx.edges("calls_http") if f.attrs["method"] != "GET"}
    remote |= {f.from_ for f in ctx.edges("publishes")}
    for symbol, file, line, method in _entry_points(ctx):
        if method != "MESSAGE":
            continue
        reach = ctx.code.reachable(symbol)
        if (remote & set(reach) or _writes(ctx, reach)) and not DEDUP.search(ctx.code.text_reachable(symbol)):
            yield Hit(file=file, line=line, symbol=symbol)


def post_not_idempotent(ctx: Context) -> Iterator[Hit]:
    remote = {f.from_ for f in ctx.edges("calls_http") if f.attrs["method"] != "GET"}
    remote |= {f.from_ for f in ctx.edges("publishes")}
    for symbol, file, line, method in _entry_points(ctx):
        reach = ctx.code.reachable(symbol)
        if method == "POST" and remote & set(reach) and _writes(ctx, reach):
            if not re.search(r"idempot|request_?id", ctx.code.text_reachable(symbol), re.I):
                yield Hit(file=file, line=line, symbol=symbol)


def no_compensation(ctx: Context) -> Iterator[Hit]:
    writes = [f for f in ctx.edges("calls_http") if f.attrs["method"] != "GET"]
    for symbol, file, line, _ in _entry_points(ctx):
        reach = ctx.code.reachable(symbol)
        hosts = {f.attrs["host"] or f.to for f in writes if f.from_ in reach}
        if len(hosts) >= 2 and _writes(ctx, reach) and not COMPENSATE.search(ctx.code.text_reachable(symbol)):
            yield Hit(file=file, line=line, symbol=symbol)


def repeated_save_without_transaction(ctx: Context) -> Iterator[Hit]:
    for path, f in ctx.code.cs.files.items():
        for _, m in f.members():
            saves = [c for c in m.calls if c.name in ("SaveChanges", "SaveChangesAsync")]
            if len(saves) >= 2 and not re.search(r"BeginTransaction|TransactionScope", text_of(m.node)):
                yield Hit(file=path, line=m.line, symbol=m.symbol)


# --- scalability -----------------------------------------------------------------------------------------


def unbounded_ef_query(ctx: Context) -> Iterator[Hit]:
    sets = [f.to.removeprefix("table:") for f in ctx.edges("maps_to")]
    if not sets:
        return
    query = re.compile(rf"\.({'|'.join(map(re.escape, sets))})\b(?P<chain>.*)$", re.I | re.S)
    for path, f in ctx.code.cs.files.items():
        for _, m in f.members():
            for call in m.calls:
                if call.name in ("ToList", "ToListAsync", "ToArray", "ToArrayAsync"):
                    hit = query.search(call.receiver)
                    if hit and not re.search(r"\.(Take|Where|First|Single)\w*\s*\(", hit.group("chain")):
                        yield Hit(file=path, line=call.line, symbol=m.symbol)


def remote_call_in_loop(ctx: Context) -> Iterator[Hit]:
    """One remote or database call per item. Retry loops are excluded: they repeat one call."""
    remote = {f.from_ for f in ctx.edges("calls_http", "reads", "writes")}
    lines = [(str(f.file), int(f.line or 0)) for f in ctx.edges("calls_http", "reads", "writes")]
    for symbol, calls in ctx.code.call_graph.items():
        lines += [(file, line) for target, file, line in calls if target in remote and symbol]
    for path, (_, root) in ctx.code.trees.items():
        for node in walk(root):
            if node.type not in LOOPS or node.type in ("while_statement", "do_statement"):
                continue
            body = node.child_by_field_name("body")
            if body is None or re.search(r"\battempt|\bretr(y|ies)\b", text_of(node), re.I):
                continue
            for file, line in lines:
                if file == path and line_of(body) <= line <= body.end_point[0] + 1:
                    yield Hit(file=path, line=line, symbol=ctx.code.symbol_at(path, line))


def deployment_without_autoscaling(ctx: Context) -> Iterator[Hit]:
    scaled = {f.to for f in ctx.edges("autoscales")}
    for f in ctx.edges("deploys"):
        if f.to not in scaled:
            yield Hit(file=f.file or "", line=f.line or 1, symbol=f.to)


DETECTORS: dict[str, Callable[[Context], Iterator[Hit]]] = {
    fn.__name__: fn
    for fn in (
        http_client_without_timeout,
        http_client_without_resilience,
        http_client_without_breaker,
        retry_without_backoff,
        stacked_retries,
        swallowed_exception,
        python_http_without_timeout,
        python_http_without_retry,
        browser_http_without_timeout,
        api_without_health_check,
        consumer_without_limits,
        deployment_without_probe,
        dual_write,
        consumer_not_idempotent,
        post_not_idempotent,
        no_compensation,
        repeated_save_without_transaction,
        unbounded_ef_query,
        remote_call_in_loop,
        deployment_without_autoscaling,
    )
}

__all__ = ["DETECTORS", "INFINITE"]
