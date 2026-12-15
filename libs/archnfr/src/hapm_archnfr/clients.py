"""Outbound HTTP clients in C#: where each is created, and which timeout, retry and breaker settings apply."""

import re
from dataclasses import dataclass, field

from hapm_codeintel.csharp import Node, ancestor, base_type, line_of, text_of, walk

from hapm_archnfr.code import RepoCode

POLICY = re.compile(
    r"\b(AddStandardResilienceHandler|AddStandardHedgingHandler|AddResilienceHandler|AddPolicyHandler\w*|"
    r"AddTransientHttpErrorPolicy)\b"
)
INLINE_POLICY = re.compile(r"\b(Policy|ResiliencePipeline\w*|IAsyncPolicy)\b")
STANDARD = re.compile(r"\bAddStandard(Resilience|Hedging)Handler\b")
RETRY = re.compile(r"\b(WaitAndRetry\w*|RetryAsync|Retry|RetryForever\w*|AddRetry)\s*\(")
BREAKER = re.compile(r"CircuitBreaker")
JITTER = re.compile(r"jitter|Random", re.I)
TIMEOUT = re.compile(r"\.?\bTimeout\s*=\s*([^;,}\n]+)")
INFINITE = re.compile(r"InfiniteTimeSpan|Timeout\.Infinite\b")


@dataclass
class HttpClientUse:
    name: str  # typed client class, client name or variable
    kind: str  # registration | new | webrequest | webclient
    file: str
    line: int
    symbol: str
    evidence: str
    timeout: str | None = None
    policies: list[str] = field(default_factory=list)
    retries: int = 0
    jitter: bool = False
    breaker: bool = False
    users: list[str] = field(default_factory=list)  # symbols that send requests through it

    @property
    def timeout_ok(self) -> bool:
        return self.timeout is not None and not INFINITE.search(self.timeout)


def _statement(node: Node) -> str:
    """The whole fluent chain a registration belongs to."""
    outer = ancestor(node, ("expression_statement", "global_statement", "local_declaration_statement"))
    return text_of(outer or node)


def _timeout(text: str) -> str | None:
    m = TIMEOUT.search(text)
    return m.group(1).strip() if m else None


def http_clients(code: RepoCode) -> list[HttpClientUse]:
    out: list[HttpClientUse] = []
    defaults = " ".join(
        _statement(call.node)
        for f in code.cs.files.values()
        for _, m in f.members()
        for call in m.calls
        if call.name == "ConfigureHttpClientDefaults"
    )
    senders = [(h["symbol"], h["file"]) for h in code.facts.http_calls if h["file"].endswith(".cs")]
    for path, f in code.cs.files.items():
        for cls, member in f.members():
            class_text = text_of(ancestor(member.node, ("class_declaration",))) if cls else text_of(member.node)
            for call in member.calls:
                if call.name == "AddHttpClient":
                    typed = [code.cs.resolve_type(base_type(t)) for t in call.type_args]
                    name = typed[-1] if typed else (code.cs.value(call.arg(0)) or "default")
                    chain = _statement(call.node) + defaults
                    owner = code.cs.classes.get(name)
                    owner_text = ""
                    if owner:  # a typed client may set its own timeout in its constructor
                        owner_text = "\n".join(text_of(m.node) for m in owner[1].members if m.name == name)
                    out.append(
                        _client(name, "registration", path, call.line, member.symbol, chain, _timeout(chain + owner_text),
                                [s for s, _ in senders if s.split(".")[0] == name])
                    )  # fmt: skip
                elif call.name in ("Create", "CreateHttp") and call.receiver.endswith("WebRequest"):
                    use = _client("WebRequest", "webrequest", path, call.line, member.symbol, text_of(call.node),
                                  _timeout(text_of(member.node)), [member.symbol])  # fmt: skip
                    if INLINE_POLICY.search(class_text):
                        use.policies.append("inline policy")
                    out.append(use)
            for node in walk(member.node):
                if node.type != "object_creation_expression":
                    continue
                made = base_type(text_of(node.child_by_field_name("type")))
                if made in ("HttpClient", "WebClient"):
                    users = list(dict.fromkeys(s for s, file in senders if file == path)) or [member.symbol]
                    timeout = _timeout(class_text) if made == "HttpClient" else None  # WebClient has no timeout
                    use = _client(made, "new" if made == "HttpClient" else "webclient", path, line_of(node),
                                  member.symbol, text_of(node), timeout, users)  # fmt: skip
                    if INLINE_POLICY.search(class_text):
                        use.policies.append("inline policy")
                        use.breaker = bool(BREAKER.search(class_text))
                    out.append(use)
    return out


def _client(
    name: str, kind: str, path: str, line: int, symbol: str, chain: str, timeout: str | None, users: list[str]
) -> HttpClientUse:
    standard = bool(STANDARD.search(chain))
    if standard and timeout is None:
        timeout = "30 s total (standard resilience handler)"
    return HttpClientUse(
        name=name,
        kind=kind,
        file=path,
        line=line,
        symbol=symbol,
        evidence=" ".join(chain.split())[:240],
        timeout=timeout,
        policies=list(dict.fromkeys(POLICY.findall(chain))),
        retries=len(RETRY.findall(chain)) + int(standard),
        jitter=standard or bool(JITTER.search(chain)),
        breaker=standard or bool(BREAKER.search(chain)),
        users=list(dict.fromkeys(users)),
    )
