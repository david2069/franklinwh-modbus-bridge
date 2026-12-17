"""#581: a corrupted counter reading must never reach a billing total, and the
totals it already poisoned are reset (this period) or flagged (closed periods)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from franklinwh_bridge.gateway.demand import DemandTracker, closed_period_problem
from franklinwh_bridge.modbus.sample import Sample

ALLDAY = {"months": [], "days": [], "start": "00:00", "end": "23:59"}
#: The owner's reading on 2026-12-13: a stray word (0x2F0C) in the top of the 64-bit
#: export counter, on top of about 11.8 kWh of real export.
CORRUPT_WH = 0x2F0C * 2**48 + 11_800.0


class Billing:
    def __init__(self, demand=None, bonus=None, charge=None):
        self._d, self._b, self._c = demand, bonus, charge

    def demand_config(self):
        return self._d

    def bonus_config(self):
        return self._b

    def charge_config(self):
        return self._c

    def as_points(self):
        return {}


def _billing():
    return Billing(
        demand={"window": ALLDAY, "rate": 0.5, "cycle_day": 1, "interval_min": 30,
                "charge_basis": "per_kw_day"},
        bonus={"window": ALLDAY, "rate": 0.1, "cycle_day": 1},
        charge={"window": ALLDAY, "rate": 0.01, "free_kwh_per_day": 0, "cycle_day": 1},
    )


def _s(dt: datetime, **points) -> Sample:
    return Sample(gateway_id="default", ts=dt.timestamp(), points=points, quality="ok")


T0 = datetime(2026, 12, 10, 12, 0)


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


async def _feed(t, readings, key="grid_export_wh", step=10):
    for i, v in enumerate(readings):
        await t.on_sample(_s(_at(i * step), **{key: v}))


# ── the guard ────────────────────────────────────────────────


async def test_the_owners_corrupt_export_reading_is_never_counted():
    t = DemandTracker(db=None, billing=_billing())
    await _feed(t, [10_000.0, 10_050.0, CORRUPT_WH, 10_150.0, 10_200.0])
    # 200 Wh of real export, nothing from the corrupt reading
    assert t._s["bonus_export_wh"] == 200.0
    assert t._s["charge_export_wh"] == 200.0
    assert t.as_points()["bonus_export_kwh"] == 0.2


async def test_a_spike_is_skipped_and_the_next_reading_counts_from_before_it():
    t = DemandTracker(db=None, billing=_billing())
    await _feed(t, [5_000.0, 5_000.0 + 500_000.0, 5_030.0])  # +500 kWh in 10 s
    assert t._s["bonus_export_wh"] == 30.0
    assert t._s["last_export_wh"] == 5_030.0


async def test_an_import_spike_reaches_neither_the_peak_nor_the_cost():
    t = DemandTracker(db=None, billing=_billing())
    await _feed(t, [1_000.0, 1_010.0, CORRUPT_WH, 1_030.0], key="grid_import_wh")
    assert t._s["period_import_kwh"] == 0.03
    assert t._s["cur_interval_kwh"] < 1.0
    # the next interval closes with the real energy only
    await t.on_sample(_s(_at(1800), grid_import_wh=1_100.0))
    assert t._s["peak_kwh"] < 1.0


async def test_a_new_level_that_keeps_coming_back_is_taken_without_counting_the_jump():
    t = DemandTracker(db=None, billing=_billing())
    jump = 1_000_000.0  # a counter that really moved (e.g. the aGate was swapped)
    await _feed(t, [2_000.0, jump, jump + 10, jump + 20, jump + 50])
    # three agreeing readings make the new level; only the 30 Wh after it counts
    assert t._s["last_export_wh"] == jump + 50
    assert t._s["bonus_export_wh"] == 30.0


async def test_a_corrupt_low_reading_then_the_real_one_counts_nothing_huge():
    t = DemandTracker(db=None, billing=_billing())
    await _feed(t, [9_000_000.0, 12.0, 9_000_010.0, 9_000_020.0, 9_000_030.0, 9_000_040.0])
    assert t._s["bonus_export_wh"] < 100.0


async def test_a_long_gap_allows_what_the_connection_could_carry_in_it():
    t = DemandTracker(db=None, billing=_billing())
    await t.on_sample(_s(_at(0), grid_export_wh=0.0))
    await t.on_sample(_s(_at(6 * 3600), grid_export_wh=60_000.0))  # 60 kWh in 6 h
    assert t._s["bonus_export_wh"] == 60_000.0


# ── repair of this period's totals ───────────────────────────


def _poisoned_state(start: datetime) -> dict:
    t = DemandTracker(db=None, billing=_billing())
    s = t._blank()
    s.update({
        "period_start": start.timestamp(),
        "bonus_export_wh": CORRUPT_WH,
        "charge_export_wh": CORRUPT_WH,
        "export_credit": CORRUPT_WH / 1000 * 0.07,
        "period_import_kwh": 150.0,
        "import_cost": 45.0,
        "last_export_wh": 11_800.0,
        "last_import_wh": 900_000.0,
    })
    return s


async def test_repair_resets_only_the_poisoned_direction_and_says_so():
    start = datetime(2026, 12, 2)
    t = DemandTracker(db=None, billing=_billing())
    t._s = _poisoned_state(start)
    assert t.repair_running_totals((start + timedelta(days=15)).timestamp())
    assert t._s["bonus_export_wh"] == 0.0 and t._s["export_credit"] == 0.0
    assert t._s["period_import_kwh"] == 150.0 and t._s["import_cost"] == 45.0  # kept
    [r] = t.repairs
    assert r["group"] == "export"
    assert "bonus_export_wh" in r["reason"]
    # a second pass finds nothing more to do
    assert not t.repair_running_totals((start + timedelta(days=15)).timestamp())
    assert len(t.repairs) == 1


async def test_believable_totals_are_left_alone():
    start = datetime(2026, 12, 2)
    t = DemandTracker(db=None, billing=_billing())
    s = _poisoned_state(start)
    s.update({"bonus_export_wh": 250_000.0, "charge_export_wh": 250_000.0, "export_credit": 20.0})
    t._s = s
    assert not t.repair_running_totals((start + timedelta(days=15)).timestamp())
    assert t.repairs == []


# ── load(): stored state and closed periods ──────────────────


def _period_row(start: datetime, end: datetime, **over) -> dict:
    row = {"gateway_id": "default", "period_start": start.timestamp(),
           "period_end": end.timestamp(), "net_total": 47.59, "energy_cost": 40.0,
           "reward_kwh": 30.0, "created_at": end.timestamp()}
    row.update(over)
    return row


async def test_load_repairs_the_stored_period_and_flags_a_poisoned_closed_one(tmp_path):
    from franklinwh_bridge.store.db import (
        get_billing_periods,
        init_db,
        insert_billing_period,
        set_app_config,
    )

    db = await init_db(tmp_path / "b.db")
    try:
        nov1, nov2, dec2 = datetime(2026, 11, 1), datetime(2026, 11, 2), datetime(2026, 12, 2)
        await insert_billing_period(db, _period_row(nov1, nov2))
        await insert_billing_period(db, _period_row(
            nov2, dec2, net_total=5415425720046608.0, energy_cost=5415425720046560.0,
            reward_kwh=3390084619503152.5))
        await set_app_config(db, "demand_state", json.dumps(_poisoned_state(dec2)))

        t = DemandTracker(db=db, billing=_billing())
        await t.load()

        assert t._s["bonus_export_wh"] == 0.0 and [r["group"] for r in t.repairs] == ["export"]
        rows = {datetime.fromtimestamp(r["period_start"]).date().day: r
                for r in await get_billing_periods(db, "default")}
        assert rows[1]["unreliable"] == ""                      # the good period is untouched
        assert "#581" in rows[2]["unreliable"]
        assert rows[2]["net_total"] == 5415425720046608.0       # kept for the record
        # the repair was saved: a fresh load finds nothing to do
        t2 = DemandTracker(db=db, billing=_billing())
        await t2.load()
        assert t2._s["bonus_export_wh"] == 0.0 and len(t2.repairs) == 1
    finally:
        await db.close()


async def test_a_closing_period_with_an_impossible_total_is_stored_flagged(tmp_path):
    from franklinwh_bridge.store.db import get_billing_periods, init_db

    db = await init_db(tmp_path / "c.db")
    try:
        t = DemandTracker(db=db, billing=_billing())
        await t.on_sample(_s(datetime(2026, 12, 10, 12), grid_export_wh=0.0))
        t._s["bonus_export_wh"] = CORRUPT_WH   # as if it got past (it no longer can)
        await t.on_sample(_s(datetime(2027, 1, 2, 12), grid_export_wh=0.0))
        [row] = await get_billing_periods(db, "default")
        assert "#581" in row["unreliable"]
    finally:
        await db.close()


def test_closed_period_problem_names_the_impossible_columns():
    p = _period_row(datetime(2026, 11, 2), datetime(2026, 12, 2),
                    net_total=5415425720046608.0, reward_kwh=3390084619503152.5)
    why = closed_period_problem(p)
    assert "net_total" in why and "reward_kwh" in why and "30 days" in why
    assert closed_period_problem(_period_row(datetime(2026, 11, 1), datetime(2026, 11, 2))) == ""
