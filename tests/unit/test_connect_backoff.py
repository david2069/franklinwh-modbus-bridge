"""#565 MB3 and X1 (#448): connects that fail back off, and a failed first connect is retried.

MB3: a failed reconnect counted only towards ``errors_total``, so the back-off
stayed at 5-10 s for a whole outage instead of growing to 60 s.
X1: a gateway whose first connect failed (the aGate busy with another client)
was never tried again until restarted.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from franklinwh_bridge.gateway import instance as instance_mod
from franklinwh_bridge.gateway.instance import GatewayConfig, GatewayInstance
from franklinwh_bridge.modbus.poller import ModbusPoller
from franklinwh_bridge.modbus.sample import SampleBus
from franklinwh_bridge.store.db import create_gateway, init_db

# ── MB3: the poller's reconnect back-off ──────────────────────


async def test_failed_reconnects_back_off_to_60_s():
    ctrl = MagicMock()
    ctrl.connect.return_value = False
    ctrl.last_error = "Connection refused"
    p = ModbusPoller(controller=ctrl, sample_bus=SampleBus(), gateway_id="gw")
    delays = []
    for _ in range(5):
        assert await p._connect() is False
        delays.append(p._backoff_delay())
    assert delays == [5.0, 10.0, 20.0, 40.0, 60.0]
    assert p.state.errors_total == 5


async def test_a_lost_session_backs_off_10_20_40_60():
    # The poll that loses the session counts one error; each failed reconnect another.
    ctrl = MagicMock()
    ctrl.connect.return_value = False
    p = ModbusPoller(controller=ctrl, sample_bus=SampleBus(), gateway_id="gw")
    p.state.consecutive_errors = 1  # the failed poll (_run_loop)
    delays = []
    for _ in range(5):
        await p._connect()
        delays.append(p._backoff_delay())
    assert delays == [10.0, 20.0, 40.0, 60.0, 60.0]


async def test_a_good_connect_after_failures_is_reported_with_the_count(caplog):
    ctrl = MagicMock()
    ctrl.connect.side_effect = [False, False, True]
    ctrl.ip_address = "192.0.2.10"
    p = ModbusPoller(controller=ctrl, sample_bus=SampleBus(), gateway_id="gw")
    for _ in range(3):
        await p._connect()
    assert p.state.connected is True
    assert "after 2 errors" in caplog.text


# ── X1: the first connect is retried ──────────────────────────


class _Ctrl:
    def __init__(self, results):
        self.results = list(results)
        self.connects = 0

    def connect(self):
        self.connects += 1
        r = self.results.pop(0) if self.results else True
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
async def db(tmp_path):
    conn = await init_db(tmp_path / "c.db")
    await create_gateway(conn, "gw", "aGate", "192.0.2.10")
    yield conn
    await conn.close()


@pytest.fixture
def sleeps(monkeypatch):
    waited: list[float] = []

    async def fake_sleep(s):
        waited.append(s)

    monkeypatch.setattr(instance_mod.asyncio, "sleep", fake_sleep)
    return waited


def _gateway(db, results):
    g = GatewayInstance(GatewayConfig(gateway_id="gw", name="aGate", host="192.0.2.10"),
                        db=db, global_bus=SampleBus())
    g.controller = _Ctrl(results)
    return g


async def test_a_failed_first_connect_is_retried_with_a_growing_wait(db, sleeps):
    g = _gateway(db, [False, ConnectionRefusedError("busy"), False, False, False, False, True])
    assert await g._first_connect() is True
    assert g.controller.connects == 7
    assert g.status.last_error is None
    assert sleeps == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0]


async def test_a_refused_serial_is_not_retried(db, sleeps):
    g = _gateway(db, [False])
    g.status.serial_refused = "locked to another serial"
    assert await g._first_connect() is False
    assert sleeps == [] and g.controller.connects == 1


async def test_init_stops_when_the_first_connect_gives_up(db, monkeypatch):
    g = _gateway(db, [])

    async def no():
        return False

    monkeypatch.setattr(g, "_first_connect", no)
    called = []
    monkeypatch.setattr(g, "_discover_device", lambda: called.append(1))
    await g._init_and_poll()
    assert called == [] and g.status.polling is False


async def test_stop_cancels_the_wait(db):
    g = _gateway(db, [False] * 100)
    task = asyncio.create_task(g._first_connect())
    await asyncio.sleep(0.05)  # first attempt fails; now waiting 5 s
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert g.controller.connects == 1
