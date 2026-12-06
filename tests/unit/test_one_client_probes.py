"""#565 MB1/X2: no second connection to the aGate while the poller holds its session.

The aGate's Modbus TCP server serves one client. The health check opened a raw
socket to :502 every 60 s beside the poller's session (the emulator logged
"session busy, close client" once a minute); Test and Diagnose did the same on
demand, and Diagnose also opened :9000, the Direct Connect bridge's port.
"""

from __future__ import annotations

import socket
from types import SimpleNamespace

import pytest

from franklinwh_bridge.api import gateways_api
from franklinwh_bridge.gateway import diagnostics, net_probe
from franklinwh_bridge.gateway.health import HealthChecker
from franklinwh_bridge.store.db import create_gateway, init_db


class _Poller:
    def __init__(self, connected: bool):
        self.state = SimpleNamespace(connected=connected, consecutive_errors=0, errors_total=0,
                                     polls_total=1, last_poll_ts=None, last_error=None)

    async def probe_protocol(self):
        return {"ok": True, "latency_ms": 1.0, "error": None, "error_type": None}


def _inst(link_up: bool, gw_id: str = "gw1"):
    return SimpleNamespace(
        gateway_id=gw_id,
        config=SimpleNamespace(enabled=True, mock=False, host="192.0.2.10", port=502),
        status=SimpleNamespace(health="unknown", connected=link_up, polling=True),
        poller=_Poller(link_up),
        link=lambda: {"link_up": link_up},
    )


@pytest.fixture
def sockets(monkeypatch):
    """Every socket the code opens, by port; none actually connects."""
    opened: list[int] = []

    class _Sock:
        def settimeout(self, _t):
            pass

        def connect(self, addr):
            opened.append(addr[1])

        def close(self):
            pass

    # Only net_probe's socket module is replaced: asyncio keeps the real one.
    monkeypatch.setattr(net_probe, "socket", SimpleNamespace(
        socket=lambda *a, **k: _Sock(), AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM))
    return opened


async def test_health_check_opens_no_socket_while_polling(sockets):
    inst = _inst(link_up=True)
    hc = HealthChecker(SimpleNamespace(instances={"gw1": inst}, get=lambda g: inst))
    await hc._check_all()
    assert await hc.check_one("gw1") == "connected"
    assert sockets == [], "a second connection was opened beside the poller's session"


async def test_health_check_probes_a_gateway_without_a_session(sockets):
    inst = _inst(link_up=False)
    hc = HealthChecker(SimpleNamespace(instances={"gw1": inst}, get=lambda g: inst))
    await hc._check_all()
    assert sockets == [502] and inst.status.health == "tcp_only"


async def test_diagnose_uses_the_session_and_skips_9000_unless_asked(sockets):
    inst = _inst(link_up=True)
    r = await diagnostics.run_diagnostics(inst)
    assert sockets == []
    assert r["checks"]["tcp_502_modbus"]["ok"] is True
    assert r["checks"]["tcp_502_modbus"]["via"] == "session"
    assert r["checks"]["tcp_9000_local_api"]["skipped"] is True
    assert "healthy" in r["verdict"]

    await diagnostics.run_diagnostics(inst, local_api=True)
    assert sockets == [9000], "only the opt-in :9000 check opens a socket"


async def test_test_connection_uses_the_session(sockets, tmp_path):
    db = await init_db(tmp_path / "t.db")
    await create_gateway(db, gateway_id="gw1", name="Shed", host="192.0.2.10")
    try:
        inst = _inst(link_up=True)
        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            db=db, registry=SimpleNamespace(get=lambda g: inst))))
        r = await gateways_api.test_gateway_tcp("gw1", req)
        assert r["ok"] is True and r["via"] == "session" and sockets == []

        stopped = _inst(link_up=False)
        req.app.state.registry = SimpleNamespace(get=lambda g: stopped)
        r = await gateways_api.test_gateway_tcp("gw1", req)
        assert r["via"] == "tcp" and sockets == [502]
    finally:
        await db.close()
