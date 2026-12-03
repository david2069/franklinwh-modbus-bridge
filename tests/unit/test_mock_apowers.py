"""A mock gateway with 1–3 aPowers, through SunSpec M714 ports (owner 2026-12-04, #296).

Each aPower gets its own power, voltage and temperature, the totals and nameplate
scale with the count, and HA gets the per-battery entities for every port. The
publisher used to keep every device at one port, so battery 2 and 3 never reached
HA for a mock or a real multi-aPower site.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from franklinwh_bridge.gateway.mock_gateway import MOCK_CAPACITY_WH, MockPoller, synthetic_points
from franklinwh_bridge.main import app
from franklinwh_bridge.modbus.sample import Sample, SampleBus


def test_three_apowers_each_have_values_and_the_totals_scale():
    p = synthetic_points("gw", 10, ts=1_796_000_000 + 13 * 3600, apower_count=3)
    assert p["battery_port_count"] == 3
    ports = [p[f"battery_{i}_power_w"] for i in (1, 2, 3)]
    assert abs(sum(ports) - p["battery_power_w"]) <= 1.0
    for i in (1, 2, 3):
        assert p[f"battery_{i}_voltage_v"] and p[f"battery_{i}_temp_c"] is not None
    assert p["wh_rating"] == 3 * MOCK_CAPACITY_WH
    assert p["max_charge_rate_w"] == p["max_discharge_rate_w"] == 15000.0


def test_one_apower_is_unchanged():
    p = synthetic_points("gw", 10, ts=1_796_000_000)
    assert p["battery_port_count"] == 1
    assert p["battery_1_power_w"] == p["battery_power_w"]
    assert "battery_2_power_w" not in p
    assert p["wh_rating"] == MOCK_CAPACITY_WH


def test_the_mock_poller_uses_its_count():
    m = MockPoller(SampleBus(), "gw", 5, apower_count=2)
    assert m.sample_points(5)["battery_port_count"] == 2
    m.apower_count = 3
    assert m.sample_points(5)["battery_port_count"] == 3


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


async def test_set_on_create_and_edit_and_reaches_ha(client):
    r = await client.post("/api/gateways", json={
        "gateway_id": "m3", "name": "M3", "mock": True, "apower_count": 3})
    assert r.status_code == 201, r.text
    assert r.json()["apower_count"] == 3
    inst = app.state.registry.get("m3")
    assert inst.poller.sample_points(5)["battery_port_count"] == 3

    pub = app.state.mqtt_publisher
    await pub.queue_sample(Sample.now("m3", inst.poller.sample_points(5)))
    slugs = {e.slug for e in pub.get_device("m3").entities}
    assert {"battery_2_power_w", "battery_3_temp_c"} <= slugs

    r = await client.patch("/api/gateways/m3", json={"apower_count": 1})
    assert r.status_code == 200, r.text
    assert inst.poller.sample_points(5)["battery_port_count"] == 1
    await pub.queue_sample(Sample.now("m3", inst.poller.sample_points(5)))
    dev = pub.get_device("m3")
    assert "battery_3_temp_c" not in {e.slug for e in dev.entities}
    assert "battery_3_temp_c" in {e.slug for e in dev.removed_entities}, "not tombstoned"


async def test_limits(client):
    r = await client.post("/api/gateways", json={
        "gateway_id": "m4", "name": "M4", "mock": True, "apower_count": 4})
    assert r.status_code == 422
    r = await client.post("/api/gateways", json={
        "gateway_id": "r1", "name": "R1", "host": "192.0.2.10"})
    assert r.status_code == 201
    r = await client.patch("/api/gateways/r1", json={"apower_count": 2})
    assert r.status_code == 400, "a real gateway reads its aPowers from the aGate"
