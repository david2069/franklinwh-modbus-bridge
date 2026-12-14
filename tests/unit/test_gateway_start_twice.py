"""#587: a second Start of a running gateway must not stop and reopen its connection.

Before, POST /start on a running gateway went through registry.start_gateway, which
logs "already registered, stopping first" and starts a new instance. Restart is the
action that does that; Start of a running gateway now leaves it alone.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from franklinwh_bridge.main import app


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        AsyncClient(transport=transport, base_url="http://test") as ac,
        app.router.lifespan_context(app),
    ):
        yield ac


async def _demo(client) -> None:
    resp = await client.post("/api/gateways", json={
        "gateway_id": "demo", "name": "Demo", "mock": True})
    assert resp.status_code == 201


async def test_start_of_a_running_gateway_keeps_its_instance(client):
    await _demo(client)
    registry = app.state.registry
    if registry.get("demo") is None:
        assert (await client.post("/api/gateways/demo/start")).status_code == 200
    first = registry.get("demo")
    assert first is not None

    resp = await client.post("/api/gateways/demo/start")
    assert resp.status_code == 200
    assert resp.json() == {"started": True, "gateway_id": "demo", "already_running": True}
    assert registry.get("demo") is first


async def test_start_of_a_stopped_gateway_starts_it(client):
    await _demo(client)
    registry = app.state.registry
    assert (await client.post("/api/gateways/demo/stop")).status_code == 200
    assert registry.get("demo") is None

    resp = await client.post("/api/gateways/demo/start")
    assert resp.status_code == 200
    assert "already_running" not in resp.json()
    assert registry.get("demo") is not None


async def test_restart_still_replaces_the_instance(client):
    await _demo(client)
    registry = app.state.registry
    if registry.get("demo") is None:
        assert (await client.post("/api/gateways/demo/start")).status_code == 200
    first = registry.get("demo")

    assert (await client.post("/api/gateways/demo/restart")).status_code == 200
    assert registry.get("demo") is not first
