from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from server import config as cfg
from server.auth import BearerTokenMiddleware, require_real_token


@pytest.fixture
def client(isolated_data_dir) -> TestClient:
    async def ok(request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/mcp", ok), Route("/healthz", ok)])
    app.add_middleware(BearerTokenMiddleware)
    return TestClient(app)


def test_only_the_right_token_is_let_in(client):
    assert client.get("/mcp").status_code == 401
    assert client.get("/mcp", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/mcp", headers={"Authorization": b"Bearer \xe5"}).status_code == 401
    assert client.get("/mcp", headers={"Authorization": "Bearer test-token"}).status_code == 200


@pytest.mark.parametrize("host", ["x/healthz?", "x/healthz#", "x/.well-known/oauth-protected-resource?"])
def test_host_header_cannot_open_a_protected_path(client, host):
    assert client.get("/mcp", headers={"Host": host}).status_code == 401


def test_healthz_is_open(client):
    assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize("token", ["", "  ", "dev-insecure-token", "replace-with-a-long-random-string"])
def test_refuses_to_start_without_a_real_token(monkeypatch, token):
    monkeypatch.setattr(cfg, "settings", cfg.Settings(token=token))
    with pytest.raises(RuntimeError):
        require_real_token()
