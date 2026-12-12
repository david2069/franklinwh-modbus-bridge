"""A failed command's toast is one short line, and the failure is logged at ERROR (#580)."""

from __future__ import annotations

import logging

from franklinwh_bridge.publish.command_handler import (
    CHARGE_REFUSED_NOTE,
    explain_command_failure,
    short_failure_reason,
)
from franklinwh_bridge.store import modbus_audit


def test_charge_refusal_is_one_phrase():
    full = f"{explain_command_failure('Modbus exception: 3')} {CHARGE_REFUSED_NOTE}"
    assert short_failure_reason(full, "Force Charge") == (
        "this aGate refuses charge commands over Modbus")


def test_other_exceptions_name_the_meaning_only():
    full = explain_command_failure("Modbus exception: 3")
    assert short_failure_reason(full, "Force Discharge") == (
        "rejected by the aGate (illegal data value)")
    assert short_failure_reason("Modbus exception: 99", "") == (
        "rejected by the aGate (exception 99)")


def test_plain_reason_keeps_its_first_sentence():
    assert short_failure_reason("Command handler not available", "") == (
        "Command handler not available")
    assert short_failure_reason("Gateway offline. Try again.", "") == "Gateway offline"


def test_refused_write_is_logged_as_error(caplog):
    caplog.set_level(logging.INFO, logger="franklinwh_bridge.store.modbus_audit")
    modbus_audit.record_write(319, b"\x00\x01\xff\xff\xfe\x0c", Exception("Modbus exception: 3"))
    assert [r.levelno for r in caplog.records
            if r.getMessage().startswith("Modbus write @319")] == [logging.ERROR]


async def test_user_command_outcome_carries_the_summary():
    from types import SimpleNamespace

    from franklinwh_bridge.api.gateways_api import send_user_command

    full = f"{explain_command_failure('Modbus exception: 3')} {CHARGE_REFUSED_NOTE}"

    class Handler:
        active_requester = None

        async def handle_command(self, slug, value, requester):
            return {"ok": value != "Force Charge", "result": full}

    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(schedule_engine=None)))
    out = await send_user_command(req, "gw", Handler(), "battery_command", "Force Charge",
                                  {"username": "u"})
    assert out["result"] == full
    assert out["summary"] == "this aGate refuses charge commands over Modbus"
    ok = await send_user_command(req, "gw", Handler(), "battery_command", "Force Discharge",
                                 {"username": "u"})
    assert ok["summary"] is None
