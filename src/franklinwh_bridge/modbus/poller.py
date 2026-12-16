"""Async Modbus poll loop wrapping franklinwh-modbus FranklinWHController."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from franklinwh_modbus import EXTENSION_REGISTRY

from franklinwh_bridge import workers
from franklinwh_bridge.gateway import link_stats
from franklinwh_bridge.modbus.dispatch_label import force_17000_label
from franklinwh_bridge.modbus.home_load import STANDARD, HomeLoadSelector
from franklinwh_bridge.modbus.register_watch import RegisterWatch
from franklinwh_bridge.modbus.reserves import ActiveReserveReader
from franklinwh_bridge.modbus.sample import Sample, SampleBus
from franklinwh_bridge.modbus.sunspec_enums import m713_sta_label

logger = logging.getLogger(__name__)

# Modbus 0xFFFF (uint16 "not available") sentinel.  Extension registers
# sporadically return this during concurrent access or firmware glitches.
_MODBUS_UINT16_NAN = 65535

# Extension register keys that must be guarded against 0xFFFF corruption.
# These are the named keys the library's _read_extension_solar() returns.
_EXTENSION_POWER_KEYS = {
    "total_solar",
    "pv_total",
    "pv_proximal",
    "pv_remote1",
    "pv_remote2",
    "home_load_ext",
    "home_load_ext_quantized",
}

# Corruption backstop for a power metric (W). It was 15 kW, which threw away
# every real reading on larger arrays: a 33 kW (DC) site had its midday solar
# replaced by a stale value every poll (#122). Only physically absurd values
# (e.g. the library summing three 0xFFFF registers to 196,605) are rejected now.
MAX_SANE_POWER_W = 150_000

# The aGate reports small negative power on 15502-15506 (an inverter's night
# standby draw) as uint16: -5 W arrives as 65531 (#122). Raw values in this
# band are decoded as int16 and, being power that can't be negative here,
# clamped to 0 — silently; they are normal, not corruption. Real readings are
# never this high (64,536 W+ on one register).
_SMALL_NEGATIVE_MIN = 65536 - 1000  # raw 64536..65534 == -1000..-2 W as int16

# Polls in a row without the 15500-15509 block, after it has been seen,
# before the library's session is rebuilt with a full reconnect (#317).
EXTENSION_MISSING_RECONNECT_POLLS = 3

# 15000-range registers that are signed (int16), from one site's readings:
# 15013 tracks M714 DCW (-4998 vs -5000 charging at 5 kW, +500 vs +500
# discharging; 2026-10-20/21), so negative = charging, as DCW. As uint16 it read
# 65496 for -40 W, and history buckets averaged across zero were nonsense.
SIGNED_VREGS = frozenset({15013} | {
    a for a, d in EXTENSION_REGISTRY.items() if 15000 <= a < 15044 and d.get("type") == "int16"})

# Read every poll cycle (10s default) — live telemetry
def _has_value(result: dict[str, Any]) -> bool:
    """A read method's result holds at least one value (nested dicts included).

    ``partial`` is the library's list of models that failed to read, not a value:
    a result holding only that read nothing.
    """
    return any(_has_value(v) if isinstance(v, dict) else v is not None
               for k, v in result.items() if k != "partial")


POLL_METHODS = [
    "read_battery_status",
    "read_grid_status",
    "read_solar_status",
    "read_control_status",
    "read_native_mode",
    "read_alarms",
]

#: Reads that return {} when their model can't be read, so a value from one of
#: them was read from the aGate this poll (#25). The others aren't proof: with
#: no usable session the library still returns solar 0 W and alarms "OK".
LIVE_METHODS = ("read_battery_status", "read_grid_status", "read_control_status")

#: SoC and the four power flows: all present and exactly 0 is the aGate's start-up
#: frame, not a reading (#541; the rule of DC #309).
STARTUP_FRAME_KEYS = ("soc", "grid_power_w", "ac_power_w", "battery_power_w", "home_load_ext")


def is_startup_frame(points: dict[str, Any]) -> bool:
    """SoC and every power flow read exactly 0: what the aGate reports for a minute
    or more after a reboot or reconnect (3 Dec 2026, 20:39 and 21:28 AEDT). A real
    reading has a load at least, so it isn't shown or recorded as one (#541)."""
    vals = [points.get(k) for k in STARTUP_FRAME_KEYS]
    return all(v is not None for v in vals) and all(float(v) == 0 for v in vals)


def is_garbled_frame(points: dict[str, Any]) -> bool:
    """SoC read outside 0-100 %: a garbled frame, not a reading. One gave a phone
    alert "OFF-GRID ... SoC 30066%" (4 Dec 2026); its other values can't be trusted
    either, so the whole frame is held back like a start-up frame."""
    soc = points.get("soc")
    return isinstance(soc, (int, float)) and not 0 <= soc <= 100


# Read once at startup — static device info and ratings
STARTUP_METHODS = [
    "read_nameplate",
]


@dataclass
class PollerState:
    connected: bool = False
    #: When the current session opened (epoch s); None while not connected.
    connected_since: float | None = None
    last_poll_ts: float | None = None
    last_error: str | None = None
    consecutive_errors: int = 0
    polls_total: int = 0
    errors_total: int = 0
    #: Last poll that read anything (quality not "error"); the alert monitor's
    #: LIVE_DATA_MISSING signal (#324).
    last_good_ts: float | None = None
    #: The 15500-15509 block, seen before, was absent from the latest good poll
    #: (DATA_MISSING_PARTIAL, #324).
    block_missing: bool = False

    def __setattr__(self, name: str, value: Any) -> None:
        # Every place that sets ``connected`` keeps ``connected_since`` right.
        if name == "connected":
            was = self.__dict__.get("connected", False)
            if value and not was:
                object.__setattr__(self, "connected_since", time.time())
            elif not value:
                object.__setattr__(self, "connected_since", None)
        object.__setattr__(self, name, value)


class ModbusPoller:
    """Polls a FranklinWH aGate via franklinwh-modbus and emits Samples."""

    def __init__(
        self,
        controller: Any,
        sample_bus: SampleBus,
        gateway_id: str = "default",
        poll_interval: int = 30,
        stats: Any | None = None,
        modbus_lock: asyncio.Lock | None = None,
        timeout: float = 10.0,
        home_load_source: Callable[[], str] | None = None,
    ) -> None:
        self._controller = controller
        # Read per poll so a settings change applies without a restart (#35).
        self._home_load_source = home_load_source or (lambda: STANDARD)
        self._home_load = HomeLoadSelector(gateway_id)
        self._register_watch = RegisterWatch(gateway_id)
        self._bus = sample_bus
        self._gateway_id = gateway_id
        self._reserves = ActiveReserveReader(gateway_id)
        self._poll_interval = poll_interval
        self._timeout = timeout
        self._state = PollerState()
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._startup_points: dict[str, Any] = {}
        self._ac_type: int = 0  # 0=Single, 1=Split, 2=Three-Phase
        self._battery_port_count: int = 1  # M714 NPrt (1 = single battery)
        self._vendor_read_failing = False  # logged once per run of failures (#426)
        # Battery dispatch source (#590): when it was last asked, whether a 17000
        # dispatch was on then, and that answer's points.
        self._disp_checked_at = float("-inf")
        self._disp17_on = False
        self._disp_points: dict[str, Any] = {}
        self._ever_connected = False  # a later connect counts as a reconnect
        self._last_good_ext: dict[str, int | float] = {}  # previous good extension values
        self._ext_seen = False  # the 15500-15509 block has arrived at least once
        self._ext_missing = 0  # polls in a row without it since then (#317)
        self._starting_since: float | None = None  # first start-up frame of a run (#541)
        self._stats = stats  # OperationalStats (optional)
        self._modbus_lock = modbus_lock or asyncio.Lock()

    @property
    def ac_type(self) -> int:
        """Detected AC wiring type: 0=Single, 1=Split, 2=Three-Phase."""
        return self._ac_type

    @property
    def battery_port_count(self) -> int:
        """Number of battery ports detected from M714 NPrt (default 1)."""
        return self._battery_port_count

    @property
    def state(self) -> PollerState:
        return self._state

    async def probe_protocol(self) -> dict[str, Any]:
        """Attempt one live Modbus register read, reusing the existing session.

        For the diagnostics tool. Deliberately does NOT open a second
        concurrent Modbus connection — a fresh session while the poller
        already has one open is a known corruption trigger on the aGate
        firmware (see docs/vendor-issues.md). Instead it re-reads a small,
        already-cached SunSpec model under the same ``_modbus_lock`` the
        regular poll cycle uses, so it either runs between poll cycles or
        waits its turn — never in parallel with one.

        Read-only: never mutates ``self._state`` or any error counters.
        """
        if not self._state.connected or self._controller is None:
            return {
                "ok": False,
                "latency_ms": None,
                "error": "No active Modbus session (poller not connected)",
                "error_type": "not_connected",
            }

        def _read() -> None:
            model = self._controller.get_model(713) or self._controller.get_model(1)
            if model is None:
                raise RuntimeError("No cached SunSpec model available to probe")
            # model.read() is not a library @_io method: take its I/O lock too,
            # so no library call shares the socket with this read (#565 MB4).
            io_lock = getattr(self._controller, "_io_lock", None) or contextlib.nullcontext()
            with io_lock, link_stats.track(self._gateway_id, "diag", "diagnostics"):
                model.read()

        t0 = time.monotonic()
        try:
            # No asyncio.wait_for: on its timeout the lock was released while the
            # thread kept reading, and the next poll shared the socket with it
            # (#565 MB4). The socket's own timeout bounds the read.
            async with self._modbus_lock:
                await asyncio.to_thread(_read)
            return {
                "ok": True,
                "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                "error": None,
                "error_type": None,
            }
        except (BrokenPipeError, ConnectionResetError) as exc:
            return {
                "ok": False,
                "latency_ms": None,
                "error": str(exc) or type(exc).__name__,
                "error_type": "dead_session",
            }
        except TimeoutError as exc:
            return {
                "ok": False,
                "latency_ms": None,
                "error": str(exc) or "Modbus read timed out",
                "error_type": "not_responding",
            }
        except OSError as exc:
            return {
                "ok": False,
                "latency_ms": None,
                "error": str(exc) or type(exc).__name__,
                "error_type": "network_error",
            }
        except Exception as exc:
            return {
                "ok": False,
                "latency_ms": None,
                "error": str(exc) or type(exc).__name__,
                "error_type": "protocol_error",
            }

    async def _connect(self) -> bool:
        async with self._modbus_lock:
            try:
                def _do_connect() -> Any:
                    with link_stats.track(self._gateway_id, "connect", "poller") as req:
                        r = self._controller.connect()
                        if not r:
                            req.fail("connect returned False")
                        return r

                result = await asyncio.to_thread(_do_connect)
                self._state.connected = bool(result)
                if not result:
                    # The library logs why and returns False (#434): keep its reason.
                    self._state.last_error = (getattr(self._controller, "last_error", None)
                                              or "Connection failed")
                    self._count_failed_attempt()
                if self._ever_connected:
                    link_stats.note_reconnect(self._gateway_id, self._state.connected)
                if self._state.connected:
                    self._ever_connected = True
                    if self._state.consecutive_errors > 0:
                        logger.warning(
                            "Reconnected to aGate at %s after %d errors",
                            self._controller.ip_address,
                            self._state.consecutive_errors,
                        )
                        if self._stats:
                            self._stats.record_conn_recovery()
                    else:
                        logger.info("Connected to aGate at %s", self._controller.ip_address)
                return self._state.connected
            except Exception as exc:
                self._state.connected = False
                self._state.last_error = str(exc)
                self._count_failed_attempt()
                if self._ever_connected:
                    link_stats.note_reconnect(self._gateway_id, False)
                logger.error("Connection failed: %s", exc)
                return False

    def _count_failed_attempt(self) -> None:
        """A reconnect that failed is a poll that read nothing (#434).

        It counts towards the back-off too: a failed connect left
        ``consecutive_errors`` as it was, so an outage was retried every 5-10 s
        instead of backing off to 60 s (#565 MB3)."""
        self._state.consecutive_errors += 1
        self._state.errors_total += 1
        if self._stats:
            self._stats.record_poll("error")

    async def _disconnect(self) -> None:
        async with self._modbus_lock:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._controller.disconnect)
            self._state.connected = False

    async def _read_startup_points(self) -> None:
        """Read static data once after connect — nameplate and M702 ratings."""
        points: dict[str, Any] = {}

        async with self._modbus_lock:
            for method_name in STARTUP_METHODS:
                method = getattr(self._controller, method_name, None)
                if method is None:
                    continue
                try:
                    result = await asyncio.to_thread(
                        self._tracked, method, "model_read", "startup",
                    )
                    if isinstance(result, dict):
                        for k, v in result.items():
                            if isinstance(v, dict):
                                points.update(v)
                            else:
                                points[k] = v
                except Exception as exc:
                    logger.warning("Startup read %s failed: %s", method_name, exc)

            # M702 nameplate ratings (max charge/discharge rates) — static
            m702 = self._controller.get_model(702)
            if m702:
                try:
                    self._tracked(m702.read, "model_read", "startup", check=False)
                    sf = getattr(m702, "W_SF", None)
                    sf_val = sf.value if sf and sf.value is not None else 0
                    for attr, key in [
                        ("WChaRteMaxRtg", "max_charge_rate_w"),
                        ("WDisChaRteMaxRtg", "max_discharge_rate_w"),
                    ]:
                        pt = getattr(m702, attr, None)
                        if pt and pt.value is not None:
                            points[key] = int(pt.value * (10**sf_val))
                except Exception as exc:
                    logger.debug("M702 rating read failed: %s", exc)

            # Read static-only models once (e.g. M703 DER Enter Service)
            # These have no POLL_METHOD calling .read(), so raw values won't
            # appear in the Explorer unless we read them here.
            for mid in self._STARTUP_READ_MODELS:
                model = self._controller.get_model(mid)
                if model:
                    try:
                        self._tracked(model.read, "model_read", "startup", check=False)
                        logger.debug("Startup read M%d OK", mid)
                    except Exception as exc:
                        logger.debug("Startup read M%d failed: %s", mid, exc)

            # Detect AC wiring type (single/split/three-phase) from M701
            self._detect_ac_type()

        self._startup_points = points
        logger.info(
            "Startup reads complete: %d points (M1 nameplate, M702 ratings, ACType=%d)",
            len(points),
            self._ac_type,
        )

    def _detect_ac_type(self) -> None:
        """Read M701 ACType once to determine AC wiring configuration.

        ACType enum: 0=Single Phase, 1=Split Phase, 2=Three Phase.
        Called during startup after the first successful read of M701.
        """
        m701 = self._controller.get_model(701)
        if not m701:
            logger.warning("M701 not available — defaulting to single-phase")
            return

        try:
            self._tracked(m701.read, "model_read", "startup", check=False)
            ac_pt = getattr(m701, "ACType", None)
            if ac_pt and hasattr(ac_pt, "value") and ac_pt.value is not None:
                val = int(ac_pt.value)
                if 0 <= val <= 2:
                    self._ac_type = val
                    AC_TYPE_NAMES = {0: "Single Phase", 1: "Split Phase", 2: "Three Phase"}
                    logger.info(
                        "AC type detected: %s (ACType=%d)",
                        AC_TYPE_NAMES.get(val, "Unknown"),
                        val,
                    )
                else:
                    logger.warning("Unexpected ACType value %d — defaulting to single-phase", val)
            else:
                logger.info("ACType point not available — defaulting to single-phase")
        except Exception as exc:
            logger.warning("ACType detection failed: %s — defaulting to single-phase", exc)

    def _get_scale_factor(self, model: Any, sf_name: str) -> int:
        """Get scale factor value from a model, default to 0.

        SunSpec scale factors are in range [-10, 10]. Values outside this
        range (e.g. -32768 / 0x8000) indicate corrupt data.
        """
        sf_point = getattr(model, sf_name, None)
        if sf_point and hasattr(sf_point, "value"):
            val = sf_point.value
            if val is not None and -10 <= val <= 10:
                return val
        return 0

    def _read_grid_phases(self) -> dict[str, Any]:
        """Read per-phase grid measurements from M701 with scale factors applied.

        Uses the model object already read by POLL_METHODS (read_grid_status),
        so the model has cached data from its last `.read()` call.
        No additional Modbus traffic.
        """
        points: dict[str, Any] = {}
        m701 = self._controller.get_model(701)
        if not m701:
            return points

        # Store ac_type_code for dashboard display
        ac_pt = getattr(m701, "ACType", None)
        if ac_pt and hasattr(ac_pt, "value") and ac_pt.value is not None:
            points["ac_type_code"] = int(ac_pt.value)
        else:
            points["ac_type_code"] = self._ac_type

        # Scale factors (already read by read_grid_status)
        sf_w = self._get_scale_factor(m701, "W_SF")
        sf_v = self._get_scale_factor(m701, "V_SF")
        sf_a = self._get_scale_factor(m701, "A_SF")
        sf_pf = self._get_scale_factor(m701, "PF_SF")
        sf_va = self._get_scale_factor(m701, "VA_SF")
        sf_var = self._get_scale_factor(m701, "Var_SF")

        def _scaled(pt_name: str, sf: int, precision: int) -> float | None:
            pt = getattr(m701, pt_name, None)
            if pt and hasattr(pt, "value") and pt.value is not None:
                return round(pt.value * (10**sf), precision)
            return None

        # Per-phase mapping: (sunspec_point, output_key, scale_factor, precision)
        phase_map: list[tuple[str, str, int, int]] = [
            # Line-neutral voltages
            ("VL1", "voltage_l1_v", sf_v, 1),
            ("VL2", "voltage_l2_v", sf_v, 1),
            ("VL3", "voltage_l3_v", sf_v, 1),
            # Line-line voltages
            ("VL1L2", "voltage_l1l2_v", sf_v, 1),
            ("VL2L3", "voltage_l2l3_v", sf_v, 1),
            ("VL3L1", "voltage_l3l1_v", sf_v, 1),
            # Current
            ("AL1", "current_l1_a", sf_a, 1),
            ("AL2", "current_l2_a", sf_a, 1),
            ("AL3", "current_l3_a", sf_a, 1),
            # Power
            ("WL1", "power_l1_w", sf_w, 0),
            ("WL2", "power_l2_w", sf_w, 0),
            ("WL3", "power_l3_w", sf_w, 0),
            # Power factor
            ("PFL1", "pf_l1", sf_pf, 3),
            ("PFL2", "pf_l2", sf_pf, 3),
            ("PFL3", "pf_l3", sf_pf, 3),
            # Apparent power
            ("VAL1", "va_l1", sf_va, 0),
            ("VAL2", "va_l2", sf_va, 0),
            ("VAL3", "va_l3", sf_va, 0),
            # Reactive power
            ("VarL1", "var_l1", sf_var, 0),
            ("VarL2", "var_l2", sf_var, 0),
            ("VarL3", "var_l3", sf_var, 0),
        ]

        for sunspec_pt, out_key, sf, precision in phase_map:
            val = _scaled(sunspec_pt, sf, precision)
            if val is not None:
                points[out_key] = val

        return points

    def _sanitize_extension_values(self, points: dict[str, Any]) -> None:
        """Filter Modbus 0xFFFF sentinel and physically impossible values.

        The aGate extension registers (15500-15513) sporadically return
        0xFFFF (65535) during concurrent Modbus access or firmware glitches.
        The library's validation sums three 0xFFFF registers to 196,605 and
        passes it through as ``total_solar``.

        This method:
        1. Rejects any extension power key whose value is exactly 0xFFFF
           or exceeds MAX_SANE_POWER_W.
        2. Recalculates ``total_solar`` from the (cleaned) component values
           when any component was rejected.
        3. Caches last-known-good values for fallback.
        """
        corrupted = False

        # Small negatives first: decode, clamp to 0, no warning (#122).
        for key in _EXTENSION_POWER_KEYS:
            val = points.get(key)
            if (
                isinstance(val, (int, float))
                and _SMALL_NEGATIVE_MIN <= val < _MODBUS_UINT16_NAN
            ):
                logger.debug("%s raw %s = %d W (int16), clamped to 0", key, val, val - 65536)
                points[key] = 0
                corrupted = True  # recompute total_solar from the clean parts

        for key in _EXTENSION_POWER_KEYS:
            val = points.get(key)
            if val is None:
                continue
            if val == _MODBUS_UINT16_NAN or val > MAX_SANE_POWER_W:
                prev = self._last_good_ext.get(key, 0)
                logger.warning(
                    "Rejected corrupted %s=%s (0xFFFF sentinel or > %dW), "
                    "using previous good value %s",
                    key,
                    val,
                    MAX_SANE_POWER_W,
                    prev,
                )
                points[key] = prev
                corrupted = True
                if self._stats:
                    self._stats.record_sanitization()

        # If any component was corrupted, recalculate total_solar from clean parts
        if corrupted and "total_solar" in points:
            pv_prox = points.get("pv_proximal", 0) or 0
            pv_r1 = points.get("pv_remote1", 0) or 0
            pv_r2 = points.get("pv_remote2", 0) or 0
            pv_total = points.get("pv_total", 0) or 0
            individual_sum = pv_prox + pv_r1 + pv_r2

            if pv_total > 0 and abs(pv_total - individual_sum) < 100:
                points["total_solar"] = pv_total
            elif individual_sum > 0:
                points["total_solar"] = individual_sum
            else:
                points["total_solar"] = pv_total

        # Also guard raw vreg_ keys for 0xFFFF (Explorer display)
        for key in list(points):
            if key.startswith("vreg_") and points[key] == _MODBUS_UINT16_NAN:
                # Keep the raw value for diagnostics but flag it
                pass  # vreg_ keys are raw — leave as-is for Explorer visibility

        # Cache good values for next cycle
        for key in _EXTENSION_POWER_KEYS:
            val = points.get(key)
            if val is not None and val != _MODBUS_UINT16_NAN and val <= MAX_SANE_POWER_W:
                self._last_good_ext[key] = val

    async def _poll_once(self) -> Sample:
        """Run all read methods and merge into a single Sample.

        Acquires the shared Modbus lock for the entire poll cycle to
        prevent command handler writes from interleaving with reads
        (which causes TCP response timeouts and metric gaps).
        """
        points: dict[str, Any] = {}
        quality = "ok"
        # Did any read method return a value from the aGate this poll (#25)? The
        # startup points and the library's model cache fill ``points`` even when
        # nothing was read, so a dead link looked like a good poll.
        live = False

        # Include cached startup points (nameplate, ratings)
        points.update(self._startup_points)

        async with self._modbus_lock:
            for method_name in POLL_METHODS:
                method = getattr(self._controller, method_name, None)
                if method is None:
                    continue
                try:
                    result = await asyncio.to_thread(
                        self._tracked, method, "model_read", "poller",
                    )
                    if isinstance(result, dict):
                        if method_name in LIVE_METHODS:
                            live = live or _has_value(result)
                        for k, v in result.items():
                            if isinstance(v, dict):
                                points.update(v)
                            else:
                                points[k] = v
                except Exception as exc:
                    logger.warning("Read %s failed: %s", method_name, exc)
                    quality = "stale"

            # Battery health from 713.Sta (0 OK / 1 Warning / 2 Error).
            sta = points.get("status_raw")
            if sta is not None:
                points["battery_health"] = m713_sta_label(sta)

            # Normalise battery state: "Idle" → "Standby" to align with
            # SunSpec M713 Sta enum and FranklinWH app terminology.
            # The library returns "Idle" for |DCW| ≤ 50W; we remap here
            # so all consumers (MQTT, dashboard, HA) see "Standby".
            if points.get("battery_state") == "Idle":
                points["battery_state"] = "Standby"

            # M704 WSetMod as the aGate reports it (SunSpec 704 symbols):
            # 0 = W_MAX_PCT (WSetPct carries the setpoint), 1 = WATTS (WSet does).
            # franklinwh-modbus 0.10.1+ sends watts, so 1 while it dispatches.
            _WSET_MOD_MAP = {0: "Pct", 1: "Watts"}
            wm = points.get("wset_mode")
            if wm is not None:
                points["wset_mode_name"] = _WSET_MOD_MAP.get(wm, f"Unknown ({wm})")

            # Guard against Modbus 0xFFFF register corruption in extension values
            self._sanitize_extension_values(points)

            try:
                extra = await asyncio.to_thread(self._read_extra_points)
                points.update(extra)
            except Exception as exc:
                logger.warning("Extra point reads failed: %s", exc)

            # Fallback: derive critical battery keys from raw model cache
            # when the library's read_battery_status() returned {} (failed
            # silently).  Prevents dashboard/HA "--" on transient failures.
            from_cache = bool(self._derive_battery_from_model(points))

            # Extract per-battery stack data from individual_batteries array
            # (new in franklinwh-modbus multi-battery update)
            self._extract_per_battery(points)

            # Reserves: 15508/15509 as read, plus the active mode's reserve.
            self._reserves.apply(points)

            # Home load from the register this gateway is set to use (#35).
            self._home_load.apply(points, self._home_load_source())

            # Log changes of still-unmapped registers with context (#36).
            self._register_watch.apply(points)

        if not points or not live:
            # Nothing read from the aGate: cached values aren't published as
            # current, and the poll counts as failed, so the loop reconnects (#25).
            quality = "error"
            points = dict(self._startup_points)
            from_cache = False

        # Link health (Phase 0b): a "stale" poll published some values from
        # the library's model cache, which is what C8 asks to count.
        link_stats.note_poll(
            self._gateway_id, good=quality != "error",
            from_cache=from_cache or quality == "stale",
        )
        # Off the event loop: the first call may resolve a hostname.
        host = getattr(self._controller, "ip_address", None)
        if host:
            with contextlib.suppress(Exception):
                link_stats.note_established(self._gateway_id, await asyncio.to_thread(
                    link_stats.count_established, str(host),
                    int(getattr(self._controller, "port", 502) or 502),
                ))

        return Sample.now(self._gateway_id, points, quality)

    # Models read during POLL_METHODS (their point values are already cached)
    _POLLED_MODELS = [1, 502, 701, 702, 704, 713, 714, 715]

    # Static models read once at startup — configuration that doesn't change.
    # These are read separately because no POLL_METHOD calls model.read() on them.
    _STARTUP_READ_MODELS = [703]

    def _extract_raw_model_values(self) -> dict[str, Any]:
        """Extract raw SunSpec point values from already-read model objects.

        Called after POLL_METHODS have run, so model objects have cached data
        from their last `.read()` call.  No additional Modbus traffic.

        Keys are formatted as ``{model_id}.{point_name}`` (e.g. ``704.WSetEna``)
        so the SunSpec Explorer can match them to catalog entries.
        """
        raw: dict[str, Any] = {}
        # Include both polled models and startup-only models
        all_models = set(self._POLLED_MODELS) | set(self._STARTUP_READ_MODELS)
        for mid in sorted(all_models):
            model = self._controller.get_model(mid)
            if model is None:
                continue
            points_dict = getattr(model, "points", None)
            if not points_dict:
                continue
            for pt_name, pt_obj in points_dict.items():
                val = getattr(pt_obj, "value", None)
                if val is not None:
                    raw[f"{mid}.{pt_name}"] = val
        return raw

    def _derive_battery_from_model(self, points: dict[str, Any]) -> list[str]:
        """Fill in critical battery keys from raw model cache when missing.

        The library's ``read_battery_status()`` returns ``soh``, ``wh_rating``,
        ``wh_available`` etc., but if it fails silently (returns ``{}``) those
        keys vanish from the sample.  Since ``_extract_raw_model_values()``
        has already populated the raw ``713.SoH``, ``713.WHRtg`` etc. from
        the model's cached last-read data, we can compute the derived keys
        as a safety net.  This prevents dashboard/HA entities from showing
        "--" during transient read failures.

        Only fills keys that are NOT already present — never overwrites a
        value from the library's high-level method.
        """
        m713 = self._controller.get_model(713)
        if not m713:
            return []

        # Scale factors from the model (already cached from last .read())
        sf_pct = self._get_scale_factor(m713, "Pct_SF")
        sf_wh = self._get_scale_factor(m713, "WH_SF")

        # (derived_key, model_attr, scale_factor, precision)
        _FALLBACKS: list[tuple[str, str, int, int]] = [
            ("soc", "SoC", sf_pct, 1),
            ("soh", "SoH", sf_pct, 1),
            ("wh_rating", "WHRtg", sf_wh, 0),
            ("wh_available", "WHAvail", sf_wh, 0),
        ]

        filled = []
        for key, attr, sf, precision in _FALLBACKS:
            if key in points:
                continue  # library already provided it
            pt = getattr(m713, attr, None)
            if pt and hasattr(pt, "value") and pt.value is not None:
                points[key] = round(pt.value * (10 ** sf), precision)
                filled.append(key)

        if filled:
            logger.info(
                "Derived %d battery key(s) from M713 model cache: %s",
                len(filled),
                ", ".join(filled),
            )
        return filled

    def _extract_per_battery(self, points: dict[str, Any]) -> None:
        """Extract per-battery stack telemetry from individual_batteries.

        The library's ``read_battery_status()`` returns an
        ``individual_batteries`` list when M714 has repeating blocks
        (multi-battery NPrt > 1).  Each entry has port, power_w,
        voltage_v, temp_c.  We flatten these into point keys like
        ``battery_1_power_w``, ``battery_2_voltage_v`` etc.

        Also updates ``_battery_port_count`` for entity filtering.
        """
        batteries = points.get("individual_batteries")
        if not batteries or not isinstance(batteries, list):
            return

        self._battery_port_count = len(batteries)
        points["battery_port_count"] = self._battery_port_count

        # A value the library reports as None (a port the aGate doesn't populate,
        # franklinwh-modbus 0.13+) is kept as None, so HA shows it as unknown.
        for bat in batteries:
            port = bat.get("port", 0)
            if port < 1:
                continue
            points[f"battery_{port}_power_w"] = bat.get("power_w")
            vv = bat.get("voltage_v")
            points[f"battery_{port}_voltage_v"] = None if vv is None else round(vv, 1)
            tc = bat.get("temp_c")
            points[f"battery_{port}_temp_c"] = None if tc is None else round(tc, 1)

    def _read_extra_points(self) -> dict[str, Any]:
        """Read points not covered by the standard controller methods."""
        points: dict[str, Any] = {}

        # ── Raw SunSpec model values for the Explorer ───────────
        # POLL_METHODS already called model.read() on M502, M701, M704,
        # M713, M714, M715.  Extract raw point values from the cached
        # model objects (no additional Modbus traffic).
        points.update(self._extract_raw_model_values())

        # M715 DERCtl points not covered by read_control_status()
        m715 = self._controller.get_model(715)
        if m715:
            for attr, key in (
                ("DERHb",        "der_heartbeat"),
                ("ControllerHb", "controller_heartbeat"),
                ("AlarmReset",   "alarm_reset"),
                ("OpCtl",        "op_ctl"),
            ):
                pt = getattr(m715, attr, None)
                if pt is not None and getattr(pt, "value", None) is not None:
                    points[key] = pt.value

        # M701 MnAlrmInfo — manufacturer alarm string (FranklinWH vendor field,
        # format unknown; exposed for observation only, no alarm tracking yet)
        m701 = self._controller.get_model(701)
        if m701:
            mn_pt = getattr(m701, "MnAlrmInfo", None)
            if mn_pt is not None:
                val = getattr(mn_pt, "value", None)
                # Only surface non-empty strings; empty/None means no active info
                if val and str(val).strip():
                    points["mfr_alarm_info"] = str(val).strip()
                else:
                    points["mfr_alarm_info"] = ""

        # ── Per-phase grid measurements (scaled from M701) ─────
        points.update(self._read_grid_phases())

        # M714 DC energy counters (battery lifetime charge/discharge)
        m714 = self._controller.get_model(714)
        if m714:
            m714.read()
            inj = getattr(m714, "DCWhInj", None)
            if inj and inj.value is not None:
                points["dc_energy_discharged_wh"] = int(inj.value)
            absorb = getattr(m714, "DCWhAbs", None)
            if absorb and absorb.value is not None:
                points["dc_energy_charged_wh"] = int(absorb.value)

        # Raw vendor extension register reads via pymodbus
        self._read_vendor_registers(points)

        # Which path is forcing the battery: Model 704 or the 17000 block (#590)
        self._read_dispatch_source(points)

        return points

    #: Ask the library for the dispatch source at least this often (#590).
    DISPATCH_CHECK_S = 60.0
    #: 15016 reads 6 while the battery is dispatched (inferred, one site, 2026-12-14).
    STATUS_DISPATCHING = 6

    def _read_dispatch_source(self, points: dict[str, Any]) -> None:
        """Add ``dispatch_kind`` and the active dispatch's details to ``points`` (#590).

        A 17000-register dispatch leaves M704 at 0, so the WSet checks miss it.
        The library's ``dispatch_source()`` (the helper the DC bridge also uses)
        reads M704, 17022-17027 and 15016 and says which path is on. It costs
        three requests, so it is asked only when it can matter on this
        one-client device:

        - 15016 (already read this poll) shows a dispatch;
        - a 17000 dispatch was on at the last ask, so its end is seen promptly;
        - M704 WSetEna is on (a SunSpec dispatch, to tell it from "both");
        - otherwise once a minute, in case another firmware doesn't set 15016.

        Between asks the last answer stands. Read-only.
        """
        fn = getattr(self._controller, "dispatch_source", None)
        if fn is None:
            return
        now = time.monotonic()
        m704 = self._controller.get_model(704)
        wset_ena = getattr(getattr(m704, "WSetEna", None), "value", None) if m704 else None
        due = (points.get("vreg_15016") == self.STATUS_DISPATCHING
               or self._disp17_on
               or wset_ena == 1
               or now - self._disp_checked_at >= self.DISPATCH_CHECK_S)
        if due:
            try:
                r = self._tracked(fn, "vreg_read", "dispatch_source", check=False)
            except Exception as exc:
                logger.debug("Gateway %s: dispatch source read failed: %s", self._gateway_id, exc)
                r = None
            if isinstance(r, dict):
                self._disp_checked_at = now
                d17 = r.get("17000") or {}
                kind = r.get("kind")
                self._disp17_on = kind in ("17000", "both")
                self._disp_points = {
                    # 'sunspec' | '17000' | 'both' | 'unknown' | None (none on)
                    "dispatch_kind": kind,
                    "dispatch_mode": r.get("mode"),  # 'charge' | 'discharge' | None
                    "dispatch_w": r.get("w"),
                    "dispatch_target_soc_pct": r.get("target_soc_pct"),
                    "disp17_enabled": d17.get("enabled"),
                    "disp17_mode_name": d17.get("mode_name"),
                    "disp17_w": d17.get("w"),
                    "disp17_target_soc_pct": d17.get("target_soc_pct"),
                    "disp17_timeout_s": d17.get("timeout_s"),
                }
                self._disp_points["dispatch17_label"] = (
                    force_17000_label(self._disp_points) if self._disp17_on else None)
        points.update(self._disp_points)

    def _tracked(self, fn: Callable[[], Any], kind: str, path: str,
                 check: bool = True) -> Any:
        """Run one blocking aGate request under link-health measurement."""
        with link_stats.track(self._gateway_id, kind, path) as req:
            result = fn()
            if check:
                req.check(result)
            return result

    def _read_regs(self, addr: int, count: int) -> list[int]:
        """Holding registers ``addr``.. as uint16, over the library's own
        connection (its pysunspec2 client). One client per aGate, the bridge
        included: a second TCP connection is refused by an aGate that serves
        one, and these reads then went missing without a word (#426)."""
        raw = self._tracked(
            lambda: self._controller.dev.client.read(addr, count),
            "vreg_read", "poller", check=False,
        )
        return list(struct.unpack(f">{count}H", bytes(raw)[: 2 * count]))

    def _read_vendor_registers(self, points: dict[str, Any]) -> None:
        """Read FranklinWH vendor extension registers.

        Three ranges, each on the library's connection (#426):
        - 15000-15043: Undocumented registers (raw values only); the library's
          EXTENSION_REGISTRY names them up to 15043 (owner 2026-12-06)
        - 15500-15513: the library's extension block, read whole for what it
          doesn't return: 15500 PVUse and 15501 apBoxPVUse (aGate / remote
          solar installed) and the 15510-15513 PV energy uint32 pairs. One
          request either way; this used to read 15510-15513 alone.
        - 16000-16002: High-resolution extension registers

        The library's named keys for 15502-15509 stay the values used; any
        vreg_155xx this read missed is derived from them by
        _derive_vreg_from_library().

        A range that fails is skipped for this poll; the first failure after a
        success is logged at WARNING, so missing values are never silent.
        """
        ranges = ((15000, 44), (15500, 14), (16000, 3))
        failed: list[str] = []
        for start, count in ranges:
            try:
                regs = self._read_regs(start, count)
            except Exception as exc:
                failed.append(f"{start}-{start + count - 1}: {str(exc) or type(exc).__name__}")
                continue
            for i, val in enumerate(regs):
                if 15502 <= start + i <= 15509:
                    continue  # the library's (sanitised) values; see below
                # int16, as the aGate means it. 0xFFFF stays as read: it is
                # also the aGate's not-available marker, which history skips.
                if start + i in SIGNED_VREGS and 0x8000 <= val < 0xFFFF:
                    val -= 0x10000
                points[f"vreg_{start + i}"] = val
            if start == 15500:
                # Solar inputs installed, as the aGate is configured (1 = yes).
                points["pv_agate_installed"] = regs[0] == 1
                points["pv_remote_installed"] = regs[1] == 1
                # PV energy counters: uint32 high:low pairs
                points["pv_energy_total_wh"] = (regs[10] << 16) | regs[11]
                points["pv_energy_proximal_wh"] = (regs[12] << 16) | regs[13]
        if failed and not self._vendor_read_failing:
            logger.warning("Gateway %s: vendor register reads failed (%s)",
                           self._gateway_id, "; ".join(failed))
        elif failed:
            logger.debug("Vendor register reads failed: %s", "; ".join(failed))
        self._vendor_read_failing = bool(failed)

        # Derive 15500-range vreg_ keys from library data (no extra Modbus traffic)
        self._derive_vreg_from_library(points)

    def _derive_vreg_from_library(self, points: dict[str, Any]) -> None:
        """Populate vreg_155xx keys from the library's extension register read.

        The library's _read_extension_solar() already reads registers 15500-15509
        and returns named keys.  We map those back to raw vreg_ keys for the
        SunSpec Explorer, avoiding a duplicate Modbus read of those addresses.

        Register-to-key mapping (from franklinwh-modbus controller.py):
          15500: PVUse, aGate solar installed (read by the bridge, not returned)
          15501: apBoxPVUse, remote solar installed (read by the bridge, not returned)
          15502: pv_total
          15503: pv_proximal
          15504: pv_remote1
          15505: pv_remote2
          15506: home_load_ext_quantized
          15507: ongrid_mode
          15508: self_reserve
          15509: tou_reserve
        """
        _KEY_TO_REG = {
            "pv_total": 15502,
            "pv_proximal": 15503,
            "pv_remote1": 15504,
            "pv_remote2": 15505,
            "home_load_ext_quantized": 15506,
            "ongrid_mode": 15507,
            "self_reserve": 15508,
            "tou_reserve": 15509,
        }

        for key, reg in _KEY_TO_REG.items():
            val = points.get(key)
            if val is not None:
                vreg_key = f"vreg_{reg}"
                if vreg_key not in points:
                    points[vreg_key] = int(val)

    def _backoff_delay(self) -> float:
        # Called after the failure is counted: 1 error -> 5 s (a failed first
        # connect), 2 -> 10 s (a lost session, then its failed reconnect), ... 60 s.
        return min(5.0 * (2 ** max(self._state.consecutive_errors - 1, 0)), 60.0)

    @property
    def worker_name(self) -> str:
        return f"poller:{self._gateway_id}"

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            workers.beat(self.worker_name)
            if not self._state.connected and not await self._connect():
                delay = self._backoff_delay()
                logger.info("Reconnect in %.0fs", delay)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                continue

            # Read static points after each (re)connect
            if not self._startup_points:
                await self._read_startup_points()

            try:
                sample = await self._poll_once()
                self._state.last_poll_ts = time.time()
                self._state.polls_total += 1

                if sample.quality == "error":
                    self._state.consecutive_errors += 1
                    self._state.errors_total += 1
                    self._state.last_error = "All reads failed"
                    if self._state.connected:
                        logger.warning("Modbus connection lost — all reads failed")
                        if self._stats:
                            self._stats.record_conn_drop()
                    self._state.connected = False
                    self._startup_points = {}  # Re-read on reconnect
                else:
                    self._state.consecutive_errors = 0
                    self._state.last_error = None
                    self._state.last_good_ts = self._state.last_poll_ts
                    reason = self._library_session_lost(sample.points)
                    if reason:
                        logger.warning("Gateway %s: %s; reconnecting to the aGate",
                                       self._gateway_id, reason)
                        self._state.last_error = reason
                        if self._stats:
                            self._stats.record_conn_drop()
                        await self._disconnect()
                        self._startup_points = {}  # Re-read on reconnect

                # Record poll quality in operational stats
                if self._stats:
                    self._stats.record_poll(sample.quality)

                await self._publish(sample)

            except Exception as exc:
                self._state.consecutive_errors += 1
                self._state.errors_total += 1
                self._state.last_error = str(exc)
                if self._state.connected:
                    logger.warning("Modbus connection lost: %s", exc)
                    if self._stats:
                        self._stats.record_conn_drop()
                self._state.connected = False
                self._startup_points = {}  # Re-read on reconnect
                logger.error("Poll failed: %s", exc)
                if self._stats:
                    self._stats.record_error(str(exc))

            # Periodically flush stats to DB
            if self._stats:
                await self._stats.maybe_flush()

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._poll_interval)

    def _library_session_lost(self, points: dict[str, Any]) -> str | None:
        """Why the library's session needs a full reconnect, or None (#317).

        A failed library-internal ``reconnect()`` leaves ``controller.dev``
        None but keeps its cached models, which go on reading. Only the
        15500-15509 read (``self.dev.client``) stops, silently, so the poll
        looks healthy and nothing reconnects (franklinwh-modbus#89).
        """
        if getattr(self._controller, "dev", True) is None:
            return "the library lost its device after a failed reconnect"
        if "ongrid_mode" in points:
            self._ext_seen = True
            self._ext_missing = 0
            self._state.block_missing = False
            return None
        if not self._ext_seen:
            return None
        self._state.block_missing = True
        self._ext_missing += 1
        if self._ext_missing < EXTENSION_MISSING_RECONNECT_POLLS:
            return None
        self._ext_missing = 0
        return (f"registers 15500-15509 (solar, home, mode, reserves) missing for "
                f"{EXTENSION_MISSING_RECONNECT_POLLS} polls")

    def set_poll_interval(self, seconds: int) -> None:
        """Change the interval live; the next wait uses it (no restart)."""
        self._poll_interval = int(seconds)
        if self._task and not self._task.done():
            workers.register(self.worker_name, "Modbus polling", max(self._poll_interval, 60),
                             scope=self._gateway_id, task=self._task)

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop())
        # A pass takes up to the read timeout; a reconnect waits up to the 60 s
        # back-off. Either way it beats at least once a minute.
        workers.register(self.worker_name, "Modbus polling", max(self._poll_interval, 60),
                         scope=self._gateway_id, task=self._task)
        logger.info("Poller started (interval=%ds)", self._poll_interval)

    async def stop(self) -> None:
        self._stop_event.set()
        workers.unregister(self.worker_name)
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self._disconnect()
        logger.info("Poller stopped")

    async def _publish(self, sample: Sample) -> None:
        """Publish a poll's sample, except an all-zero start-up frame (#541) or a garbled one.

        Held back like DC (#309): not recorded or sent to HA, so history and HA
        never get a 0 % / 0 W that wasn't a reading. Logged once per run.
        """
        if sample.quality != "error" and is_startup_frame(sample.points):
            if self._starting_since is None:
                self._starting_since = time.time()
                logger.warning(
                    "Gateway %s: aGate reconnecting: it reports all zeros (start-up frame) "
                    "— not recorded or published until real readings return",
                    self._gateway_id)
            return
        if sample.quality != "error" and is_garbled_frame(sample.points):
            logger.warning(
                "Gateway %s: garbled frame (SoC %s %%) — not recorded, published or "
                "used for notifications", self._gateway_id, sample.points.get("soc"))
            return
        if self._starting_since is not None and sample.quality != "error":
            logger.info("Gateway %s: aGate readings returned after %.0f s of start-up frames",
                        self._gateway_id, time.time() - self._starting_since)
            self._starting_since = None
        await self._bus.publish(sample)

    async def poll_once(self) -> Sample:
        """Single poll for CLI 'bridge run --once'."""
        if not self._state.connected:
            await self._connect()
        if not self._startup_points:
            await self._read_startup_points()
        sample = await self._poll_once()
        self._state.last_poll_ts = time.time()
        self._state.polls_total += 1
        await self._bus.publish(sample)
        return sample
