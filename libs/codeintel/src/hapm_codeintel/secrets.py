"""Secret redaction shared by the gateway, the snapshot guardrails and the architecture/NFR extractors.

Only the secret value is replaced, never the key or the line breaks, so evidence line numbers stay valid.
References and placeholders (env:, kv:, ${VAR}, {{ value }}, <token>) are not secrets and are kept.
"""

import re

PLACEHOLDER = "[REDACTED:secret]"
_KEY = r"[\w.\-:]*(?:password|passwd|pwd|secret|api[_\-]?key|access[_\-]?key|account[_\-]?key|private[_\-]?key|token)"
_SAFE_VALUE = re.compile(r"^(?:\$|\{|<|%|#\{|\*+$|env:|kv:|\[REDACTED)", re.I)

# Each pattern captures (prefix, value); only the value is replaced.
_VALUE_PATTERNS = [
    # Connection strings: ...;Password=x;  ...;SharedAccessKey=x
    re.compile(
        r"""((?:[;"'])\s*(?:password|pwd|accountkey|sharedaccesskey|sharedaccesssignature|sharedsecret)\s*=\s*)([^;"'\s]+)""",
        re.I,
    ),
    # URLs with credentials: amqp://user:pass@host
    re.compile(r"""([a-z][a-z0-9+.\-]*://[^/\s:@"']*:)([^@\s/"']+)(?=@)""", re.I),
    # "Password": "x", password = 'x', ApiKey="x"
    re.compile(r"""(["']?\b""" + _KEY + r"""["']?\s*(?:[:=]|=>)\s*@?["'])([^"'\r\n]{4,})(?=["'])""", re.I),
    # <add key="ApiPassword" value="x" />
    re.compile(r"""((?:key|name)\s*=\s*["']""" + _KEY + r"""["']\s+value\s*=\s*["'])([^"']+)""", re.I),
    # YAML or .env: password: x9..., API_KEY=x9... (a digit is required, so type annotations never match)
    re.compile(
        r"""(^[ \t]*(?:-[ \t]+|export[ \t]+)?"""
        + _KEY
        + r"""[ \t]*[:=][ \t]*)(?=[^\s"']*\d)([^\s"',;(){}\[\]]{6,})(?=[ \t]*$)""",
        re.I | re.M,
    ),
]
# Tokens recognisable on their own.
_TOKEN_PATTERNS = [
    re.compile(r"sk[_\-](?:live|test|ant|proj)?[_\-]?[A-Za-z0-9_\-]{16,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[opsu]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]+"),
]
_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)


def redact_secrets(text: str) -> tuple[str, int]:
    """(text with secret values replaced, number of replacements). The number of lines never changes."""
    count = 0

    def value(m: re.Match[str]) -> str:
        nonlocal count
        if _SAFE_VALUE.match(m.group(2)):
            return m.group(0)
        count += 1
        return m.group(1) + PLACEHOLDER

    def token(_: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return PLACEHOLDER

    def pem(m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return PLACEHOLDER + "\n" * m.group(0).count("\n")

    text = _PEM.sub(pem, text)
    for pattern in _VALUE_PATTERNS:
        text = pattern.sub(value, text)
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub(token, text)
    return text, count


def contains_secret(text: str) -> bool:
    return redact_secrets(text)[1] > 0
