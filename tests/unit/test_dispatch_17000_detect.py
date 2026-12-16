"""A battery dispatch through the 17000 extension registers (#590): the poller asks the
library's dispatch_source() when it can matter, and the command handler logs and
notifies it as someone else's Force, as it does an external M704 dispatch."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

from franklinwh_bridge.modbus.dispatch_label import force_17000_label
from franklinwh_bridge.modbus.poller import ModbusPoller
from franklinwh_bridge.modbus.sample import SampleBus
from franklinwh_bridge.publish.command_handler import CommandHandler
from tests.conftest import calibrated_rating

from .test_alert_triggers import db  # noqa: F401
from .test_dispatch_verification import _Sample, controller

D17_OFF = {"enabled": False, "mode": 0, "mode_name": "Not set", "w": 0,
           "target_soc_pct": 0.0, "timeout_s": None}
D17_CHARGE = {"enabled": True, "mode": 1, "mode_name": "Charge", "w": 1000,
              "target_soc_pct": 80.0, "timeout_s": 600}
OFF = {"kind": None, "mode": None, "w": None, "target_soc_pct": None,
       "sunspec": {"enabled": False}, "17000": D17_OFF, "status_15016": None, "errors": {}}
CHARGE = {"kind": "17000", "mode": "charge", "w": 1000, "target_soc_pct": 80.0,
          "sunspec": {"enabled": False}, "17000": D17_CHARGE, "status_15016": None, "errors": {}}


def _poller(answers, wset_ena=0):
    ctrl = MagicMock()
    ctrl.dispatch_source = MagicMock(side_effect=list(answers))
    m704 = SimpleNamespace(WSetEna=SimpleNamespace(value=wset_ena))
    ctrl.get_model = lambda mid: m704 if mid == 704 else None
    p = ModbusPoller(controller=ctrl, sample_bus=SampleBus(), gateway_id="gw", poll_interval=0)
    return p, ctrl


# ── label ────────────────────────────────────────────────────


def test_label_follows_the_force_pattern():
    pts = {"dispatch_kind": "17000", "dispatch_mode": "charge", "disp17_w": 1000,
           "disp17_target_soc_pct": 80.0}
    assert force_17000_label(pts) == "Force Charge (Modbus extensions) · 1000 W · target 80%"
    assert force_17000_label({"dispatch_kind": "both", "disp17_mode_name": "Discharge",
                              "disp17_w": 2000}) == "Force Discharge (Modbus extensions) · 2000 W"
    assert force_17000_label({}) == "Force (Modbus extensions)"


# ── poller: when it asks ─────────────────────────────────────


def test_asks_on_the_first_poll_then_not_while_all_is_quiet():
    p, ctrl = _poller([OFF, OFF])
    pts: dict = {"vreg_15016": 2}
    p._read_dispatch_source(pts)
    assert pts["dispatch_kind"] is None and ctrl.dispatch_source.call_count == 1
    pts = {"vreg_15016": 2}
    p._read_dispatch_source(pts)
    assert ctrl.dispatch_source.call_count == 1  # no extra Modbus traffic at rest
    assert pts["dispatch_kind"] is None          # the last answer stands


def test_status_6_asks_and_reports_the_17000_dispatch():
    p, ctrl = _poller([OFF, CHARGE])
    p._read_dispatch_source({"vreg_15016": 2})
    pts = {"vreg_15016": 6}
    p._read_dispatch_source(pts)
    assert ctrl.dispatch_source.call_count == 2
    assert pts["dispatch_kind"] == "17000" and pts["disp17_w"] == 1000
    assert pts["dispatch17_label"] == "Force Charge (Modbus extensions) · 1000 W · target 80%"


def test_keeps_asking_while_a_17000_dispatch_is_on_so_its_end_is_seen():
    p, ctrl = _poller([CHARGE, CHARGE, OFF])
    p._read_dispatch_source({"vreg_15016": 6})
    p._read_dispatch_source({"vreg_15016": 2})  # 15016 back first: still ask
    pts = {"vreg_15016": 2}
    p._read_dispatch_source(pts)
    assert ctrl.dispatch_source.call_count == 3
    assert pts["dispatch_kind"] is None and pts["dispatch17_label"] is None


def test_a_sunspec_dispatch_asks_too():
    p, ctrl = _poller([OFF, OFF], wset_ena=1)
    p._read_dispatch_source({})
    p._read_dispatch_source({})
    assert ctrl.dispatch_source.call_count == 2


def test_once_a_minute_even_when_quiet():
    p, ctrl = _poller([OFF, OFF])
    p._read_dispatch_source({})
    p._disp_checked_at -= ModbusPoller.DISPATCH_CHECK_S
    p._read_dispatch_source({})
    assert ctrl.dispatch_source.call_count == 2


def test_a_failed_ask_keeps_the_last_answer_and_asks_again():
    p, ctrl = _poller([CHARGE, OSError("timed out"), OFF])
    p._read_dispatch_source({"vreg_15016": 6})
    pts: dict = {}
    p._read_dispatch_source(pts)
    assert pts["dispatch_kind"] == "17000"
    p._read_dispatch_source(pts)
    assert ctrl.dispatch_source.call_count == 3 and pts["dispatch_kind"] is None


def test_a_library_without_the_helper_adds_nothing():
    ctrl = MagicMock(spec=["get_model"])
    p = ModbusPoller(controller=ctrl, sample_bus=SampleBus(), gateway_id="gw", poll_interval=0)
    pts: dict = {}
    p._read_dispatch_source(pts)
    assert pts == {}


# ── command handler: log and notify ──────────────────────────


class _Calls(list):
    async def __call__(self, *args):
        self.append(args)


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


async def test_17000_dispatch_started_and_ended(db):  # noqa: F811
    told = _Calls()
    h = CommandHandler(controller(), db, rating=calibrated_rating())
    h.on_dispatch = told
    t = 1_000_000.0
    label = "Force Charge (Modbus extensions) · 1000 W · target 80%"
    quiet = {"wset_enabled": 0, "wset_pct": 0, "dispatch_kind": None}
    await h.observe_sample(_Sample(t, **quiet))
    await h.observe_sample(_Sample(t + 10, wset_enabled=0, wset_pct=0, dispatch_kind="17000",
                                   dispatch17_label=label, battery_power_w=-1000))
    await h.observe_sample(_Sample(t + 20, wset_enabled=0, wset_pct=0, dispatch_kind="17000",
                                   dispatch17_label=label, battery_power_w=-1000))
    await h.observe_sample(_Sample(t + 75, **quiet))
    await _settle()
    assert [c[0] for c in told] == ["dispatch_start", "dispatch_end"]
    assert "Modbus extensions" in told[0][1]["source"]
    assert told[0][1]["metrics"] == f"{label}, battery -1000 W"
    assert told[1][1] == {"detail": "external, Modbus extensions, after 1 min"}
    async with db.execute("SELECT event, detail FROM control_log ORDER BY id") as cur:
        rows = [tuple(r) for r in await cur.fetchall()]
    assert any(r[0] == "external_dispatch_started"
               and r[1].startswith(f"{label} — not sent by this bridge") for r in rows)
    assert any(r[0] == "external_dispatch_ended" and r[1].startswith(label) for r in rows)


async def test_unknown_does_not_end_a_17000_dispatch(db):  # noqa: F811
    told = _Calls()
    h = CommandHandler(controller(), db, rating=calibrated_rating())
    h.on_dispatch = told
    t = 1_000_000.0
    await h.observe_sample(_Sample(t, wset_enabled=0, dispatch_kind="17000", dispatch17_label="F"))
    await h.observe_sample(_Sample(t + 10, wset_enabled=0, dispatch_kind="unknown"))
    await _settle()
    assert [c[0] for c in told] == ["dispatch_start"]


async def test_no_dispatch_kind_yet_does_nothing(db):  # noqa: F811
    told = _Calls()
    h = CommandHandler(controller(), db, rating=calibrated_rating())
    h.on_dispatch = told
    await h.observe_sample(_Sample(1_000_000.0, wset_enabled=0, wset_pct=0))
    await _settle()
    assert told == []
