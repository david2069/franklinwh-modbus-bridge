"""A gateway's Modbus client: pause with expiry, resume, restart (#554).

Before a live aGate test the owner stopped the bridge by hand so only one client was on
:502. A pause does it, ends by itself, survives a restart, is refused while a battery
command runs (unless it's released), and a schedule that comes due during it is missed,
not run when the pause ends.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI

from franklinwh_bridge.api import modbus_client_api
from franklinwh_bridge.gateway.modbus_client import ModbusClientControl
from franklinwh_bridge.gateway.registry import GatewayRegistry
from franklinwh_bridge.gateway.scheduler import ScheduleEngine
from franklinwh_bridge.modbus.sample import SampleBus
from franklinwh_bridge.store.db import create_gateway, get_gateway, init_db, update_gateway

MON = datetime(2026, 6, 15, 10, 30)  # a Monday, inside the 10:00–11:00 window


class FakeHandler:
    def __init__(self, active: bool = False):
        self.calls: list[tuple[str, str]] = []

        class _S:
            pass

        self.state = _S()
        self.state.active = active
        self.state.action = "Force Discharge" if active else ""

    async def handle_command(self, slug: str, value: str) -> None:
        self.calls.append((slug, value))
        if slug == "battery_command":
            self.state.active = value not in ("Release", "Not Active", "Stop")


class FakeInstance:
    def __init__(self, active: bool = False):
        self.command_handler = FakeHandler(active)


class FakeRegistry:
    def __init__(self):
        self.instances: dict[str, FakeInstance] = {}
        self.started: list[str] = []

    def get(self, gw_id):
        return self.instances.get(gw_id)

    async def start_gateway(self, gw_id):
        self.instances[gw_id] = FakeInstance()
        self.started.append(gw_id)
        return self.instances[gw_id]

    async def stop_gateway(self, gw_id):
        self.instances.pop(gw_id, None)


@pytest.fixture
async def db(tmp_path):
    conn = await init_db(tmp_path / "t.db")
    await create_gateway(conn, gateway_id="gw1", name="Shed", host="192.0.2.10")
    await create_gateway(conn, gateway_id="gw2", name="House", host="192.0.2.11")
    yield conn
    await conn.close()


@pytest.fixture
def reg():
    r = FakeRegistry()
    r.instances["gw1"] = FakeInstance()
    r.instances["gw2"] = FakeInstance()
    return r


# ── pause, resume, expiry ─────────────────────────────────────


async def test_pause_closes_the_connection_and_says_until_when(db, reg):
    ctl = ModbusClientControl(db, reg)
    until = time.time() + 600
    st = await ctl.pause("gw1", until, "G2b test", "owner")
    assert "gw1" not in reg.instances, "the Modbus connection was left open"
    assert st["state"] == "paused" and st["until"] == pytest.approx(until)
    assert st["reason"] == "G2b test" and st["by"] == "owner"
    assert (await ctl.status("gw2"))["state"] == "on"


async def test_resume_reconnects(db, reg):
    ctl = ModbusClientControl(db, reg)
    await ctl.pause("gw1", time.time() + 600, "", "owner")
    st = await ctl.resume("gw1", "owner")
    assert st["state"] == "on" and "gw1" in reg.instances
    assert (await get_gateway(db, "gw1"))["pause_until"] is None


async def test_a_pause_ends_by_itself(db, reg):
    ctl = ModbusClientControl(db, reg)
    await ctl.pause("gw1", time.time() + 60, "", "owner")
    assert await ctl.end_expired(time.time() + 30) == []
    assert await ctl.end_expired(time.time() + 61) == ["gw1"]
    assert (await ctl.status("gw1"))["state"] == "on"


async def test_a_pause_is_limited_to_24_h_and_must_end_in_the_future(db, reg):
    ctl = ModbusClientControl(db, reg)
    with pytest.raises(ValueError, match="24 h"):
        await ctl.pause("gw1", time.time() + 25 * 3600, "", "owner")
    with pytest.raises(ValueError, match="future"):
        await ctl.pause("gw1", time.time() - 1, "", "owner")
    assert "gw1" in reg.instances


async def test_resume_does_not_start_a_stopped_gateway(db, reg):
    # Stop is the deliberate "off": a pause ending must not undo it.
    ctl = ModbusClientControl(db, reg)
    await update_gateway(db, "gw1", autostart=0)
    reg.instances.pop("gw1")
    await ctl.pause("gw1", time.time() + 60, "", "owner")
    st = await ctl.resume("gw1", "owner")
    assert st["state"] == "off" and "gw1" not in reg.instances


async def test_a_pause_survives_a_bridge_restart(db, tmp_path, monkeypatch):
    # The registry's start-up skips a gateway whose pause hasn't ended.
    await update_gateway(db, "gw1", pause_until=time.time() + 600)
    await update_gateway(db, "gw2", pause_until=time.time() - 1)  # ended while down
    registry = GatewayRegistry(db=db, global_bus=SampleBus())
    started = []

    async def fake_start(gw_id):
        started.append(gw_id)

    monkeypatch.setattr(registry, "start_gateway", fake_start)
    await registry.start_all()
    assert started == ["gw2"]


# ── a running battery command ─────────────────────────────────


async def test_pause_is_refused_while_a_battery_command_runs(db, reg):
    reg.instances["gw1"] = FakeInstance(active=True)
    ctl = ModbusClientControl(db, reg)
    from franklinwh_bridge.gateway.modbus_client import PauseRefused

    with pytest.raises(PauseRefused, match="Release it first"):
        await ctl.pause("gw1", time.time() + 600, "", "owner")
    assert "gw1" in reg.instances
    assert (await ctl.status("gw1"))["state"] == "on"


async def test_status_says_a_battery_command_runs(db, reg):
    # The Edit dialog reads this before pausing, so a refusal logs no 409 (#555).
    reg.instances["gw1"] = FakeInstance(active=True)
    ctl = ModbusClientControl(db, reg)
    assert (await ctl.status("gw1"))["command_running"] is True
    rows = await ctl.status_all()
    assert [g["command_running"] for g in rows if g["gateway_id"] == "gw1"] == [True]
    reg.instances["gw1"] = FakeInstance(active=False)
    assert (await ctl.status("gw1"))["command_running"] is False


async def test_release_and_pause(db, reg):
    inst = FakeInstance(active=True)
    reg.instances["gw1"] = inst
    ctl = ModbusClientControl(db, reg)
    st = await ctl.pause("gw1", time.time() + 600, "", "owner", release_force=True)
    assert inst.command_handler.calls == [("battery_command", "Release")]
    assert st["state"] == "paused"


async def test_restart_is_refused_while_paused(db, reg):
    from franklinwh_bridge.gateway.modbus_client import PauseRefused

    ctl = ModbusClientControl(db, reg)
    await ctl.pause("gw1", time.time() + 600, "", "owner")
    with pytest.raises(PauseRefused, match="Resume"):
        await ctl.restart("gw1", "owner")
    assert "gw1" not in reg.instances


# ── the scheduler ─────────────────────────────────────────────


def _entry():
    return {"id": "e1", "name": "Evening discharge", "enabled": True,
            "when_spec": {"windows": [{"start": "10:00", "end": "11:00"}]},
            "action": "force_discharge", "params": {"power_w": 1000},
            "target_type": "gateway", "target_id": "default", "release": "release",
            "conflict": "defer", "priority": 0, "entry_conditions": None,
            "exit_conditions": None}


async def test_a_schedule_due_during_a_pause_is_missed_not_run_on_resume():
    handler = FakeHandler()
    running = {"on": False}
    audits = []

    async def on_audit(sid, action, target, result, detail):
        audits.append((result, detail))

    eng = ScheduleEngine(db=None, on_audit=on_audit,
                         resolver=lambda tt, tid: [("default", handler)] if running["on"] else [])
    eng._entries = [_entry()]
    eng.set_paused("default", True)
    await eng.tick(MON)
    await eng.tick(MON + timedelta(minutes=1))
    missed = [a for a in audits if a[0] == "missed"]
    assert len(missed) == 1 and "Modbus client paused" in missed[0][1]

    # The pause ends inside the window: the rest of it is not run.
    eng.set_paused("default", False)
    running["on"] = True
    await eng.tick(MON + timedelta(minutes=5))
    assert handler.calls == [], "the window fired when the pause ended"

    # The next occurrence runs as normal.
    await eng.tick(MON + timedelta(days=7))
    assert ("battery_command", "Force Discharge") in handler.calls


# ── the API (shared shape with DC #1024) ──────────────────────


@pytest.fixture
async def client(db, reg):
    app = FastAPI()
    app.include_router(modbus_client_api.router)
    app.dependency_overrides[modbus_client_api._ADMIN.dependency] = lambda: {"username": "owner"}
    app.state.modbus_client = ModbusClientControl(db, reg)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t") as c:
        yield c


async def test_api_pause_status_resume(client):
    r = await client.post("/api/gateways/gw1/modbus/client/pause",
                          json={"minutes": 30, "reason": "G2b"})
    assert r.status_code == 200 and r.json()["state"] == "paused"
    body = (await client.get("/api/gateways/gw1/modbus/client")).json()
    assert {k: body[k] for k in ("state", "reason", "by")} == {
        "state": "paused", "reason": "G2b", "by": "owner"}
    assert (await client.post("/api/gateways/gw1/modbus/client/resume")).json()["state"] == "on"


async def test_api_all_gateways(client):
    r = await client.post("/api/modbus/client/pause", json={"minutes": 10})
    assert [g["state"] for g in r.json()["gateways"]] == ["paused", "paused"]
    states = [g["state"] for g in (await client.get("/api/modbus/client")).json()["gateways"]]
    assert states == ["paused", "paused"]
    r = await client.post("/api/modbus/client/resume")
    assert [g["state"] for g in r.json()["gateways"]] == ["on", "on"]


async def test_api_errors(client, reg):
    reg.instances["gw1"] = FakeInstance(active=True)
    r = await client.post("/api/gateways/gw1/modbus/client/pause", json={"minutes": 5})
    assert r.status_code == 409 and "Release it first" in r.json()["detail"]
    r = await client.post("/api/gateways/nope/modbus/client/pause", json={"minutes": 5})
    assert r.status_code == 404
    r = await client.post("/api/gateways/gw2/modbus/client/pause", json={"minutes": 5000})
    assert r.status_code == 422
    r = await client.post("/api/gateways/gw2/modbus/client/pause",
                          json={"minutes": 5, "until": time.time() + 60})
    assert r.status_code == 422


async def test_start_stop_restart_supersede_a_pause(db, reg):
    # The gateway list's toggle is Start/Stop: either ends the pause, so the list
    # never says "paused" about a gateway that is polling (or deliberately off).
    from franklinwh_bridge.api.gateways_api import _idle_health

    ctl = ModbusClientControl(db, reg)
    await ctl.pause("gw1", time.time() + 600, "", "owner")
    assert _idle_health(await get_gateway(db, "gw1")) == "paused"
    await ctl.clear("gw1")
    row = await get_gateway(db, "gw1")
    assert row["pause_until"] is None and _idle_health(row) == "stopped"
