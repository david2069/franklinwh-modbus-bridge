"""A gateway's Modbus client: pause it for a while, resume it, restart it (#554).

The aGate's Modbus TCP server takes one client. Before a live test the owner stopped the
bridges by hand; a pause does it with an expiry, so a forgotten pause can't leave the
bridge off. The shape is shared with the Direct Connect bridge (#1024) and modbus-bridge
(#1), so one roll-call script can pause all of them.

States:

- ``on``: the gateway is polling.
- ``paused``: no :502 connection until ``until``; it resumes by itself then. Survives a
  restart (stored on the gateway row).
- ``off``: not running and not paused: Stop, as before; only Start brings it back.

A pause is refused while a battery command runs, unless the caller asks to release it.
A scheduled battery command that comes due during a pause is recorded as missed and not
run when the pause ends (the scheduler's part, :meth:`ScheduleEngine.set_paused`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import aiosqlite

from franklinwh_bridge import status_notices, workers
from franklinwh_bridge.store import alerts as alert_store
from franklinwh_bridge.store.db import get_gateway, get_gateways, update_gateway

logger = logging.getLogger(__name__)

#: The longest pause: a pause always ends, Stop is the deliberate "off".
MAX_PAUSE_S = 24 * 3600
#: How often an expired pause is looked for.
CHECK_S = 15.0


class PauseRefused(Exception):
    """The pause (or restart) can't be done now; the message says why."""


def paused_row(row: dict, now: float | None = None) -> bool:
    """The row's pause is still running."""
    until = row.get("pause_until")
    return until is not None and float(until) > (time.time() if now is None else now)


def client_state(row: dict, running: bool, now: float | None = None) -> dict[str, Any]:
    """``{state, until, reason, by}`` for one gateway row."""
    if paused_row(row, now):
        return {"state": "paused", "until": float(row["pause_until"]),
                "reason": row.get("pause_reason") or "", "by": row.get("pause_by") or ""}
    return {"state": "on" if running else "off", "until": None, "reason": "", "by": ""}


def _command_running(inst: Any) -> bool:
    handler = getattr(inst, "command_handler", None) if inst is not None else None
    return bool(handler is not None and handler.state.active)


class ModbusClientControl:
    """Pause, resume and restart each gateway's Modbus client; ends expired pauses."""

    def __init__(
        self,
        db: aiosqlite.Connection,
        registry: Any,
        engine: Any = None,
        on_started: Callable[[str], Awaitable[None]] | None = None,
        ha: Any = None,
    ) -> None:
        self._db = db
        self._registry = registry
        self._engine = engine
        self._on_started = on_started
        self._ha = ha
        self._task: asyncio.Task | None = None

    # ── state ─────────────────────────────────────────────────

    async def status(self, gw_id: str) -> dict[str, Any]:
        row = await self._row(gw_id)
        return {"gateway_id": gw_id, "name": row.get("name") or gw_id,
                **client_state(row, self._running(gw_id)),
                "command_running": _command_running(self._registry.get(gw_id))}

    async def status_all(self) -> list[dict[str, Any]]:
        return [{"gateway_id": r["id"], "name": r.get("name") or r["id"],
                 **client_state(r, self._running(r["id"])),
                 "command_running": _command_running(self._registry.get(r["id"]))}
                for r in await get_gateways(self._db)]

    # ── actions ───────────────────────────────────────────────

    async def pause(self, gw_id: str, until: float, reason: str, by: str,
                    release_force: bool = False) -> dict[str, Any]:
        """Close the gateway's Modbus connection until ``until`` (epoch seconds)."""
        row = await self._row(gw_id)
        now = time.time()
        if until <= now:
            raise ValueError("The pause must end in the future")
        if until > now + MAX_PAUSE_S:
            raise ValueError("A pause lasts at most 24 h; use Stop to turn it off")
        inst = self._registry.get(gw_id)
        if _command_running(inst):
            if not release_force:
                raise PauseRefused(
                    f"A battery command is running on {row.get('name') or gw_id}: "
                    "Release it first")
            await inst.command_handler.handle_command("battery_command", "Release")
        await update_gateway(self._db, gw_id, pause_until=until, pause_reason=reason or None,
                             pause_by=by)
        if inst is not None:
            await self._registry.stop_gateway(gw_id)
        self._tell_engine(row, True)
        await self._record(gw_id, f"Gateway {gw_id} Modbus client paused until "
                           f"{status_notices.site_time(until)}"
                           + (f" ({reason})" if reason else ""), by)
        await self._notice(row, *status_notices.pause_text(
            row.get("name") or gw_id, by, until, reason))
        return await self.status(gw_id)

    async def resume(self, gw_id: str, by: str) -> dict[str, Any]:
        """End a pause now and reconnect. Not a Start: a stopped gateway stays off."""
        row = await self._row(gw_id)
        if row.get("pause_until") is None:
            return await self.status(gw_id)
        await update_gateway(self._db, gw_id, pause_until=None, pause_reason=None,
                             pause_by=None)
        self._tell_engine(row, False)
        if row.get("enabled", 1) and row.get("autostart", 1) and not self._running(gw_id):
            await self._registry.start_gateway(gw_id)
            if self._on_started is not None:
                try:
                    await self._on_started(gw_id)
                except Exception as exc:  # never fail the resume over the side effect
                    logger.warning("After resuming %s: %s", gw_id, exc)
        await self._record(gw_id, f"Gateway {gw_id} Modbus client resumed", by)
        await self._notice(row, *status_notices.resumed_text(row.get("name") or gw_id, by))
        return await self.status(gw_id)

    async def clear(self, gw_id: str) -> None:
        """Forget a pause without acting on it: Start, Stop and Restart supersede it."""
        row = await self._row(gw_id)
        if row.get("pause_until") is None:
            return
        await update_gateway(self._db, gw_id, pause_until=None, pause_reason=None,
                             pause_by=None)
        self._tell_engine(row, False)

    async def restart(self, gw_id: str, by: str, release_force: bool = False) -> dict[str, Any]:
        """Drop the connection and reconnect. Refused while paused: Resume does that."""
        row = await self._row(gw_id)
        if paused_row(row):
            raise PauseRefused(f"{row.get('name') or gw_id} is paused: Resume it instead")
        if not self._running(gw_id):
            raise PauseRefused(f"{row.get('name') or gw_id} is not running: Start it instead")
        inst = self._registry.get(gw_id)
        if _command_running(inst):
            if not release_force:
                raise PauseRefused(
                    f"A battery command is running on {row.get('name') or gw_id}: "
                    "Release it first")
            await inst.command_handler.handle_command("battery_command", "Release")
        await self._registry.start_gateway(gw_id)  # stops the old instance first
        if self._on_started is not None:
            with contextlib.suppress(Exception):
                await self._on_started(gw_id)
        await self._record(gw_id, f"Gateway {gw_id} Modbus client restarted", by)
        return await self.status(gw_id)

    # ── expiry ────────────────────────────────────────────────

    async def restore(self) -> None:
        """At start-up: tell the scheduler which gateways are paused."""
        for row in await get_gateways(self._db):
            if paused_row(row):
                self._tell_engine(row, True)

    async def end_expired(self, now: float | None = None) -> list[str]:
        """Resume every gateway whose pause has ended. Returns their ids."""
        now = time.time() if now is None else now
        done = []
        for row in await get_gateways(self._db):
            until = row.get("pause_until")
            if until is not None and float(until) <= now:
                try:
                    await self.resume(row["id"], "pause expiry")
                    done.append(row["id"])
                except Exception as exc:
                    logger.error("Ending the pause of %s failed: %s", row["id"], exc)
        return done

    async def start(self) -> None:
        await self.restore()
        self._task = asyncio.create_task(self._loop())
        workers.register("modbus_client_pause", "Modbus client pause expiry", CHECK_S,
                         task=self._task)

    async def stop(self) -> None:
        workers.unregister("modbus_client_pause")
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _loop(self) -> None:
        while True:
            try:
                await self.end_expired()
            except Exception as exc:
                logger.error("Modbus client pause check failed: %s", exc)
            workers.beat("modbus_client_pause")
            await asyncio.sleep(CHECK_S)

    # ── helpers ───────────────────────────────────────────────

    async def _row(self, gw_id: str) -> dict:
        row = await get_gateway(self._db, gw_id)
        if row is None:
            raise LookupError(f"Gateway '{gw_id}' not found")
        return row

    def _running(self, gw_id: str) -> bool:
        # Registered = on, connecting or not: Stop and a pause unregister it.
        return self._registry.get(gw_id) is not None

    def _tell_engine(self, row: dict, paused: bool) -> None:
        if self._engine is not None:
            self._engine.set_paused(row["id"], paused, row.get("service_id"))

    async def _record(self, gw_id: str, what: str, by: str) -> None:
        msg = f"{what} (by {by})"
        logger.warning("Admin action: %s", msg)
        await alert_store.raise_event(self._db, "ADMIN_ACTION", msg, gateway_id=gw_id)

    async def _notice(self, row: dict, title: str, message: str) -> None:
        await status_notices.send(self._db, self._ha, status_notices.gateway_notification_id(
            row["id"]), title, message, time.time())
