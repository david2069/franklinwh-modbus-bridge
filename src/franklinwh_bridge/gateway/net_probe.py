"""Shared raw-socket TCP reachability probe.

Used independently by the periodic HealthChecker, the on-demand
"test connection" endpoint, and the diagnostics tool — all three just
want "can I open a TCP connection to host:port, and how long did it take."

The aGate's Modbus TCP server serves one client. While the bridge's poller
holds its session, none of them opens a socket: :func:`session_result` reports
that session instead (#565 MB1/X2).
"""

from __future__ import annotations

import asyncio
import socket
import time
from dataclasses import dataclass

from franklinwh_bridge.gateway import link_stats

DEFAULT_TIMEOUT_S = 5.0


@dataclass
class ProbeResult:
    ok: bool
    host: str
    port: int
    latency_ms: float | None = None
    error: str | None = None
    #: "tcp": a socket was opened; "session": the poller's own session, no socket.
    via: str = "tcp"

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "host": self.host,
            "port": self.port,
            "latency_ms": self.latency_ms,
            "error": self.error,
            "via": self.via,
        }


def session_held(inst) -> bool:
    """The gateway's poller holds a live Modbus session: probing :502 would open
    a second client on a server that serves one (#565)."""
    link = getattr(inst, "link", None)
    if inst is None or inst.config.mock or link is None:
        return False
    return bool(link()["link_up"])


def session_result(inst) -> ProbeResult:
    """:502 reachability from the poller's session, without opening a socket."""
    return ProbeResult(ok=True, host=inst.config.host, port=inst.config.port, via="session")


async def tcp_probe(
    host: str, port: int, timeout: float = DEFAULT_TIMEOUT_S,
    gateway_id: str | None = None, path: str = "health",
) -> ProbeResult:
    """Attempt a raw TCP connection to host:port. Never raises.

    With *gateway_id*, the probe is counted in that gateway's link health
    (Phase 0b): it is one more connection to the aGate.
    """

    def _raw() -> float:
        t0 = time.monotonic()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect((host, port))
        finally:
            sock.close()
        return time.monotonic() - t0

    def _connect() -> float:
        if not gateway_id:
            return _raw()
        link_stats.note_connection(gateway_id, "probe")
        with link_stats.track(gateway_id, "probe", path):
            return _raw()

    try:
        elapsed = await asyncio.wait_for(
            asyncio.to_thread(_connect), timeout=timeout + 1,
        )
        return ProbeResult(ok=True, host=host, port=port, latency_ms=round(elapsed * 1000, 1))
    except (ConnectionRefusedError, OSError, TimeoutError) as exc:
        return ProbeResult(ok=False, host=host, port=port, error=str(exc) or type(exc).__name__)
