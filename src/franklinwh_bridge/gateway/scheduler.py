"""Schedule engine (SCH1) — declarative time → command-handler dispatch.

A thin, deterministic loop that, each tick, computes the *winning* active
schedule entry per target and drives the existing ``CommandHandler`` to match.
It is **not** a HEMS — see ``docs/scheduling-and-orchestration-design.md``.

Design points realised here:
- **VPP overrides native TOU** (§4a): dispatch is just the normal command path,
  so taking control needs no mode switch. The lever is the **release/gap**
  behaviour on window exit: ``release`` hands back to native TOU, ``hold`` keeps
  a 0 W VPP standby to keep native suppressed.
- **Conflict policy** (§4b): when a target is already under *foreign* (manual)
  control, ``defer``/``wait`` leave it alone, ``override`` preempts it.
- **Idempotent**: re-issuing the same desired state is a no-op; we dispatch only
  on a state change, so the loop never thrashes the battery.

The control-bearing logic lives in module-level pure functions
(``entry_active_at``, ``winner``, ``action_to_commands`` …) so it is unit-tested
without a controller, a registry, or hardware.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any

from franklinwh_bridge import workers
from franklinwh_bridge.gateway.scheduler_conditions import evaluate as eval_conditions
from franklinwh_bridge.gateway.scheduler_sensors import snapshot as sensor_snapshot
from franklinwh_bridge.gateway.scheduler_triggers import prev_fire_at
from franklinwh_bridge.store import alerts as alert_store
from franklinwh_bridge.store import dispatch_outcomes

logger = logging.getLogger(__name__)

# Resolver: (target_type, target_id) -> list of (gateway_id, handler) pairs.
# Each handler exposes ``handle_command(slug, value)`` (awaitable) and ``state``
# with ``.active`` / ``.action``. A ``gateway`` target yields one pair; a
# ``service``/``site`` target fans out to every member gateway (SCH3). The
# gateway_id makes ownership stable across a changing member set.
Resolver = Callable[[str, str | None], list[tuple[str, Any]]]

DEFAULT_TICK_S = 15  # window resolution is per-minute; 15s keeps latency low

# action → the CommandHandler's canonical state label (for ownership/idempotency)
_DISPLAY = {
    "force_charge": "Force Charge",
    "force_discharge": "Force Discharge",
    "force_standby": "Force Standby",
    "release": "",
}
# actions that hold sustained control (and thus get a release on window exit)
_SUSTAINED = frozenset({"force_charge", "force_discharge", "force_standby"})
# one-off setting writes, judged by the handler's result (#166)
_SETTINGS = frozenset({"mode", "reserve_self", "reserve_tou"})

# ── Dispatch verification (design PR #57 §5.1) ─────────────────────────────
#: Wait before the next attempt after a failed send: 15 s, 30 s, then every 60 s.
RETRY_BACKOFF_S = (15, 30, 60)

#: Lines the debug monitor keeps in memory (one per enabled entry per tick).
MONITOR_MAX = 500
#: A reason that starts this way is the aGate refusing the value (a Modbus
#: exception), not a lost link: the same send would be refused again, so it is
#: not retried this window (#323; on 2026-10-23 a refused 18:00 discharge was
#: re-sent 58 times in an hour).
REFUSED_PREFIX = "Rejected by the aGate"
#: The library's read-back verdict: the aGate accepted the write but the register
#: kept its old value (extension registers on some firmware, #166). The same write
#: would be ignored again, so it is not retried this window either.
IGNORED_MARK = "Hardware ignored write"
#: Time after a send before checking the battery is moving. Discharge reached
#: full output within 2.1 s on the reference aGate (2026-10-09); 90 s leaves room
#: for charge and other modes, which were not measured.
VERIFY_AFTER_S = 90
#: Lost-setpoint re-sends allowed per window before giving up and notifying.
MAX_REASSERTS = 3
#: Points older than this are not used to judge a dispatch.
POINTS_MAX_AGE_S = 45
#: Battery power counts as "moving" at >= max(this, 20% of the request).
MIN_RESPONSE_W = 100
#: SoC margins within which the battery may legitimately not move.
SOC_FULL_PCT = 98
RESERVE_MARGIN_PCT = 3


# ── pure helpers (unit-tested) ────────────────────────────────

def setting_failure(action: str, handler: Any) -> str | None:
    """Why a mode or reserve write didn't take, from the handler's result (the
    library reads the register back), or None when it did (#166)."""
    if action not in _SETTINGS:
        return None
    state = getattr(handler, "state", None)
    if state is None or getattr(state, "last_success", True):
        return None
    return str(getattr(state, "last_result", "") or "write failed")



def _to_minutes(hhmm: str) -> int:
    """'HH:MM' → minutes since midnight. Tolerates 'H:MM' and bad input → 0."""
    try:
        h, m = hhmm.strip().split(":")
        return (int(h) % 24) * 60 + int(m) % 60
    except (ValueError, AttributeError):
        return 0


def parse_when(when_spec: dict) -> tuple[set[int], list[tuple[int, int]]]:
    """Return (weekday-set, [(start_min, end_min)…]) from a when-spec.

    days: ints 0..6, Monday=0 (Python ``date.weekday``). Empty/absent = every
    day (ignored entirely when ``date`` is set — see ``entry_date``). windows:
    list of {start,end} 'HH:MM'. end<=start means the window wraps past
    midnight.
    """
    days = {int(d) for d in (when_spec.get("days") or []) if 0 <= int(d) <= 6}
    windows: list[tuple[int, int]] = []
    for w in when_spec.get("windows") or []:
        windows.append((_to_minutes(w.get("start", "00:00")), _to_minutes(w.get("end", "24:00"))))
    return days, windows


def entry_date(when_spec: dict) -> date | None:
    """Parse when_spec['date'] (ISO 'YYYY-MM-DD'), or None for a recurring entry.

    A one-time entry is scoped to this exact calendar date instead of a
    weekday set — it fires only that day and goes dormant forever after,
    with no separate "consumed" flag needed.
    """
    date_str = when_spec.get("date")
    if not date_str:
        return None
    try:
        return date.fromisoformat(date_str)
    except ValueError:
        return None


def _window_contains(start: int, end: int, t: int) -> bool:
    """Is minute ``t`` inside [start, end)? Handles past-midnight wrap."""
    if end == start:
        return False  # zero-length window matches nothing
    if start < end:
        return start <= t < end
    return t >= start or t < end  # wraps midnight


def entry_active_at(when_spec: dict, now: datetime) -> bool:
    """True if ``now`` falls inside any of the entry's windows on a matching day."""
    d = entry_date(when_spec)
    if d is not None and now.date() != d:
        return False
    days, windows = parse_when(when_spec)
    if d is None and days and now.weekday() not in days:
        return False
    t = now.hour * 60 + now.minute
    return any(_window_contains(s, e, t) for s, e in windows)


def next_fire(when_spec: dict, now: datetime, horizon_days: int = 8) -> datetime | None:
    """Next window *start* at/after ``now`` (minute resolution), or None.

    A dated (one-time) entry is checked against its own date directly, not
    the rolling ``horizon_days`` window, since it may be scheduled further
    out than a recurring entry ever needs to look.
    """
    days, windows = parse_when(when_spec)
    if not windows:
        return None
    now = now.replace(second=0, microsecond=0)
    d = entry_date(when_spec)
    if d is not None:
        if d < now.date():
            return None  # date has passed — this entry will never fire again
        for start_min, _end in sorted(windows):
            cand = datetime(d.year, d.month, d.day) + timedelta(minutes=start_min)
            if cand >= now:
                return cand
        return None
    for day_offset in range(horizon_days):
        day = now + timedelta(days=day_offset)
        if days and day.weekday() not in days:
            continue
        for start_min, _end in sorted(windows):
            cand = day.replace(hour=0, minute=0) + timedelta(minutes=start_min)
            if cand >= now:
                return cand
    return None


def _by(own: dict) -> str | None:
    """Requester for a command the engine sends for an owned run."""
    return f"schedule:{own['entry_id']}" if own.get("entry_id") else None


def _is_v2(entry: dict) -> bool:
    """A v2 entry carries a trigger kind and/or a condition tree. Only these opt
    into fire-based activation and release_policy; legacy entries are untouched."""
    return bool(
        entry.get("trigger_kind") or entry.get("entry_conditions") or entry.get("exit_conditions")
    )


def trigger_active_at(entry: dict, now: datetime) -> bool:
    """Is a fire-based (v2) entry currently active?

    Active during ``[prev_fire, prev_fire + duration_s)``. ``always`` is
    continuously active (its entry-conditions gate decides dispatch). A missing
    ``duration_s`` yields a minimal one-minute active window — enough for an
    instantaneous fire (e.g. a mode/reserve set); sustained actions should set a
    duration or an exit condition.
    """
    kind = entry.get("trigger_kind")
    if kind == "always":
        return True
    spec = dict(entry.get("trigger_spec") or {})
    spec["kind"] = kind
    prev = prev_fire_at(spec, now)
    if prev is None:
        return False
    dur = entry.get("duration_s")
    window_s = int(dur) if dur else 60
    return now < prev + timedelta(seconds=window_s)


def in_date_range(entry: dict, day: date) -> bool:
    """The entry's optional Start date / End date (as DC's Advanced…), inclusive."""
    sd, ed, d = entry.get("start_date"), entry.get("end_date"), day.isoformat()
    return (not sd or d >= sd) and (not ed or d <= ed)


def entry_active(entry: dict, now: datetime) -> bool:
    """Unified activation: fire-based for v2 trigger entries, window-based for
    legacy (and any v2 entry that still expresses timing via when_spec). An
    occurrence counts on the day it starts, so a window open past midnight on the
    End date runs to its end."""
    if entry.get("trigger_kind"):
        active = trigger_active_at(entry, now)
    else:
        active = entry_active_at(entry.get("when_spec", {}), now)
    if not active or not (entry.get("start_date") or entry.get("end_date")):
        return active
    start = occurrence_start(entry, now)
    return in_date_range(entry, datetime.fromisoformat(start).date() if start else now.date())


def entry_next_fire(entry: dict, now: datetime) -> datetime | None:
    """The entry's next fire or window start, inside its date range."""
    from franklinwh_bridge.gateway.scheduler_triggers import next_fire_at

    def _next(t: datetime) -> datetime | None:
        if entry.get("trigger_kind"):
            spec = dict(entry.get("trigger_spec") or {})
            spec["kind"] = entry["trigger_kind"]
            return next_fire_at(spec, t)
        return next_fire(entry.get("when_spec", {}), t)

    sd, ed = entry.get("start_date"), entry.get("end_date")
    if sd and now.date().isoformat() < sd:
        # Search from the start date (the base search only looks a week ahead).
        now = datetime.fromisoformat(sd) - timedelta(seconds=1)
    nf = _next(now)
    if nf is not None and ed and nf.date().isoformat() > ed:
        return None
    return nf


def occurrence_start(entry: dict, now: datetime) -> str | None:
    """Start of the entry's window or fire open at ``now``, as an ISO string: the
    identity of this occurrence, so a *done* mark saved in it can be told apart
    from a later one. None when nothing is open, and for ``always``, which has no
    occurrence to end (its mark stays in memory only)."""
    kind = entry.get("trigger_kind")
    if kind:
        if kind == "always" or not trigger_active_at(entry, now):
            return None
        spec = dict(entry.get("trigger_spec") or {})
        spec["kind"] = kind
        prev = prev_fire_at(spec, now)
        return prev.isoformat() if prev else None
    when = entry.get("when_spec", {})
    if not entry_active_at(when, now):
        return None
    t = now.hour * 60 + now.minute
    for s, e in parse_when(when)[1]:
        if _window_contains(s, e, t):
            day = now.date() - timedelta(days=1) if (s > e and t < e) else now.date()
            return (datetime(day.year, day.month, day.day) + timedelta(minutes=s)).isoformat()
    return None


def _missed_fire_time(entry: dict, since: datetime, now: datetime) -> datetime | None:
    """The most recent fire/window-start in ``(since, now]`` for an entry, or None.

    Used by catch-up to decide whether an outage swallowed a fire. The caller
    only invokes this for entries that are NOT currently active (a still-open
    window is resumed by the normal tick, not treated as missed). ``always`` has
    no discrete fire to miss.
    """
    kind = entry.get("trigger_kind")
    if kind:
        if kind == "always":
            return None
        spec = dict(entry.get("trigger_spec") or {})
        spec["kind"] = kind
        last = prev_fire_at(spec, now)
        ok = last is not None and last >= since and in_date_range(entry, last.date())
        return last if ok else None
    nf = next_fire(entry.get("when_spec", {}), since)
    return nf if (nf is not None and nf <= now and in_date_range(entry, nf.date())) else None


def winner(entries: list[dict], now: datetime) -> dict | None:
    """Pick the single winning *active* entry for one target, ignoring gates.

    Entries are pre-sorted (priority desc, created_at ASC) by the store, so the
    first active one is the winner: highest priority, oldest as tie-break — an
    entry added later never displaces an established one at equal priority.
    Disabled entries are excluded by the caller.

    The engine itself uses :meth:`SchedulerEngine._battery_winner`, which also
    skips entries whose conditions currently fail; this stays as the pure
    activity-only ranking.
    """
    for e in entries:
        if entry_active(e, now):
            return e
    return None


def action_signature(action: str, params: dict) -> str:
    """Stable string identifying a desired dispatch, for change detection."""
    p = params or {}
    return "|".join(
        str(x)
        for x in (
            action,
            p.get("power_w", ""),
            p.get("power_pct", ""),
            p.get("pct", ""),
            p.get("mode", ""),
            p.get("duration_s", ""),
            p.get("target_soc", ""),
        )
    )


def _leaf_str(t: dict) -> str:
    """Readable `sensor op value (live=…)` for one condition-trace leaf."""
    val = t.get("value")
    if t.get("op") == "between" and t.get("value2") is not None:
        val = f"{t.get('value')}..{t.get('value2')}"
    return f"{t.get('sensor')} {t.get('op')} {val} (live={t.get('live_value')})"


def _condition_reason(prefix: str, trace: list[dict]) -> str:
    """One-line audit detail listing the FAILING conditions (with live values).

    A condition that failed because its reading is unknown (no value from the
    gateway) is said so first: that is a missing reading, not a false one (#25).
    """
    fails = [_leaf_str(t) for t in trace if not t.get("result")]
    unknown = _unknown_sensors(trace)
    if unknown:
        prefix = f"{prefix} — reading unknown ({', '.join(unknown[:4])}: no value from the gateway)"
    return f"{prefix}: " + "; ".join(fails[:4]) if fails else prefix


def _unknown_sensors(trace: list[dict]) -> list[str]:
    """Sensors of the failing conditions whose live value is unknown (None)."""
    return [str(t.get("sensor")) for t in trace
            if not t.get("result") and t.get("live_value") is None]


def _monitor_conds(kind: str, trace: list[dict]) -> list[dict]:
    """Condition-trace leaves for a monitor line: what was tested, and the value."""
    return [
        {
            "kind": kind,
            "sensor": t.get("sensor"),
            "op": t.get("op"),
            "value": t.get("value"),
            "value2": t.get("value2"),
            "live_value": t.get("live_value"),
            "result": bool(t.get("result")),
        }
        for t in trace
    ]


def _action_summary(action: str, params: dict) -> str:
    """Human one-liner for an action + its resolved power/pct, e.g.
    ``Force Discharge @ 100%`` / ``Force Charge @ 1000W`` / ``Self-Reserve 20%``."""
    labels = {
        "force_charge": "Force Charge",
        "force_discharge": "Force Discharge",
        "force_standby": "Force Standby",
        "release": "Release",
        "reserve_self": "Self-Consumption Reserve",
        "reserve_tou": "TOU Reserve",
        "mode": "Operating Mode",
        "none": "No battery action",
    }
    lbl = labels.get(action, action)
    p = params or {}
    if action in ("force_charge", "force_discharge"):
        if p.get("power_pct"):
            return f"{lbl} @ {p['power_pct']}%"
        if p.get("power_w"):
            return f"{lbl} @ {p['power_w']}W"
        return lbl
    if action in ("reserve_self", "reserve_tou") and "pct" in p:
        return f"{lbl} {p['pct']}%"
    if action == "mode" and p.get("mode"):
        return f"{lbl}: {p['mode']}"
    return lbl


def action_to_commands(action: str, params: dict) -> list[tuple[str, str]]:
    """Translate (action, params) into ordered (slug, value) command-handler calls.

    Power/duration/target-SoC are set *before* the battery command so the
    handler applies them. Returns [] for an unknown action.
    """
    p = params or {}
    pre: list[tuple[str, str]] = []
    # A force entry always states its own duration, target SoC and power: 0 when
    # the entry leaves one empty (no time limit / no target / full trusted
    # rating). The command handler is shared with manual control, so anything
    # not staged here leaked from the last manual command into the schedule.
    if action in ("force_charge", "force_discharge", "force_standby"):
        pre.append(("battery_command_duration", str(int(p.get("duration_s") or 0))))
        pre.append(("battery_command_target_soc", str(int(p.get("target_soc") or 0))))

    if action in ("force_charge", "force_discharge"):
        if p.get("power_pct"):
            pre.append(("battery_command_power_pct", str(int(p["power_pct"]))))
        else:
            pre.append(("battery_command_power", str(int(p.get("power_w") or 0))))
        label = _DISPLAY[action]
        return [*pre, ("battery_command", label)]
    if action == "force_standby":
        return [*pre, ("battery_command", "Force Standby")]
    if action == "release":
        return [("battery_command", "Release")]
    if action == "reserve_self":
        return [("self_reserve_pct", str(int(p.get("pct", 0))))]
    if action == "reserve_tou":
        return [("tou_reserve_pct", str(int(p.get("pct", 0))))]
    if action == "mode":
        return [("operating_mode", str(p.get("mode", "")))]
    return []


def restore_mode_note(prior: str | None, current: str | None) -> str:
    """Audit note for a ``restore_prior_mode`` release — which never writes.

    ``prior`` is the mode snapshotted at dispatch, ``current`` the mode read
    just before release. Only force dispatches are released, and those never
    change the mode, so a mode that differs at release was changed by someone
    else (the app, the cloud, another integration) and is theirs to keep. It
    used to be written back blindly, which overwrote the user's choice and
    failed nightly on write-locked gateways (#27); now the difference is only
    audited. An unchanged mode needs no write either.
    """
    if not prior:
        return ""
    if current is None:
        return f"mode not restored: current mode unknown (was {prior})"
    if current == prior:
        return f"mode unchanged ({prior})"
    return f"mode not restored: changed during dispatch ({prior} → {current}), left as-is"


# ── the engine ────────────────────────────────────────────────


#: Audit results that are a Scheduler trigger notification. Aborted: stopped,
#: deferred or ended early (the Direct Connect bridge's "Run aborted").
_OUTCOME_EVENTS = {"missed": "schedule_missed", "stopped": "schedule_aborted",
                   "released": "schedule_aborted", "deferred": "schedule_aborted",
                   "exit_condition_met": "schedule_aborted", "expired": "schedule_aborted"}


def _guard_text(g: dict) -> str:
    """A guard leaf for the Activity Log: ``soc>50``, ``soc between 20 and 80``, or a
    Lookup's sensor id (``soc>const.min_discharge_soc``)."""
    lhs, op = g.get("sensor"), g.get("op")
    if (g.get("value_kind") or "value") == "sensor":
        return f"{lhs}{op}{g.get('value_sensor')}"
    if op == "between":
        return f"{lhs} between {g.get('value')} and {g.get('value2')}"
    return f"{lhs}{op}{g.get('value')}"


# ── Actionable notifications (as DC #576) ─────────────────────────────────────
#: Where decided runs are kept across a restart (app_config, JSON), and how many.
ASK_RUNS_KEY = "schedule_ask_runs"
ASK_RUNS_KEEP = 50
#: The default buttons: Yes runs the action, No skips this run.
_DEFAULT_CHOICES = ({"label": "Yes", "then": "run"}, {"label": "No", "then": "skip"})


def ask_row(entry: dict) -> dict | None:
    """The entry's actionable notification row (one per schedule, on entry), or None."""
    return next((a for a in (entry.get("ha_actions") or [])
                 if a.get("kind") == "notify" and a.get("actionable")), None)


def ask_choices(ask: dict) -> list[dict]:
    """The row's buttons: its own, or Yes (run) / No (skip)."""
    return [dict(c) for c in (ask.get("choices") or _DEFAULT_CHOICES)]


#: Mode entries with "Put the previous mode back" (as DC's restore_on_exit, BR-50, made
#: safe: #27). One record per entry and gateway while its run is on; kept in the store
#: so a restart neither loses it nor captures the mode the entry itself set.
MODE_BACK_KEY = "schedule_mode_put_back"


async def _load_mode_back(db: Any) -> dict[str, dict]:
    if db is None:
        return {}
    from franklinwh_bridge.store.db import get_app_config
    try:
        raw = await get_app_config(db, MODE_BACK_KEY, "")
        return json.loads(raw) if raw else {}
    except Exception as exc:
        logger.debug("Schedule: modes to put back not loaded: %s", exc)
        return {}


async def _load_ask_runs(db: Any) -> dict[str, dict]:
    if db is None:
        return {}
    from franklinwh_bridge.store.db import get_app_config
    try:
        raw = await get_app_config(db, ASK_RUNS_KEY, "")
        return json.loads(raw) if raw else {}
    except Exception as exc:
        logger.debug("Schedule: decided questions not loaded: %s", exc)
        return {}


class ScheduleEngine:
    """Evaluates schedule entries and drives command handlers."""

    def __init__(
        self,
        db: Any,
        resolver: Resolver,
        *,
        now_fn: Callable[[], datetime] | None = None,
        tick_s: int = DEFAULT_TICK_S,
        on_audit: Callable[..., Awaitable[None]] | None = None,
        points_fn: Callable[[str], dict] | None = None,
        connectivity: Any | None = None,
        ha_action_fn: Callable[[str, str, str, dict], Awaitable[dict]] | None = None,
        ha_notify_fn: Callable[..., Awaitable[dict]] | None = None,
        gw_label_fn: Callable[[str], str] | None = None,
        asker: Any | None = None,
    ) -> None:
        self._db = db
        # Actionable notifications (as DC #576): the Actionable wrapper (ask_schedule,
        # open_request, wait). None → an actionable row follows its "if no reply".
        self._asker = asker
        # tkey -> the open or decided question of the run there: {run, decision
        # ("run"/"skip"/None), answer, task}. _ask_runs: decided runs, kept across a
        # restart so a run is never asked twice.
        self._asks: dict[tuple, dict] = {}
        self._ask_runs: dict[str, dict] = {}
        self._resolver = resolver
        # Optional gw_id -> human label ("Default Gateway", "FHP 2 (mock)") for
        # readable audit targets. None → the raw gateway id is shown.
        self._gw_label_fn = gw_label_fn
        # Optional HA-action dispatcher: (instance_id, entity_id, service, data)
        # -> {"ok": bool, ...}. Wired to HaRegistry.call_service in main.py. None
        # → HA actions are skipped (no HA configured).
        self._ha_action_fn = ha_action_fn
        # One-way notifications: (instance_id, service, title, message) -> {ok}.
        # Separate from ha_action_fn because notify.* is a service call with no
        # entity. A question with buttons goes through ``asker`` instead.
        self._ha_notify_fn = ha_notify_fn
        self._now = now_fn or datetime.now
        self._tick_s = tick_s
        self._on_audit = on_audit
        # Optional ConnectivityMonitor — driven once per tick to detect outages
        # (staleness) alongside its SampleBus-driven recovery.
        self._connectivity = connectivity
        # gw_id -> latest cached poll points (no Modbus call). Feeds the sensor
        # snapshot that entry/exit condition trees evaluate against. None → the
        # engine runs condition-free (legacy SCH1 behaviour, all sensors None).
        self._points_fn = points_fn
        self._entries: list[dict] = []
        #: The Scheduler trigger notifications: set by main.py (notify_triggers).
        self.on_outcome: Callable[[str, str, str, str], Awaitable[Any]] | None = None
        self._outcome_tasks: set[asyncio.Task] = set()
        self._task: asyncio.Task | None = None
        # serialise tick() so reload()'s immediate eval can't race the periodic
        # loop tick (both would dispatch before ownership is recorded — observed
        # as a double command on hardware during live LT-1 testing).
        self._tick_lock = asyncio.Lock()
        # Ownership is keyed per *physical gateway* so a fan-out target
        # (service/site) tracks each member independently and a changing member
        # set can't shift ownership between gateways. Key = (ttype, tid, gw_id).
        #   tkey -> {entry_id, signature, action, display, release, mode}
        self._owned: dict[tuple, dict] = {}
        self._mode_back: dict[str, dict] = {}  # see MODE_BACK_KEY
        self._mode_back_loaded = False
        # targets we're currently deferring on (so we audit the defer once, not
        # every tick while a manual command stays active)
        self._deferred: set[tuple] = set()
        # (tkey, loser_id, winner_id) already audited as skipped, and the last
        # battery-lane winner per target — so losing the gateway is logged once
        # per contest rather than every tick.
        self._skipped: set[tuple] = set()
        self._last_win: dict[tuple, str] = {}
        # tkey -> entry_id whose CURRENT window we've already completed (its
        # sustained dispatch ended in-window via the watchdog or an external
        # release). Suppresses re-firing until the window is re-entered.
        self._expired: dict[tuple, str] = {}
        # targets whose entry-conditions gate is currently failing (so we audit
        # the gate once, not every tick while the window stays open and gated).
        self._gated: set[tuple] = set()
        # per-tick gw_id -> sensor snapshot, rebuilt each _tick_locked so one
        # gateway's points are read at most once per tick and every tree sees a
        # consistent view.
        self._snap_cache: dict[str, dict] = {}
        # Condition-dwell timers: tkey -> (entry_id, first_eligible_at). An entry
        # with entry_hold_s > 0 only fires once it's been eligible (window active
        # + entry conditions passing) continuously for that long. Reset when the
        # gate fails or the window exits. In-memory: on restart the timer restarts
        # (the safe direction — never fires early). _dwelling audits the wait once.
        self._dwell_since: dict[tuple, tuple[str, datetime]] = {}
        self._dwelling: set[tuple] = set()
        # One-shot HA actions are edge-triggered: tkey -> entry_id we've already
        # run actions for this activation. Cleared on window exit so re-entry
        # re-fires. Prevents re-running on a battery re-dispatch (sig change).
        self._ha_fired: dict[tuple, str] = {}
        # tkey -> the entry that fired, kept so its exit-tagged HA actions can run
        # when the activation ends (window/trigger inactive, exit condition, etc.).
        self._exit_entry: dict[tuple, dict] = {}
        # Failed sustained dispatches waiting for a retry, per target:
        # {entry_id, attempts, next_at, first_at, last_reason, win}.
        self._retry: dict[tuple, dict] = {}
        # Debug monitor: what each enabled entry did on each tick, in memory
        # only (lost on restart). The Activity Log records decisions; this
        # records every evaluation, so "why didn't it fire?" can be watched.
        self._monitor: deque[dict] = deque(maxlen=MONITOR_MAX)
        self._monitor_seq = 0
        # tkey -> id of the entry that won the target on this tick (or None).
        self._tick_win: dict[tuple, str | None] = {}
        # Run now: tkey -> the same record as _owned plus the entry, for a
        # sustained command fired by execute(). Followed like a scheduled run
        # (exit conditions, supervision, the Monitor) until it ends, outside
        # any window; handed to _owned if the entry's own window opens.
        self._manual: dict[tuple, dict] = {}
        # Modbus client pauses (#554): gw_id -> its service id. A battery entry that
        # comes due on a paused gateway is audited missed once and its occurrence
        # blocked, so the pause ending doesn't fire the rest of the window:
        # tkey -> {(entry_id, occurrence)}. In memory: after a restart a still-paused
        # gateway is blocked again (and audited again) on the first tick.
        self._paused: dict[str, str | None] = {}
        self._pause_blocked: dict[tuple, set[tuple[str, str | None]]] = {}

    # ---- lifecycle ----

    def set_paused(self, gw_id: str, paused: bool, service_id: str | None = None) -> None:
        """A gateway's Modbus client is paused (or isn't any more)."""
        if paused:
            self._paused[gw_id] = service_id
        else:
            self._paused.pop(gw_id, None)

    def _paused_for(self, target_type: str, target_id: str | None) -> list[str]:
        """The paused gateways a target would reach, as the resolver's fan-out."""
        if target_type == "gateway":
            gw_id = target_id or "default"
            return [gw_id] if gw_id in self._paused else []
        if target_type == "site":
            return list(self._paused)
        if target_type == "service" and target_id:
            return [g for g, svc in self._paused.items() if svc == target_id]
        return []

    async def _skip_paused(self, tkey: tuple, battery: list[dict], now: datetime) -> None:
        """A paused gateway: each battery entry that comes due is missed, once."""
        self._owned.pop(tkey, None)  # the pause released the command
        blocked = self._pause_blocked.setdefault(tkey, set())
        for e in battery:
            if not entry_active(e, now):
                continue
            occ = (e["id"], occurrence_start(e, now))
            if occ in blocked:
                continue
            blocked.add(occ)
            await self._audit(e["id"], e.get("action"), tkey, "missed",
                              "Modbus client paused — not run this window")

    def _not_blocked(self, tkey: tuple, active: list[dict], now: datetime) -> list[dict]:
        """``active`` without the occurrences missed during a pause; drops ended ones."""
        blocked = self._pause_blocked.get(tkey)
        if not blocked:
            return active
        current = {(e["id"], occurrence_start(e, now)) for e in active}
        blocked &= current
        if not blocked:
            self._pause_blocked.pop(tkey, None)
            return active
        return [e for e in active if (e["id"], occurrence_start(e, now)) not in blocked]

    async def load(self) -> None:
        """(Re)load enabled entries from the store, store-sorted."""
        from franklinwh_bridge.store.db import get_schedules

        rows = await get_schedules(self._db)
        self._entries = [r for r in rows if r.get("enabled")]
        if not self._ask_runs:
            self._ask_runs = await _load_ask_runs(self._db)
        if not self._mode_back_loaded:
            self._mode_back = await _load_mode_back(self._db)
            self._mode_back_loaded = True
        # A disabled (or deleted) entry loses its done mark, so enabling it again
        # starts afresh instead of waiting out a window it was stopped in.
        ids = {e["id"] for e in self._entries}
        for tkey, entry_id in list(self._expired.items()):
            if entry_id not in ids:
                await self._clear_done(tkey)

    async def reload(self) -> None:
        """Reload + evaluate immediately (call after a CRUD change)."""
        await self.load()
        await self.tick()

    async def catchup(
        self, gateway_id: str, since_ts: float, now: datetime | None = None
    ) -> dict:
        """After an outage on ``gateway_id`` spanning ``since_ts``..now, resolve the
        fires that were swallowed per each entry's ``missed_policy``.

        - A window still open now is left for the normal tick to resume (not
          "missed") — this is the default ``late_fire_remaining`` behaviour.
        - A window that fully passed during the outage is recorded as ``missed``.
        - ``late_fire_always``: additionally **re-dispatch** the entry now for its
          duration (``catchup_duration_s`` if set, else ``duration_s``), gated by
          ``entry_conditions`` — audited ``late_fired``. The dispatch carries a
          command watchdog so the handler auto-releases (it takes no engine
          ownership; the stateless tick won't manage or release it).

        Returns ``{"missed": [...], "late_fired": [...]}`` (entry ids) for linking
        to the OutageEvent. Serialised against the tick.

        Still a follow-up: startup catch-up (needs a persisted last-ok timestamp
        across restarts — this runs on live recovery only).
        """
        now_dt = now or self._now()
        since_dt = datetime.fromtimestamp(since_ts)
        missed_ids: list[str] = []
        late_fired: list[str] = []
        async with self._tick_lock:
            self._snap_cache = {}  # fresh reads for any late-fire gate check
            for entry in self._entries:
                pairs = self._resolver(entry.get("target_type", "gateway"), entry.get("target_id"))
                handlers = {gw: h for gw, h in pairs}
                if gateway_id not in handlers:
                    continue
                if entry_active(entry, now_dt):
                    continue  # still-open window → the normal tick resumes it
                missed_at = _missed_fire_time(entry, since_dt, now_dt)
                if missed_at is None:
                    continue
                missed_ids.append(entry["id"])
                policy = entry.get("missed_policy") or "late_fire_remaining"
                ttype = entry.get("target_type", "gateway")
                target = f"{ttype}:{entry.get('target_id') or ''}:{gateway_id}"

                if policy != "late_fire_always":
                    await self._audit(
                        entry["id"], entry.get("action"), target, "missed",
                        f"fire at {missed_at.isoformat()} missed during outage (policy={policy})",
                    )
                    continue

                # late_fire_always → re-dispatch now, gated by entry_conditions.
                entry_tree = entry.get("entry_conditions")
                if entry_tree is not None:
                    ok, trace = eval_conditions(entry_tree, self._snapshot(gateway_id, now_dt))
                    if not ok:
                        await self._audit(
                            entry["id"], entry.get("action"), target, "missed",
                            _condition_reason(
                                f"missed at {missed_at.isoformat()} — late_fire_always gated", trace
                            ),
                        )
                        continue
                params = dict(entry.get("params") or {})
                dur = entry.get("catchup_duration_s") or entry.get("duration_s")
                if dur:
                    params.setdefault("duration_s", dur)
                cmds = action_to_commands(entry.get("action"), params)
                if cmds:
                    await self._send(handlers[gateway_id], cmds,
                                     requester=f"schedule:{entry['id']}")
                    late_fired.append(entry["id"])
                    await self._audit(
                        entry["id"], entry.get("action"), target, "late_fired",
                        f"late-fired (missed at {missed_at.isoformat()}, policy late_fire_always)",
                    )
        if missed_ids:
            logger.info(
                "Catch-up: gateway %s — %d missed, %d late-fired after recovery",
                gateway_id, len(missed_ids), len(late_fired),
            )
        return {"missed": missed_ids, "late_fired": late_fired}

    async def execute(
        self, schedule_id: str, *, force: bool = False, now: datetime | None = None
    ) -> dict:
        """Fire an entry's action immediately (manual "fire now"), regardless of
        its trigger/window. Respects ``entry_conditions`` unless ``force``.

        Dispatches with the entry's ``duration_s`` as the command watchdog so the
        handler auto-releases. A sustained command is then followed like a
        scheduled run (``_manual``): exit conditions end it, supervision checks
        it and the Monitor shows it, until it is released.
        Serialised against the tick so the snapshot can't race a reconcile.
        """
        from franklinwh_bridge.store.db import get_schedule

        if self._db is None:
            return {"status": "no_store", "schedule_id": schedule_id}
        entry = await get_schedule(self._db, schedule_id)
        if entry is None:
            return {"status": "not_found", "schedule_id": schedule_id}

        action = entry.get("action")
        params = dict(entry.get("params") or {})
        if entry.get("duration_s"):
            params.setdefault("duration_s", entry["duration_s"])
        ttype = entry.get("target_type", "gateway")
        tid = entry.get("target_id")

        async with self._tick_lock:
            self._snap_cache = {}  # fresh reads for this manual fire
            now_dt = now or self._now()
            pairs = self._resolver(ttype, tid)
            if not pairs:
                return {"status": "no_target", "schedule_id": schedule_id}

            dispatched: list[str] = []
            gated: list[str] = []
            entry_tree = entry.get("entry_conditions")
            for gw_id, handler in pairs:
                target = (ttype, tid, gw_id)
                if not force and entry_tree is not None:
                    ok, trace = eval_conditions(entry_tree, self._snapshot(gw_id, now_dt))
                    if not ok:
                        gated.append(gw_id)
                        await self._audit(
                            schedule_id, action, target, "gated",
                            _condition_reason("execute gated", trace),
                        )
                        continue
                cmds = action_to_commands(action, params)
                if not cmds:
                    return {"status": "unknown_action", "action": action}
                await self._send(handler, cmds, requester=f"schedule:{schedule_id}")
                res = getattr(handler, "last_dispatch", None)
                if action in _SUSTAINED and res is not None and not res.ok:
                    await self._audit(
                        schedule_id, action, target, "failed",
                        f"manual execute failed: {res.reason}",
                    )
                    continue
                why = setting_failure(action, handler)
                if why is not None:
                    await self._audit(schedule_id, action, target, "failed",
                                      f"manual execute failed: {why}")
                    continue
                dispatched.append(gw_id)
                await self._audit(
                    schedule_id, action, target, "executed",
                    f"manual execute{' (forced)' if force else ''} — "
                    f"{_action_summary(action, params)}",
                )
                if action in _SUSTAINED:
                    await self._start_manual(target, handler, entry, params, res, now_dt)

        status = "fired" if dispatched else ("gated" if gated else "noop")
        return {"status": status, "dispatched": dispatched, "gated": gated}

    async def stop_entry(self, schedule_id: str, now: datetime | None = None) -> dict:
        """Gracefully stop an entry's CURRENT run: release any dispatch it owns
        (honouring its release policy) and mark its current window completed so
        it won't re-fire until the next scheduled window. The entry stays
        ENABLED — this stops *this occurrence*, not the automation. (To stop
        permanently, disable the entry.) Returns
        ``{status, released: [gw_ids]}``."""
        async with self._tick_lock:
            now_dt = now or self._now()
            entry = next((e for e in self._entries if e.get("id") == schedule_id), None)
            released: list[str] = []
            # Release every target this entry currently owns.
            for tkey, own in list(self._owned.items()):
                if own.get("entry_id") != schedule_id:
                    continue
                ttype, tid, gw_id = tkey
                handler = next(
                    (h for g, h in self._resolver(ttype, tid) if g == gw_id), None
                )
                note = ""
                if handler is not None:
                    if own.get("is_v2"):
                        note = await self._apply_release(
                            handler,
                            own.get("release_policy") or "release",
                            own,
                            gw_id,
                            now_dt,
                        )
                    else:
                        await self._send(handler, [("battery_command", "Release")],
                                         requester=f"schedule:{schedule_id}")
                    released.append(gw_id)
                self._owned.pop(tkey, None)
                await self._mark_done(tkey, schedule_id, now_dt)  # not until next window
                await self._fire_exit_ha_actions(tkey, now_dt)
                await self._audit(
                    schedule_id, own.get("action"), tkey, "stopped",
                    "stopped by user — released; won't re-fire until the next window"
                    + (f"; {note}" if note else ""),
                )
            # A Run now of this entry ends the same way.
            for tkey, man in list(self._manual.items()):
                if man["entry_id"] != schedule_id:
                    continue
                handler = next(
                    (h for g, h in self._resolver(tkey[0], tkey[1]) if g == tkey[2]), None
                )
                self._manual.pop(tkey, None)
                if handler is None:
                    continue
                note = await self._release_manual(handler, man, tkey[2], now_dt)
                released.append(tkey[2])
                await self._audit(
                    schedule_id, man["action"], tkey, "stopped",
                    "stopped by user — Run now released" + (f"; {note}" if note else ""),
                )
            # Block the current window on any not-yet-owned target too, so a
            # between-ticks fire can't slip through right after Stop.
            if entry is not None:
                ttype = entry.get("target_type", "gateway")
                tid = entry.get("target_id")
                for gw_id, _h in self._resolver(ttype, tid):
                    if (ttype, tid, gw_id) not in self._expired:
                        await self._mark_done((ttype, tid, gw_id), schedule_id, now_dt)
            if released:
                return {"status": "stopped", "released": released}
            return {"status": "not_active" if entry is not None else "not_found", "released": []}

    async def note_release(self, gw_id: str, owner: str | None, by: str, result: str) -> None:
        """Record a Release sent outside the scheduler (the top bar's Release
        button, the API) in the Activity Log of the entry whose command it ended.
        ``owner`` is who sent that command; only ``schedule:<entry id>`` counts."""
        if not owner or not owner.startswith("schedule:"):
            return
        schedule_id = owner.split(":", 1)[1]
        entry = next((e for e in self._entries if e.get("id") == schedule_id), None)
        name = by.split(":", 1)[1] if by.startswith("user:") else by
        for tkey in [k for k, m in self._manual.items()
                     if k[2] == gw_id and m["entry_id"] == schedule_id]:
            self._manual.pop(tkey, None)  # this row is how it ended
        await self._audit(
            schedule_id, entry.get("action", "") if entry else "", ("gateway", gw_id, gw_id),
            "released", f"released by {name} — {result}",
        )

    async def start(self) -> None:
        await self.load()
        await self._restore_done(self._now())
        self._task = asyncio.create_task(self._loop())
        # A tick that dispatches waits on the Modbus lock and the read-back, so
        # it is given at least a minute (4 × 15 s) before it counts as stalled.
        workers.register("scheduler", "Schedules", max(self._tick_s, 15), task=self._task)
        logger.info("Schedule engine started (%d active entries)", len(self._entries))

    async def stop(self) -> None:
        workers.unregister("scheduler")
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None

    async def _loop(self) -> None:
        try:
            while True:
                workers.beat("scheduler")
                try:
                    await self.tick()
                except Exception as exc:  # never let one bad tick kill the loop
                    logger.warning("Schedule tick failed: %s", exc)
                await asyncio.sleep(self._tick_s)
        except asyncio.CancelledError:
            pass

    # ---- evaluation ----

    def _targets(self) -> dict[tuple[str, str | None], list[dict]]:
        """Group active entries by (target_type, target_id)."""
        groups: dict[tuple[str, str | None], list[dict]] = {}
        for e in self._entries:
            key = (e.get("target_type", "gateway"), e.get("target_id"))
            groups.setdefault(key, []).append(e)
        return groups

    async def tick(self, now: datetime | None = None) -> None:
        """Evaluate every target once and reconcile dispatch to the winner."""
        async with self._tick_lock:
            await self._tick_locked(now or self._now())

    async def _tick_locked(self, now: datetime) -> None:
        # Fresh per-tick snapshot cache: each gateway's points are read at most
        # once per tick and shared by every condition-tree evaluation.
        self._snap_cache = {}
        self._tick_win = {}
        watched: list[tuple[tuple, list[dict]]] = []
        # Drive the connectivity monitor's staleness check (never let it break a
        # tick — recovery/catch-up is best-effort relative to dispatch).
        if self._connectivity is not None:
            try:
                await self._connectivity.tick()
            except Exception as exc:
                logger.debug("Connectivity tick failed: %s", exc)
        # Keep ownership for targets that still have entries; targets dropped
        # entirely (entry deleted) are reconciled to "no desired" below.
        seen: set[tuple] = set()
        for (ttype, tid), entries in self._targets().items():
            # Two lanes. Only a battery command is exclusive — one gateway can
            # run one setpoint at a time — so only those entries contend for the
            # target. HA-actions-only entries command other devices entirely
            # (a solar inverter that may not even be wired through this
            # gateway), so they reconcile under their own key and never block a
            # battery entry. Before this split, an "always evaluate" HA-only
            # entry held the target permanently and starved every schedule on
            # that gateway while dispatching nothing itself.
            battery = [e for e in entries if e.get("action") != "none"]
            ha_only = [e for e in entries if e.get("action") == "none"]
            for gw_id in self._paused_for(ttype, tid):
                tkey = (ttype, tid, gw_id)
                seen.add(tkey)
                await self._skip_paused(tkey, battery, now)
            for gw_id, h in self._resolver(ttype, tid):
                tkey = (ttype, tid, gw_id)
                seen.add(tkey)
                win = await self._battery_winner(battery, tkey, now)
                self._tick_win[tkey] = win["id"] if win else None
                watched.append((tkey, battery))
                man = self._manual.get(tkey)
                if man is not None and win is not None and win["id"] == man["entry_id"]:
                    # The entry's own window opened during its Run now: the
                    # window takes the run over (and ends it at window exit).
                    self._manual.pop(tkey)
                    self._owned[tkey] = {
                        k: v for k, v in man.items() if k != "entry"} | {"mode": "window"}
                await self._reconcile(tkey, h, win, now)
                for e in ha_only:
                    # Same gw_id in slot 2 so the audit target still resolves to
                    # the gateway's name; the entry id only isolates the state.
                    hkey = (ttype, f"{tid}#{e['id']}", gw_id)
                    seen.add(hkey)
                    active = entry_active(e, now)
                    self._tick_win[hkey] = e["id"] if active else None
                    watched.append((hkey, [e]))
                    await self._reconcile(hkey, h, e if active else None, now)

        # A target/gateway we used to own but whose entries are now gone (or that
        # left a fan-out group) → release it. Re-resolve the handler by gw_id.
        for tkey in list(self._owned):
            if tkey in seen:
                continue
            ttype, tid, gw_id = tkey
            handler = next((h for g, h in self._resolver(ttype, tid) if g == gw_id), None)
            if handler is not None:
                await self._reconcile(tkey, handler, None, now)
            else:
                # gateway is gone — drop our records (nothing to release)
                self._owned.pop(tkey, None)
                self._deferred.discard(tkey)
                await self._clear_done(tkey)
                self._gated.discard(tkey)
                self._ha_fired.pop(tkey, None)
                self._exit_entry.pop(tkey, None)
                self._last_win.pop(tkey, None)
                self._skipped = {m for m in self._skipped if m[0] != tkey}

        await self._tick_manual(now)
        await self._put_modes_back(now)
        self._record_monitor(watched, now)

    # ---- Run now ----

    async def _start_manual(
        self, tkey: tuple, handler: Any, entry: dict, params: dict, res: Any, now: datetime,
    ) -> None:
        """Follow a Run now's sustained command until it ends."""
        own = self._own_record(entry, entry["action"], params, handler, res, tkey, now)
        prev = self._owned.get(tkey)
        if prev is not None and prev["entry_id"] == entry["id"]:
            self._owned[tkey] = own  # its window is open: the window keeps it
            return
        if prev is not None:
            # Run now replaced another entry's scheduled command.
            self._owned.pop(tkey, None)
            await self._audit(
                prev["entry_id"], prev["action"], tkey, "expired",
                f"replaced by Run now of {entry.get('name') or entry['id']}",
            )
        old = self._manual.get(tkey)
        if old is not None and old["entry_id"] != entry["id"]:
            await self._audit(
                old["entry_id"], old["action"], tkey, "expired",
                f"Run now replaced by Run now of {entry.get('name') or entry['id']}",
            )
        self._manual[tkey] = {**own, "mode": "run_now", "entry": entry}

    async def _release_manual(self, handler: Any, man: dict, gw_id: str, now: datetime) -> str:
        policy = (man.get("release_policy") or "release") if man.get("is_v2") else "release"
        return await self._apply_release(handler, policy, man, gw_id, now)

    async def _tick_manual(self, now: datetime) -> None:
        """One tick for each Run now: has it ended, should it end, is it working?"""
        for tkey, man in list(self._manual.items()):
            ttype, tid, gw_id = tkey
            handler = next((h for g, h in self._resolver(ttype, tid) if g == gw_id), None)
            if handler is None:
                self._manual.pop(tkey, None)
                continue
            e, eid = man["entry"], man["entry_id"]
            mine = f"schedule:{eid}"
            sender = getattr(handler, "active_requester", mine)
            if not handler.state.active or sender != mine:
                self._manual.pop(tkey, None)
                if handler.state.active:
                    result, detail = "expired", (
                        f"Run now ended — replaced by another command ({handler.state.action})")
                elif man.get("duration_s") and (
                        now.timestamp() - man["since"] >= int(man["duration_s"]) - self._tick_s):
                    result, detail = "duration_elapsed", (
                        f"Run now ended — its {int(man['duration_s'])}s time limit")
                else:
                    result, detail = "expired", (
                        "Run now ended — the command was released (time limit or a release)")
                await self._audit(eid, man["action"], tkey, result, detail)
                continue
            exit_tree = e.get("exit_conditions")
            if exit_tree is not None:
                met, trace = eval_conditions(exit_tree, self._snapshot(gw_id, now))
                if met:
                    self._manual.pop(tkey, None)
                    note = await self._release_manual(handler, man, gw_id, now)
                    await self._audit(
                        eid, man["action"], tkey, "exit_condition_met",
                        "Run now: " + _condition_reason("exit conditions met", trace)
                        + (f"; {note}" if note else ""),
                    )
                    continue
            await self._supervise(tkey, handler, e, man, now)
            rec = self._retry.get(tkey)
            if rec is not None and rec["entry_id"] == eid:
                # A re-send failed (audited by _dispatch_failed): no retries
                # outside a window, so the Run now ends here.
                self._retry.pop(tkey, None)
                self._manual.pop(tkey, None)

    # ---- debug monitor ----

    def _record_monitor(self, watched: list[tuple[tuple, list[dict]]], now: datetime) -> None:
        """Add one monitor line per watched (target, entry) for this tick."""
        for tkey, entries in watched:
            for e in entries:
                try:
                    state, detail, conds = self._monitor_state(tkey, e, now)
                except Exception as exc:  # the monitor must never break a tick
                    state, detail, conds = "error", f"monitor: {exc}", []
                self._monitor_seq += 1
                self._monitor.append({
                    "seq": self._monitor_seq,
                    "ts": now.timestamp(),
                    "entry_id": e["id"],
                    "name": e.get("name") or e["id"],
                    "target": self._target_label(tkey),
                    "state": state,
                    "detail": detail,
                    "conditions": conds,
                })

    def _monitor_state(self, tkey: tuple, e: dict, now: datetime) -> tuple[str, str, list[dict]]:
        """Where an entry stands on a target after this tick's reconcile."""
        man = self._manual.get(tkey)
        if man is not None and man["entry_id"] == e["id"]:
            return self._running_state(
                e, f"Run now — running {man.get('display') or man.get('action')}",
                self._snapshot(tkey[2], now))
        if not entry_active(e, now):
            return "idle", "not active now (outside its window or not due)", []
        win_id = self._tick_win.get(tkey)
        if win_id != e["id"]:
            other = next((x for x in self._entries if x["id"] == win_id), None)
            held = (other.get("name") or win_id) if other else win_id
            # Say first whether it could have run at all: an entry whose own
            # gate fails is blocked, whoever holds the gateway.
            tree = e.get("entry_conditions")
            if tree is not None:
                ok, trace = eval_conditions(tree, self._snapshot(tkey[2], now))
                if not ok:
                    return "blocked", _condition_reason(
                        "entry conditions fail", trace
                    ) + f"; gateway held by '{held}'", _monitor_conds("entry", trace)
            return "skipped", f"gateway held by '{held}'", []
        snap = self._snapshot(tkey[2], now)
        own = self._owned.get(tkey)
        if own and own.get("entry_id") == e["id"]:
            return self._running_state(e, (
                "active (HA actions only)" if e.get("action") == "none"
                else f"running {own.get('display') or own.get('action')}"
            ), snap)
        if self._expired.get(tkey) == e["id"]:
            return "done", "finished for this window; fires again next window", []
        if tkey in self._deferred:
            return "deferred", "gateway under manual control", []
        retry = self._retry.get(tkey)
        if retry is not None and retry.get("entry_id") == e["id"]:
            nxt = retry["next_at"].strftime("%H:%M:%S")
            return "retrying", (
                f"{retry['attempts']} failed attempt(s), last: {retry['last_reason']}; "
                f"next try {nxt}"
            ), []
        tree = e.get("entry_conditions")
        conds: list[dict] = []
        if tree is not None:
            ok, trace = eval_conditions(tree, snap)
            conds = _monitor_conds("entry", trace)
            if not ok:
                return "blocked", _condition_reason("entry conditions fail", trace), conds
        dwell = self._dwell_since.get(tkey)
        hold_s = int(e.get("entry_hold_s") or 0)
        if dwell is not None and dwell[0] == e["id"] and hold_s > 0:
            left = max(0, hold_s - int((now - dwell[1]).total_seconds()))
            return "holding", f"conditions met — {left}s left of {hold_s}s hold", conds
        return "ready", "conditions met — fires on the next tick", conds

    @property
    def run_now_ids(self) -> set[str]:
        """Entries with a Run now still running."""
        return {m["entry_id"] for m in self._manual.values()}

    @staticmethod
    def _running_state(e: dict, detail: str, snap: dict) -> tuple[str, str, list[dict]]:
        exit_tree = e.get("exit_conditions")
        if exit_tree is None:
            return "running", detail, []
        met, trace = eval_conditions(exit_tree, snap)
        fails = "; ".join(_leaf_str(t) for t in trace if not t.get("result"))
        return "running", detail + (
            " — exit conditions met" if met else f" — exit not met: {fails}"
        ), _monitor_conds("exit", trace)

    @property
    def tick_s(self) -> int:
        """Seconds between scheduler ticks."""
        return self._tick_s

    def monitor(self, entry_id: str | None = None, since: int = 0) -> list[dict]:
        """Monitor lines newer than ``since`` (a seq), oldest first."""
        return [
            m for m in self._monitor
            if m["seq"] > since and (entry_id is None or m["entry_id"] == entry_id)
        ]

    async def _battery_winner(
        self, entries: list[dict], tkey: tuple, now: datetime
    ) -> dict | None:
        """Which battery entry owns this gateway right now.

        A gateway runs one setpoint at a time, so exactly one entry may hold it.
        Order of preference:

        1. **The incumbent** — an entry we already own keeps the gateway even if
           its gate blips false, so a running dispatch is never dropped and
           re-acquired mid-window.
        2. **The first ranked entry whose entry-conditions pass.** Ranking is
           priority, then oldest-first. Skipping a gated entry is the fix for
           the starvation bug: previously the first *active* entry took the
           gateway and then did nothing when its own conditions failed, while
           every entry behind it went unevaluated and unlogged.
        3. **The first active entry**, when none pass — so a single gated entry
           still audits its own gate exactly as before.
        """
        active = self._not_blocked(tkey, [e for e in entries if entry_active(e, now)], now)
        if not active:
            self._last_win.pop(tkey, None)
            return None

        own = self._owned.get(tkey)
        if own is not None:
            incumbent = next((e for e in active if e["id"] == own.get("entry_id")), None)
            if incumbent is not None:
                await self._note_skips(active, incumbent, tkey)
                return incumbent

        snap = None
        for e in active:
            tree = e.get("entry_conditions")
            if tree is None:
                await self._note_skips(active, e, tkey)
                return e
            if snap is None:
                snap = self._snapshot(tkey[2], now)
            ok, _trace = eval_conditions(tree, snap)
            if ok:
                await self._note_skips(active, e, tkey)
                return e

        # Nobody's gate passes — hand back the top-ranked entry so it audits its
        # own gate failure (unchanged single-entry behaviour).
        await self._note_skips(active, active[0], tkey)
        return active[0]

    async def _note_skips(self, active: list[dict], win: dict, tkey: tuple) -> None:
        """Audit the entries that lost this gateway, once per contest.

        Losing was previously invisible: a non-winning entry is never evaluated,
        so it wrote nothing to the activity log and simply appeared not to run.
        """
        if len(active) < 2:
            return
        if self._last_win.get(tkey) != win["id"]:
            # New winner → this is a fresh contest; let the losers re-audit.
            self._last_win[tkey] = win["id"]
            self._skipped = {m for m in self._skipped if m[0] != tkey}
        for e in active:
            if e["id"] == win["id"]:
                continue
            mark = (tkey, e["id"], win["id"])
            if mark in self._skipped:
                continue
            self._skipped.add(mark)
            await self._audit(
                e["id"],
                e.get("action", "none"),
                tkey,
                "skipped",
                f"gateway held by '{win.get('name', win['id'])}' this tick",
            )

    async def _reconcile(self, tkey: tuple, handler: Any, win: dict | None, now: datetime) -> None:
        own = self._owned.get(tkey)

        # ── no winning entry: release/hold if we hold a sustained dispatch ──
        if win is None:
            rec = self._retry.pop(tkey, None)
            if rec is not None:
                # The window closed without a single successful send.
                w = rec["win"]
                msg = (f"window ended without a successful dispatch "
                       f"({rec['attempts']} attempt(s); last: {rec['last_reason']})")
                await self._audit(w["id"], w["action"], tkey, "failed", msg)
                await self._alert("SCHEDULE_FAILED", w, tkey, msg)
                if not rec.get("refused"):  # a refusal was notified when it happened
                    await self._notify_owner(
                        w, tkey, f"FAILED: {w.get('name') or w['id']} — {msg}", now)
            await self._clear_done(tkey)  # window over — next entry may re-fire
            self._gated.discard(tkey)  # gate resets; re-entry re-audits if gated
            self._dwell_since.pop(tkey, None)  # dwell timer resets on window exit
            self._dwelling.discard(tkey)
            self._ha_fired.pop(tkey, None)  # re-entry re-fires one-shot HA actions
            self._drop_ask(tkey)  # a question still open is discarded with its run
            await self._fire_exit_ha_actions(tkey, now)  # exit-tagged HA actions on window close
            if own and own["action"] in _SUSTAINED:
                if own["release"] == "hold" and own.get("mode") != "hold":
                    await self._dispatch(handler, "force_standby", {}, label="hold",
                                         requester=own.get("entry_id"))
                    self._owned[tkey] = {
                        **own,
                        "action": "force_standby",
                        "display": "Force Standby",
                        "mode": "hold",
                    }
                    await self._audit(
                        own.get("entry_id"),
                        "hold",
                        tkey,
                        "ok",
                        "window exit — holding native suppressed",
                    )
                elif own["release"] != "hold":
                    # v2 entries honour release_policy on window/duration exit too
                    # (so a duration-elapsed dispatch restores the prior mode);
                    # legacy entries keep the plain hand-back.
                    policy = own.get("release_policy", "release")
                    if own.get("is_v2") and policy != "release":
                        note = await self._apply_release(handler, policy, own, tkey[2], now)
                        detail = f"window exit — released ({policy})" + (
                            f"; {note}" if note else ""
                        )
                    else:
                        await self._send(handler, [("battery_command", "Release")],
                                         requester=_by(own))
                        detail = "window exit — released to native"
                    self._owned.pop(tkey, None)
                    await self._audit(own.get("entry_id"), "release", tkey, "ok", detail)
            else:
                self._owned.pop(tkey, None)
            return

        action = win["action"]
        params = win.get("params", {})
        sig = action_signature(action, params)
        display = _DISPLAY.get(action)

        # ── exit criteria met? intentional in-window termination ──
        # While we actively own a sustained dispatch, a satisfied exit tree
        # (e.g. "battery.soc_pct <= 20") ends the window early and hands back to
        # native. Mark the window completed so it doesn't immediately re-fire —
        # same bound the watchdog-expiry path uses.
        if (
            own
            and own["action"] in _SUSTAINED
            and own.get("mode") != "hold"
            and handler.state.active
        ):
            exit_tree = win.get("exit_conditions")
            if exit_tree is not None:
                met, trace = eval_conditions(exit_tree, self._snapshot(tkey[2], now))
                if met:
                    note = await self._release_with_policy(handler, win, own, tkey[2], now)
                    self._owned.pop(tkey, None)
                    await self._mark_done(tkey, win["id"], now)
                    reason = _condition_reason("exit conditions met", trace)
                    await self._audit(
                        win["id"],
                        own["action"],
                        tkey,
                        "exit_condition_met",
                        reason + (f"; {note}" if note else ""),
                    )
                    await self._fire_exit_ha_actions(tkey, now)
                    return

        # ── Always entry: its entry conditions are its window (#165) ──
        # An Always window never closes, so the gate plays that part: when it turns
        # false the run ends (a force is released) and any done mark from an exit,
        # Stop or time limit is cleared, so the entry fires again on the next true.
        gate = win.get("entry_conditions")
        if win.get("trigger_kind") == "always" and gate is not None:
            ok, trace = eval_conditions(gate, self._snapshot(tkey[2], now))
            if not ok:
                if own and own.get("entry_id") == win["id"]:
                    await self._end_always_run(tkey, handler, win, own, trace, now)
                    own = None
                if self._expired.get(tkey) == win["id"]:
                    await self._clear_done(tkey)
                self._ha_fired.pop(tkey, None)  # the next true edge re-fires HA actions
                self._drop_ask(tkey)  # and asks again

        # ── supervise our active dispatch: setpoint still there, battery moving? ──
        if (
            own
            and own["action"] in _SUSTAINED
            and own.get("mode") != "hold"
            and handler.state.active
            and own.get("entry_id") == win["id"]
            and await self._supervise(tkey, handler, win, own, now)
        ):
            return

        # ── our sustained dispatch ended in-window (watchdog or external
        #    release)? Mark the window completed and don't re-fire until it's
        #    re-entered. The window — not a per-command watchdog — is the
        #    schedule's bound; without this the engine would re-charge ~1 tick
        #    after a safety release. (hold-mode standby is still active, so it
        #    doesn't trip this.)
        if (
            own
            and own["action"] in _SUSTAINED
            and own.get("mode") != "hold"
            and not handler.state.active
        ):
            await self._mark_done(tkey, win["id"], now)
            self._owned.pop(tkey, None)
            await self._audit(
                win["id"],
                own["action"],
                tkey,
                "expired",
                "dispatch ended in-window (watchdog/release) — not re-firing until next window",
            )
            await self._fire_exit_ha_actions(tkey, now)
            return

        # Already completed this entry's current window — hold off.
        if self._expired.get(tkey) == win["id"]:
            return

        # ── foreign (manual) control present? ──
        we_own_current = bool(
            own and handler.state.active and handler.state.action == own.get("display")
        )
        foreign = handler.state.active and not we_own_current
        if foreign and action in _SUSTAINED:
            policy = win.get("conflict", "defer")
            if policy in ("defer", "wait"):
                # leave the manual command alone; drop any stale ownership
                if own:
                    self._owned.pop(tkey, None)
                if tkey not in self._deferred:  # audit the defer once, not per tick
                    self._deferred.add(tkey)
                    await self._audit(
                        win["id"],
                        action,
                        tkey,
                        "deferred",
                        f"target under manual control ({handler.state.action})",
                    )
                return
            # override → fall through and take control (logs a supersede via handler)
        self._deferred.discard(tkey)  # no longer deferring this target

        # ── idempotent: already applying this exact desired state? ──
        if (
            own
            and own["signature"] == sig
            and (action not in _SUSTAINED or handler.state.action == display)
        ):
            return

        # ── a failed dispatch is waiting for its next attempt ──
        retry = self._retry.get(tkey)
        if retry is not None and retry["entry_id"] != win["id"]:
            self._retry.pop(tkey, None)  # a different entry won the target
            retry = None
        if retry is not None and now < retry["next_at"]:
            return

        # ── entry gate: conditions must hold at fire-time ──
        # Checked only here, on the verge of a (new/changed) dispatch — not while
        # already owning idempotently (that returned above). A failing gate skips
        # the fire and audits once; when it later passes, dispatch proceeds.
        entry_tree = win.get("entry_conditions")
        if entry_tree is not None:
            ok, trace = eval_conditions(entry_tree, self._snapshot(tkey[2], now))
            if not ok:
                self._dwell_since.pop(tkey, None)  # gate failed → reset dwell timer
                self._dwelling.discard(tkey)
                if tkey not in self._gated:
                    self._gated.add(tkey)
                    await self._audit(
                        win["id"],
                        action,
                        tkey,
                        "gated",
                        _condition_reason("entry gated", trace),
                    )
                    unknown = _unknown_sensors(trace)
                    if unknown:
                        # A missed night shouldn't be silent (#25): once per window.
                        await self._notify_owner(
                            win, tkey,
                            f"SKIPPED: {win.get('name') or win['id']} — "
                            f"{', '.join(unknown[:4])} unknown (no reading from the "
                            "gateway), so the entry didn't start.", now)
                return
        self._gated.discard(tkey)  # gate passed — clear any prior gated mark

        # ── dwell: eligible (window active + gate passing) continuously for N? ──
        hold_s = int(win.get("entry_hold_s") or 0)
        if hold_s > 0 and retry is None:  # a retry already satisfied the dwell
            rec = self._dwell_since.get(tkey)
            if rec is None or rec[0] != win["id"]:
                rec = (win["id"], now)
                self._dwell_since[tkey] = rec
            if (now - rec[1]).total_seconds() < hold_s:
                if tkey not in self._dwelling:
                    self._dwelling.add(tkey)
                    await self._audit(
                        win["id"], action, tkey, "waiting",
                        f"conditions met — holding {hold_s}s before firing",
                    )
                return
            self._dwell_since.pop(tkey, None)  # dwell satisfied → fire
            self._dwelling.discard(tkey)

        # ── an actionable question (as DC #576): asked once per run; the run waits
        #    for the answer. A retry reuses the decision. Skip ends the run here, so
        #    neither its on-entry nor its exit HA actions run.
        ask = ask_row(win)
        if ask is not None:
            verdict = await self._ask_gate(win, ask, tkey, now)
            if verdict == "wait":
                return
            if verdict == "skip":
                self._ha_fired[tkey] = win["id"]
                await self._mark_done(tkey, win["id"], now)
                return

        await self._clear_done(tkey)  # fresh dispatch supersedes any old mark
        if action == "mode" and params.get("restore_mode"):
            await self._capture_mode(win, params, tkey, now)  # BEFORE the write
        await self._dispatch(
            handler, action, params, label=win.get("name", action), requester=win["id"]
        )
        res = getattr(handler, "last_dispatch", None)
        if action in _SUSTAINED and res is not None and not res.ok:
            await self._dispatch_failed(win, tkey, res.reason, now)
            return
        why = setting_failure(action, handler)
        if why is not None:
            await self._drop_mode_back(win, tkey)  # nothing was changed: nothing to put back
            await self._dispatch_failed(win, tkey, why, now)
            return
        recovered = self._retry.pop(tkey, None)
        # One-shot HA actions on this activation edge (after the battery action).
        if self._ha_fired.get(tkey) != win["id"]:
            self._ha_fired[tkey] = win["id"]
            await self._run_ha_actions(win, tkey, "fire", now)
            # Remember the entry so its exit-tagged actions run when it ends.
            if any(
                (a.get("when") in ("exit", "both")) for a in (win.get("ha_actions") or [])
            ):
                self._exit_entry[tkey] = win
        self._owned[tkey] = self._own_record(win, action, params, handler, res, tkey, now)
        detail = f"dispatched {win.get('name', action)} — {_action_summary(action, params)}"
        if recovered is not None:
            detail += f" — recovered after {recovered['attempts']} failed attempt(s)"
        await self._audit(win["id"], action, tkey, "ok", detail)
        if recovered is not None:
            await self._notify_owner(
                win, tkey,
                f"Recovered: {win.get('name') or win['id']} dispatched after "
                f"{recovered['attempts']} failed attempt(s)", now)

    # ── actionable question ─────────────────────────────────
    async def _ask_gate(self, win: dict, ask: dict, tkey: tuple, now: datetime) -> str:
        """"run", "skip" or "wait" for this run of ``win`` on ``tkey``: asks once,
        then waits for the answer in the background (never inside the tick)."""
        run = f"{tkey[2]}:{win['id']}@{occurrence_start(win, now) or 'always'}"
        if self._asker is not None and not getattr(self._asker, "ready", True):
            return "wait"  # notifications still starting (just after a restart)
        st = self._asks.get(tkey)
        if st is None or st["run"] != run:
            self._drop_ask(tkey)
            done = self._ask_runs.get(run)
            st = {"run": run, "decision": None, "answer": None, "task": None}
            if done is not None:  # decided before a restart: never ask twice
                st.update(decision=done["decision"], answer=done.get("answer"))
            else:
                st["task"] = asyncio.create_task(self._ask_run(win, ask, tkey, run, now))
            self._asks[tkey] = st
        return st["decision"] or "wait"

    async def _ask_run(self, win: dict, ask: dict, tkey: tuple, run: str,
                       now: datetime) -> None:
        """Send the question (or find the one sent before a restart), wait for the
        tap, decide. No reply, or nobody reachable, follows "if no reply"."""
        st = self._asks.get(tkey)
        wait_s = max(1, int(ask.get("timeout_min") or 5)) * 60
        choices = ask_choices(ask)
        question = self._render(ask.get("message") or "", tkey, now)
        title = self._render(ask.get("title") or "", tkey, now) or (win.get("name") or "")
        answer, why = None, ""
        try:
            req = self._asker.open_request(run) if self._asker is not None else None
            if req is None and self._asker is not None:
                req, why = await self._asker.ask_schedule(
                    title=title, question=f"{question} (reply within {wait_s // 60} min)",
                    choices=choices, ttl_s=wait_s, gateway=tkey[2],
                    send_to=ask.get("send_to") or {"type": "all"}, run=run)
            elif self._asker is None:
                why = "notifications are not running"
            if req is not None:
                await self._audit(win["id"], win["action"], tkey, "waiting",
                                  f"asked: {question} — waiting up to {wait_s // 60} min")
                ans = await self._asker.wait(req, wait_s)
                if not ans.timed_out:
                    verb = str(ans.verb)
                    i = int(verb[1:]) if verb[:1] == "C" and verb[1:].isdigit() else -1
                    c = choices[i] if 0 <= i < len(choices) else None
                    if c is not None:
                        answer = (ans.reply or c["label"]) if c.get("reply") else c["label"]
                        decision = c.get("then", "run")
                else:
                    why = "no reply"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a broken ask must not hang the run
            why = str(exc) or type(exc).__name__
        if answer is None:
            decision = "run" if (ask.get("if_no_reply") or "skip") == "continue" else "skip"
            then = "continuing" if decision == "run" else "skipped this run"
            detail = f"{why or 'no answer'} — {then}"
            if why == "no reply":
                self._tell_outcome("schedule_no_reply", win["id"], tkey,
                                   f"no reply within {wait_s // 60} min — "
                                   + ("continued" if decision == "run" else "skipped this run"))
        else:
            then = "continuing" if decision == "run" else "skipped this run"
            detail = f"answered {answer} — {then}"
        if st is not None and self._asks.get(tkey) is st:
            st.update(decision=decision, answer=answer, task=None)
        self._ask_runs[run] = {"decision": decision, "answer": answer, "at": time.time()}
        await self._save_ask_runs()
        await self._audit(win["id"], win["action"], tkey,
                          "ok" if decision == "run" else "skipped", detail)

    def _drop_ask(self, tkey: tuple) -> None:
        """Forget the question of a run that ended; an open one is cancelled (its
        phone notification simply expires)."""
        st = self._asks.pop(tkey, None)
        if st and st.get("task") is not None and not st["task"].done():
            st["task"].cancel()

    def _ask_answer(self, gw_id: str) -> str | None:
        """``ask.answer`` for a gateway: the answer of its latest decided question."""
        for tkey, st in self._asks.items():
            if tkey[2] == gw_id and st.get("answer") is not None:
                return st["answer"]
        return None

    # ── Put the previous mode back (Mode entries, opt-in) ──
    async def _capture_mode(self, win: dict, params: dict, tkey: tuple, now: datetime) -> None:
        """Remember the mode this run is about to replace. Once per run: a re-dispatch
        (or a restart mid-window) keeps the first capture, else it would "put back" the
        mode the entry itself set. Nothing is kept when the mode is unknown (a guess put
        back would look deliberate) or already the one the entry sets."""
        key = f"{win['id']}|{tkey[0]}|{tkey[1]}|{tkey[2]}"
        if key in self._mode_back:
            return
        was = self._current_mode(tkey[2], now)
        want = str(params.get("mode") or "")
        if not was or was == want:
            return
        self._mode_back[key] = {"entry_id": win["id"], "name": win.get("name") or win["id"],
                                "tkey": list(tkey), "prior": was, "set": want,
                                "since": now.timestamp()}
        await self._save_mode_back()

    async def _drop_mode_back(self, win: dict, tkey: tuple) -> None:
        """Forget this run's captured mode: the entry's write didn't take."""
        key = f"{win['id']}|{tkey[0]}|{tkey[1]}|{tkey[2]}"
        if self._mode_back.pop(key, None) is not None:
            await self._save_mode_back()

    async def _put_modes_back(self, now: datetime) -> None:
        """When a Mode entry's window has ended (or the entry was disabled or deleted,
        or the window ended while the bridge was down), put the mode it replaced back:
        only if the mode is still the one it set (a change since, by you, the app or
        another entry, is kept), and not on a gateway whose mode is write-locked.
        Each outcome is in the Activity Log."""
        if not self._mode_back:
            return
        changed = False
        for key, rec in list(self._mode_back.items()):
            tkey = tuple(rec["tkey"])
            own = self._owned.get(tkey)
            if own is not None and own.get("entry_id") == rec["entry_id"]:
                continue  # still its run
            entry = next((e for e in self._entries if e["id"] == rec["entry_id"]), None)
            if entry is not None and entry_active(entry, now):
                continue  # its window is still open (a hold, a gate, a restart): wait
            handler = next((h for gw, h in self._resolver(tkey[0], tkey[1]) if gw == tkey[2]),
                           None)
            cur = self._current_mode(tkey[2], now)
            if handler is None or cur is None:
                if now.timestamp() - rec.get("ended_at", now.timestamp()) < 3600:
                    rec.setdefault("ended_at", now.timestamp())
                    continue  # gateway not reachable yet: try again next tick
                note = (f"mode not put back to {rec['prior']}: gateway or mode unknown "
                        f"for an hour")
                result = "failed"
            elif cur != rec["set"]:
                note = (f"mode not put back to {rec['prior']}: changed to {cur} since "
                        f"this entry set {rec['set']}, left as-is")
                result = "skipped"
            elif getattr(handler, "mode_write_locked", False):
                note = (f"mode not put back to {rec['prior']}: the mode register is "
                        f"write-locked")
                result = "skipped"
            else:
                await self._send(handler, [("operating_mode", rec["prior"])],
                                 requester=f"schedule:{rec['entry_id']}")
                state = getattr(handler, "state", None)
                if state is not None and not getattr(state, "last_success", True):
                    note = (f"mode not put back to {rec['prior']}: write failed: "
                            f"{getattr(state, 'last_result', '')}")
                    result = "failed"
                else:
                    note = f"mode put back to {rec['prior']} (was {rec['set']})"
                    result = "ok"
            self._mode_back.pop(key, None)
            changed = True
            await self._audit(rec["entry_id"], "mode", tkey, result, note)
        if changed:
            await self._save_mode_back()

    async def _save_mode_back(self) -> None:
        if self._db is None:
            return
        from franklinwh_bridge.store.db import set_app_config
        try:
            await set_app_config(self._db, MODE_BACK_KEY, json.dumps(self._mode_back))
        except Exception as exc:
            logger.debug("Schedule: modes to put back not saved: %s", exc)

    async def _save_ask_runs(self) -> None:
        if self._db is None:
            return
        from franklinwh_bridge.store.db import set_app_config
        newest = sorted(self._ask_runs.items(), key=lambda kv: kv[1].get("at", 0))
        keep = dict(newest[-ASK_RUNS_KEEP:])
        self._ask_runs = keep
        try:
            await set_app_config(self._db, ASK_RUNS_KEY, json.dumps(keep))
        except Exception as exc:
            logger.debug("Schedule: decided questions not saved: %s", exc)

    def _own_record(
        self, win: dict, action: str, params: dict, handler: Any, res: Any,
        tkey: tuple, now: datetime,
    ) -> dict:
        """What the engine keeps about a sustained command it sent for ``win``."""
        return {
            "entry_id": win["id"],
            # Name + start so "why is the battery doing this?" is answerable
            # without joining back to the entry list.
            "name": win.get("name") or win["id"],
            "since": now.timestamp(),
            "duration_s": win.get("duration_s"),
            "signature": action_signature(action, params),
            "action": action,
            "display": _DISPLAY.get(action),
            "release": win.get("release", "release"),
            "mode": "window",
            # Snapshot the native mode at dispatch so a restore_prior_mode exit
            # can audit a mode changed mid-window (it is never written back).
            "prior_mode": self._snapshot(tkey[2], now).get("mode.name"),
            # v2 entries honour release_policy on ALL release paths (condition
            # exit + duration/window exit); legacy entries never do.
            "is_v2": _is_v2(win),
            "release_policy": win.get("release_policy") or "release",
            # Verification state (design §5.1): when to check the battery,
            # what was asked for, and what has already been tried.
            "verify_at": now + timedelta(seconds=VERIFY_AFTER_S),
            "requested_w": getattr(res, "requested_w", None),
            "dispatch_id": getattr(handler, "active_dispatch_id", None),
            "verified": False,
            "resent": False,
            "reasserts": 0,
        }

    def _render(self, text: str, tkey: tuple, now: datetime | None) -> str:
        """Substitute %sensor.id% placeholders from the live snapshot.

        Uses the SAME sensor ids conditions use — %battery.soc_pct%,
        %mode.name%, %battery.reserve_pct%, %inverter.status% — rather than a
        second set of friendly aliases. One vocabulary: whatever you can gate a
        rule on, you can quote in its message, and there is no alias table to
        drift out of step with the catalog.

        An unknown or unreadable sensor renders "?" rather than failing the
        send. A notification is what you reach for when something has gone
        wrong; a message with a gap still beats no message.
        """
        if not text or "%" not in text:
            return text
        snap = self._snapshot(tkey[2], now or self._now())

        def _sub(m: Any) -> str:
            v = snap.get(m.group(1))
            if v is None:
                return "?"
            if isinstance(v, float):
                return f"{v:g}"      # 63.0 -> "63", 2.75 -> "2.75"
            return str(v)

        # Any id the {x} dialog lists: two or more parts (%energy.grid_import.today_kwh%),
        # and an HA entity with its instance (%ha:<instance>:sensor.x%).
        return re.sub(r"%((?:ha:[a-z0-9_]+:)?[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+)%", _sub, text)

    def _guard_ok(self, guard: dict, gw_id: str, now: datetime | None) -> bool:
        """Evaluate an HA action's optional guard leaf against the snapshot."""
        snap = self._snapshot(gw_id, now or self._now())
        ok, _ = eval_conditions({"match": "ALL", "conditions": [guard]}, snap)
        return ok

    async def _run_ha_actions(
        self, win: dict, tkey: tuple, phase: str = "fire", now: datetime | None = None
    ) -> None:
        """Run an entry's one-shot HA-entity actions for the given ``phase`` —
        ``fire`` (on the activation edge, after the battery action) or ``exit``
        (when the window/activation ends). Each is best-effort and audited so one
        failure (HA offline) can't abort the rest or the dispatch. An action with
        an optional ``guard`` leaf runs only if that guard is currently true."""
        # "both" runs in EACH phase — a notification that should announce the
        # start and the end of a window is one action, not two rows the user
        # has to keep in step.
        actions = [
            a for a in (win.get("ha_actions") or [])
            if (a.get("when") or "fire") in (phase, "both") and not a.get("actionable")
        ]
        if not actions:
            return
        # Bail only when NEITHER hook is available. Checking just ha_action_fn
        # would skip notifications on a bridge that has notify wired but no
        # entity-action dispatcher — the two are independent capabilities.
        if self._ha_action_fn is None and self._ha_notify_fn is None:
            msg = f"{len(actions)} HA action(s) skipped — no HA configured"
            await self._audit(win["id"], "ha_action", tkey, "failed", msg)
            await self._alert("SCHEDULE_FAILED", win, tkey, msg)
            return
        for a in actions:
            inst = a.get("instance_id")
            eid = a.get("entity_id")
            svc = a.get("service")
            data = a.get("data") or {}
            # A notification is not an entity operation: notify.* takes
            # title/message and no entity_id, so it needs its own route rather
            # than being forced through call_service.
            is_notify = (a.get("kind") == "notify")
            # A raw service call (as DC's Advanced) names its domain; entity optional.
            dom = (a.get("domain") or "").strip()
            did = a.get("device_id") or ""  # a saved device (as DC): sent as it is now
            if is_notify:
                if not (did or (inst and svc)):
                    continue
            elif not (inst and svc and (eid or dom)):
                continue
            if dom:
                eid = self._render(eid or "", tkey, now)
                data = {k: self._render(v, tkey, now) if isinstance(v, str) else v
                        for k, v in data.items()}
            guard = a.get("guard")
            if guard and not self._guard_ok(guard, tkey[2], now):
                await self._audit(
                    win["id"], "ha_action", tkey, "gated",
                    f"[{phase}] {eid or svc} skipped — guard {_guard_text(guard)} not met",
                )
                continue
            sent_msg = a.get("message") or ""  # audit what was sent, not the template
            try:
                if is_notify:
                    title = self._render(a.get("title") or "", tkey, now)
                    sent_msg = self._render(sent_msg, tkey, now)
                    if self._ha_notify_fn is None:
                        res = {"ok": False, "error": "notifications not wired"}
                    else:
                        res = await self._ha_notify_fn(
                            inst or "", svc or "", title, sent_msg,
                            **({"device_id": did} if did else {}))
                elif self._ha_action_fn is None:
                    res = {"ok": False, "error": "HA entity actions not wired"}
                else:
                    res = await self._ha_action_fn(
                        inst, eid, svc, data, **({"domain": dom} if dom else {}))
            except Exception as exc:  # defensive — call_service already soft-fails
                res = {"ok": False, "error": str(exc) or type(exc).__name__}
            ok = bool(res.get("ok"))
            if is_notify:
                to = f"notify {res['to']}" if res.get("to") else f"notify.{svc}"
                detail = f"[{phase}] {to}: {sent_msg[:60]}"
            else:
                call = f"{dom}.{svc}" + (f" {eid}" if eid else "") if dom else f"{eid} → {svc}"
                detail = f"[{phase}] {call}" + (f" {data}" if data else "")
            if res.get("skipped"):  # Push notifications off: not sent, by choice
                await self._audit(win["id"], "ha_action", tkey, "skipped",
                                  f"{detail} — {res['skipped']}")
                continue
            if not ok:
                detail += f" — {res.get('error')}"
            await self._audit(
                win["id"], "ha_action", tkey, "ha_action" if ok else "failed", detail
            )
            if not ok and not is_notify:
                await self._alert("SCHEDULE_FAILED", win, tkey, f"HA action failed: {detail}")

    async def _fire_exit_ha_actions(self, tkey: tuple, now: datetime | None = None) -> None:
        """Run any exit-tagged HA actions for a just-ended activation, then forget it."""
        entry = self._exit_entry.pop(tkey, None)
        if entry is not None:
            await self._run_ha_actions(entry, tkey, "exit", now)

    async def _dispatch(
        self, handler: Any, action: str, params: dict, label: str, requester: str | None = None,
    ) -> None:
        if action == "none":
            return  # HA-actions-only entry: no battery command
        cmds = action_to_commands(action, params)
        if not cmds:
            logger.warning("Schedule: unknown action %r — skipped", action)
            return
        logger.info("Schedule dispatch: %s (%s)", label, action)
        await self._send(handler, cmds, requester=f"schedule:{requester}" if requester else None)

    async def _send(
        self, handler: Any, cmds: list[tuple[str, str]], requester: str | None = None,
    ) -> None:
        # Pass the requester only to handlers that take it (test doubles may not).
        takes_requester = requester is not None and "requester" in inspect.signature(
            handler.handle_command).parameters
        for slug, value in cmds:
            if takes_requester:
                await handler.handle_command(slug, value, requester=requester)
            else:
                await handler.handle_command(slug, value)

    # ── dispatch verification (design PR #57 §5.1) ─────────────────────────

    async def _dispatch_failed(self, win: dict, tkey: tuple, reason: str, now: datetime) -> None:
        """A send that did not take: audit it truthfully, don't own the window,
        and schedule the next attempt with backoff. Notifies on the first failure."""
        rec = self._retry.get(tkey)
        if rec is None or rec["entry_id"] != win["id"]:
            rec = {"entry_id": win["id"], "attempts": 0, "first_at": now, "win": win}
        rec["attempts"] += 1
        rec["last_reason"] = reason
        self._retry[tkey] = rec
        self._owned.pop(tkey, None)
        if REFUSED_PREFIX in reason or IGNORED_MARK in reason:
            # Held until the window ends: the window-end audit still records it,
            # but the owner is told once, here.
            rec["refused"] = True
            rec["next_at"] = datetime.max.replace(tzinfo=now.tzinfo)
            await self._audit(
                win["id"], win["action"], tkey, "failed",
                f"{'not applied' if IGNORED_MARK in reason else 'dispatch refused'}: "
                f"{reason} — not retrying this window",
            )
            await self._notify_owner(
                win, tkey,
                f"FAILED: {win.get('name') or win['id']} — {reason} "
                "Not retrying this window.", now)
            return
        delay = RETRY_BACKOFF_S[min(rec["attempts"] - 1, len(RETRY_BACKOFF_S) - 1)]
        rec["next_at"] = now + timedelta(seconds=delay)
        await self._audit(
            win["id"], win["action"], tkey, "failed",
            f"dispatch failed: {reason} — attempt {rec['attempts']}, retrying in {delay}s",
        )
        if rec["attempts"] == 1:
            await self._notify_owner(
                win, tkey,
                f"FAILED: {win.get('name') or win['id']} — {reason}. Retrying.", now)

    def _fresh_points(self, gw_id: str, now: datetime) -> dict | None:
        """Latest polled points if recent and good, else None (never a Modbus call)."""
        if self._points_fn is None:
            return None
        try:
            pts = self._points_fn(gw_id) or {}
        except Exception:
            return None
        ts = pts.get("_sample_ts")
        if ts is None or pts.get("_sample_quality") not in (None, "ok"):
            return None
        if now.timestamp() - float(ts) > POINTS_MAX_AGE_S:
            return None
        return pts

    async def _supervise(
        self, tkey: tuple, handler: Any, win: dict, own: dict, now: datetime,
    ) -> bool:
        """Check an owned, active dispatch against fresh points.

        Re-asserts a setpoint the aGate dropped (WSetEna 0), and after
        VERIFY_AFTER_S checks the battery is moving the commanded way: if not,
        re-sends once, then records not_effective and notifies. Returns True
        when it acted this tick (the caller stops there).
        """
        pts = self._fresh_points(tkey[2], now)
        if pts is None:
            return False
        name = win.get("name") or win["id"]

        # 1. Setpoint lost? Re-send it (output is already gone, so the send's
        #    WSetEna=0 first step can't interrupt anything).
        ena = pts.get("wset_enabled")
        if ena is not None and int(ena) == 0:
            if own.get("reasserts", 0) >= MAX_REASSERTS:
                if not own.get("gave_up"):
                    own["gave_up"] = True
                    msg = f"setpoint lost {MAX_REASSERTS} times — not re-sending again this window"
                    await self._audit(win["id"], own["action"], tkey, "failed", msg)
                    await self._alert("SCHEDULE_FAILED", win, tkey, msg)
                    await self._notify_owner(win, tkey, f"FAILED: {name} — {msg}", now)
                return True
            own["reasserts"] = own.get("reasserts", 0) + 1
            await self._dispatch(handler, win["action"], win.get("params", {}),
                                 label=f"{name} (re-assert)", requester=win["id"])
            res = getattr(handler, "last_dispatch", None)
            if res is not None and not res.ok:
                await self._dispatch_failed(win, tkey, f"re-assert failed: {res.reason}", now)
                return True
            own["dispatch_id"] = getattr(handler, "active_dispatch_id", None)
            own["verify_at"] = now + timedelta(seconds=VERIFY_AFTER_S)
            own["verified"] = False
            await self._outcome(
                own["dispatch_id"], "reasserted",
                reason="aGate dropped the setpoint (WSetEna=0); re-sent")
            await self._audit(
                win["id"], own["action"], tkey, "reasserted",
                f"aGate dropped the setpoint (WSetEna=0) — re-sent "
                f"({own['reasserts']}/{MAX_REASSERTS})",
            )
            return True

        # 2. Battery moving the commanded way?
        if own.get("verified") or own.get("ineffective_final") or now < own["verify_at"]:
            return False
        req = own.get("requested_w")
        bw = pts.get("battery_power_w")  # + discharging, - charging
        if req is None or bw is None:
            return False
        req, bw = int(req), float(bw)
        if req == 0:  # standby: the battery should be (near) idle
            moving_right = abs(bw) <= max(MIN_RESPONSE_W, 200)
        else:
            expect_sign = 1 if req < 0 else -1  # BatteryCommand: negative = discharge
            threshold = max(MIN_RESPONSE_W, 0.2 * abs(req))
            moving_right = bw * expect_sign >= threshold
            if not moving_right and self._soc_limited(pts, discharging=req < 0):
                own["verified"] = True  # can't judge at a SoC limit; don't flag
                await self._audit(
                    win["id"], own["action"], tkey, "unverifiable",
                    f"battery at {bw:.0f} W, SoC {pts.get('soc')}% at its limit — not judged",
                )
                return False
        if moving_right:
            own["verified"] = True
            await self._outcome(own.get("dispatch_id"), "verified",
                                           actual_w=bw)
            await self._audit(
                win["id"], own["action"], tkey, "verified",
                f"battery at {bw:.0f} W (requested {abs(req)} W)",
            )
            return False
        if not own.get("resent"):
            own["resent"] = True
            await self._outcome(
                own.get("dispatch_id"), "not_effective", actual_w=bw,
                reason=f"battery at {bw:.0f} W after {VERIFY_AFTER_S}s")
            await self._audit(
                win["id"], own["action"], tkey, "not_effective",
                f"setpoint accepted but battery at {bw:.0f} W (requested {abs(req)} W) "
                f"after {VERIFY_AFTER_S}s — re-sending once",
            )
            await self._dispatch(handler, win["action"], win.get("params", {}),
                                 label=f"{name} (re-send)", requester=win["id"])
            res = getattr(handler, "last_dispatch", None)
            if res is not None and not res.ok:
                await self._dispatch_failed(win, tkey, f"re-send failed: {res.reason}", now)
                return True
            own["dispatch_id"] = getattr(handler, "active_dispatch_id", None)
            own["verify_at"] = now + timedelta(seconds=VERIFY_AFTER_S)
            return True
        own["ineffective_final"] = True
        await self._outcome(
            own.get("dispatch_id"), "not_effective", actual_w=bw,
            reason=f"battery at {bw:.0f} W after a re-send")
        msg = (f"battery at {bw:.0f} W (requested {abs(req)} W) even after a re-send — "
               f"not effective")
        await self._audit(win["id"], own["action"], tkey, "not_effective", msg)
        await self._alert("COMMAND_UNCONFIRMED", win, tkey, msg)
        await self._notify_owner(win, tkey, f"NOT EFFECTIVE: {name} — {msg}", now)
        return False

    async def _outcome(self, dispatch_id: str | None, state: str, **kw: Any) -> None:
        if self._db is not None:
            await dispatch_outcomes.update(self._db, dispatch_id, state, **kw)

    async def _alert(self, code: str, win: dict, tkey: tuple, message: str) -> None:
        """A bridge alert, so the failure reaches the modal and HA even when the
        entry has no notify target of its own. The alert store never raises."""
        if self._db is not None:
            name = win.get("name") or win["id"]
            await alert_store.raise_event(self._db, code, f"Schedule '{name}': {message}",
                                          gateway_id=tkey[2])
        if code == "SCHEDULE_FAILED":
            self._tell_outcome("schedule_failed", win["id"], tkey, message,
                               name=win.get("name"))

    @staticmethod
    def _soc_limited(pts: dict, discharging: bool) -> bool:
        """At a SoC limit the battery may legitimately not move."""
        soc = pts.get("soc")
        if soc is None:
            return False
        if discharging:
            reserve = pts.get("active_reserve_pct")
            return reserve is not None and float(soc) <= float(reserve) + RESERVE_MARGIN_PCT
        return float(soc) >= SOC_FULL_PCT

    async def _notify_owner(self, win: dict, tkey: tuple, message: str, now: datetime) -> None:
        """Tell the owner about a failed or recovered dispatch, through the
        entry's own notify target(s) (its ha_actions of kind "notify")."""
        targets = {
            (a.get("instance_id") or "", a.get("service") or "", a.get("device_id") or "")
            for a in (win.get("ha_actions") or [])
            if a.get("kind") == "notify" and not a.get("actionable")
            and (a.get("device_id") or (a.get("instance_id") and a.get("service")))
        }
        if not targets or self._ha_notify_fn is None:
            logger.warning("Schedule %s: %s (no notify target configured)", win["id"], message)
            await self._audit(win["id"], "notify", tkey, "skipped",
                              f"{message[:80]} — no notify target on this entry")
            return
        for inst, svc, did in sorted(targets):
            try:
                res = await self._ha_notify_fn(inst, svc, "FranklinWH bridge", message,
                                               **({"device_id": did} if did else {}))
            except Exception as exc:
                res = {"ok": False, "error": str(exc) or type(exc).__name__}
            to = f"notify {res['to']}" if res.get("to") else f"notify.{svc}"
            detail = f"[alert] {to}: {message[:60]}"
            if res.get("skipped"):
                await self._audit(win["id"], "ha_action", tkey, "skipped",
                                  f"{detail} — {res['skipped']}")
                continue
            if not res.get("ok"):
                detail += f" — {res.get('error')}"
            await self._audit(win["id"], "ha_action", tkey,
                              "ha_action" if res.get("ok") else "failed", detail)

    async def _apply_release(
        self, handler: Any, policy: str, own: dict, gw_id: str, now: datetime
    ) -> str:
        """Hand VPP control back (``battery_command Release``), then apply the
        release policy: audit the prior mode, set a specific mode, or nothing.

        ``restore_prior_mode`` no longer writes (see ``restore_mode_note``).
        ``set_operating_mode`` skips a mode already in place and a gateway
        known to ignore mode writes (#27). Returns a note for the audit row
        ("" if none).

        Applies to v2 entries only (condition-exit and v2 duration/window-exit);
        the legacy release/hold path never calls this, so it is unaffected.
        """
        await self._send(handler, [("battery_command", "Release")], requester=_by(own))
        if policy == "restore_prior_mode":
            prior = own.get("prior_mode")
            return restore_mode_note(
                str(prior) if prior else None, self._current_mode(gw_id, now)
            )
        if policy.startswith("set_operating_mode:"):
            target = policy.split(":", 1)[1].strip()
            if not target:
                return ""
            if self._current_mode(gw_id, now) == target:
                return f"mode already {target}"
            if getattr(handler, "mode_write_locked", False):
                return f"mode not set: mode register is write-locked — {target} skipped"
            await self._send(handler, [("operating_mode", target)], requester=_by(own))
            state = getattr(handler, "state", None)
            if state is not None and not getattr(state, "last_success", True):
                return f"mode {target} write failed: {getattr(state, 'last_result', '')}"
            return f"mode set to {target}"
        return ""

    def _current_mode(self, gw_id: str, now: datetime) -> str | None:
        """The gateway's mode right now — the per-tick cache is dropped so a
        release decides on the latest poll, not the tick-start read."""
        self._snap_cache.pop(gw_id, None)
        mode = self._snapshot(gw_id, now).get("mode.name")
        return str(mode) if mode else None

    async def _end_always_run(
        self, tkey: tuple, handler: Any, win: dict, own: dict, trace: list[dict], now: datetime
    ) -> None:
        """An Always entry's gate turned false: end its run as a window exit would."""
        self._owned.pop(tkey, None)
        reason = _condition_reason("entry conditions no longer met", trace)
        if own["action"] in _SUSTAINED and own.get("mode") != "hold" and handler.state.active:
            note = await self._release_with_policy(handler, win, own, tkey[2], now)
            await self._audit(win["id"], "release", tkey, "ok",
                              f"{reason} — released" + (f"; {note}" if note else ""))
        else:
            await self._audit(win["id"], own["action"], tkey, "ok", f"{reason} — run ended")
        await self._fire_exit_ha_actions(tkey, now)

    async def _release_with_policy(
        self, handler: Any, win: dict, own: dict, gw_id: str, now: datetime
    ) -> str:
        """Condition-exit release honouring the winning entry's release_policy."""
        return await self._apply_release(
            handler, win.get("release_policy") or "release", own, gw_id, now
        )

    def _snapshot(self, gw_id: str, now: datetime) -> dict[str, Any]:
        """Sensor snapshot for a gateway, cached per tick. No points source (or a
        failing one) yields an all-None snapshot, so conditions fail closed."""
        cached = self._snap_cache.get(gw_id)
        if cached is not None:
            return cached
        pts: dict = {}
        if self._points_fn is not None:
            try:
                pts = self._points_fn(gw_id) or {}
            except Exception as exc:
                logger.debug("Schedule: points_fn(%s) failed: %s", gw_id, exc)
                pts = {}
        pts = {**pts, **self._dispatch_points(gw_id, now)}
        snap = sensor_snapshot(pts, now)
        snap["ask.answer"] = self._ask_answer(gw_id)  # %ask.answer%, guards, exit conditions
        self._snap_cache[gw_id] = snap
        return snap

    def dispatch_points(self, gw_id: str, now: datetime | None = None) -> dict[str, Any]:
        """Public view of the same state, for /api/sensors and the UI.

        Without this the dispatch.* sensors resolved only inside condition
        evaluation — an automation could read them but nobody could SEE them,
        which defeats the point of explaining why the battery is busy.
        """
        return self._dispatch_points(gw_id, now or self._now())

    def _dispatch_points(self, gw_id: str, now: datetime) -> dict[str, Any]:
        """Why the battery is doing what it is, as points.

        The engine already tracked which entry owns a target; it was internal,
        so nothing could answer "why is it discharging?" — not the UI, not HA,
        not another automation. This exposes it.

        ``source`` distinguishes three real states: a schedule is driving it, a
        manual/external command is (the gateway reports a WSet the engine
        doesn't own), or nothing is — in which case the gateway is running its
        OWN mode and the bridge is not overriding at all.
        """
        own = None
        for (ttype, _tid, owner_gw), rec in self._owned.items():
            if owner_gw == gw_id and ttype in ("gateway", "site", "service"):
                own = rec
                break

        if own is not None:
            since = float(own.get("since") or now.timestamp())
            dur = own.get("duration_s")
            elapsed_min = max(0.0, (now.timestamp() - since) / 60.0)
            return {
                "dispatch_active": True,
                "dispatch_source": "schedule",
                "dispatch_entry": own.get("name") or own.get("entry_id"),
                "dispatch_action": own.get("display") or own.get("action"),
                "dispatch_since_min": round(elapsed_min, 1),
                "dispatch_expires_min": (
                    round(max(0.0, float(dur) / 60.0 - elapsed_min), 1) if dur else None
                ),
            }

        # No schedule owns it. A live WSet means something else commanded the
        # gateway — the UI's manual controls, or a direct MQTT/API call.
        pts = self._points_fn(gw_id) if self._points_fn is not None else {}
        manual = bool((pts or {}).get("wset_enabled"))
        return {
            "dispatch_active": manual,
            "dispatch_source": "manual" if manual else "none",
            "dispatch_entry": None,
            "dispatch_action": None,
            "dispatch_since_min": None,
            "dispatch_expires_min": None,
        }

    # ---- done marks (#231) ----

    async def _mark_done(self, tkey: tuple, entry_id: str, now: datetime) -> None:
        """Mark ``entry_id``'s current occurrence on ``tkey`` finished, and save it
        so a restart inside the same window doesn't fire it again."""
        self._expired[tkey] = entry_id
        entry = next((e for e in self._entries if e.get("id") == entry_id), None)
        occ = occurrence_start(entry, now) if entry is not None else None
        if self._db is None or occ is None:
            return
        try:
            await self._db.execute(
                "INSERT OR REPLACE INTO schedule_done (tkey, entry_id, occurrence) "
                "VALUES (?, ?, ?)", (json.dumps(list(tkey)), entry_id, occ))
            await self._db.commit()
        except Exception as exc:
            logger.warning("Could not save the schedule done mark: %s", exc)

    async def _clear_done(self, tkey: tuple) -> None:
        if self._expired.pop(tkey, None) is None or self._db is None:
            return
        try:
            await self._db.execute("DELETE FROM schedule_done WHERE tkey = ?",
                                   (json.dumps(list(tkey)),))
            await self._db.commit()
        except Exception as exc:
            logger.warning("Could not clear the schedule done mark: %s", exc)

    async def _restore_done(self, now: datetime) -> None:
        """At start-up, bring back the done marks whose occurrence is still open;
        drop the rest (their window ended while the bridge was down)."""
        if self._db is None:
            return
        try:
            async with self._db.execute(
                "SELECT tkey, entry_id, occurrence FROM schedule_done") as cur:
                rows = list(await cur.fetchall())
            stale = []
            for tkey_s, entry_id, occ in rows:
                entry = next((e for e in self._entries if e.get("id") == entry_id), None)
                if entry is not None and occurrence_start(entry, now) == occ:
                    self._expired[tuple(json.loads(tkey_s))] = entry_id
                    logger.info("Schedule '%s' already finished this window; "
                                "not firing it again", entry.get("name") or entry_id)
                else:
                    stale.append((tkey_s,))
            if stale:
                await self._db.executemany("DELETE FROM schedule_done WHERE tkey = ?", stale)
                await self._db.commit()
        except Exception as exc:
            logger.warning("Could not restore schedule done marks: %s", exc)

    async def _audit(
        self,
        schedule_id: str | None,
        action: str,
        target: str,
        result: str,
        detail: str,
    ) -> None:
        event = _OUTCOME_EVENTS.get(result)
        if event is not None:
            self._tell_outcome(event, schedule_id, target, detail)
        if self._on_audit is None:
            return
        try:
            await self._on_audit(schedule_id, action, self._target_label(target), result, detail)
        except Exception as exc:
            logger.debug("Schedule audit failed: %s", exc)

    def _tell_outcome(self, event: str, schedule_id: str | None, target: Any,
                      detail: str, name: str | None = None) -> None:
        """The Scheduler trigger notifications (run failed, missed, aborted), in the
        background: ``on_outcome(event, schedule name, gateway id, detail)``."""
        if self.on_outcome is None:
            return
        entry = next((e for e in self._entries if e.get("id") == schedule_id), None)
        name = name or (entry or {}).get("name") or schedule_id or ""
        if isinstance(target, (tuple, list)) and len(target) == 3:
            gw_id = target[2]
        else:
            gw_id = str(target).rsplit(":", 1)[-1]
        try:
            task = asyncio.ensure_future(self.on_outcome(event, name, gw_id, detail))
        except Exception as exc:
            logger.warning("Schedule notification not sent: %s", exc)
            return
        self._outcome_tasks.add(task)
        task.add_done_callback(self._outcome_tasks.discard)

    def _target_label(self, target: Any) -> str:
        """Readable target for the audit column. A ``(ttype, tid, gw_id)`` tuple
        renders as the resolved gateway's human name (+ "(mock)" flag) so a
        simulator target is obvious; anything else is stringified as-is."""
        if isinstance(target, (tuple, list)) and len(target) == 3:
            gw_id = target[2]
            if self._gw_label_fn is not None:
                try:
                    return self._gw_label_fn(gw_id)
                except Exception:
                    pass
            return str(gw_id)
        return str(target)
