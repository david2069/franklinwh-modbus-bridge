"""Battery values the aGate doesn't report read unknown in HA, not 0 or a frozen value.

franklinwh-modbus 0.13 (#129/#130 there) returns None for M714 port values and the
battery temperature and current when the aGate doesn't populate them (always on
V12R02B60D00), where 0.10 returned 0. A key absent from a poll keeps its last value
in HA; a key present as None on a reset_when_unknown entity is published as unknown.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from franklinwh_bridge.modbus.poller import ModbusPoller
from franklinwh_bridge.modbus.sample import SampleBus
from franklinwh_bridge.publish.entities import BRIDGE_ENTITIES


def _poller() -> ModbusPoller:
    return ModbusPoller(controller=MagicMock(), sample_bus=SampleBus(), gateway_id="gw",
                        poll_interval=0)


def test_an_unpopulated_port_is_kept_as_none():
    points = {"individual_batteries": [
        {"port": 1, "power_w": None, "voltage_v": None, "current_a": None, "temp_c": None}]}
    _poller()._extract_per_battery(points)
    assert points["battery_port_count"] == 1
    for key in ("battery_1_power_w", "battery_1_voltage_v", "battery_1_temp_c"):
        assert key in points and points[key] is None, key


def test_a_populated_port_keeps_its_values():
    points = {"individual_batteries": [
        {"port": 1, "power_w": -1500, "voltage_v": 51.234, "current_a": -29.3, "temp_c": 24.56}]}
    _poller()._extract_per_battery(points)
    assert points["battery_1_power_w"] == -1500
    assert points["battery_1_voltage_v"] == 51.2
    assert points["battery_1_temp_c"] == 24.6


def test_battery_values_that_can_be_unknown_reset_in_ha():
    by_slug = {e.slug: e for e in BRIDGE_ENTITIES}
    slugs = ["battery_current_a", "battery_temp_c"] + [
        f"battery_{p}_{k}" for p in (1, 2, 3) for k in ("power_w", "voltage_v", "temp_c")]
    assert all(by_slug[s].reset_when_unknown for s in slugs), [
        s for s in slugs if not by_slug[s].reset_when_unknown]
