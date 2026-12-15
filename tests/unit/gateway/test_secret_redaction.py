"""Secrets never reach a provider, and redaction keeps line numbers and code intact (ADR-0024)."""

import pytest
from hapm_codeintel import redact_secrets
from hapm_config import SandboxConfig
from hapm_developer.guardrails import check_change
from hapm_gateway.providers import ChatResult, EmbedResult

from tests.unit.gateway.test_gateway import CONFIG, HEADERS, make

FAKE = "FakeProbe123"  # a made-up value; nothing here is a real credential
SECRETS = [
    f"Server=db;User Id=sa;Password={FAKE};",
    f"Endpoint=sb://x.servicebus.windows.net/;SharedAccessKeyName=Root;SharedAccessKey={FAKE}",
    f"postgresql://app:{FAKE}@db/orders",
    f"amqp://guest:{FAKE}@rabbit:5672/",
    f'"Password": "{FAKE}"',
    f"<add key='ApiPassword' value='{FAKE}' />",
    f"db_password: {FAKE}",
    f"API_KEY={FAKE}",
    "-----BEGIN " + f"PRIVATE KEY-----\n{FAKE}\n-----END PRIVATE KEY-----",
]
NOT_SECRETS = [
    "def login(user: str, password: str) -> None:",
    "connect(password=settings.password)",
    "password: string;",
    '"Password": "${DB_PASSWORD}"',
    "token_ref: env:JIRA_API_TOKEN",
    "var cts = new CancellationTokenSource();",
    "http://payment-service:8080/api/pay",
    '"SecretName": "orders-db"',
]


@pytest.mark.parametrize("text", SECRETS)
def test_secret_values_are_replaced_and_lines_kept(text: str) -> None:
    out, n = redact_secrets(text)
    assert FAKE not in out and n >= 1
    assert out.count("\n") == text.count("\n")


@pytest.mark.parametrize("text", NOT_SECRETS)
def test_code_and_references_are_untouched(text: str) -> None:
    assert redact_secrets(text) == (text, 0)


class Spy:
    name = "fake"

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def chat(self, model, messages, max_tokens, options):  # type: ignore[no-untyped-def]
        self.seen += [m["content"] for m in messages]
        return ChatResult("ok", 1, 1, model)

    async def embed(self, model, inputs):  # type: ignore[no-untyped-def]
        self.seen += inputs
        return EmbedResult([[0.0]] * len(inputs), 1, model)


def test_provider_and_stored_record_never_see_the_secret() -> None:
    spy = Spy()
    client, recorder = make(config=CONFIG, providers={"fake": spy})
    text = "\n".join(SECRETS)
    body = {"model": "fast", "messages": [{"role": "user", "content": text}]}
    assert client.post("/v1/chat", json=body, headers=HEADERS).status_code == 200
    assert client.post("/v1/embeddings", json={"model": "embed", "input": text}, headers=HEADERS).status_code == 200
    assert len(spy.seen) == 2 and all(FAKE not in s for s in spy.seen)
    assert FAKE not in str(recorder.usages)


def test_a_model_edit_cannot_write_the_placeholder_into_code() -> None:
    before = {"a.py": 'URL = "x"\nPW = load()\n'}
    result = check_change(before, {"a.py": 'URL = "x"\nPW = "[REDACTED:secret]"\n'}, SandboxConfig())
    assert not result.ok and "placeholder" in result.blocked[0]
