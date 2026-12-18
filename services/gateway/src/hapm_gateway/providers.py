"""Provider adapters behind one interface: Fake (tests and demo), Azure OpenAI, Anthropic, Copilot and local."""

import asyncio
import hashlib
import json
import math
import os
import re
import tempfile
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from hapm_gateway.config import ProviderConfig

EMBED_DIM = 1536
JUDGE_MARKER = "You are an evaluation judge"
SENTINEL_ENRICH_MARKER = "You are Sentinel's enrichment model"
SENTINEL_ASK_MARKER = "You are Sentinel's query planner"
PACK_EDIT_MARKER = "You change code for one child task of an epic."


def fake_pack_edit(user: str) -> str:
    """A harmless edit: one comment at the end of the first file. It shows the flow, it does not do the task."""
    m = re.search(r"<<<FILE (\S+)\n(.*?)\nFILE>>>", user, re.S)
    task = re.search(r"^TASK (\S+)", user, re.M)
    if not m or not task:
        return "{}"
    path, text = m.groups()
    mark = "//" if path.endswith((".cs", ".ts", ".js", ".java")) else "#"
    content = f"{text.rstrip()}\n\n{mark} {task.group(1)}: placeholder edit by the fake model.\n"
    return json.dumps({"edits": [{"path": path, "content": content}], "summary": "Placeholder edit by the fake model."})


def _field(text: str, name: str) -> str:
    for line in text.splitlines():
        if line.startswith(f"{name}:"):
            return line.split(":", 1)[1].strip()
    return ""


def fake_enrichment(user: str) -> str:
    """Deterministic JSON so Sentinel's enrichment plumbing runs offline. Not a quality signal."""
    import json

    label = _field(user, "NODE") or "node"
    caps = json.loads(_field(user, "CAPABILITIES") or "[]")
    words = re.findall(r"[a-z]+", label.lower())
    chosen = [c for c in caps if any(w[:4] in c.lower() for w in words if len(w) > 3)][:2]
    return json.dumps(
        {
            "summary": f"{label} (fake summary for offline tests).",
            "capabilities": chosen,
            "label": " ".join(words[:4]).title() or "Group",
        }
    )


def fake_query_plan(user: str) -> str:
    """Keyword planner standing in for a model in offline tests. Not a quality signal."""
    import json

    question = _field(user, "QUESTION") or user
    low = question.lower()
    if any(k in low for k in ("break", "impact", "affect", "depends on", "depend on", "who uses", "callers")):
        intent = "impact"
    elif any(k in low for k in ("path", "between", "connect", "reach")):
        intent = "path"
    elif any(k in low for k in ("test", "coverage", "untested")):
        intent = "coverage"
    elif any(k in low for k in ("explain", "what is", "what does", "describe")):
        intent = "explain"
    else:
        intent = "find"
    names = re.findall(
        r"`([^`]+)`|\b([A-Za-z_][A-Za-z0-9_]*(?:[\./][A-Za-z0-9_\.\-]+)+|[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*|[a-z]+_[a-z0-9_]+)\b",
        question,
    )
    entities = [a or b for a, b in names][:2]
    plan = {
        "question": question,
        "intent": intent,
        "entities": entities[:1] if intent != "path" else entities[:1],
        "target": entities[1] if intent == "path" and len(entities) > 1 else None,
        "depth": 2,
    }
    return json.dumps(plan)


@dataclass
class ChatResult:
    content: str
    prompt_tokens: int
    completion_tokens: int
    model: str


@dataclass
class EmbedResult:
    vectors: list[list[float]]
    prompt_tokens: int
    model: str


class ProviderError(Exception):
    """status is the HTTP status the gateway returns; retryable errors trigger fallback."""

    def __init__(self, status: int, message: str, retryable: bool) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class Provider(Protocol):
    name: str

    async def chat(
        self, model: str, messages: list[dict[str, str]], max_tokens: int | None, options: dict[str, Any]
    ) -> ChatResult: ...

    async def embed(self, model: str, inputs: list[str]) -> EmbedResult: ...


def _words(text: str) -> int:
    return max(1, len(text.split()))


def map_http_error(exc: Exception) -> ProviderError:
    """Map provider transport and HTTP errors to gateway errors."""
    if isinstance(exc, httpx.TimeoutException):
        return ProviderError(504, "provider timed out", retryable=True)
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 429:
            return ProviderError(429, "provider rate limited", retryable=True)
        if code >= 500:
            return ProviderError(502, f"provider error {code}", retryable=True)
        if code in (401, 403):
            return ProviderError(502, "provider rejected credentials", retryable=False)
        return ProviderError(400, f"provider rejected request ({code})", retryable=False)
    if isinstance(exc, httpx.TransportError):
        return ProviderError(502, "provider unreachable", retryable=True)
    return ProviderError(500, f"unexpected provider error: {exc}", retryable=False)


class FakeProvider:
    """Deterministic: the same input always gives the same output, cost and tokens."""

    def __init__(self, name: str, always_fail: bool = False) -> None:
        self.name = name
        self.always_fail = always_fail

    async def chat(
        self, model: str, messages: list[dict[str, str]], max_tokens: int | None, options: dict[str, Any]
    ) -> ChatResult:
        delay = min(float(options.get("fake_delay_seconds", 0) or 0), 60.0)
        if delay:
            await asyncio.sleep(delay)
        if self.always_fail:
            raise ProviderError(502, "fake provider configured to fail", retryable=True)
        prompt = " ".join(m["content"] for m in messages)
        user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        if "FAKE_PROVIDER_ERROR" in user:
            raise ProviderError(400, "fake provider rejected request", retryable=False)
        system = " ".join(m["content"] for m in messages if m["role"] == "system")
        if JUDGE_MARKER in system:
            score = 0.0 if "FAIL_JUDGE" in user else 1.0
            content = f'{{"score": {score}, "reason": "deterministic fake judge"}}'
        elif SENTINEL_ENRICH_MARKER in system:
            content = fake_enrichment(user)
        elif SENTINEL_ASK_MARKER in system:
            content = fake_query_plan(user)
        elif PACK_EDIT_MARKER in system:
            content = fake_pack_edit(user)
        else:
            text = user.split(":", 1)[-1].strip() if ":" in user else user
            words = text.split()
            content = "Summary: " + " ".join(words[:20]) + ("..." if len(words) > 20 else "")
        if max_tokens:
            content = " ".join(content.split()[:max_tokens])
        return ChatResult(content, _words(prompt), _words(content), model)

    async def embed(self, model: str, inputs: list[str]) -> EmbedResult:
        if self.always_fail:
            raise ProviderError(502, "fake provider configured to fail", retryable=True)
        return EmbedResult([fake_embedding(t) for t in inputs], sum(_words(t) for t in inputs), model)


def fake_embedding(text: str) -> list[float]:
    """Bag-of-words hashing: texts sharing words get similar vectors. Mechanics only, not quality."""
    vec = [0.0] * EMBED_DIM
    for word in text.lower().split():
        digest = hashlib.sha256(word.strip(".,!?;:").encode()).digest()
        vec[int.from_bytes(digest[:4], "big") % EMBED_DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class AzureOpenAIProvider:
    def __init__(self, name: str, endpoint: str, api_key: str, api_version: str, client: httpx.AsyncClient) -> None:
        self.name = name
        self._base = endpoint.rstrip("/")
        self._key = api_key
        self._version = api_version
        self._client = client

    async def _post(self, deployment: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base}/openai/deployments/{deployment}/{path}"
        try:
            resp = await self._client.post(
                url, params={"api-version": self._version}, headers={"api-key": self._key}, json=body
            )
            resp.raise_for_status()
        except Exception as exc:
            raise map_http_error(exc) from exc
        data: dict[str, Any] = resp.json()
        return data

    async def chat(
        self, model: str, messages: list[dict[str, str]], max_tokens: int | None, options: dict[str, Any]
    ) -> ChatResult:
        body: dict[str, Any] = {"messages": messages}
        if max_tokens:
            body["max_tokens"] = max_tokens
        data = await self._post(model, "chat/completions", body)
        usage = data.get("usage", {})
        return ChatResult(
            data["choices"][0]["message"]["content"] or "",
            int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)),
            str(data.get("model", model)),
        )

    async def embed(self, model: str, inputs: list[str]) -> EmbedResult:
        data = await self._post(model, "embeddings", {"input": inputs})
        vectors = [item["embedding"] for item in sorted(data["data"], key=lambda i: i["index"])]
        return EmbedResult(vectors, int(data.get("usage", {}).get("prompt_tokens", 0)), model)


class AnthropicProvider:
    URL = "https://api.anthropic.com/v1/messages"

    def __init__(self, name: str, api_key: str, client: httpx.AsyncClient) -> None:
        self.name = name
        self._key = api_key
        self._client = client

    async def chat(
        self, model: str, messages: list[dict[str, str]], max_tokens: int | None, options: dict[str, Any]
    ) -> ChatResult:
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens or 1024,
            "messages": [m for m in messages if m["role"] in ("user", "assistant")],
        }
        if system:
            body["system"] = system
        try:
            resp = await self._client.post(
                self.URL,
                headers={"x-api-key": self._key, "anthropic-version": "2023-06-01"},
                json=body,
            )
            resp.raise_for_status()
        except Exception as exc:
            raise map_http_error(exc) from exc
        data = resp.json()
        text = "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")
        usage = data.get("usage", {})
        return ChatResult(
            text, int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0)), str(data.get("model", model))
        )

    async def embed(self, model: str, inputs: list[str]) -> EmbedResult:
        raise ProviderError(400, "anthropic provider does not offer embeddings", retryable=False)


class LocalOpenAIProvider:
    """OpenAI-compatible server on the office machine: Ollama (/v1), llama.cpp llama-server or vLLM.

    Concurrency is capped per provider because Ollama and llama.cpp serve one request at a time by default.
    `response_format` is forwarded according to json_mode, so Sentinel can ask for schema-constrained JSON.
    """

    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: str,
        client: httpx.AsyncClient,
        max_concurrency: int,
        json_mode: str,
        timeout: float,
    ) -> None:
        self.name = name
        self._base = base_url.rstrip("/")
        self._key = api_key
        self._client = client
        self._limit = asyncio.Semaphore(max_concurrency)
        self._json_mode = json_mode
        self._timeout = timeout

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._key}"} if self._key else {}
        async with self._limit:
            try:
                resp = await self._client.post(
                    f"{self._base}/{path}", headers=headers, json=body, timeout=self._timeout
                )
                resp.raise_for_status()
            except Exception as exc:
                raise map_http_error(exc) from exc
        data: dict[str, Any] = resp.json()
        return data

    async def chat(
        self, model: str, messages: list[dict[str, str]], max_tokens: int | None, options: dict[str, Any]
    ) -> ChatResult:
        body: dict[str, Any] = {"model": model, "messages": messages, "temperature": 0}
        if max_tokens:
            body["max_tokens"] = max_tokens
        fmt = options.get("response_format")
        if fmt and self._json_mode == "json_schema":
            body["response_format"] = fmt
        elif fmt and self._json_mode == "json_object":
            body["response_format"] = {"type": "json_object"}
        data = await self._post("chat/completions", body)
        usage = data.get("usage", {})
        return ChatResult(
            data["choices"][0]["message"].get("content") or "",
            int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)),
            str(data.get("model", model)),
        )

    async def embed(self, model: str, inputs: list[str]) -> EmbedResult:
        data = await self._post("embeddings", {"model": model, "input": inputs})
        vectors = [item["embedding"] for item in sorted(data["data"], key=lambda i: i["index"])]
        return EmbedResult(vectors, int(data.get("usage", {}).get("prompt_tokens", 0)), model)


class CopilotProvider:
    """GitHub Copilot through the official SDK (microsoft-copilot-sdk), used as a plain chat model (ADR-0025).

    Sessions start in "empty" mode with no tools, so the model can only answer. Only the configured token is
    used: never the signed-in user, an IDE session or a token from the environment.
    """

    def __init__(self, name: str, token: str, base_directory: str | None, max_concurrency: int, timeout: float) -> None:
        self.name = name
        self._token = token
        # Empty mode needs its own storage; it never falls back to the user's ~/.copilot.
        self._base_directory = base_directory or tempfile.mkdtemp(prefix="hapm-copilot-")
        self._limit = asyncio.Semaphore(max_concurrency)
        self._starting = asyncio.Lock()
        self._timeout = timeout
        self._client: Any = None

    async def _connect(self) -> Any:
        async with self._starting:
            if self._client is None:
                from copilot import CopilotClient, RuntimeConnection  # optional extra: hapm-gateway[copilot]

                client = CopilotClient(
                    mode="empty",
                    github={"token": self._token, "use_logged_in_user": False},
                    runtime=RuntimeConnection.for_default(base_directory=self._base_directory),
                )
                await client.start()
                self._client = client
            return self._client

    async def chat(
        self, model: str, messages: list[dict[str, str]], max_tokens: int | None, options: dict[str, Any]
    ) -> ChatResult:
        # The SDK has no limit on output tokens, so max_tokens is not sent; the gateway budget still applies.
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        prompt = "\n\n".join(m["content"] for m in messages if m["role"] != "system")
        schema = ((options.get("response_format") or {}).get("json_schema") or {}).get("schema")
        used = {"input": 0, "output": 0, "model": model}

        def on_event(event: Any) -> None:
            if type(event.data).__name__ == "AssistantUsageData":
                used["input"] += int(event.data.input_tokens or 0)
                used["output"] += int(event.data.output_tokens or 0)
                used["model"] = str(event.data.model or model)

        async with self._limit:
            session = None
            try:
                client = await self._connect()
                session = await client.create_session(
                    model=model,
                    system_message={"mode": "replace", "content": system} if system else None,
                    tools={"available_tools": []},
                )
                session.on(on_event)
                event = await session.send_and_wait(prompt, response_schema=schema, timeout=self._timeout)
            except TimeoutError as exc:
                raise ProviderError(504, "copilot timed out", retryable=True) from exc
            except ImportError as exc:
                raise ProviderError(502, "the Copilot SDK is not installed (hapm-gateway[copilot])", False) from exc
            except Exception as exc:  # the SDK raises untyped errors; the text may hold prompt data
                raise ProviderError(502, f"copilot failed ({type(exc).__name__})", retryable=True) from exc
            finally:
                if session is not None:
                    await self._forget(session)
        content = getattr(getattr(event, "data", None), "content", None)
        if not content:
            raise ProviderError(502, "copilot returned no answer", retryable=True)
        return ChatResult(str(content), used["input"], used["output"], str(used["model"]))

    async def _forget(self, session: Any) -> None:
        """Delete the conversation from disk: it holds repository content."""
        try:
            session_id = session.session_id
            await session.disconnect()
            await self._client.delete_session(session_id)
        except Exception:
            import logging

            logging.getLogger(__name__).warning("copilot session could not be deleted", exc_info=True)

    async def embed(self, model: str, inputs: list[str]) -> EmbedResult:
        raise ProviderError(400, "copilot_sdk does not offer embeddings", retryable=False)


def _secret(ref: str | None, legacy_env: str | None) -> str:
    """Resolve env:/kv: references (hapm_config), falling back to the older *_env field names."""
    from hapm_config import resolve_ref

    if ref:
        return resolve_ref(ref, required=False) or ""
    return os.environ.get(legacy_env or "", "")


def build_provider(name: str, cfg: ProviderConfig, client: httpx.AsyncClient) -> Provider | None:
    """Return None when a real provider has no credentials, so it is simply unavailable."""
    if cfg.type == "fake":
        return FakeProvider(name, cfg.always_fail)
    if cfg.type == "copilot_sdk":
        token = _secret(cfg.github_token_ref, None)
        if not token:
            return None
        return CopilotProvider(name, token, cfg.base_directory, cfg.max_concurrency, cfg.timeout_seconds)
    key = _secret(cfg.api_key_ref, cfg.api_key_env)
    if cfg.type == "local_openai":
        base = _secret(cfg.base_url_ref, None) or (cfg.endpoint or "")
        if not base:
            return None
        return LocalOpenAIProvider(name, base, key, client, cfg.max_concurrency, cfg.json_mode, cfg.timeout_seconds)
    if cfg.type == "azure_openai":
        endpoint = _secret(cfg.endpoint_ref, cfg.endpoint_env) or (cfg.endpoint or "")
        if not (key and endpoint):
            return None
        return AzureOpenAIProvider(name, endpoint, key, cfg.api_version or "2024-10-21", client)
    if not key:
        return None
    return AnthropicProvider(name, key, client)
