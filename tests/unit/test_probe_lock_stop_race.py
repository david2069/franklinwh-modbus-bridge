"""#565 MB4 and MB5: the diagnostics probe and stop() leave nothing running on the socket.

MB4: probe_protocol() read under ``asyncio.wait_for``: on its timeout the gateway
lock was released while the read's thread kept going, so the next poll could
share the socket with it. The read also bypassed the library's I/O lock.
MB5: stop() during the first connect cancelled the await, not the thread; the
connect could finish after the disconnect and leave a socket open.
"""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from franklinwh_bridge.gateway.instance import GatewayConfig, GatewayInstance
from franklinwh_bridge.modbus.poller import ModbusPoller
from franklinwh_bridge.modbus.sample import SampleBus
from franklinwh_bridge.store.db import create_gateway, init_db

# ── MB4 ───────────────────────────────────────────────────────


class _RecordingLock:
    def __init__(self):
        self.held = False

    def __enter__(self):
        self.held = True

    def __exit__(self, *exc):
        self.held = False


def _probe_poller(read_s: float):
    ctrl = MagicMock()
    ctrl._io_lock = _RecordingLock()
    seen = SimpleNamespace(done=False, under_io_lock=None)

    def read():
        seen.under_io_lock = ctrl._io_lock.held
        time.sleep(read_s)
        seen.done = True

    ctrl.get_model.return_value = SimpleNamespace(read=read)
    p = ModbusPoller(controller=ctrl, sample_bus=SampleBus(), gateway_id="gw", timeout=0.05)
    p._state.connected = True
    return p, seen


async def test_the_probe_holds_the_gateway_lock_until_its_read_ends():
    p, seen = _probe_poller(read_s=0.3)  # longer than the poller's 0.05 s timeout
    await p.probe_protocol()
    assert seen.done, "the probe returned while its read was still running on the socket"
    assert not p._modbus_lock.locked()


async def test_the_probe_reads_under_the_librarys_io_lock():
    p, seen = _probe_poller(read_s=0)
    r = await p.probe_protocol()
    assert r["ok"] is True and seen.under_io_lock is True


# ── MB5 ───────────────────────────────────────────────────────


class _SlowCtrl:
    def __init__(self, connect_s: float):
        self.connect_s = connect_s
        self.events: list[str] = []
        self._lock = threading.Lock()

    def connect(self):
        time.sleep(self.connect_s)
        with self._lock:
            self.events.append("connected")
        return True

    def disconnect(self):
        with self._lock:
            self.events.append("disconnect")


@pytest.fixture
async def db(tmp_path):
    conn = await init_db(tmp_path / "m.db")
    await create_gateway(conn, "gw", "aGate", "192.0.2.10")
    yield conn
    await conn.close()


async def test_stop_during_the_first_connect_leaves_no_socket_open(db):
    g = GatewayInstance(GatewayConfig(gateway_id="gw", name="aGate", host="192.0.2.10"),
                        db=db, global_bus=SampleBus())
    g.controller = _SlowCtrl(connect_s=0.3)
    g._init_task = asyncio.create_task(g._init_and_poll())
    await asyncio.sleep(0.05)  # the connect's thread is running
    await g.stop()
    await asyncio.sleep(0.4)  # long enough for an orphaned connect to finish
    assert g.controller.events[:1] == ["connected"]
    assert g.controller.events[-1] == "disconnect", (
        f"the connect finished after stop() and its socket stayed open: {g.controller.events}")
