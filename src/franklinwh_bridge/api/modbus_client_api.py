"""Modbus client pause / resume / restart (#554): per gateway, and for every gateway.

The shape is shared with the Direct Connect bridge (#1024) and modbus-bridge (#1), so a
roll-call script can pause all the bridges and check they are paused:

- ``GET  …/modbus-client`` → ``{state: on|paused|off, until, reason, by}``
- ``POST …/modbus-client/pause {minutes | until, reason, release_force}``
- ``POST …/modbus-client/resume`` and ``…/restart {release_force}``

``/api/gateways/{id}/modbus-client…`` acts on one gateway; ``/api/modbus/client…`` on
every gateway, with a result per gateway. Admin only.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from franklinwh_bridge.api.auth import require_role
from franklinwh_bridge.gateway.modbus_client import MAX_PAUSE_S, ModbusClientControl, PauseRefused

router = APIRouter(prefix="/api", tags=["modbus-client"])
_ADMIN = Depends(require_role("admin"))


class PauseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    minutes: int | None = Field(default=None, ge=1, le=MAX_PAUSE_S // 60)
    #: Epoch seconds, or an ISO date-time (a naive one is the bridge's own time).
    until: float | str | None = None
    reason: str = Field(default="", max_length=200)
    release_force: bool = False

    @model_validator(mode="after")
    def _one_end(self) -> PauseRequest:
        if (self.minutes is None) == (self.until is None):
            raise ValueError("give minutes or until, not both")
        return self

    def end_ts(self) -> float:
        if self.minutes is not None:
            return time.time() + self.minutes * 60
        if isinstance(self.until, str):
            try:
                dt = datetime.fromisoformat(self.until)
            except ValueError as exc:
                raise HTTPException(422, f"until is not a date-time: {self.until}") from exc
            return (dt if dt.tzinfo else dt.astimezone()).timestamp()
        return float(self.until)


class RestartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    release_force: bool = False


def _control(request: Request) -> ModbusClientControl:
    ctl = getattr(request.app.state, "modbus_client", None)
    if ctl is None:
        raise HTTPException(503, "Modbus client control is not running")
    return ctl


def _by(user: dict | None) -> str:
    return (user or {}).get("username") or "unknown"


async def _one(fn, *args: Any) -> dict:
    try:
        return await fn(*args)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PauseRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


async def _each(ctl: ModbusClientControl, fn, *args: Any) -> dict:
    """Run ``fn(gw_id, *args)`` on every gateway; one's failure doesn't stop the rest."""
    out = []
    for gw in await ctl.status_all():
        try:
            out.append({"ok": True, **await fn(gw["gateway_id"], *args)})
        except (PauseRefused, ValueError, LookupError) as exc:
            out.append({"ok": False, "gateway_id": gw["gateway_id"], "name": gw["name"],
                        "error": str(exc)})
    return {"gateways": out}


# ── one gateway ───────────────────────────────────────────────


@router.get("/gateways/{gw_id}/modbus-client", dependencies=[_ADMIN])
async def client_status(gw_id: str, request: Request):
    return await _one(_control(request).status, gw_id)


@router.post("/gateways/{gw_id}/modbus-client/pause")
async def client_pause(gw_id: str, body: PauseRequest, request: Request, user: dict = _ADMIN):
    return await _one(_control(request).pause, gw_id, body.end_ts(), body.reason, _by(user),
                      body.release_force)


@router.post("/gateways/{gw_id}/modbus-client/resume")
async def client_resume(gw_id: str, request: Request, user: dict = _ADMIN):
    return await _one(_control(request).resume, gw_id, _by(user))


@router.post("/gateways/{gw_id}/modbus-client/restart")
async def client_restart(gw_id: str, request: Request, user: dict = _ADMIN,
                         body: RestartRequest | None = None):
    return await _one(_control(request).restart, gw_id, _by(user),
                      bool(body and body.release_force))


# ── every gateway ─────────────────────────────────────────────


@router.get("/modbus/client", dependencies=[_ADMIN])
async def all_status(request: Request):
    return {"gateways": await _control(request).status_all()}


@router.post("/modbus/client/pause")
async def all_pause(body: PauseRequest, request: Request, user: dict = _ADMIN):
    ctl = _control(request)
    return await _each(ctl, ctl.pause, body.end_ts(), body.reason, _by(user), body.release_force)


@router.post("/modbus/client/resume")
async def all_resume(request: Request, user: dict = _ADMIN):
    ctl = _control(request)
    return await _each(ctl, ctl.resume, _by(user))


@router.post("/modbus/client/restart")
async def all_restart(request: Request, user: dict = _ADMIN, body: RestartRequest | None = None):
    ctl = _control(request)
    return await _each(ctl, ctl.restart, _by(user), bool(body and body.release_force))
