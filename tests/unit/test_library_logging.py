"""franklinwh-ha-notify's warnings are logged like the bridge's own (#575).

Its tap listener logs ``HA <id> tap listener: <error>`` under
``franklinwh_ha_notify.listener``. With no handler on that logger, Python's
last-resort handler printed the bare message to the add-on Log, with no time,
level or source, and the Logs tab never saw it.
"""

from __future__ import annotations

import io
import logging

from httpx import ASGITransport, AsyncClient

from franklinwh_bridge.main import LIBRARY_LOGGERS, app, configure_console_logging

MESSAGE = "HA local tap listener: InvalidStatus: server rejected WebSocket connection: HTTP 502"


def test_notify_library_is_a_routed_library():
    assert "franklinwh_ha_notify" in LIBRARY_LOGGERS
    assert "franklinwh_modbus" in LIBRARY_LOGGERS


def test_notify_warning_reaches_the_console_timestamped():
    configure_console_logging(logging.INFO)
    configure_console_logging(logging.INFO)  # idempotent
    lib = logging.getLogger("franklinwh_ha_notify")
    consoles = [h for h in lib.handlers if getattr(h, "_bridge_console", False)]
    assert len(consoles) == 1
    assert lib.isEnabledFor(logging.WARNING) and not lib.isEnabledFor(logging.INFO)

    stream = io.StringIO()
    old = consoles[0].setStream(stream)
    try:
        logging.getLogger("franklinwh_ha_notify.listener").warning(
            "HA %s tap listener: %s", "local",
            "InvalidStatus: server rejected WebSocket connection: HTTP 502")
    finally:
        consoles[0].setStream(old)
    line = stream.getvalue().strip()
    assert line.endswith(f"WARNING franklinwh_ha_notify.listener: {MESSAGE}")
    assert line[:4].isdigit() and line[4] == "-"  # 2026-12-12 22:05:31 …


async def test_notify_warning_reaches_the_logs_tab(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        AsyncClient(transport=transport, base_url="http://test"),
        app.router.lifespan_context(app),
    ):
        logging.getLogger("franklinwh_ha_notify.listener").warning(MESSAGE)
        rows = [e for e in app.state.log_buffer if e["message"] == MESSAGE]
        assert rows and rows[-1]["name"] == "franklinwh_ha_notify.listener"
        assert rows[-1]["level"] == "WARNING"
