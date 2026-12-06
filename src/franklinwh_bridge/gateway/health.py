"""Gateway health checker — periodic TCP probes independent of the poller.

Detects three states per gateway:
- ``connected``: TCP + Modbus reads succeeding (poller is healthy)
- ``tcp_only``: TCP port reachable but Modbus reads failing
- ``unreachable``: TCP connection refused or timed out

Runs as a background asyncio task, probing all registered gateways
every ``check_interval_s`` seconds (default 60).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING

from franklinwh_bridge import workers
from franklinwh_bridge.gateway.net_probe import session_held, tcp_probe

if TYPE_CHECKING:
    from franklinwh_bridge.gateway.instance import GatewayInstance
    from franklinwh_bridge.gateway.registry import GatewayRegistry

logger = logging.getLogger(__name__)

DEFAULT_CHECK_INTERVAL_S = 60
TCP_TIMEOUT_S = 5


class HealthChecker:
    """Periodic TCP probe for all registered gateways."""

    def __init__(
        self,
        registry: GatewayRegistry,
        check_interval_s: int = DEFAULT_CHECK_INTERVAL_S,
    ) -> None:
        self._registry = registry
        self._check_interval = check_interval_s
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())
        workers.register("health_checker", "aGate reachability", self._check_interval,
                         task=self._task)
        logger.info("Health checker started (interval=%ds)", self._check_interval)

    async def stop(self) -> None:
        workers.unregister("health_checker")
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None

    async def _loop(self) -> None:
        try:
            while True:
                workers.beat("health_checker")
                try:
                    await self._check_all()
                except Exception:  # never let one bad pass kill the monitor (#31)
                    logger.exception("Health check pass failed; retrying next interval")
                await asyncio.sleep(self._check_interval)
        except asyncio.CancelledError:
            pass

    async def _check_all(self) -> None:
        """Probe every registered gateway's TCP port."""
        # Snapshot: probes await, and a gateway added or removed meanwhile
        # would otherwise raise "dictionary changed size during iteration".
        for gw_id, inst in list(self._registry.instances.items()):
            if not inst.config.enabled:
                continue
            try:
                await self._check_instance(gw_id, inst)
            except Exception:
                logger.exception("Health check failed for gateway %s", gw_id)

    async def _check_instance(self, gw_id: str, inst: GatewayInstance) -> None:
        """Probe one gateway and update its health."""
        host = inst.config.host
        port = inst.config.port
        old_health = inst.status.health

        # A mock gateway has no socket — never TCP-probe it (that would time
        # out against its synthetic host and mislabel it "unreachable").
        # Reflect the in-process mock poller's state instead.
        if inst.config.mock:
            inst.status.health = "connected" if inst.status.polling else "unknown"
        else:
            inst.status.health = await self._assess(inst, gw_id)

        if inst.status.health != old_health:
            logger.info(
                "Gateway %s health: %s → %s (%s:%d)",
                gw_id, old_health, inst.status.health, host, port,
            )

    @staticmethod
    async def _tcp_probe(host: str, port: int, gateway_id: str | None = None) -> bool:
        """Attempt a TCP connection. Returns True if the port is reachable."""
        result = await tcp_probe(host, port, timeout=TCP_TIMEOUT_S, gateway_id=gateway_id)
        return result.ok

    async def check_one(self, gateway_id: str) -> str:
        """Probe a single gateway and return the health status string."""
        inst = self._registry.get(gateway_id)
        if inst is None:
            return "unknown"

        if inst.config.mock:  # no socket to probe — see _check_all
            inst.status.health = "connected" if inst.status.polling else "unknown"
            return inst.status.health
        inst.status.health = await self._assess(inst, gateway_id)
        return inst.status.health

    async def _assess(self, inst: GatewayInstance, gw_id: str) -> str:
        """Health of a real gateway. While the poller holds its session that is
        the answer: no second socket to a server that serves one client (#565
        MB1). Only a gateway without a session is TCP-probed."""
        if inst.status.polling and session_held(inst):
            return "connected"
        if not await self._tcp_probe(inst.config.host, inst.config.port, gw_id):
            return "unreachable"
        return "tcp_only"
