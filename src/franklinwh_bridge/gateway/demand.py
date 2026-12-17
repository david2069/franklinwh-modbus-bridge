"""Demand-charge + battery-bonus calculator.

Tracks, over the current **billing period** (from the service's configurable
billing-cycle day), the peak grid-import demand and the bonus-window export:

- **Peak demand (kW)** = the highest completed grid-import interval (kWh) that
  falls inside the demand window, × (60/interval_min) — 30-min→×2, 15→×4, 60→×1.
  The interval + charge basis are user-configurable (per service).
- **Demand charge** = peak_kW × demand_rate ($/kW/day) × days in the period.
- **Bonus export (kWh)** = grid export accumulated while inside the bonus window
  (v1: total grid export — may include solar, flagged in the UI).
- **Bonus credit** = bonus_kWh × export_bonus_rate ($/kWh).

Uses the monotonic ``grid_import_wh`` / ``grid_export_wh`` counters (default
gateway) via counter deltas, mirroring EnergyTotals. State persists to
``app_config`` so a restart doesn't lose the period's running peak. The window +
rate + cycle day come from BillingStore (first service with each flag).
"""

from __future__ import annotations

import calendar
import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from franklinwh_bridge.gateway.scheduler_sensors import _in_window
from franklinwh_bridge.store.db import (
    get_app_config,
    get_billing_periods,
    insert_billing_period,
    mark_billing_period_unreliable,
    set_app_config,
)

logger = logging.getLogger(__name__)

_KEY = "demand_state"
_PERSIST_INTERVAL_S = 60
_INTERVAL_MIN = 30  # NEM demand interval
#: A dynamic plan prices a slice at the live rate at its END. A slice longer
#: than this (the bridge was down, or polling stalled) is not priced at all:
#: the live rate an hour later says nothing about when that energy flowed. Its
#: kWh are still counted, as unpriced. The Local Bridge's "gaps > 1 h ignored".
_DYNAMIC_MAX_SLICE_S = 3600

# ── Impossible readings (#581) ───────────────────────────────
#: The most power a home's grid connection could carry, with a wide margin:
#: several times a three-phase 63 A service. A lifetime counter that climbs
#: faster than this is a corrupted reading, not energy. A garbled frame once put
#: 3.4 quadrillion kWh into a period's export total this way.
MAX_GRID_W = 100_000.0
#: Slack on top of that rate, for counter rounding (Wh).
_STEP_SLACK_WH = 1000.0
#: An impossible jump is accepted as the counter's new level (never counted as
#: energy) once this many readings in a row agree with each other.
_REBASE_AFTER = 3
#: The most any energy price could be ($/kWh): bounds a stored money total.
_MAX_RATE = 10.0
#: Running totals that are energy (and their unit in Wh) or money, by direction.
#: A total that is impossible for the time it covers is reset with its group.
_REPAIR_GROUPS: dict[str, tuple[tuple[str, float | None], ...]] = {
    "import": (("period_import_kwh", 1000.0), ("unpriced_import_kwh", 1000.0),
               ("peak_kwh", 1000.0), ("cur_interval_kwh", 1000.0), ("import_cost", None)),
    "export": (("bonus_export_wh", 1.0), ("charge_export_wh", 1.0),
               ("unpriced_export_kwh", 1000.0), ("export_credit", None)),
    "priced": (("live_priced_kwh", 1000.0), ("static_priced_kwh", 1000.0)),
}
#: Closed-period columns: energy (kWh) and money ($).
_PERIOD_KWH_COLS = ("reward_kwh", "charge_kwh", "charge_net_kwh",
                    "unpriced_import_kwh", "unpriced_export_kwh")
_PERIOD_MONEY_COLS = ("demand_charge", "reward_credit", "charge_cost", "energy_cost",
                      "energy_credit", "net_total")


def max_energy_wh(seconds: float) -> float:
    """The most energy the grid connection could move in ``seconds`` (Wh)."""
    return MAX_GRID_W * max(0.0, seconds) / 3600.0 + _STEP_SLACK_WH


def closed_period_problem(p: dict) -> str:
    """Why a closed billing period's figures can't be right, or "" if they can."""
    try:
        seconds = float(p["period_end"]) - float(p["period_start"])
    except (KeyError, TypeError, ValueError):
        return ""
    cap_kwh = max_energy_wh(seconds) / 1000.0
    cap_money = cap_kwh * _MAX_RATE
    bad = [f"{c} {float(p[c]):.6g} kWh" for c in _PERIOD_KWH_COLS
           if isinstance(p.get(c), (int, float)) and abs(p[c]) > cap_kwh]
    bad += [f"{c} ${float(p[c]):.6g}" for c in _PERIOD_MONEY_COLS
            if isinstance(p.get(c), (int, float)) and abs(p[c]) > cap_money]
    if not bad:
        return ""
    return (f"{', '.join(bad)}: more than the grid connection could carry in "
            f"{seconds / 86400:.0f} days; a corrupted aGate reading (#581)")


def _period_start(now: datetime, cycle_day: int) -> datetime:
    """Start of the billing period containing ``now`` for a monthly cycle whose
    boundary is ``cycle_day`` (clamped to month length). The most recent
    occurrence of the cycle day at/before ``now``."""
    cycle_day = max(1, min(31, cycle_day))
    day = min(cycle_day, calendar.monthrange(now.year, now.month)[1])
    start = now.replace(day=day, hour=0, minute=0, second=0, microsecond=0)
    if start > now:  # cycle day later this month → step to previous month
        y, m = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
        start = start.replace(year=y, month=m, day=min(cycle_day, calendar.monthrange(y, m)[1]))
    return start


def _period_end(period_start: datetime, cycle_day: int) -> datetime:
    """Start of the NEXT period (one month after period_start, day-clamped)."""
    y, m = (period_start.year, period_start.month + 1)
    if m > 12:
        y, m = y + 1, 1
    return period_start.replace(year=y, month=m, day=min(cycle_day, calendar.monthrange(y, m)[1]))


class DemandTracker:
    def __init__(
        self,
        db: Any,
        billing: Any,
        *,
        gateway_id: str = "default",
        fixed_charges: Any = None,
        live_prices: Callable[[dict], dict] | None = None,
    ) -> None:
        self._db = db
        self._billing = billing
        #: ``pricing.dynamic`` -> live {buy, sell} $/kWh (#89 part B); main.py
        #: passes ``NemPricingService.dynamic_prices``. None -> a dynamic plan
        #: prices nothing (all unpriced), never the static rates.
        self._live_prices = live_prices
        #: Optional FixedChargesStore — its accrual is folded into the closing
        #: period's ``net_total`` so history reflects the whole bill, not just
        #: the usage-driven part. ``None`` → fixed charges count as 0.
        self._fixed = fixed_charges
        self._gw = gateway_id
        self._last_persist = 0.0
        self._s: dict[str, Any] = self._blank()

    @staticmethod
    def _blank() -> dict[str, Any]:
        return {
            "period_start": None,        # unix ts of the current period start
            "interval_start": None,      # unix ts of the current 30-min interval
            "interval_start_import_wh": None,
            "last_import_wh": None,
            "last_export_wh": None,
            "peak_kwh": 0.0,             # max completed-interval import kWh in window
            "cur_interval_kwh": 0.0,     # accumulated import this interval (any window)
            "bonus_export_wh": 0.0,      # export accumulated inside the bonus (reward) window
            "charge_export_wh": 0.0,     # export accumulated inside the export-charge window
            # Energy COST, integrated as it accrues against the rate in force
            # at that moment. Integrating beats "kWh x today's rate" because a
            # period spans seasons, waves and midnight — the rate genuinely
            # changes underneath it, and only the running total is right.
            "import_cost": 0.0,          # $ of grid import so far this period
            "export_credit": 0.0,        # $ earned on grid export so far
            # Cumulative import this billing period — what a TIERED rate is
            # priced against. Resets with the period, which is what makes a
            # tier ladder mean "this month's first N kWh".
            "period_import_kwh": 0.0,
            "unpriced_import_kwh": 0.0,  # import the plan priced no rate for
            "unpriced_export_kwh": 0.0,
            # #89 part B: when the previous sample was taken (a dynamic slice
            # longer than an hour is not priced), and how much energy each
            # pricing kind priced this period (history labels a period that
            # was switched mid-way "mixed").
            "last_sample_ts": None,
            "live_priced_kwh": 0.0,
            "static_priced_kwh": 0.0,
            # #581: when each counter's last accepted reading was taken, an
            # impossible reading waiting to be confirmed as a new level
            # ([value, ts, count]), and the totals reset this period because
            # they were impossible ([{ts, group, reason}]).
            "last_import_ts": None,
            "last_export_ts": None,
            "pending_import": None,
            "pending_export": None,
            "repairs": [],
        }

    async def load(self) -> None:
        try:
            raw = await get_app_config(self._db, _KEY)
        except Exception as exc:  # pragma: no cover
            logger.debug("DemandTracker load failed: %s", exc)
            return
        if raw:
            try:
                stored = json.loads(raw)
            except (ValueError, TypeError):
                return
            self._s.update({k: stored.get(k, v) for k, v in self._blank().items()})
        if self.repair_running_totals(time.time()):
            await self._persist()
        await self.repair_closed_periods()

    # ── #581: impossible readings and the totals they poisoned ──

    def _guard(self, name: str, value: Any, ts: float) -> float | None:
        """``value`` if it is a believable reading of the ``name`` counter, else None.

        A rise faster than the grid connection could carry is refused and logged.
        If the same new level keeps coming back (``_REBASE_AFTER`` readings that
        agree), it becomes the counter's level, with nothing counted for the jump.
        """
        if not isinstance(value, (int, float)):
            return None
        value = float(value)
        last = self._s.get(f"last_{name}_wh")
        last_ts = self._s.get(f"last_{name}_ts") or self._s.get("last_sample_ts")
        if last is None or value <= last or last_ts is None:
            self._s[f"pending_{name}"] = None
            return value
        step = value - last
        if step <= max_energy_wh(ts - last_ts):
            self._s[f"pending_{name}"] = None
            return value
        pend = self._s.get(f"pending_{name}")
        if pend and pend[0] <= value and value - pend[0] <= max_energy_wh(ts - pend[1]):
            count = int(pend[2]) + 1
        else:
            count = 1
        if count >= _REBASE_AFTER:
            logger.error(
                "Gateway %s: grid %s counter now reads %.0f kWh, %.0f kWh above its last "
                "accepted reading; taken as its new level, with nothing counted for the "
                "jump (#581)",
                self._gw, name, value / 1000.0, step / 1000.0)
            self._s[f"pending_{name}"] = None
            self._s[f"last_{name}_wh"] = value
            self._s[f"last_{name}_ts"] = ts
            if name == "import":  # the open demand interval can't span the jump
                self._s["interval_start"] = None
                self._s["interval_start_import_wh"] = None
                self._s["cur_interval_kwh"] = 0.0
            return None
        self._s[f"pending_{name}"] = [value, ts, count]
        logger.error(
            "Gateway %s: grid %s counter jumped %.0f kWh in %.0f s, more than the grid "
            "connection could carry; reading ignored, not billed (#581)",
            self._gw, name, step / 1000.0, ts - last_ts)
        return None

    def repair_running_totals(self, now_ts: float) -> bool:
        """Reset this period's totals that are impossible for the time it has run.

        Each direction (import, export) is reset as a group, so its money and
        energy stay consistent; the reset is logged and kept in ``repairs`` for
        the Energy Costs tab. Returns True if anything was reset.
        """
        ps = self._s.get("period_start")
        if ps is None:
            return False
        cap_wh = max_energy_wh(now_ts - ps)
        cap_money = cap_wh / 1000.0 * _MAX_RATE
        changed = False
        for group, fields in _REPAIR_GROUPS.items():
            bad = []
            for key, wh_per_unit in fields:
                v = self._s.get(key)
                if not isinstance(v, (int, float)):
                    continue
                limit = cap_money if wh_per_unit is None else cap_wh / wh_per_unit
                if abs(v) > limit:
                    bad.append(f"{key}={v:.6g}")
            if not bad:
                continue
            for key, _unit in fields:
                self._s[key] = 0.0
            reason = (f"{', '.join(bad)}: more than the grid connection could carry since "
                      f"the period began; this period's {group} totals restart from here")
            self._s.setdefault("repairs", []).append(
                {"ts": now_ts, "group": group, "reason": reason})
            logger.error("Gateway %s: billing %s totals reset (#581): %s",
                         self._gw, group, reason)
            changed = True
        return changed

    async def repair_closed_periods(self) -> int:
        """Mark closed periods whose totals are impossible as not reliable.

        Their figures can't be rebuilt (a period's cost depends on when each kWh
        flowed), so they are kept for the record, flagged with the reason, and
        left out of totals and charts. Returns how many were marked.
        """
        if self._db is None:
            return 0
        try:
            rows = await get_billing_periods(self._db, self._gw, 240)
        except Exception as exc:  # pragma: no cover - reporting must not break tracking
            logger.debug("billing-period repair read failed: %s", exc)
            return 0
        marked = 0
        for p in rows:
            if p.get("unreliable"):
                continue
            reason = closed_period_problem(p)
            if reason:
                await mark_billing_period_unreliable(self._db, p["id"], reason)
                logger.error("Gateway %s: billing period %s marked not reliable (#581): %s",
                             self._gw, datetime.fromtimestamp(p["period_start"]).date(), reason)
                marked += 1
        return marked

    @property
    def repairs(self) -> list[dict]:
        """Totals reset this period because they were impossible (#581)."""
        return list(self._s.get("repairs") or [])

    def _cycle_day(self) -> int:
        cfg = self._billing.demand_config() or self._billing.bonus_config() or {}
        return int(cfg.get("cycle_day", 1) or 1)

    def _interval_min(self) -> int:
        cfg = self._billing.demand_config() or {}
        iv = int(cfg.get("interval_min", _INTERVAL_MIN) or _INTERVAL_MIN)
        return iv if iv in (15, 30, 60) else _INTERVAL_MIN

    async def on_sample(self, sample: Any) -> None:
        if getattr(sample, "gateway_id", None) != self._gw:
            return
        pts = sample.points or {}
        imp = pts.get("grid_import_wh")
        exp = pts.get("grid_export_wh")
        now = datetime.fromtimestamp(sample.ts)
        cycle_day = self._cycle_day()

        # ── period rollover ─────────────────────────────────────
        ps = _period_start(now, cycle_day)
        if self._s["period_start"] != ps.timestamp():
            old_ps = self._s["period_start"]
            if old_ps is not None:  # close the previous period into history first
                await self._snapshot_closing_period(old_ps, ps)
            self._s.update(self._blank())
            self._s["period_start"] = ps.timestamp()

        # #581: a reading faster than the grid connection could carry is refused
        # here, before it can reach a demand interval, a cost or a credit.
        imp = self._guard("import", imp, sample.ts)
        exp = self._guard("export", exp, sample.ts)

        # Snapshot the previous import counter now: the interval logic below
        # advances last_import_wh, so reading it afterwards always yields a
        # zero delta and prices nothing. (It did exactly that until tests
        # caught it.)
        prev_import_wh = self._s["last_import_wh"]

        # ── demand: 30-min interval buckets ─────────────────────
        if isinstance(imp, (int, float)):
            imp = float(imp)
            interval_min = self._interval_min()
            slot = now.replace(
                minute=(now.minute // interval_min) * interval_min, second=0, microsecond=0
            )
            st = self._s["interval_start"]
            last = self._s["last_import_wh"]
            counter_reset = last is not None and imp < last
            if st is None or self._s["interval_start_import_wh"] is None or counter_reset:
                self._start_interval(slot, imp)
            elif slot.timestamp() != st:
                # A new interval started → close the previous one. Its energy is
                # the counter delta up to NOW (the boundary): current imp minus
                # the counter at the interval's start — not `last` (which may be a
                # mid-interval reading). Fold into the period peak if in-window.
                prev_kwh = max(0.0, (imp - self._s["interval_start_import_wh"]) / 1000.0)
                dcfg = self._billing.demand_config()
                if dcfg and _in_window(dcfg["window"], datetime.fromtimestamp(st)):
                    self._s["peak_kwh"] = max(self._s["peak_kwh"], prev_kwh)
                self._start_interval(slot, imp)
            # live accumulation this interval
            base = self._s["interval_start_import_wh"]
            self._s["cur_interval_kwh"] = (
                max(0.0, (imp - base) / 1000.0) if base is not None else 0.0
            )
            self._s["last_import_wh"] = imp
            self._s["last_import_ts"] = sample.ts

        # ── energy cost, integrated against the rate in force ────────
        # Deliberately NOT gated on a window: the rate model covers all 24h, so
        # every kWh is priced by whichever wave is live. An hour the plan does
        # not cover accumulates as UNPRICED rather than free — a gap must be
        # visible, not quietly discounted.
        # Resolve against consumption BEFORE this delta: the kWh being priced
        # is the one that takes you up to the boundary, not past it.
        rate = self._rate_now(now, self._s.get("period_import_kwh", 0.0))
        dynamic = self._dynamic() is not None
        last_ts = self._s.get("last_sample_ts")
        if dynamic and last_ts is not None and sample.ts - last_ts > _DYNAMIC_MAX_SLICE_S:
            rate = {}  # too long a slice to price at one live rate -> unpriced
        priced_key = "live_priced_kwh" if dynamic else "static_priced_kwh"
        if isinstance(imp, (int, float)) and prev_import_wh is not None:
            d_kwh = (float(imp) - prev_import_wh) / 1000.0
            if d_kwh > 0:
                self._s["period_import_kwh"] = self._s.get("period_import_kwh", 0.0) + d_kwh
                if rate.get("buy") is None:
                    self._s["unpriced_import_kwh"] += d_kwh
                else:
                    self._s["import_cost"] += d_kwh * rate["buy"]
                    self._s[priced_key] = self._s.get(priced_key, 0.0) + d_kwh

        # ── export accumulation inside the reward + charge windows ───
        if isinstance(exp, (int, float)):
            exp = float(exp)
            last = self._s["last_export_wh"]
            if last is not None and exp >= last:  # monotonic counter delta
                delta = exp - last
                d_kwh = delta / 1000.0
                if rate.get("sell") is None:
                    self._s["unpriced_export_kwh"] += d_kwh
                else:
                    self._s["export_credit"] += d_kwh * rate["sell"]
                    self._s[priced_key] = self._s.get(priced_key, 0.0) + d_kwh
                bcfg = self._billing.bonus_config()
                if bcfg and _in_window(bcfg["window"], now):
                    self._s["bonus_export_wh"] += delta
                ccfg = self._billing.charge_config()
                if ccfg and _in_window(ccfg["window"], now):
                    self._s["charge_export_wh"] += delta
            self._s["last_export_wh"] = exp
            self._s["last_export_ts"] = sample.ts
        self._s["last_sample_ts"] = sample.ts

        if sample.ts - self._last_persist >= _PERSIST_INTERVAL_S:
            self._last_persist = sample.ts
            await self._persist()

    def _prices_export(self) -> bool:
        """Does a rate model price exported energy?

        When it does it is authoritative, and the legacy export-bonus window
        must not also credit the same kWh.

        A dynamic plan returns False: its live sell price is the wholesale
        feed-in, and a retailer's bonus window stays on top of it (#89).
        """
        if self._dynamic() is not None:
            return False
        try:
            pts = self._billing.as_points()
        except Exception:  # pragma: no cover - defensive
            return False
        if pts.get("tariff_seasons"):
            return True
        default = pts.get("tariff_default_rate") or {}
        return default.get("sell") is not None

    def _dynamic(self) -> dict | None:
        """The active plan's live-price provider, or None for a static plan."""
        fn = getattr(self._billing, "dynamic_config", None)
        try:
            return fn() if callable(fn) else None
        except Exception:  # pragma: no cover - defensive
            return None

    def _rate_now(self, now: datetime, used_kwh: float | None = None) -> dict:
        """Resolved buy/sell for this instant, or empty if no plan is set up.

        A dynamic plan resolves to the LIVE price (no seasons, no tiers). A
        side with no live price is None, so that energy goes to unpriced.
        """
        from franklinwh_bridge.gateway.rate_model import resolve

        dyn = self._dynamic()
        if dyn is not None:
            from franklinwh_bridge.gateway.dynamic_pricing import as_rate

            try:
                prices = self._live_prices(dyn) if self._live_prices else None
            except Exception as exc:  # pragma: no cover - pricing must not stop tracking
                logger.debug("Live price failed: %s", exc)
                prices = None
            return as_rate(prices)

        try:
            pts = self._billing.as_points()
            return resolve(
                pts.get("tariff_seasons"), now, used_kwh,
                pts.get("tariff_default_rate"),
            )
        except Exception as exc:  # pragma: no cover - pricing must not stop tracking
            logger.debug("Rate resolve failed: %s", exc)
            return {}

    def _start_interval(self, slot: datetime, imp: float) -> None:
        self._s["interval_start"] = slot.timestamp()
        self._s["interval_start_import_wh"] = imp
        self._s["cur_interval_kwh"] = 0.0

    async def _persist(self) -> None:
        try:
            await set_app_config(self._db, _KEY, json.dumps(self._s))
        except Exception as exc:  # pragma: no cover
            logger.debug("DemandTracker persist failed: %s", exc)

    async def close_period_now(self, now: datetime | None = None) -> bool:
        """Close the running period immediately and start a fresh one.

        Used when the plan changes mid-period: the numbers accrued so far
        belong to the OUTGOING plan, so they are snapshotted under it before
        the new one starts. Without this, a switch would leave one period
        priced by two different tariffs.

        Returns True if a period was actually closed (False when none had
        started yet). Never raises — a failed close must not block the switch.
        """
        now = now or datetime.now()
        old_ps = self._s.get("period_start")
        if old_ps is None:
            return False
        try:
            await self._snapshot_closing_period(old_ps, now)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Closing the period on plan switch failed: %s", exc)
            return False
        self._s.update(self._blank())
        # The new period starts NOW, not at the next cycle day: the plan
        # changed today, so today's costs belong to the new plan.
        self._s["period_start"] = now.timestamp()
        await self._persist()
        return True

    async def _snapshot_closing_period(self, old_ps_ts: float, period_end: datetime) -> None:
        """At a cycle rollover, freeze the just-closed period's final tariff totals
        into ``billing_periods`` for the reporting/history view. Reuses the sensor
        formulas (single source of truth) so history matches the live values.

        Must never break live tracking — any failure is swallowed. Skipped when no
        tariff is configured (nothing worth recording)."""
        try:
            if not (
                self._billing.demand_config()
                or self._billing.bonus_config()
                or self._billing.charge_config()
                or (self._fixed and self._fixed.charges())
                # A dynamic plan's energy is the bill; record it even when no
                # surcharge is configured.
                or self._dynamic() is not None
            ):
                return
            from franklinwh_bridge.gateway.scheduler_sensors import snapshot

            # Value the closing state as of the period END so days == full length.
            vals = self.as_points(now=period_end)
            # Standing charges resolve their own period from ``now``, and
            # ``period_end`` is the NEXT period's start — value them at the
            # closing period's last instant or they'd price the wrong month.
            fixed_pts = (
                self._fixed.as_points(now=period_end - timedelta(seconds=1))
                if self._fixed
                else {}
            )
            merged = {**vals, **self._billing.as_points(), **fixed_pts}
            snap = snapshot(merged, period_end)

            def _f(x: Any) -> float:
                return round(float(x), 2) if isinstance(x, (int, float)) else 0.0

            demand_charge = _f(snap.get("demand.period_charge"))
            reward_credit = _f(snap.get("bonus.period_credit"))
            charge_cost = _f(snap.get("tariff.export_charge_cost"))
            # Standing charges for the full period (0 when none are configured).
            fixed_charges = _f(snap.get("fixed.period_total"))
            record = {
                "gateway_id": self._gw,
                "period_start": old_ps_ts,
                "period_end": period_end.timestamp(),
                "demand_peak_kw": _f(vals.get("demand_peak_kw")),
                "demand_charge": demand_charge,
                "reward_kwh": _f(vals.get("bonus_export_kwh")),
                "reward_credit": reward_credit,
                "charge_kwh": _f(vals.get("charge_export_kwh")),
                "charge_net_kwh": _f(snap.get("tariff.export_charge_net_kwh")),
                "charge_cost": charge_cost,
                "fixed_charges": fixed_charges,
                # Consumption now counts. Until the rate model landed, a
                # period's "net total" was surcharges only: demand, the
                # two-way export charge and standing charges, minus the export
                # bonus. The kWh you actually bought and sold — the bulk of a
                # real bill — were simply absent.
                "energy_cost": _f(vals.get("energy_import_cost")),
                "energy_credit": _f(vals.get("energy_export_credit")),
                **self._pricing_record(),
                "net_total": round(
                    demand_charge + charge_cost + fixed_charges
                    + _f(vals.get("energy_import_cost"))
                    # The export bonus window and the rate model's sell price
                    # are two ways of saying the same thing. Counting both
                    # credited evening export TWICE — AGL's 28c bonus window
                    # covers 17:00-21:00, and so does mid_peak.sell. The rate
                    # model wins once configured; the bonus window is the
                    # pre-rate-model way to express a time-varying feed-in.
                    - (0.0 if self._prices_export() else reward_credit)
                    - _f(vals.get("energy_export_credit")),
                    2,
                ),
                "created_at": period_end.timestamp(),
            }
            # Stamp WHO produced these numbers. Snapshotted, not joined at read
            # time: the service can be renamed, re-rated or retired later, and
            # a closed period must keep reading as what it actually was.
            #
            # Guarded separately because the whole method swallows exceptions:
            # a failure here would silently discard the ENTIRE period record,
            # trading a missing retailer name for a lost month of billing. The
            # numbers matter more than the label on them.
            try:
                plan = self._billing.plan() if self._billing else {}
                record.update({
                    "service_id": plan.get("service_id"),
                    "retailer": plan.get("retailer") or "",
                    "network": plan.get("network") or "",
                    "plan_version": int(plan.get("plan_version") or 1),
                })
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(
                    "Billing period %s recorded without supplier attribution: %s",
                    old_ps_ts, exc,
                )
            # #581: should an impossible total still get this far, the period is
            # kept for the record but flagged, so it never reads as a real bill.
            problem = closed_period_problem(record)
            if problem:
                record["unreliable"] = problem
                logger.error("Gateway %s: closing billing period marked not reliable (#581): %s",
                             self._gw, problem)
            await insert_billing_period(self._db, record)
        except Exception as exc:  # pragma: no cover - reporting must not break tracking
            logger.debug("billing-period snapshot failed: %s", exc)

    def _pricing_record(self) -> dict[str, Any]:
        """How the closing period's energy was priced, for billing history."""
        from franklinwh_bridge.gateway.dynamic_pricing import label

        live = float(self._s.get("live_priced_kwh") or 0.0)
        static = float(self._s.get("static_priced_kwh") or 0.0)
        dyn = self._dynamic()
        if live > 0 and static > 0:
            kind = "mixed"
        elif live > 0 or (dyn is not None and static == 0):
            kind = "dynamic"
        else:
            kind = "static"
        if kind == "static":
            lbl = ""
        elif dyn is not None:
            lbl = label(dyn)
        else:  # switched back to static before the close
            lbl = label(None)
        if kind == "mixed":
            lbl = f"Static + {lbl}"
        return {
            "pricing_kind": kind,
            "pricing_label": lbl,
            "unpriced_import_kwh": round(float(self._s.get("unpriced_import_kwh") or 0.0), 3),
            "unpriced_export_kwh": round(float(self._s.get("unpriced_export_kwh") or 0.0), 3),
        }

    def as_points(self, now: datetime | None = None) -> dict[str, float]:
        """Calculator outputs merged into the sensor snapshot. The sensors
        (scheduler_sensors) turn these into demand.*/bonus.* values."""
        now = now or datetime.now()
        # interval kWh → kW: multiply by (60 / interval_min). 30→×2, 15→×4, 60→×1.
        mult = 60.0 / self._interval_min()
        peak_kw = round(self._s["peak_kwh"] * mult, 3)
        # live current-interval running-average kW (accumulated ÷ elapsed hours)
        interval_kw = 0.0
        st = self._s["interval_start"]
        if st is not None:
            elapsed_h = max(1.0 / 3600.0, (now.timestamp() - st) / 3600.0)
            interval_kw = round(self._s["cur_interval_kwh"] / elapsed_h, 3)
        ps_ts = self._s["period_start"]
        days = 0.0                # days elapsed this period
        period_days = 0.0         # full length of the billing period (for the free allowance)
        if ps_ts is not None:
            ps = datetime.fromtimestamp(ps_ts)
            days = round(max(0.0, (now - ps).total_seconds() / 86400.0), 3)
            pe = _period_end(ps, self._cycle_day())
            period_days = round((pe - ps).total_seconds() / 86400.0, 3)
        # Export-charge free allowance = free_kwh_per_day × full-period days.
        ccfg = self._billing.charge_config() or {}
        free_kwh = round(float(ccfg.get("free_kwh_per_day") or 0.0) * period_days, 3)
        return {
            "demand_peak_kw": peak_kw,
            "demand_interval_kw": interval_kw,
            "demand_days_in_period": days,
            "demand_period_days": period_days,
            "energy_period_import_kwh": round(self._s.get("period_import_kwh", 0.0), 3),
            "energy_import_cost": round(self._s.get("import_cost", 0.0), 4),
            "energy_export_credit": round(self._s.get("export_credit", 0.0), 4),
            "energy_unpriced_import_kwh": round(self._s.get("unpriced_import_kwh", 0.0), 3),
            "energy_unpriced_export_kwh": round(self._s.get("unpriced_export_kwh", 0.0), 3),
            "bonus_export_kwh": round(self._s["bonus_export_wh"] / 1000.0, 3),
            "charge_export_kwh": round(self._s["charge_export_wh"] / 1000.0, 3),
            "charge_free_kwh": free_kwh,
        }
