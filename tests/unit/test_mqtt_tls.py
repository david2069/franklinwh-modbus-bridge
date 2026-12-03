"""Settings → MQTT → TLS Mode is used for every broker connection (#544).

It was saved and shown, but no aiomqtt.Client was given it, so the bridge always
connected in plain text. These tests run the publisher against real listeners on
loopback: a TLS one (self-signed certificate, made with openssl) and a plain one.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import shutil
import ssl
import subprocess
from pathlib import Path

import pytest

from franklinwh_bridge.config.mqtt_broker import resolve_broker
from franklinwh_bridge.publish.mqtt_publisher import MqttPublisher

SRC = Path(__file__).resolve().parents[2] / "src" / "franklinwh_bridge"
CONNACK = b"\x20\x02\x00\x00"

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


@pytest.fixture(scope="module")
def cert(tmp_path_factory) -> tuple[Path, Path]:
    d = tmp_path_factory.mktemp("tls")
    crt, key = d / "broker.crt", d / "broker.key"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
         "-keyout", str(key), "-out", str(crt)],
        check=True, capture_output=True,
    )
    return crt, key


class _Broker:
    """Accepts one client, records the first byte it sends, answers CONNACK."""

    def __init__(self, ctx: ssl.SSLContext | None) -> None:
        self.ctx = ctx
        self.first: bytes | None = None
        self.got = asyncio.Event()
        self.server: asyncio.base_events.Server | None = None

    async def __aenter__(self) -> _Broker:
        async def handle(reader, writer):
            try:
                self.first = await reader.read(1)
                self.got.set()
                writer.write(CONNACK)
                await writer.drain()
                await reader.read(1024)
            except Exception:  # noqa: BLE001 - a refused handshake ends here
                pass
            finally:
                writer.close()

        self.server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=self.ctx)
        return self

    @property
    def port(self) -> int:
        return self.server.sockets[0].getsockname()[1]

    async def __aexit__(self, *exc) -> None:
        self.server.close()
        await self.server.wait_closed()


def _tls_server(cert) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*cert)
    return ctx


async def _connect(port: int, tls_mode: str, broker: _Broker, wait: float = 4.0) -> MqttPublisher:
    pub = MqttPublisher.from_db_config(
        {"host": "127.0.0.1", "port": port, "tls_mode": tls_mode, "client_id": "t544"})
    await pub.start()
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(broker.got.wait(), wait)
    await asyncio.sleep(0.3)
    await pub.stop()
    return pub


async def test_tls_insecure_connects_over_tls(cert):
    async with _Broker(_tls_server(cert)) as b:
        await _connect(b.port, "tls_insecure", b)
    assert b.first == b"\x10", "no MQTT CONNECT arrived over TLS"


async def test_tls_checks_the_certificate(cert, monkeypatch):
    # Trusted (SSL_CERT_FILE names it): the CONNECT arrives over TLS.
    monkeypatch.setenv("SSL_CERT_FILE", str(cert[0]))
    async with _Broker(_tls_server(cert)) as b:
        await _connect(b.port, "tls", b)
    assert b.first == b"\x10"


async def test_tls_refuses_an_untrusted_certificate(cert, tmp_path, monkeypatch):
    empty = tmp_path / "none.pem"
    empty.write_text("")
    monkeypatch.setenv("SSL_CERT_FILE", str(empty))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    async with _Broker(_tls_server(cert)) as b:
        pub = await _connect(b.port, "tls", b, wait=2.0)
    assert b.first is None
    assert "certificate" in (pub.state.last_error or "").lower()


async def test_off_stays_plain_text():
    async with _Broker(None) as b:
        await _connect(b.port, "off", b)
    assert b.first == b"\x10"


async def test_reconnect_applies_a_changed_tls_mode(cert):
    pub = MqttPublisher.from_db_config({"host": "127.0.0.1", "port": 1, "tls_mode": "off"})
    async with _Broker(_tls_server(cert)) as b:
        pub.set_broker({"host": "127.0.0.1", "port": b.port, "tls_mode": "tls_insecure"})
        await pub.start()
        await asyncio.wait_for(b.got.wait(), 4)
        await pub.stop()
    assert b.first == b"\x10"


async def test_supervisor_ssl_turns_tls_on():
    async def found():
        return {"host": "core-mosquitto", "port": 8883, "username": "u", "password": "p",
                "tls": True}

    config, sources = await resolve_broker({"host": "localhost", "tls_mode": "off"}, found)
    assert config["tls_mode"] == "tls" and sources["tls_mode"] == "supervisor"
    config, _ = await resolve_broker({"host": "localhost", "tls_mode": "tls_insecure"}, found)
    assert config["tls_mode"] == "tls_insecure", "a choice made in Settings is kept"


def test_every_broker_connection_uses_the_tls_setting():
    calls = []
    for path in SRC.rglob("*.py"):
        text = path.read_text()
        for m in re.finditer(r"aiomqtt\.Client\(", text):
            calls.append((path.name, "client_args(" in text[m.end():m.end() + 120]))
    assert calls, "no aiomqtt.Client calls found"
    missing = [name for name, ok in calls if not ok]
    assert not missing, f"aiomqtt.Client without the TLS setting in: {missing}"
