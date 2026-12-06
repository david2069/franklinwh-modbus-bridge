"""The Connections card (owner 2026-12-06): this bridge's Modbus TCP (:502) connections
to each aGate: open now, the poller session's age, the most at once and the
connections opened in the last hour by part.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from franklinwh_bridge.api import gateways_api
from franklinwh_bridge.gateway import link_stats
from franklinwh_bridge.gateway.link_stats import LinkCollector
from franklinwh_bridge.modbus.poller import PollerState


class _Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_last_hour_counts_connections_by_part_and_forgets_older_ones():
    clock = _Clock(10_000.0)
    c = LinkCollector("gw", clock=clock)
    with c.track("connect", "startup"):
        pass
    clock.t += 1000
    for path in ("health", "test"):
        with c.track("probe", path):
            pass
    with c.track("model_read", "poller"):  # a read on the open session opens nothing
        pass
    c.note_rescan(120.0, ok=True)          # the library's reconnect connects again
    c.note_established(1)
    c.note_established(2)
    assert c.last_hour() == {
        "opened": 4,
        "by_part": {"startup": 1, "health": 1, "test": 1, "library_reconnect": 1},
        "most_at_once": 2,
    }
    clock.t += 2700  # the start-up connect is now over an hour old, the rest isn't
    h = c.last_hour()
    assert h["by_part"] == {"health": 1, "test": 1, "library_reconnect": 1}
    assert h["most_at_once"] == 2
    clock.t += 1000  # now everything is
    c.note_established(1)
    assert c.last_hour() == {"opened": 0, "by_part": {}, "most_at_once": 1}


def test_not_measured_is_none_not_zero():
    c = LinkCollector("gw")
    c.note_established(None)
    assert c.last_hour()["most_at_once"] is None


def test_session_age_follows_connected():
    s = PollerState()
    assert s.connected_since is None
    s.connected = True
    first = s.connected_since
    assert first is not None and abs(first - time.time()) < 5
    s.connected = True  # already connected: the session didn't restart
    assert s.connected_since == first
    s.connected = False
    assert s.connected_since is None


async def test_api_reports_one_gateway(monkeypatch):
    gw = "card_gw"
    col = link_stats.collector(gw)
    with col.track("connect", "poller"):
        pass
    col.note_established(1)
    state = PollerState()
    state.connected = True
    inst = SimpleNamespace(
        config=SimpleNamespace(host="192.0.2.10", port=502, name="Shed", mock=False),
        poller=SimpleNamespace(state=state),
    )
    monkeypatch.setattr(link_stats, "count_established", lambda host, port: 1)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        registry=SimpleNamespace(get=lambda g: inst if g == gw else None))))
    r = await gateways_api.get_connections(gw, req)
    assert (r.open_now, r.port, r.name) == (1, 502, "Shed")
    assert r.session_open_s is not None and r.session_open_s >= 0
    assert r.opened_last_hour >= 1 and r.by_part.get("poller", 0) >= 1
    assert r.most_at_once == 1

    with pytest.raises(gateways_api.HTTPException):
        await gateways_api.get_connections("nope", req)
