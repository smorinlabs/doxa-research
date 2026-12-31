"""`[execution].submit_once` sends each paid create request at most once.

Every test drives the provider-built SDK clients over a stub transport and
counts the create requests that reach it. Mocking the SDK method instead would
hide the retries that happen inside the provider libraries.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import anyio
import httpx
import httpx2
import pytest
from click.testing import CliRunner

from doxa_research.cli import cli
from doxa_research.config import ConfigManager
from doxa_research.errors import DoxaError, ProviderError
from doxa_research.interactive import ClarificationSession, InteractiveSession
from doxa_research.providers import create_provider

OPENAI_IMMEDIATE = {"kind": "immediate", "model": "gpt-4o-mini"}
OPENAI_BACKGROUND = {"kind": "background", "model": "gpt-5.6-sol"}
PERPLEXITY_IMMEDIATE = {"kind": "immediate", "model": "sonar"}
PERPLEXITY_BACKGROUND = {"kind": "background", "model": "sonar-deep-research"}
GEMINI_IMMEDIATE = {"kind": "immediate", "model": "gemini-2.5-flash-lite"}
GEMINI_BACKGROUND = {"kind": "background", "model": "deep-research-preview-04-2026"}


async def _submit(provider: Any) -> None:
    await provider.submit("prompt", "mode")


async def _stream(provider: Any) -> None:
    async for _ in provider.stream("prompt", "mode"):
        pass


Call = Callable[[Any], Awaitable[None]]

# The last element is how many create requests are sent with submit_once off:
# (after a timeout or connection error, after an HTTP 503). google-genai resends
# Deep Research creates on 408, 409, 429 and 5xx, but not on a client-side timeout.
PATHS = [
    pytest.param("openai", OPENAI_IMMEDIATE, _submit, (9, 3), id="openai-submit"),
    pytest.param("openai", OPENAI_BACKGROUND, _submit, (9, 3), id="openai-background"),
    pytest.param("openai", OPENAI_IMMEDIATE, _stream, (3, 3), id="openai-stream"),
    pytest.param("perplexity", PERPLEXITY_IMMEDIATE, _submit, (9, 3), id="perplexity-submit"),
    pytest.param("perplexity", PERPLEXITY_IMMEDIATE, _stream, (3, 3), id="perplexity-stream"),
    pytest.param("perplexity", PERPLEXITY_BACKGROUND, _submit, (1, 1), id="perplexity-background"),
    pytest.param("gemini", GEMINI_IMMEDIATE, _submit, (3, 3), id="gemini-submit"),
    pytest.param("gemini", GEMINI_IMMEDIATE, _stream, (3, 3), id="gemini-stream"),
    pytest.param("gemini", GEMINI_BACKGROUND, _submit, (1, 4), id="gemini-background"),
]


@pytest.fixture(autouse=True)
def _no_backoff_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(anyio, "sleep", AsyncMock())


def _config(submit_once: Any = None) -> ConfigManager:
    execution = {} if submit_once is None else {"submit_once": submit_once}
    return cast(ConfigManager, SimpleNamespace(data={"execution": execution, "providers": {}}))


def _provider(
    name: str, mode: dict[str, Any], submit_once: Any, respond: Callable[[Any, Any], Any]
) -> Any:
    """Build a real provider, then swap only the network transport underneath it."""
    provider: Any = create_provider(
        name, _config(submit_once), cli_api_key="placeholder", mode_config=mode
    )
    if name == "gemini":
        stub = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: respond(httpx, request))
        )
        api_client = provider.client._api_client
        api_client._async_httpx_client = stub
        # Without this, google-genai bypasses the stub whenever aiohttp is installed.
        api_client._http_options.httpx_async_client = stub
        return provider
    transport = httpx2.MockTransport(lambda request: respond(httpx2, request))
    provider.client = provider.client.copy(http_client=httpx2.AsyncClient(transport=transport))
    if name == "perplexity":
        provider._async_http = httpx2.AsyncClient(
            base_url="https://api.perplexity.ai", transport=transport
        )
    return provider


def _failing(kind: str, sent: list[Any]) -> Callable[[Any, Any], Any]:
    def respond(lib: Any, request: Any) -> Any:
        sent.append(request)
        if kind == "timeout":
            raise lib.ReadTimeout("timed out", request=request)
        if kind == "connection":
            raise lib.ConnectError("connection reset", request=request)
        return lib.Response(503, json={"error": {"message": "unavailable"}}, request=request)

    return respond


@pytest.mark.parametrize(("name", "mode", "call", "default_counts"), PATHS)
@pytest.mark.parametrize("failure", ["timeout", "connection", "http-503"])
def test_default_keeps_existing_retry_counts(
    name: str, mode: dict[str, Any], call: Call, default_counts: tuple[int, int], failure: str
) -> None:
    async def _run() -> None:
        sent: list[Any] = []
        provider = _provider(name, mode, None, _failing(failure, sent))
        with pytest.raises(DoxaError):
            await call(provider)
        assert [r.method for r in sent] == ["POST"] * default_counts[failure == "http-503"]

    asyncio.run(_run())


@pytest.mark.parametrize(("name", "mode", "call", "default_counts"), PATHS)
@pytest.mark.parametrize("failure", ["timeout", "connection", "http-503"])
def test_submit_once_sends_one_create_request(
    name: str, mode: dict[str, Any], call: Call, default_counts: tuple[int, int], failure: str
) -> None:
    async def _run() -> None:
        sent: list[Any] = []
        provider = _provider(name, mode, True, _failing(failure, sent))
        with pytest.raises(DoxaError):
            await call(provider)
        assert [r.method for r in sent] == ["POST"]

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("name", "mode"),
    [
        ("openai", OPENAI_IMMEDIATE),
        ("openai", OPENAI_BACKGROUND),
        ("perplexity", PERPLEXITY_IMMEDIATE),
        ("perplexity", PERPLEXITY_BACKGROUND),
        ("gemini", GEMINI_IMMEDIATE),
        ("gemini", GEMINI_BACKGROUND),
    ],
)
def test_submit_once_does_not_change_the_request(name: str, mode: dict[str, Any]) -> None:
    async def _run() -> None:
        sent: list[Any] = []

        def respond(lib: Any, request: Any) -> Any:
            sent.append(request)
            return lib.Response(200, json={"id": "job_1", "status": "in_progress"})

        for submit_once in (False, True):
            await _submit(_provider(name, mode, submit_once, respond))
        off, on = sent
        assert on.url == off.url
        assert on.content == off.content

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("name", "mode", "polls"),
    [("openai", OPENAI_BACKGROUND, 3), ("gemini", GEMINI_BACKGROUND, 4)],
)
def test_submit_once_leaves_status_check_retries_alone(
    name: str, mode: dict[str, Any], polls: int
) -> None:
    async def _run() -> None:
        sent: list[Any] = []

        def respond(lib: Any, request: Any) -> Any:
            sent.append(request)
            if request.method == "GET":
                return lib.Response(503, json={"error": {"message": "unavailable"}})
            return lib.Response(200, json={"id": "job_1", "status": "in_progress"})

        provider = _provider(name, mode, True, respond)
        job_id = await provider.submit("prompt", "mode")
        await provider.check_status(job_id)
        assert [r.method for r in sent] == ["POST"] + ["GET"] * polls

    asyncio.run(_run())


def test_submit_once_keeps_google_genai_off_its_resending_aiohttp_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """google-genai re-POSTs once inside its aiohttp branch, used when aiohttp is installed."""
    from google.genai import _api_client

    async def _run() -> None:
        provider: Any = create_provider(
            "gemini", _config(True), cli_api_key="placeholder", mode_config=GEMINI_IMMEDIATE
        )
        monkeypatch.setattr(_api_client, "has_aiohttp", True)
        assert provider.client._api_client._use_aiohttp() is False

    asyncio.run(_run())


def test_submit_once_refuses_to_submit_if_gemini_retries_cannot_be_disabled() -> None:
    async def _run() -> None:
        provider: Any = create_provider(
            "gemini", _config(True), cli_api_key="placeholder", mode_config=GEMINI_BACKGROUND
        )
        create = AsyncMock()
        # A future google-genai whose interactions client has no known retry switch.
        interactions = SimpleNamespace(create=create)
        provider.client = SimpleNamespace(aio=SimpleNamespace(interactions=interactions))
        with pytest.raises(ProviderError, match="submit_once"):
            await provider.submit("prompt", "mode")
        create.assert_not_awaited()

    asyncio.run(_run())


@pytest.mark.parametrize("value", ["true", "false", 1, 0])
def test_submit_once_rejects_non_boolean_values(value: Any) -> None:
    with pytest.raises(DoxaError, match="submit_once"):
        create_provider(
            "openai", _config(value), cli_api_key="placeholder", mode_config=OPENAI_IMMEDIATE
        )


@pytest.mark.parametrize(("submit_once", "expected"), [(False, 3), (True, 1)])
def test_submit_once_covers_interactive_clarification(
    monkeypatch: pytest.MonkeyPatch, submit_once: bool, expected: int
) -> None:
    async def _run() -> None:
        sent: list[Any] = []
        transport = httpx2.MockTransport(lambda request: _failing("timeout", sent)(httpx2, request))
        import openai

        def make_sdk(**kwargs: Any) -> openai.AsyncOpenAI:
            return openai.AsyncOpenAI(http_client=httpx2.AsyncClient(transport=transport), **kwargs)

        monkeypatch.setattr("doxa_research.interactive.AsyncOpenAI", make_sdk)
        app = cast(Any, object.__new__(InteractiveSession))
        app.config = _config(submit_once)
        app.cli_api_keys = {"openai": "placeholder"}
        app.clarification_session = ClarificationSession()
        app._log_retry_attempt = lambda retry_state: None
        with pytest.raises(Exception, match=f"after {expected} attempts"):
            await app._get_clarification_suggestions("query")
        assert len(sent) == expected

    asyncio.run(_run())


@pytest.mark.parametrize("timeout", [None, 120.0])
@pytest.mark.parametrize("mode_config", [GEMINI_IMMEDIATE, GEMINI_BACKGROUND])
def test_submit_once_keeps_the_gemini_request_timeout(
    monkeypatch: pytest.MonkeyPatch, mode_config: dict[str, Any], timeout: float | None
) -> None:
    """A shorter timeout would abandon a paid job that the provider accepted."""
    seen: list[Any] = []

    async def send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> None:
        seen.append(request.extensions["timeout"])
        raise httpx.ReadTimeout("stub", request=request)

    # Patch the class, not the provider's client, so its own timeout is tested.
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    provider = create_provider(
        "gemini",
        _config(True),
        cli_api_key="placeholder",
        timeout_override=timeout,
        mode_config=mode_config,
    )
    with pytest.raises(DoxaError):
        asyncio.run(_submit(provider))
    assert seen == [dict.fromkeys(("connect", "read", "write", "pool"), timeout)]


@pytest.mark.parametrize("value", ["true", "false", 0, 1])
def test_clarification_rejects_non_boolean_values_before_sending(
    monkeypatch: pytest.MonkeyPatch, value: Any
) -> None:
    sdk = MagicMock()
    monkeypatch.setattr("doxa_research.interactive.AsyncOpenAI", sdk)
    app = cast(Any, object.__new__(InteractiveSession))
    app.config = _config(value)
    app.cli_api_keys = {"openai": "placeholder"}
    app.clarification_session = ClarificationSession()
    app._log_retry_attempt = lambda retry_state: None

    with pytest.raises(DoxaError, match="submit_once"):
        asyncio.run(app._get_clarification_suggestions("query"))
    sdk.assert_not_called()


def test_submit_once_is_off_by_default_and_readable_from_config(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from doxa_research.config_schema import ConfigSchema, ExecutionConfig

    assert ExecutionConfig().submit_once is False
    assert ("execution", "submit_once") not in ConfigSchema.starter_keys()

    path = tmp_path / "doxa.config.toml"
    path.write_text('version = "2.0"\n[execution]\nsubmit_once = true\n')
    monkeypatch.chdir(tmp_path)
    manager = ConfigManager(path)
    manager.load_all_layers()
    assert manager.get("execution.submit_once") is True
    assert not manager.validation_reports["user"].warnings


def test_defaults_layer_shows_that_this_version_supports_submit_once() -> None:
    """The documented check: older versions echo the user's file but lack this default."""
    result = CliRunner().invoke(
        cli, ["config", "get", "execution.submit_once", "--layer", "defaults"]
    )
    assert result.exit_code == 0
    assert result.output.strip() == "false"
