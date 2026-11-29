import httpx
import pytest

from server import config
from server.deps import EmbedError, embed

VEC = [0.1] * 768


def _client(handler):
    return httpx.AsyncClient(
        base_url="http://ollama.test", transport=httpx.MockTransport(handler)
    )


@pytest.fixture(autouse=True)
def fast_budget(monkeypatch):
    monkeypatch.setattr(config.settings, "ollama_url", "http://ollama.test")
    monkeypatch.setattr(config.settings, "embed_budget_s", 2.0)
    monkeypatch.setattr("server.deps.asyncio.sleep", _no_sleep)


async def _no_sleep(_s):
    return None


async def test_embed_returns_vector():
    async with _client(lambda req: httpx.Response(200, json={"embeddings": [VEC]})) as c:
        assert await embed(c, "hi") == VEC


async def test_embed_retries_timeout_then_succeeds():
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ReadTimeout("", request=req)
        return httpx.Response(200, json={"embeddings": [VEC]})

    async with _client(handler) as c:
        assert await embed(c, "hi") == VEC
    assert len(calls) == 3


async def test_embed_timeout_error_names_cause(monkeypatch):
    monkeypatch.setattr(config.settings, "embed_budget_s", 0.0)

    def handler(req):
        raise httpx.ReadTimeout("", request=req)

    async with _client(handler) as c:
        with pytest.raises(EmbedError) as ei:
            await embed(c, "hi")
    msg = str(ei.value)
    assert "ReadTimeout" in msg
    assert "http://ollama.test" in msg
    assert config.settings.ollama_model in msg
    assert "GPU" in msg


async def test_embed_4xx_fails_fast_with_body():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(404, json={"error": "model not found"})

    async with _client(handler) as c:
        with pytest.raises(EmbedError) as ei:
            await embed(c, "hi")
    assert len(calls) == 1
    assert "HTTP 404" in str(ei.value) and "model not found" in str(ei.value)


async def test_embed_retries_503():
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json={"embeddings": [VEC]})

    async with _client(handler) as c:
        assert await embed(c, "hi") == VEC
