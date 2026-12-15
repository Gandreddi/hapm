"""Copilot provider against a stand-in for the SDK. A live call needs a licence and the office approval."""

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest
from hapm_gateway.config import GatewayConfig, ProviderConfig
from hapm_gateway.providers import CopilotProvider, ProviderError, build_provider


class AssistantUsageData:
    input_tokens, output_tokens, model = 11, 7, "served-model"


class Session:
    session_id = "s1"

    def __init__(self, log: list[Any], fail: Exception | None) -> None:
        self.log, self.fail = log, fail

    def on(self, handler: Any) -> None:
        self.handler = handler

    async def send_and_wait(self, prompt: str, **kw: Any) -> Any:
        if self.fail:
            raise self.fail
        self.log.append(("send", prompt, kw))
        self.handler(SimpleNamespace(data=AssistantUsageData()))
        return SimpleNamespace(data=SimpleNamespace(content="answer"))

    async def disconnect(self) -> None:
        self.log.append("disconnect")


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    box = SimpleNamespace(log=[], fail=None)

    class Client:
        def __init__(self, **kw: Any) -> None:
            box.log.append(("client", kw))

        async def start(self) -> None: ...

        async def create_session(self, **kw: Any) -> Session:
            box.log.append(("session", kw))
            return Session(box.log, box.fail)

        async def delete_session(self, session_id: str) -> None:
            box.log.append(("delete", session_id))

    module = ModuleType("copilot")
    module.CopilotClient = Client  # type: ignore[attr-defined]
    module.RuntimeConnection = SimpleNamespace(for_default=lambda base_directory: base_directory)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "copilot", module)
    return box


MESSAGES = [{"role": "system", "content": "rules"}, {"role": "user", "content": "question"}]


def test_chat_has_no_tools_and_deletes_the_session(sdk: SimpleNamespace) -> None:
    provider = CopilotProvider("copilot", "tok", None, 1, 30)
    options = {"response_format": {"json_schema": {"schema": {"type": "object"}}}}
    result = asyncio.run(provider.chat("m", MESSAGES, 100, options))
    assert (result.content, result.prompt_tokens, result.completion_tokens, result.model) == (
        "answer",
        11,
        7,
        "served-model",
    )
    client, session = sdk.log[0][1], sdk.log[1][1]
    assert client["mode"] == "empty" and client["github"] == {"token": "tok", "use_logged_in_user": False}
    assert client["runtime"]  # the SDK refuses empty mode without its own storage folder
    assert session["tools"] == {"available_tools": []}
    assert session["system_message"] == {"mode": "replace", "content": "rules"}
    assert sdk.log[2] == ("send", "question", {"response_schema": {"type": "object"}, "timeout": 30})
    assert sdk.log[3:] == ["disconnect", ("delete", "s1")]


@pytest.mark.parametrize(("raised", "status"), [(TimeoutError(), 504), (RuntimeError("prompt text"), 502)])
def test_errors_do_not_leak_the_prompt_and_still_clean_up(sdk: SimpleNamespace, raised: Exception, status: int) -> None:
    sdk.fail = raised
    with pytest.raises(ProviderError) as error:
        asyncio.run(CopilotProvider("copilot", "tok", None, 1, 30).chat("m", MESSAGES, None, {}))
    assert error.value.status == status and "prompt text" not in str(error.value)
    assert ("delete", "s1") in sdk.log


def test_unavailable_without_token_or_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COPILOT_GITHUB_TOKEN", raising=False)
    cfg = ProviderConfig(type="copilot_sdk", github_token_ref="env:COPILOT_GITHUB_TOKEN")
    assert build_provider("copilot", cfg, httpx.AsyncClient()) is None
    limit = {"tokens": 1, "cost_usd": 1}
    body: dict[str, Any] = {
        "providers": {"copilot": {"type": "copilot_sdk"}},
        "aliases": {"smart": {"targets": [{"provider": "copilot", "model": "m"}]}},
        "prices": {"default": {"prompt": 0, "completion": 0}},
        "budgets": {"per_run": limit, "per_team_daily": limit},
    }
    with pytest.raises(ValueError, match="data_approval"):
        GatewayConfig.model_validate(body)
    GatewayConfig.model_validate({**body, "data_approval": "TICKET-1"})
