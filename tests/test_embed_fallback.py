"""Primary -> fallback Ollama failover in server.deps.embed."""

import httpx
import pytest

from server import config
from server.deps import EmbedError, embed
from server import deps


def _client(name: str, calls: list[str], *, up: bool = True) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(name)
        if not up:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"embeddings": [[1.0 if name == "primary" else 2.0]]})

    return httpx.AsyncClient(base_url=f"http://{name}", transport=httpx.MockTransport(handler))


def _status_client(name: str, calls: list[str], status: int) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(name)
        if name == "primary":
            return httpx.Response(status, text="Forbidden" if status == 403 else "boom")
        return httpx.Response(200, json={"embeddings": [[2.0]]})

    return httpx.AsyncClient(base_url=f"http://{name}", transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _fast_and_clean(monkeypatch):
    # Budget small and no real sleeps, so retry loops finish instantly.
    monkeypatch.setattr(deps, "_primary_down_until", 0.0)
    monkeypatch.setattr(config.settings, "embed_budget_s", 2.0)

    async def _no_sleep(_s):
        return None

    monkeypatch.setattr("server.deps.asyncio.sleep", _no_sleep)


async def test_uses_primary_when_up():
    calls: list[str] = []
    vec = await embed(_client("primary", calls), "x", _client("fallback", calls))
    assert vec == [1.0]
    assert calls == ["primary"]


async def test_fails_over_without_retrying_primary_on_connect_error():
    calls: list[str] = []
    vec = await embed(_client("primary", calls, up=False), "x", _client("fallback", calls))
    assert vec == [2.0]
    assert calls == ["primary", "fallback"]


async def test_skips_primary_during_cooldown():
    calls: list[str] = []
    primary, fallback = _client("primary", calls, up=False), _client("fallback", calls)
    await embed(primary, "x", fallback)
    calls.clear()
    assert await embed(primary, "x", fallback) == [2.0]
    assert calls == ["fallback"]


async def test_back_to_primary_when_fallback_goes_away(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(deps, "_primary_down_until", float("inf"))
    vec = await embed(_client("primary", calls), "x", _client("fallback", calls, up=False))
    assert vec == [1.0]
    assert calls == ["fallback", "primary"]
    assert deps._primary_down_until == 0.0


async def test_no_fallback_keeps_retry():
    calls: list[str] = []
    with pytest.raises(EmbedError) as ei:
        await embed(_client("primary", calls, up=False), "x")
    assert len(calls) == 3  # retried until the 2s budget is spent
    assert ei.value.connect


async def test_read_timeout_does_not_fail_over():
    calls: list[str] = []

    def slow(request: httpx.Request) -> httpx.Response:
        calls.append("primary")
        raise httpx.ReadTimeout("cold load", request=request)

    primary = httpx.AsyncClient(base_url="http://primary", transport=httpx.MockTransport(slow))
    with pytest.raises(EmbedError) as ei:
        await embed(primary, "x", _client("fallback", calls))
    assert "ReadTimeout" in str(ei.value)
    assert calls == ["primary"] * 3


@pytest.mark.parametrize("status", [403, 500, 503])
async def test_primary_403_or_5xx_fails_over(status):
    calls: list[str] = []
    vec = await embed(
        _status_client("primary", calls, status), "x", _status_client("fallback", calls, 200)
    )
    assert vec == [2.0]
    assert calls[-1] == "fallback"
    assert deps._primary_down_until > 0.0
    if status == 403:
        assert calls == ["primary", "fallback"]  # 403 is not retried
    else:
        assert calls.count("primary") > 1  # 5xx is retried within the budget first


async def test_primary_other_4xx_does_not_fail_over():
    calls: list[str] = []
    with pytest.raises(EmbedError) as ei:
        await embed(
            _status_client("primary", calls, 400), "x", _status_client("fallback", calls, 200)
        )
    assert ei.value.status == 400
    assert calls == ["primary"]
    assert deps._primary_down_until == 0.0


async def test_cooldown_fallback_http_error_retries_recovered_primary(monkeypatch):
    # Primary is healthy now; fallback doesn't have the model (404). The primary
    # must not stay sidelined for the rest of the cooldown.
    calls: list[str] = []
    monkeypatch.setattr(deps, "_primary_down_until", float("inf"))

    def primary_ok(request: httpx.Request) -> httpx.Response:
        calls.append("primary")
        return httpx.Response(200, json={"embeddings": [[1.0]]})

    def fallback_404(request: httpx.Request) -> httpx.Response:
        calls.append("fallback")
        return httpx.Response(404, text="model not found")

    primary = httpx.AsyncClient(base_url="http://primary", transport=httpx.MockTransport(primary_ok))
    fallback = httpx.AsyncClient(base_url="http://fallback", transport=httpx.MockTransport(fallback_404))
    assert await embed(primary, "x", fallback) == [1.0]
    assert calls == ["fallback", "primary"]
    assert deps._primary_down_until == 0.0


async def test_fallback_also_down_raises_and_logs(capsys):
    calls: list[str] = []
    with pytest.raises(EmbedError):
        await embed(_client("primary", calls, up=False), "x", _client("fallback", calls, up=False))
    assert "fallback Ollama also failed" in capsys.readouterr().err


async def test_errors_name_the_endpoint_that_failed(capsys):
    calls: list[str] = []
    with pytest.raises(EmbedError) as ei:
        await embed(_client("primary", calls, up=False), "x", _client("fallback", calls, up=False))
    assert "ollama at http://fallback," in str(ei.value)
    assert "fallback Ollama also failed (embedding failed: ollama at http://fallback," in capsys.readouterr().err
