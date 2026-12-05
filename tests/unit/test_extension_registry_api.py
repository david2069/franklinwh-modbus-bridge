"""The Explorer shows franklinwh-modbus EXTENSION_REGISTRY names, scale, status (2026-12-06)."""

from __future__ import annotations

import httpx
from fastapi import FastAPI

from franklinwh_bridge.api import admin


async def test_extension_registry_is_the_librarys():
    from franklinwh_modbus import EXTENSION_REGISTRY

    app = FastAPI()
    app.include_router(admin.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/extension-registry")
    assert r.status_code == 200
    body = r.json()
    assert body["library_version"] >= "0.16.1"
    assert set(body["registers"]) == {str(a) for a in EXTENSION_REGISTRY}
    assert body["registers"]["15040"]["name"] == EXTENSION_REGISTRY[15040]["name"]
    assert {d["status"] for d in body["registers"].values()} <= {"measured", "inferred", "unknown"}
