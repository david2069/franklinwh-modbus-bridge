"""Auto-notify triggers (owner, 2026-11-13): the Direct Connect bridge's rows, defaults and
wording, and off-grid with how long the battery lasts at current usage."""

from __future__ import annotations

import json

import pytest

from franklinwh_bridge import notify_triggers as nt
from franklinwh_bridge.actionable import _TEMPLATES

ON = {"connection_state": "Connected", "soc": 40.0, "wh_available": 6800, "home_load_ext": 1200}
OFF = {**ON, "connection_state": "Disconnected"}


def cfg(**changes) -> dict:
    return nt.apply(nt.merged(None), {"triggers": changes})


def test_rows_and_defaults_match_the_direct_connect_bridge():
    c = nt.merged(None)
    # DC's rows, plus two of ours the owner asked for (2026-11-17, 2026-12-05), off by default.
    assert list(c["triggers"]) == [
        "aGate_offline", "off_grid", "dispatch", "soc_low", "soc_full", "solar_short",
        "bridge", "mode_change", "reserve_change", "schedule_failed", "schedule_missed",
        "schedule_aborted", "schedule_no_reply"]
    on = {k for k, t in c["triggers"].items() if t["enabled"]}
    assert on == {"aGate_offline", "off_grid", "dispatch", "bridge", "mode_change",
                  "schedule_failed", "schedule_missed", "schedule_no_reply"}
    assert c["triggers"]["soc_low"]["threshold"] == 20
    assert c["triggers"]["soc_full"]["threshold"] == 100
    assert all(t["target"] == {"type": "all"} for t in c["triggers"].values())


def test_off_grid_says_how_long_the_battery_lasts_at_current_usage():
    out = nt.evaluate(ON, OFF, nt.merged(None))
    assert out == [("off_grid", {"metrics": "SoC 40%, stored 6.8 kWh, home 1.2 kW — "
                                             "about 5 h 40 min left at current usage"})]
    _, msg = _TEMPLATES.render("off_grid", gateway="Shed", **out[0][1])
    assert msg == ("Gateway went OFF-GRID [Shed] — running on battery: SoC 40%, stored 6.8 kWh, "
                   "home 1.2 kW — about 5 h 40 min left at current usage.")


def test_off_grid_estimate_uses_net_draw_like_the_direct_connect_bridge():
    # Solar is taken off the home load: 6.8 kWh at 1.2 − 0.4 kW = 8 h 30 min.
    assert nt.off_grid_metrics({**OFF, "total_solar": 400}) == (
        "SoC 40%, stored 6.8 kWh, home 1.2 kW, solar 0.4 kW — about 8 h 30 min left at "
        "current usage")
    assert nt.off_grid_metrics({**OFF, "total_solar": 1500}) == (
        "SoC 40%, stored 6.8 kWh, home 1.2 kW, solar 1.5 kW — solar is covering the home")


def test_off_grid_shows_only_what_was_read():
    assert nt.off_grid_metrics({**OFF, "wh_available": None}) == "SoC 40%, home 1.2 kW"
    assert nt.off_grid_metrics({"connection_state": "Disconnected"}) == "no live readings"


def test_back_on_grid():
    assert nt.evaluate(OFF, ON, nt.merged(None)) == [("on_grid", {})]


def test_first_poll_and_unknown_state_announce_nothing():
    assert nt.evaluate(None, OFF, nt.merged(None)) == []
    assert nt.evaluate({"soc": 40}, OFF, nt.merged(None)) == []


def test_mode_change_from_the_app_is_announced():
    # #559: Storm Hedge switched Self-Consumption -> Emergency Backup and back, unflagged.
    sc = {**ON, "mode_name": "Self-Consumption", "active_reserve_pct": 20}
    eb = {**ON, "mode_name": "Emergency Backup", "active_reserve_pct": 100}
    assert nt.evaluate(sc, eb, nt.merged(None)) == [
        ("mode_change", {"from": "Self-Consumption", "to": "Emergency Backup"})]
    both = cfg(reserve_change={"enabled": True})
    assert nt.evaluate(eb, sc, both) == [
        ("mode_change", {"from": "Emergency Backup", "to": "Self-Consumption"}),
        ("reserve_change", {"from": 100, "to": 20, "mode": "Self-Consumption"})]
    assert nt.evaluate(sc, sc, both) == []
    assert nt.evaluate(sc, eb, cfg(mode_change={"enabled": False})) == []


def test_unknown_or_missing_mode_announces_nothing():
    sc = {**ON, "mode_name": "Self-Consumption"}
    for other in ({**ON, "mode_name": "Unknown (9)"}, ON, {**ON, "mode_name": ""}):
        assert nt.evaluate(sc, other, nt.merged(None)) == []
        assert nt.evaluate(other, sc, nt.merged(None)) == []


async def test_a_partial_poll_keeps_the_mode(tmp_path):
    t = nt.Triggers.__new__(nt.Triggers)
    t._prev, t.cfg, fired = {}, nt.merged(None), []

    async def fire(event, gateway, **values):
        fired.append((event, values))
    t.fire = fire
    await t.on_points("gw", "Home", {**ON, "mode_name": "Self-Consumption"})
    await t.on_points("gw", "Home", {"soc": 41.0})  # mode not read this poll
    await t.on_points("gw", "Home", {**ON, "mode_name": "Emergency Backup"})
    assert fired == [("mode_change", {"from": "Self-Consumption", "to": "Emergency Backup"})]


def test_switched_off_trigger_and_master_send_nothing():
    assert nt.evaluate(ON, OFF, cfg(off_grid={"enabled": False})) == []
    off = nt.apply(nt.merged(None), {"master": False})
    assert nt.evaluate(ON, OFF, off) == []


def test_soc_thresholds_fire_once_on_crossing():
    c = cfg(soc_low={"enabled": True, "threshold": 30}, soc_full={"enabled": True, "threshold": 90})
    assert nt.evaluate({"soc": 31}, {"soc": 29.6}, c) == [("soc_low", {"threshold": 30, "soc": 30})]
    assert nt.evaluate({"soc": 29}, {"soc": 28}, c) == []
    assert nt.evaluate({"soc": 89}, {"soc": 90}, c) == [("soc_full", {"threshold": 90, "soc": 90})]
    # Off by default.
    assert nt.evaluate({"soc": 25}, {"soc": 15}, nt.merged(None)) == []


@pytest.mark.parametrize("patch", [
    {"triggers": {"nope": {"enabled": True}}},
    {"triggers": {"off_grid": {"enabled": "yes"}}},
    {"triggers": {"off_grid": {"threshold": 5}}},
    {"triggers": {"soc_low": {"threshold": 101}}},
    {"triggers": {"soc_low": {"target": {"type": "role", "role": "admin"}}}},
    {"triggers": {"soc_low": {"target": {"type": "device", "ids": []}}}},
    {"master": "on"},
])
def test_a_bad_save_is_refused(patch):
    with pytest.raises(ValueError):
        nt.apply(nt.merged(None), patch)


def test_saved_config_round_trips_and_ignores_junk():
    c = cfg(soc_low={"enabled": True, "threshold": 15,
                     "target": {"type": "device", "ids": ["d1"]}})
    back = nt.merged(json.loads(json.dumps(nt.stored(c))))
    assert back == c
    junk = {"master": "x", "triggers": {"gone": {}, "soc_low": {"threshold": True,
                                                              "target": {"type": "x"}}}}
    assert nt.merged(junk) == nt.merged(None)


def test_stats_count_both_directions():
    rows = [("off_grid", 3, 100.0), ("on_grid", 2, 200.0), ("bridge_stopped", 1, 50.0)]
    assert nt.stats_by_trigger(rows) == {"off_grid": {"count": 5, "last_ts": 200.0},
                                         "bridge": {"count": 1, "last_ts": 50.0}}


def test_every_event_renders_with_its_variables():
    for e in nt.EVENTS:
        title, msg = _TEMPLATES.render(e.key, gateway="Shed", **{v: "x" for v in e.variables})
        assert "{" not in title + msg, e.key


def test_asks_send_to_is_kept_checked_and_defaults_to_all():
    from franklinwh_bridge.notify_triggers import apply, merged, stored

    cfg = merged(None)
    assert cfg["asks"]["alert"]["target"] == {"type": "all"}
    cfg = apply(cfg, {"asks": {"alert": {"target": {"type": "device", "ids": ["d1"]}}}})
    again = merged(stored(cfg))
    assert again["asks"]["alert"]["target"] == {"type": "device", "ids": ["d1"]}
    for bad in ({"nope": {"target": {"type": "all"}}},
                {"alert": {"target": {"type": "device", "ids": []}}}):
        try:
            apply(cfg, {"asks": bad})
        except ValueError:
            continue
        raise AssertionError(bad)


async def test_solar_wont_fill_is_sent_once_a_day_from_ten(tmp_path):
    from datetime import datetime

    from franklinwh_bridge.notify_triggers import Triggers
    from franklinwh_bridge.store.db import init_db

    db = await init_db(tmp_path / "t.db")
    sent = []
    trg = Triggers(db, None)

    async def fire(event, **kw):
        sent.append((event, kw))
        return 1

    trg.fire = fire
    day = datetime(2026, 11, 17, 11, 0)
    SUN = {"forecast_kw_now": 2.5, "solar_kw_now": 1.8}  # daylight, solar generating
    assert await trg.on_solar("gw", "Home", 3.1, 6.4, day, **SUN) is False  # off by default
    trg.cfg["triggers"]["solar_short"]["enabled"] = True
    nine = day.replace(hour=9)
    assert await trg.on_solar("gw", "Home", 3.1, 6.4, nine, **SUN) is False  # before 10
    assert await trg.on_solar("gw", "Home", 8.0, 6.4, day, **SUN) is False      # it will fill
    assert await trg.on_solar("gw", "Home", 3.1, 6.4, day, **SUN) is True
    assert sent == [("solar_short", {"gateway": "Home", "solar_left": "3.1", "to_full": "6.4"})]
    two_pm = day.replace(hour=14)
    assert await trg.on_solar("gw", "Home", 2.0, 6.4, two_pm, **SUN) is False  # once a day
    assert await trg.on_solar("gw", "Home", 2.0, 6.4, datetime(2026, 11, 18, 10, 30),
                              **SUN) is True
    # #518: not after sunset, nor once solar has stopped.
    trg._solar_sent.clear()
    evening = day.replace(hour=19)
    assert await trg.on_solar("gw", "Home", 0.2, 5.7, evening,
                              forecast_kw_now=0.0, solar_kw_now=0.0) is False
    assert await trg.on_solar("gw", "Home", 0.2, 5.7, day.replace(hour=17),
                              forecast_kw_now=0.6, solar_kw_now=0.0) is False
    assert await trg.on_solar("gw", "Home", 0.2, 5.7, day.replace(hour=17), **SUN) is True
    await db.close()
