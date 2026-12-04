"""An all-zero start-up frame isn't recorded or published (#541, parity with DC #309).

After a reboot or a reconnect the aGate answers with SoC and every power flow at 0
for a minute or more. Shown as a reading, the dashboard and HA said "battery 0 %,
nothing flowing" (3 Dec 2026, 20:39 and 21:28 AEDT). DC's rule: SoC, grid, solar,
battery and home load all present and exactly 0 is a start-up frame, not a reading.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

from franklinwh_bridge.modbus.poller import ModbusPoller, is_garbled_frame, is_startup_frame
from franklinwh_bridge.modbus.sample import Sample, SampleBus

ZERO = {"soc": 0, "grid_power_w": 0, "ac_power_w": 0, "battery_power_w": 0, "home_load_ext": 0}
REAL = {"soc": 91, "grid_power_w": 120, "ac_power_w": 0, "battery_power_w": -650,
        "home_load_ext": 770}


def test_all_zero_is_a_startup_frame():
    assert is_startup_frame(ZERO)
    assert is_startup_frame({**ZERO, "soc": 0.0, "grid_power_w": -0.0})


def test_a_real_reading_is_not():
    assert not is_startup_frame(REAL)
    # One non-zero value is enough: night, battery idle, but a load.
    assert not is_startup_frame({**ZERO, "home_load_ext": 350})
    assert not is_startup_frame({**ZERO, "soc": 1})


def test_a_missing_value_is_not():
    # As DC: all five must be present; a failed read is a different case (#25).
    for key in ZERO:
        assert not is_startup_frame({k: v for k, v in ZERO.items() if k != key}), key
    assert not is_startup_frame({**ZERO, "soc": None})


async def test_startup_frames_are_held_back_then_readings_flow(caplog):
    bus = SampleBus()
    got: list[Sample] = []

    async def on_sample(s):
        got.append(s)

    bus.subscribe(on_sample)
    p = ModbusPoller(controller=MagicMock(), sample_bus=bus, gateway_id="gw", poll_interval=0)
    caplog.set_level(logging.INFO)

    for _ in range(3):
        await p._publish(Sample.now("gw", dict(ZERO), "ok"))
    assert got == [], "a start-up frame was published"
    warns = [r for r in caplog.records if "start-up frame" in r.getMessage()]
    assert len(warns) == 1 and warns[0].levelno == logging.WARNING

    await p._publish(Sample.now("gw", dict(REAL), "ok"))
    assert [s.points["soc"] for s in got] == [91]
    assert any("readings returned after" in r.getMessage() for r in caplog.records)


async def test_a_failed_poll_is_still_published():
    # quality "error" carries only start-up points; the poller's own outage path
    # (#25/#434) handles it, so the gate leaves it alone.
    bus = SampleBus()
    got: list[Sample] = []

    async def on_sample(s):
        got.append(s)

    bus.subscribe(on_sample)
    p = ModbusPoller(controller=MagicMock(), sample_bus=bus, gateway_id="gw", poll_interval=0)
    await p._publish(Sample.now("gw", {}, "error"))
    assert len(got) == 1


def test_soc_outside_0_100_is_garbled():
    assert is_garbled_frame({**REAL, "soc": 30066})
    assert is_garbled_frame({**REAL, "soc": -1})
    assert not is_garbled_frame(REAL)
    assert not is_garbled_frame({**REAL, "soc": 100})
    assert not is_garbled_frame({**REAL, "soc": None})


async def test_a_garbled_frame_is_not_published(caplog):
    # 4 Dec 2026: a phone alert said "OFF-GRID ... SoC 30066%".
    bus = SampleBus()
    got: list[Sample] = []

    async def on_sample(s):
        got.append(s)

    bus.subscribe(on_sample)
    p = ModbusPoller(controller=MagicMock(), sample_bus=bus, gateway_id="gw", poll_interval=0)
    await p._publish(Sample.now("gw", {**REAL, "soc": 30066,
                                       "connection_state": "Disconnected"}, "ok"))
    assert got == []
    assert any("garbled frame" in r.getMessage() for r in caplog.records)
    await p._publish(Sample.now("gw", dict(REAL), "ok"))
    assert [s.points["soc"] for s in got] == [91]
