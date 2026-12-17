"""SQLite config store with WAL mode and forward-only migrations."""

from __future__ import annotations

import contextlib
import json
import logging
import time
from pathlib import Path
from typing import Any

import aiosqlite

logger = logging.getLogger(__name__)

#: Supported gateway device types and what they can do. A Meter Adaptor Collar
#: measures; it has no battery to command and exposes a fraction of the aGate's
#: SunSpec models, so "missing" models are normal for it rather than a fault.
DEVICE_TYPES = {
    "agate": {"label": "aGate X", "battery": True},
    "mac1": {"label": "MAC-1 (Meter Adaptor Collar)", "battery": False},
}


def device_is_battery_capable(device_type: str | None) -> bool:
    """False for metering-only devices — they can't accept a battery command."""
    return bool(DEVICE_TYPES.get(device_type or "agate", DEVICE_TYPES["agate"])["battery"])


#: Description given to a gateway row that exists but has no address yet.
UNCONFIGURED_DESCRIPTION = "Not configured — set the aGate address (Edit)"


def gateway_is_unconfigured(row: dict[str, Any] | None) -> bool:
    """True for a real (non-mock) gateway with no host: it cannot be started.

    The default gateway is created this way when no host is configured, rather
    than pointed at a made-up address it would poll forever.
    """
    if row is None:
        return False
    return not row.get("mock") and not str(row.get("host") or "").strip()


#: Must equal the highest key in MIGRATIONS. It is not derived from the dict
#: because it is also what backup manifests are stamped with and what restore
#: compares against — a value that silently follows the code would let a backup
#: claim whatever schema happened to be loaded when it was written.
CURRENT_SCHEMA_VERSION = 73

MIGRATIONS: dict[int, str] = {
    73: """
    -- A closed billing period whose figures are impossible (#581): the reason, or ''.
    -- Kept for the record, left out of totals and charts. Added by
    -- MIGRATION_COLUMNS[73] (safe to re-apply).
    SELECT 1;
    """,
    72: """
    -- A gateway's Modbus client paused until a time (#554): pause_until (epoch s),
    -- pause_reason, pause_by. Added by MIGRATION_COLUMNS[72] (safe to re-apply).
    SELECT 1;
    """,
    71: """
    -- A mock gateway's number of aPowers, 1-3 (owner 2026-12-04, #296). Added by
    -- MIGRATION_COLUMNS[71] (safe to re-apply). A real gateway reads its own.
    SELECT 1;
    """,
    70: """
    -- Schedule date range (as DC's Advanced…): a recurring entry runs only from
    -- start_date to end_date (YYYY-MM-DD, inclusive). NULL = open-ended. The two
    -- columns are added by MIGRATION_COLUMNS[70] (safe to re-apply).
    SELECT 1;
    """,
    69: """
    -- Schedule occurrences already finished (#231): Stop, an exit condition, a time
    -- limit or a release inside an open window. One row per target; occurrence is
    -- the start of the window or fire it applies to, so a restart inside that window
    -- does not fire it again and a later window is not blocked.
    CREATE TABLE IF NOT EXISTS schedule_done (
        tkey       TEXT PRIMARY KEY,
        entry_id   TEXT NOT NULL,
        occurrence TEXT NOT NULL
    );
    """,
    68: """
    -- Scheduled health check (#296 item 51). health_daily: one row per gateway per
    -- site day, kept for good (the 30-day purges don't touch it), read at the end
    -- of the day; gateway_id '' is the bridge itself (its log counts). ts is when
    -- the counters were read: normally just after midnight, later if the bridge
    -- was down then. health_reports: the daily (and later weekly) reports, body
    -- JSON, kept 400 days.
    CREATE TABLE IF NOT EXISTS health_daily (
        gateway_id            TEXT NOT NULL,
        day                   TEXT NOT NULL,
        ts                    REAL NOT NULL,
        soh                   REAL,
        wh_rating             REAL,
        wh_available          REAL,
        soc                   REAL,
        battery_charged_wh    REAL,
        battery_discharged_wh REAL,
        grid_import_wh        REAL,
        grid_export_wh        REAL,
        solar_wh              REAL,
        inverter_out_wh       REAL,
        inverter_in_wh        REAL,
        alerts                INTEGER,
        alarms                INTEGER,
        log_warnings          INTEGER,
        log_errors            INTEGER,
        PRIMARY KEY (gateway_id, day)
    );
    CREATE TABLE IF NOT EXISTS health_reports (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        kind     TEXT NOT NULL,
        period   TEXT NOT NULL,
        ts       REAL NOT NULL,
        level    TEXT NOT NULL,
        headline TEXT NOT NULL,
        body     TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_health_reports ON health_reports (kind, ts);
    """,
    67: """
    -- A notification device's type (phone, tablet, tv, speaker, other), chosen in the Add
    -- dialog as in the Direct Connect bridge; the column is added by MIGRATION_COLUMNS[67].
    -- Devices saved on 0.2.55/0.2.56 get a type from their service name.
    UPDATE notify_devices SET kind = CASE
        WHEN service LIKE '%ipad%' OR service LIKE '%tablet%' THEN 'tablet'
        WHEN service LIKE 'mobile_app_%' THEN 'phone'
        ELSE 'other' END
     WHERE kind = 'other';
    """,
    66: """
    -- Phone notifications with buttons (#296 item 48), through franklinwh-ha-notify.
    -- notify_ledger and notify_requests are that library's SCHEMA (version 2),
    -- copied here so this migration never changes with the library. notify_devices
    -- is ours: one HA notify service on one HA instance, with an alias.
    CREATE TABLE IF NOT EXISTS notify_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        direction TEXT NOT NULL,
        event TEXT NOT NULL,
        gateway TEXT,
        request_id TEXT,
        status TEXT,
        title TEXT,
        message TEXT,
        delivered INTEGER,
        total INTEGER,
        detail TEXT
    );
    CREATE INDEX IF NOT EXISTS notify_ledger_ts ON notify_ledger (ts);
    CREATE TABLE IF NOT EXISTS notify_requests (
        id TEXT PRIMARY KEY,
        event TEXT NOT NULL,
        gateway TEXT,
        buttons TEXT NOT NULL,
        expires_at REAL NOT NULL,
        meta TEXT,
        used INTEGER NOT NULL DEFAULT 0,
        answer_verb TEXT,
        answer_reply TEXT
    );
    CREATE TABLE IF NOT EXISTS notify_devices (
        id          TEXT PRIMARY KEY,
        alias       TEXT NOT NULL,
        instance_id TEXT NOT NULL,
        service     TEXT NOT NULL,
        enabled     INTEGER NOT NULL DEFAULT 1,
        created_at  REAL NOT NULL DEFAULT 0,
        updated_at  REAL NOT NULL DEFAULT 0,
        UNIQUE (instance_id, service)
    );
    """,
    65: """
    -- Home load register choice restored (#35; owner, 2026-11-03: it stays until
    -- per-vendor/firmware quirks exist). Migration 64 (0.2.53) dropped it; the
    -- column is re-added by MIGRATION_COLUMNS[65] as 'standard' (15506), so a
    -- gateway that was on 'high_res' before 0.2.53 needs it chosen again.
    SELECT 1;
    """,
    64: """
    -- Was (0.2.53): drop gateways.home_load_source. Now a no-op, so an install
    -- updating from before 0.2.53 keeps its choice; 0.2.53 installs get the
    -- column back from migration 65.
    SELECT 1;
    """,
    63: """
    -- The designated default gateway (#296 item 43): always listed first, and
    -- the page opens on it. A designation only: the gateway with ID 'default'
    -- keeps its HA identity whichever gateway is designated. Marks the first
    -- gateway in today's order when none is marked yet.
    UPDATE gateways SET is_default = 1
     WHERE id = (SELECT id FROM gateways ORDER BY display_order, id LIMIT 1)
       AND NOT EXISTS (SELECT 1 FROM gateways WHERE is_default = 1);
    """,
    62: """
    -- Modbus write audit trail (#342 part 1): every SunSpec write as sent and
    -- as answered. values = JSON list of the raw register words (int16).
    CREATE TABLE IF NOT EXISTS modbus_writes (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ts         REAL NOT NULL,
        gateway_id TEXT NOT NULL DEFAULT '',
        initiator  TEXT NOT NULL DEFAULT '',
        address    INTEGER NOT NULL,
        "values"   TEXT NOT NULL DEFAULT '[]',
        result     TEXT NOT NULL,             -- ok | error
        detail     TEXT                       -- the error, e.g. "Modbus exception 3 ..."
    );
    CREATE INDEX IF NOT EXISTS idx_modbus_writes_ts ON modbus_writes (ts);
    """,
    61: """
    -- Critical alerts (#324; shared spec with the DC bridge, its #271).
    --   kind 'event':     open until acknowledged
    --   kind 'condition': active until resolved_ts; the ack stops the modal only
    -- Repeats of an open event within 10 min merge: count + 1, last_ts moves.
    CREATE TABLE IF NOT EXISTS alerts (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        gateway_id  TEXT NOT NULL DEFAULT '',
        kind        TEXT NOT NULL CHECK (kind IN ('event','condition')),
        severity    TEXT NOT NULL CHECK (severity IN ('warning','critical')),
        code        TEXT NOT NULL,
        title       TEXT NOT NULL,
        message     TEXT NOT NULL DEFAULT '',
        opened_ts   REAL NOT NULL,
        last_ts     REAL NOT NULL,
        count       INTEGER NOT NULL DEFAULT 1,
        resolved_ts REAL,
        acked_by    TEXT,
        acked_ts    REAL
    );
    CREATE INDEX IF NOT EXISTS idx_alerts_open ON alerts (acked_ts, resolved_ts);
    CREATE INDEX IF NOT EXISTS idx_alerts_code ON alerts (gateway_id, code);
    -- Outbox: one row per alert and channel ('ha', 'push', ...).
    --   status 'pending' | 'delivered' | 'failed' | 'skipped'
    CREATE TABLE IF NOT EXISTS alert_deliveries (
        alert_id     INTEGER NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
        channel      TEXT NOT NULL,
        status       TEXT NOT NULL DEFAULT 'pending',
        attempts     INTEGER NOT NULL DEFAULT 0,
        delivered_ts REAL,
        last_error   TEXT,
        PRIMARY KEY (alert_id, channel)
    );
    """,
    60: """
    -- Battery power rating evidence per gateway and direction (#133, #134).
    -- Force commands are sized against a rating only once it is trusted:
    -- calibrated by the owner, or Model 702 confirmed by an observed peak.
    CREATE TABLE IF NOT EXISTS battery_ratings (
        gateway_id          TEXT NOT NULL,
        direction           TEXT NOT NULL,      -- charge | discharge
        m702_w              INTEGER,
        peak_w              INTEGER,
        peak_at             REAL,
        calibrated_w        INTEGER,
        calibrated_at       REAL,
        contradicted_at     REAL,
        contradicted_reason TEXT,
        PRIMARY KEY (gateway_id, direction)
    );
    """,
    59: """
    -- Dynamic (live) tariffs (#89 part B). A closed billing period records HOW
    -- its energy was priced, so history can say "Wholesale (live)" rather than
    -- read like a static plan, and how much energy had NO price (a live price
    -- was missing, a gap over an hour, or a static plan's uncovered hour).
    --   pricing_kind:  'static' | 'dynamic' | 'mixed' (both within one period)
    --   pricing_label: e.g. 'Wholesale (live) · AEMO NEM NSW1'
    -- The columns are added by MIGRATION_COLUMNS[59] first, so a re-run is
    -- safe; the rows written before this keep the defaults ('static', 0 kWh).
    SELECT 1;
    """,
    58: """
    -- Interim REST API access (#99): an 'api' role (view + control, REST only)
    -- and an account expiry date. The role CHECK from migration 32 can only be
    -- widened by rebuilding the table (SQLite has no ALTER CONSTRAINT). Every
    -- row, id and password hash is copied as-is; nothing references users by
    -- foreign key, and the only index is UNIQUE(username)'s automatic one.
    -- expires_at (epoch seconds, NULL = never) is added beforehand by
    -- MIGRATION_COLUMNS, so a re-run copies it rather than dropping it.
    DROP TABLE IF EXISTS users_v58;
    CREATE TABLE users_v58 (
        id            TEXT PRIMARY KEY,
        username      TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        role          TEXT NOT NULL DEFAULT 'viewer'
                        CHECK (role IN ('admin','user','viewer','api')),
        enabled       INTEGER NOT NULL DEFAULT 1,
        created_at    REAL NOT NULL DEFAULT 0,
        updated_at    REAL NOT NULL DEFAULT 0,
        last_login_at REAL,
        expires_at    REAL
    );
    INSERT INTO users_v58 (id, username, password_hash, role, enabled, created_at,
                           updated_at, last_login_at, expires_at)
        SELECT id, username, password_hash, role, enabled, created_at,
               updated_at, last_login_at, expires_at FROM users;
    DROP TABLE users;
    ALTER TABLE users_v58 RENAME TO users;
    """,
    57: """
    -- Link health per gateway per hour (design PR #57 §5.4, Phase 0b). The
    -- baseline Phase 2 is measured against; read-only instrumentation.
    -- Request rows: kind = model_read|vreg_read|write|connect|probe|diag,
    -- path = the code path that sent it. One 'link' row per gateway-hour
    -- (path '') carries the connection-level columns. A restart inside an
    -- hour leaves two rows for it (the first partial = 1); readers sum.
    -- See franklinwh_bridge/gateway/link_stats.py for every column.
    CREATE TABLE IF NOT EXISTS link_stats (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        gateway_id        TEXT NOT NULL,
        hour_start        REAL NOT NULL,
        kind              TEXT NOT NULL,
        path              TEXT NOT NULL DEFAULT '',
        partial           INTEGER NOT NULL DEFAULT 0,
        count             INTEGER,
        ok                INTEGER,
        empty             INTEGER,
        timeout_no_reply  INTEGER,
        timeout_closed    INTEGER,
        error             INTEGER,
        error_classes     TEXT,
        lat_p50_ms        REAL,
        lat_p95_ms        REAL,
        lat_max_ms        REAL,
        conns_opened      TEXT,
        reconnects        INTEGER,
        reconnects_failed INTEGER,
        rescans           INTEGER,
        rescans_failed    INTEGER,
        rescan_max_ms     REAL,
        lib_retries       INTEGER,
        max_consec_fail   INTEGER,
        newest_good_age_s REAL,
        polls             INTEGER,
        cache_polls       INTEGER,
        overlaps          INTEGER,
        overlap_pairs     TEXT,
        max_in_flight     INTEGER,
        max_established   INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_link_stats_gw_hour ON link_stats (gateway_id, hour_start);
    """,
    1: """
    CREATE TABLE IF NOT EXISTS schema_version (
        version INTEGER PRIMARY KEY,
        applied_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS gateways (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        host TEXT NOT NULL,
        port INTEGER NOT NULL DEFAULT 502,
        unit_id INTEGER NOT NULL DEFAULT 1,
        enabled INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS gateway_state (
        gateway_id TEXT PRIMARY KEY REFERENCES gateways(id),
        conn_state TEXT NOT NULL DEFAULT 'disconnected',
        last_ok_ts REAL,
        last_error TEXT
    );

    CREATE TABLE IF NOT EXISTS device_models (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        gateway_id TEXT NOT NULL REFERENCES gateways(id),
        model_id INTEGER NOT NULL,
        label TEXT,
        captured_at REAL NOT NULL,
        hash TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS device_points (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        model_db_id INTEGER NOT NULL REFERENCES device_models(id),
        point_name TEXT NOT NULL,
        type TEXT,
        unit TEXT,
        addr INTEGER,
        writable INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS entity_map (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        point_id INTEGER NOT NULL REFERENCES device_points(id),
        ha_component TEXT NOT NULL,
        ha_config_json TEXT NOT NULL DEFAULT '{}',
        enabled INTEGER NOT NULL DEFAULT 1
    );

    CREATE TABLE IF NOT EXISTS mqtt_config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        host TEXT NOT NULL DEFAULT 'localhost',
        port INTEGER NOT NULL DEFAULT 1883,
        username TEXT,
        password TEXT,
        tls_mode TEXT NOT NULL DEFAULT 'off'
    );

    CREATE TABLE IF NOT EXISTS app_config (
        key TEXT PRIMARY KEY,
        value TEXT
    );

    CREATE TABLE IF NOT EXISTS metric_samples (
        gateway_id TEXT NOT NULL,
        point_id TEXT NOT NULL,
        ts REAL NOT NULL,
        value REAL,
        quality TEXT NOT NULL DEFAULT 'ok'
    );

    CREATE INDEX IF NOT EXISTS idx_metric_samples_ts
        ON metric_samples(gateway_id, point_id, ts);

    CREATE TABLE IF NOT EXISTS startup_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        event TEXT NOT NULL,
        detail TEXT
    );
    """,
    2: """
    ALTER TABLE device_points ADD COLUMN label TEXT;
    ALTER TABLE device_points ADD COLUMN description TEXT;
    ALTER TABLE device_points ADD COLUMN scale_factor TEXT;
    ALTER TABLE device_points ADD COLUMN symbols_json TEXT;
    ALTER TABLE device_points ADD COLUMN access TEXT NOT NULL DEFAULT 'R';
    ALTER TABLE device_points ADD COLUMN size INTEGER;
    """,
    3: """
    ALTER TABLE mqtt_config ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE mqtt_config ADD COLUMN client_id TEXT NOT NULL DEFAULT 'franklinwh_bridge';
    ALTER TABLE mqtt_config ADD COLUMN qos INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE mqtt_config ADD COLUMN retain_discovery INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE mqtt_config ADD COLUMN topic_prefix TEXT NOT NULL DEFAULT 'franklinwh';
    ALTER TABLE mqtt_config ADD COLUMN discovery_prefix TEXT NOT NULL DEFAULT 'homeassistant';
    INSERT OR IGNORE INTO mqtt_config (id) VALUES (1);
    """,
    4: """
    CREATE TABLE IF NOT EXISTS control_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        event TEXT NOT NULL,
        action TEXT,
        power_w INTEGER,
        detail TEXT,
        hw_state_json TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_control_log_ts ON control_log(ts);

    CREATE TABLE IF NOT EXISTS control_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        active INTEGER NOT NULL DEFAULT 0,
        action TEXT NOT NULL DEFAULT '',
        power_w INTEGER NOT NULL DEFAULT 0,
        started_at REAL NOT NULL DEFAULT 0,
        watchdog_s INTEGER NOT NULL DEFAULT 3600,
        updated_at REAL NOT NULL DEFAULT 0
    );
    INSERT OR IGNORE INTO control_state (id) VALUES (1);
    """,
    5: """
    CREATE TABLE IF NOT EXISTS metrics (
        ts REAL NOT NULL,
        battery_w REAL,
        grid_w REAL,
        solar_w REAL,
        home_w REAL,
        soc REAL
    );
    CREATE INDEX IF NOT EXISTS idx_metrics_ts ON metrics(ts);
    """,
    6: """
    CREATE TABLE IF NOT EXISTS pics_compliance (
        model_id    INTEGER NOT NULL,
        point_name  TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'U',
        notes       TEXT,
        updated_at  REAL NOT NULL,
        PRIMARY KEY (model_id, point_name)
    );
    """,
    7: """
    CREATE TABLE IF NOT EXISTS operational_stats (
        id          INTEGER PRIMARY KEY CHECK (id = 1),
        started_at  REAL NOT NULL,
        polls_ok    INTEGER NOT NULL DEFAULT 0,
        polls_stale INTEGER NOT NULL DEFAULT 0,
        polls_error INTEGER NOT NULL DEFAULT 0,
        samples_recorded INTEGER NOT NULL DEFAULT 0,
        samples_rejected INTEGER NOT NULL DEFAULT 0,
        sanitizations    INTEGER NOT NULL DEFAULT 0,
        conn_drops       INTEGER NOT NULL DEFAULT 0,
        conn_recoveries  INTEGER NOT NULL DEFAULT 0,
        mqtt_sent        INTEGER NOT NULL DEFAULT 0,
        last_poll_ts     REAL,
        last_error       TEXT,
        updated_at       REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS metrics_archive (
        ts           REAL NOT NULL,
        battery_w    REAL,
        grid_w       REAL,
        solar_w      REAL,
        home_w       REAL,
        soc          REAL,
        sample_count INTEGER NOT NULL DEFAULT 1
    );
    CREATE INDEX IF NOT EXISTS idx_metrics_archive_ts
        ON metrics_archive(ts);
    """,
    # v8 is applied via Python code in run_migrations (needs entity import)
    8: """
    CREATE TABLE IF NOT EXISTS publishing_groups (
        slug        TEXT PRIMARY KEY,
        name        TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        enabled     INTEGER NOT NULL DEFAULT 1,
        is_default  INTEGER NOT NULL DEFAULT 1,
        sort_order  INTEGER NOT NULL DEFAULT 0,
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL
    );

    CREATE TABLE IF NOT EXISTS publishing_group_members (
        group_slug   TEXT NOT NULL REFERENCES publishing_groups(slug) ON DELETE CASCADE,
        entity_slug  TEXT NOT NULL,
        PRIMARY KEY (group_slug, entity_slug)
    );

    CREATE INDEX IF NOT EXISTS idx_pgm_entity
        ON publishing_group_members(entity_slug);
    """,
    9: """
    -- Multi-gateway: extend gateways table with device info + config
    ALTER TABLE gateways ADD COLUMN description TEXT NOT NULL DEFAULT '';
    ALTER TABLE gateways ADD COLUMN poll_interval INTEGER NOT NULL DEFAULT 10;
    ALTER TABLE gateways ADD COLUMN display_order INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE gateways ADD COLUMN serial TEXT;
    ALTER TABLE gateways ADD COLUMN model TEXT;
    ALTER TABLE gateways ADD COLUMN firmware TEXT;
    ALTER TABLE gateways ADD COLUMN ac_type INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE gateways ADD COLUMN last_connected_at REAL;

    -- Add gateway_id to control tables
    ALTER TABLE control_log ADD COLUMN gateway_id TEXT NOT NULL DEFAULT 'default';
    ALTER TABLE control_state ADD COLUMN gateway_id TEXT NOT NULL DEFAULT 'default';

    -- Add gateway_id to metrics tables
    ALTER TABLE metrics ADD COLUMN gateway_id TEXT NOT NULL DEFAULT 'default';
    ALTER TABLE metrics_archive ADD COLUMN gateway_id TEXT NOT NULL DEFAULT 'default';

    -- Per-gateway operational stats
    ALTER TABLE operational_stats ADD COLUMN gateway_id TEXT NOT NULL DEFAULT 'default';

    -- Site-level config
    CREATE TABLE IF NOT EXISTS site_config (
        id                INTEGER PRIMARY KEY CHECK (id = 1),
        name              TEXT NOT NULL DEFAULT 'My Site',
        description       TEXT NOT NULL DEFAULT '',
        meter_number      TEXT NOT NULL DEFAULT '',
        account_number    TEXT NOT NULL DEFAULT '',
        ac_service_type   INTEGER NOT NULL DEFAULT 1,
        aggregate_entities INTEGER NOT NULL DEFAULT 1,
        updated_at        REAL NOT NULL DEFAULT 0
    );
    INSERT OR IGNORE INTO site_config (id, updated_at) VALUES (1, 0);
    """,
    10: """
    -- Mock gateways: synthetic data source, no Modbus connection
    ALTER TABLE gateways ADD COLUMN mock INTEGER NOT NULL DEFAULT 0;
    """,
    11: """
    -- Publishing groups: support promoted catalog points as members.
    -- entity_slug doubles as the ref: an entity slug, or "model.point".
    ALTER TABLE publishing_group_members ADD COLUMN member_type TEXT NOT NULL DEFAULT 'entity';
    ALTER TABLE publishing_group_members ADD COLUMN disp_name TEXT;
    ALTER TABLE publishing_group_members ADD COLUMN disp_unit TEXT;
    """,
    12: """
    -- Persist user "Stop" as a transient pause, distinct from admin disable.
    -- autostart=0 means: don't auto-start on app boot (but enabled stays 1,
    -- so it's still a valid, configured gateway the user can start again).
    -- Without this, a stopped gateway (esp. a mock) self-restarts on reboot
    -- because start_all() restarted every enabled row.
    ALTER TABLE gateways ADD COLUMN autostart INTEGER NOT NULL DEFAULT 1;
    """,
    13: """
    -- Electricity Utility Services (Layer 1, customer-declared). A site can
    -- have multiple services / meters, each with its own declared AC type and
    -- rated amperage. Replaces the single site_config.ac_service_type.
    CREATE TABLE IF NOT EXISTS services (
        id            TEXT PRIMARY KEY,
        name          TEXT NOT NULL DEFAULT 'Service 1',
        meter_number  TEXT NOT NULL DEFAULT '',
        account       TEXT NOT NULL DEFAULT '',
        ac_service    INTEGER NOT NULL DEFAULT 1,   -- 1 single / 2 split / 3 three
        rated_amps    INTEGER NOT NULL DEFAULT 0,
        display_order INTEGER NOT NULL DEFAULT 0,
        created_at    REAL NOT NULL DEFAULT 0
    );
    -- Seed one service from the existing single site_config so nothing is lost.
    INSERT OR IGNORE INTO services
        (id, name, meter_number, account, ac_service, rated_amps, display_order, created_at)
    SELECT 'service1', 'Service 1', meter_number, account_number, ac_service_type, 0, 0, 0
    FROM site_config WHERE id = 1;
    """,
    14: """
    -- Gateway → service / phase linkage (Layer 2). 'all' = today's behaviour
    -- (no specific phase). A specific value is 'L1'|'L2'|'L3' (or a combo like
    -- 'L1+L2'), constrained by the gateway's detected ACType.
    ALTER TABLE gateways ADD COLUMN service_id TEXT;
    ALTER TABLE gateways ADD COLUMN phase TEXT NOT NULL DEFAULT 'all';
    """,
    15: """
    -- Per-gateway phase-view preference for a multi-phase aGate (Topology B).
    -- 'both' (default) = today's behaviour: publish aggregate + per-leg entities.
    -- 'aggregate' = suppress the per-leg L1/L2/L3 entities (only on split/three-
    -- phase units; single-phase keeps its L1 set). 'per_phase' = per-leg shown,
    -- aggregate de-emphasised on the dashboard.
    ALTER TABLE gateways ADD COLUMN phase_view TEXT NOT NULL DEFAULT 'both';
    """,
    17: """
    -- Add temperature columns to metrics tables for chart overlays.
    ALTER TABLE metrics ADD COLUMN ambient_temp_c REAL;
    ALTER TABLE metrics ADD COLUMN cabinet_temp_c REAL;
    ALTER TABLE metrics_archive ADD COLUMN ambient_temp_c REAL;
    ALTER TABLE metrics_archive ADD COLUMN cabinet_temp_c REAL;
    """,
    18: """
    -- Add operating mode to metrics for per-segment chart shading and tooltip.
    ALTER TABLE metrics ADD COLUMN mode_name TEXT;
    ALTER TABLE metrics_archive ADD COLUMN mode_name TEXT;
    """,
    19: """
    -- Add reserve percentage columns for historical charting and export.
    ALTER TABLE metrics ADD COLUMN self_reserve_pct INTEGER;
    ALTER TABLE metrics ADD COLUMN tou_reserve_pct INTEGER;
    ALTER TABLE metrics_archive ADD COLUMN self_reserve_pct INTEGER;
    ALTER TABLE metrics_archive ADD COLUMN tou_reserve_pct INTEGER;
    """,
    20: """
    -- gateway_id was already added to metrics_archive in migration 9 (NOT NULL DEFAULT 'default').
    -- This migration is intentionally a no-op; version bump ensures archive INSERT uses it correctly.
    SELECT 1;
    """,
    21: """
    -- Add grid_mode (701.ConnSt decoded: Grid Following/Grid Forming/PV Clipped) for
    -- event-marker rendering on the power history chart.
    ALTER TABLE metrics ADD COLUMN grid_mode TEXT;
    ALTER TABLE metrics_archive ADD COLUMN grid_mode TEXT;
    """,
    22: """
    -- Alarm events: sparse records written only when alarm state changes.
    -- source: 'M701_Alrm' | 'M714_PrtAlrms' | 'M713_Sta'
    -- alarms_set / alarms_cleared: comma-separated human-readable bit names.
    -- severity: 'info' | 'warning' | 'fault'
    CREATE TABLE IF NOT EXISTS alarm_events (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        ts          REAL NOT NULL,
        gateway_id  TEXT NOT NULL DEFAULT 'default',
        source      TEXT NOT NULL,
        value_raw   INTEGER NOT NULL,
        alarms_set  TEXT NOT NULL DEFAULT '',
        alarms_cleared TEXT NOT NULL DEFAULT '',
        severity    TEXT NOT NULL DEFAULT 'info'
    );
    CREATE INDEX IF NOT EXISTS idx_alarm_events_ts ON alarm_events(ts);
    CREATE INDEX IF NOT EXISTS idx_alarm_events_gw ON alarm_events(gateway_id, ts);
    """,
    23: """
    -- System topology flags for site setup wizard.
    ALTER TABLE site_config ADD COLUMN full_backup       INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE site_config ADD COLUMN grid_forming      INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE site_config ADD COLUMN generator_input   INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE site_config ADD COLUMN solar_type        TEXT    NOT NULL DEFAULT 'none';
    ALTER TABLE site_config ADD COLUMN solar_kwp         REAL    NOT NULL DEFAULT 0;
    ALTER TABLE site_config ADD COLUMN load_shedding     INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE site_config ADD COLUMN nonbackup_loads   INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE site_config ADD COLUMN battery_label     TEXT    NOT NULL DEFAULT '';
    """,
    24: """
    -- Per-gateway Modbus connection timeout (seconds), user-configurable
    -- (default matches the franklinwh-modbus library's own prior default,
    -- so existing gateways see no behaviour change until adjusted).
    ALTER TABLE gateways ADD COLUMN timeout REAL NOT NULL DEFAULT 10;
    """,
    16: """
    -- Scheduler (SCH1): declarative time -> command-handler action entries.
    -- when_spec/params are JSON; action draws from the command vocabulary.
    -- release governs window-exit behaviour (§4a): 'release' hands back to
    -- native TOU/mode, 'hold' keeps a 0W VPP standby to suppress native.
    -- conflict governs what happens when the target is already under control
    -- (§4b): 'defer' (skip), 'override' (preempt), 'wait' (retry in-window).
    CREATE TABLE IF NOT EXISTS schedules (
        id          TEXT PRIMARY KEY,
        name        TEXT NOT NULL DEFAULT 'Schedule',
        enabled     INTEGER NOT NULL DEFAULT 1,
        when_spec   TEXT NOT NULL DEFAULT '{}',   -- {days:[0..6], windows:[{start,end}]}
        action      TEXT NOT NULL DEFAULT 'force_standby',
        params      TEXT NOT NULL DEFAULT '{}',   -- {power_w, power_pct, pct, mode, ...}
        target_type TEXT NOT NULL DEFAULT 'gateway',  -- gateway | service | site
        target_id   TEXT,                          -- nullable for site
        release     TEXT NOT NULL DEFAULT 'release',  -- release | hold
        conflict    TEXT NOT NULL DEFAULT 'defer',    -- defer | override | wait
        priority    INTEGER NOT NULL DEFAULT 0,
        created_at  REAL NOT NULL DEFAULT 0,
        updated_at  REAL NOT NULL DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS schedule_log (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        ts          REAL NOT NULL,
        schedule_id TEXT,
        action      TEXT,
        target      TEXT,
        result      TEXT,
        detail      TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_schedule_log_ts ON schedule_log(ts);
    """,
    25: """
    -- Scheduler v2 (FWHAI-parity): extend `schedules` with FWHAI-style trigger
    -- kinds, a shared ALL/ANY condition tree used for BOTH entry gates and exit
    -- criteria, a bounded duration, and richer release/missed policies. All
    -- columns are additive with back-compatible defaults so existing SCH1 rows
    -- (which are when_spec-driven) keep firing untouched: a NULL `trigger_kind`
    -- means "evaluate the legacy when_spec", exactly the pre-v25 behaviour.
    --
    -- NOTE: the legacy `release` column (release|hold, window-exit hand-back)
    -- co-exists with the new `release_policy` (release|restore_prior_mode|
    -- set_operating_mode:<v>) rather than being repurposed, to avoid a
    -- destructive rewrite. Reconciling the two is a follow-up, not this
    -- migration.
    ALTER TABLE schedules ADD COLUMN trigger_kind TEXT;
    ALTER TABLE schedules ADD COLUMN trigger_spec TEXT NOT NULL DEFAULT '{}';
    ALTER TABLE schedules ADD COLUMN entry_conditions TEXT;   -- JSON ConditionTree | NULL (always allow)
    ALTER TABLE schedules ADD COLUMN exit_conditions TEXT;    -- JSON ConditionTree | NULL (disabled)
    ALTER TABLE schedules ADD COLUMN duration_s INTEGER;      -- NULL = open-ended
    ALTER TABLE schedules ADD COLUMN release_policy TEXT NOT NULL DEFAULT 'restore_prior_mode';
    ALTER TABLE schedules ADD COLUMN missed_policy TEXT NOT NULL DEFAULT 'late_fire_remaining';
    """,
    26: """
    -- Scheduler v2 Phase 2: first-class connectivity outages. One row per
    -- per-gateway outage (a stretch with no successful poll beyond the
    -- threshold). end_ts/duration_s are filled on recovery; missed_job_ids /
    -- catchup_run_ids link an outage to the schedule fires it caused to be
    -- missed and the catch-up runs that resolved them (populated by catchup).
    CREATE TABLE IF NOT EXISTS outages (
        id              TEXT PRIMARY KEY,
        gateway_id      TEXT NOT NULL,
        start_ts        REAL NOT NULL,
        end_ts          REAL,
        duration_s      REAL,
        reason          TEXT NOT NULL DEFAULT 'stale_reads',
        missed_job_ids  TEXT NOT NULL DEFAULT '[]',
        catchup_run_ids TEXT NOT NULL DEFAULT '[]'
    );
    CREATE INDEX IF NOT EXISTS idx_outages_gw_start ON outages(gateway_id, start_ts);
    """,
    27: """
    -- Multiple Home Assistant instances → one Bridge. Each row is an HA
    -- instance the Bridge reads entity states from (inbound), exposed as
    -- `ha:<id>:<entity_id>` automation condition sensors. token = long-lived
    -- access token (NULL → use the Supervisor token for the co-hosted addon).
    CREATE TABLE IF NOT EXISTS ha_instances (
        id         TEXT PRIMARY KEY,
        name       TEXT NOT NULL,
        base_url   TEXT NOT NULL,
        token      TEXT,
        is_default INTEGER NOT NULL DEFAULT 0,
        enabled    INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL DEFAULT 0
    );
    """,
    28: """
    -- Allowlist of HA entities exposed as `ha:<inst>:<entity>` condition
    -- sensors. An HA can have thousands of entities; only rows here reach the
    -- Automation condition namespace. Empty for an instance → nothing exposed.
    CREATE TABLE IF NOT EXISTS ha_exposed_entities (
        instance_id TEXT NOT NULL,
        entity_id   TEXT NOT NULL,
        added_at    REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (instance_id, entity_id)
    );
    CREATE INDEX IF NOT EXISTS idx_ha_exposed_instance
        ON ha_exposed_entities (instance_id);
    """,
    29: """
    -- Condition dwell: entry conditions must hold continuously for this many
    -- seconds before the entry fires (0 = fire immediately). Like HA's `for:`.
    ALTER TABLE schedules ADD COLUMN entry_hold_s INTEGER NOT NULL DEFAULT 0;
    """,
    30: """
    -- One-shot HA-entity actions run when the entry fires (after the battery
    -- action): JSON list of {instance_id, entity_id, service, data}. NULL/[] =
    -- none. Edge-triggered; no revert (see docs/automations-ha-actions...).
    ALTER TABLE schedules ADD COLUMN ha_actions TEXT;
    """,
    31: """
    -- Persisted application logs (INFO+), so the Logs tab survives restarts and
    -- can be filtered by time span. The in-memory ring buffer stays the fast
    -- "recent" view; this table is the searchable history (with retention).
    CREATE TABLE IF NOT EXISTS logs (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ts         REAL NOT NULL,
        level      TEXT NOT NULL,
        name       TEXT,
        message    TEXT,
        gateway_id TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs (ts);
    CREATE INDEX IF NOT EXISTS idx_logs_level ON logs (level);
    """,
    32: """
    -- User accounts + roles (multi-user Phase 1). Sessions ride signed cookies
    -- (no table). password_hash = argon2id. An admin is seeded on first startup.
    CREATE TABLE IF NOT EXISTS users (
        id            TEXT PRIMARY KEY,
        username      TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        role          TEXT NOT NULL DEFAULT 'viewer'
                        CHECK (role IN ('admin','user','viewer')),
        enabled       INTEGER NOT NULL DEFAULT 1,
        created_at    REAL NOT NULL DEFAULT 0,
        updated_at    REAL NOT NULL DEFAULT 0,
        last_login_at REAL
    );
    """,
    33: """
    -- Utility-service billing/tariff parameters. Flags gate whether each applies;
    -- demand_window/bonus_window are JSON {months:[1..12], days:[0..6 Mon=0],
    -- start:"HH:MM", end:"HH:MM"}; pricing is a free-form JSON of rate params.
    ALTER TABLE services ADD COLUMN has_tou INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE services ADD COLUMN has_peak_demand INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE services ADD COLUMN has_export_bonus INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE services ADD COLUMN min_monthly_bill REAL NOT NULL DEFAULT 0;
    ALTER TABLE services ADD COLUMN pricing_api TEXT NOT NULL DEFAULT 'none';
    ALTER TABLE services ADD COLUMN demand_window TEXT;
    ALTER TABLE services ADD COLUMN bonus_window TEXT;
    ALTER TABLE services ADD COLUMN pricing TEXT;
    """,
    34: """
    -- Billing-period history (tariff reporting, Phase C). One row per closed
    -- billing period, snapshotted by the DemandTracker at each cycle rollover.
    -- period_start/end are unix ts; UNIQUE(gateway_id, period_start) makes the
    -- snapshot idempotent across restarts / re-fires.
    CREATE TABLE IF NOT EXISTS billing_periods (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        gateway_id     TEXT NOT NULL DEFAULT 'default',
        period_start   REAL NOT NULL,
        period_end     REAL NOT NULL,
        demand_peak_kw REAL NOT NULL DEFAULT 0,
        demand_charge  REAL NOT NULL DEFAULT 0,
        reward_kwh     REAL NOT NULL DEFAULT 0,
        reward_credit  REAL NOT NULL DEFAULT 0,
        charge_kwh     REAL NOT NULL DEFAULT 0,
        charge_net_kwh REAL NOT NULL DEFAULT 0,
        charge_cost    REAL NOT NULL DEFAULT 0,
        net_total      REAL NOT NULL DEFAULT 0,
        created_at     REAL NOT NULL DEFAULT 0,
        UNIQUE(gateway_id, period_start)
    );
    """,
    35: """
    -- Fixed / standing charges accrued over the period (daily supply, metering,
    -- membership, …). Folded into net_total from here on; rows written before
    -- this migration keep 0, so their net_total is usage-driven cost only.
    ALTER TABLE billing_periods ADD COLUMN fixed_charges REAL NOT NULL DEFAULT 0;
    """,
    36: """
    -- What the electricity PLAN permits, as opposed to what the user prefers.
    -- plan_type is informational (it describes the tariff; it does not drive any
    -- rate calculation yet). The four permissions are utility/plan requirements
    -- exposed to the scheduler as service.* sensors so automations can condition
    -- on them. export_limit_kw NULL = unlimited.
    ALTER TABLE services ADD COLUMN plan_type TEXT NOT NULL DEFAULT 'unknown';
    ALTER TABLE services ADD COLUMN export_allowed INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE services ADD COLUMN export_limit_kw REAL;
    ALTER TABLE services ADD COLUMN charging_allowed INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE services ADD COLUMN discharging_allowed INTEGER NOT NULL DEFAULT 1;
    """,
    37: """
    -- Device type. 'agate' is the full aGate X (battery, inverter, the whole
    -- SunSpec model set). 'mac1' is a Meter Adaptor Collar: a metering device
    -- with no battery and a much smaller model/point set, so absent models are
    -- expected rather than a fault, and battery commands don't apply to it.
    -- Existing rows are aGates, which is what they were.
    ALTER TABLE gateways ADD COLUMN device_type TEXT NOT NULL DEFAULT 'agate';
    """,
    38: """
    -- Where the service is billed. country is an ISO 3166-1 alpha-2 code and
    -- seeds season boundaries / holiday sets; timezone is an IANA name
    -- ("Australia/Sydney") and is the timezone the plan's TOU windows are
    -- written in.
    --
    -- ADVISORY for now: the engine still evaluates windows on the container
    -- clock. This records the INTENT so the two can be cross-checked — on
    -- 2026-09-12 the container drifted AEST->UTC and a daily 18:00 export
    -- silently stopped firing, with nothing on file saying what the clock was
    -- supposed to be. Empty = not stated; never guess a location.
    ALTER TABLE services ADD COLUMN country TEXT NOT NULL DEFAULT '';
    ALTER TABLE services ADD COLUMN timezone TEXT NOT NULL DEFAULT '';
    """,
    39: """
    -- Whether this gateway publishes MQTT/HA Discovery entities of its own.
    --
    -- ON for every gateway, mocks included (user decision, 2026-09-13): a mock
    -- only exists because someone created one in a dev environment, so what it
    -- publishes is their call, not the product's. The toggle is there to turn
    -- a gateway off, not to withhold it by default.
    --
    -- Worth knowing when you do point a mock at a production HA: the energy
    -- entities carry state_class=total_increasing, so HA ingests them into
    -- long-term statistics, and synthetic kWh recorded there outlives the
    -- entity and has to be deleted by hand.
    ALTER TABLE gateways ADD COLUMN publish_to_ha INTEGER NOT NULL DEFAULT 1;
    """,
    40: """
    -- Attribute billing history to WHO supplied it.
    --
    -- Demand charges, two-way export, bonus credits and standing charges all
    -- accrued against a gateway with no record of the plan that priced them.
    -- Switch retailer and the old and new periods were indistinguishable, and
    -- the only way to retire a provider was to delete it — taking its history.
    --
    -- AU separates the two parties, and they change independently: you can
    -- switch RETAILER (AGL) while staying on the same NETWORK/DNSP (Ausgrid),
    -- whose two-way export tariff applies either way.
    ALTER TABLE services ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE services ADD COLUMN retailer TEXT NOT NULL DEFAULT '';
    ALTER TABLE services ADD COLUMN network TEXT NOT NULL DEFAULT '';
    ALTER TABLE services ADD COLUMN plan_version INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE services ADD COLUMN plan_started_at REAL;

    -- Snapshotted onto each closed period, NOT joined at read time: history has
    -- to stay truthful after the service is renamed, re-rated or retired. A
    -- period shows the retailer and plan that actually produced those numbers.
    ALTER TABLE billing_periods ADD COLUMN service_id TEXT;
    ALTER TABLE billing_periods ADD COLUMN retailer TEXT NOT NULL DEFAULT '';
    ALTER TABLE billing_periods ADD COLUMN network TEXT NOT NULL DEFAULT '';
    ALTER TABLE billing_periods ADD COLUMN plan_version INTEGER NOT NULL DEFAULT 1;
    """,
    41: """
    -- Consumption cost, now that a rate model exists to price it. Before this
    -- a period's net_total was surcharges only (demand, two-way export charge,
    -- standing charges, less the export bonus) — the kWh actually bought and
    -- sold, which is most of a real bill, were absent.
    ALTER TABLE billing_periods ADD COLUMN energy_cost REAL NOT NULL DEFAULT 0;
    ALTER TABLE billing_periods ADD COLUMN energy_credit REAL NOT NULL DEFAULT 0;
    """,
    42: """
    -- Permission To Operate: the NETWORK's approval of the connection, not a
    -- term of the retail plan. It is issued against the connection point (the
    -- meter/NMI this service already identifies) and SURVIVES a change of
    -- retailer or plan — which is exactly the distinction the service model
    -- was missing, having filed every permission under "Electricity plan".
    --
    -- export_limit_kw is re-read as the network-APPROVED limit rather than a
    -- plan preference; no second limit column, because two limits invite the
    -- question of which one wins.
    ALTER TABLE services ADD COLUMN pto_status TEXT NOT NULL DEFAULT 'unknown';
    ALTER TABLE services ADD COLUMN pto_date REAL;
    ALTER TABLE services ADD COLUMN pto_reference TEXT NOT NULL DEFAULT '';
    """,
    43: """
    -- Rename the tariff band from "wave" to FranklinWH's own term, so the
    -- bridge and the vendor app say the same thing. Data lives in the pricing
    -- JSON, so the rewrite happens in Python below (SQLite cannot edit JSON
    -- structurally here); this entry exists to pin the version.
    --
    -- Internally it is time_period, not period: this schema already uses
    -- "period" throughout for the BILLING period (period_start, and the
    -- billing_periods table), and one word for two concepts would be a
    -- lasting trap.
    SELECT 1;
    """,
    47: """
    -- Acknowledgement of the legal notice, per user and per notice version.
    --
    -- A table rather than a column on users: an acknowledgement is a record of
    -- something someone did at a point in time, so it must accumulate rather
    -- than be overwritten. Keeping the version means a material change to the
    -- notice re-prompts instead of silently inheriting consent to wording the
    -- user never saw.
    --
    -- client_ip is recorded for the same reason a login is: "who accepted, and
    -- from where" is the whole value of an acknowledgement after the fact.
    CREATE TABLE IF NOT EXISTS disclaimer_acks (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id    TEXT NOT NULL,
        version    TEXT NOT NULL,
        acked_at   REAL NOT NULL,
        client_ip  TEXT NOT NULL DEFAULT '',
        user_agent TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_disclaimer_acks_user
        ON disclaimer_acks(user_id, version);
    """,
    48: """
    -- Un-phantom the default gateway.
    --
    -- With no host configured, the bridge used to create "Default Gateway" at
    -- a made-up 192.168.1.100 and poll it forever — someone else's device, or
    -- nothing — and the default gateway cannot be deleted. It is now created
    -- with an empty host, which the registry never starts. Bring existing
    -- installs into line, but only a row that is unmistakably that phantom:
    -- the auto-created description AND the placeholder address AND it never
    -- once connected or reported a serial. A real aGate that happens to live
    -- at 192.168.1.100 will have connected; and if MODBUS_HOST still names it,
    -- startup fills the host straight back in.
    UPDATE gateways
       SET host = '',
           description = 'Not configured — set the aGate address (Edit)'
     WHERE id = 'default'
       AND host = '192.168.1.100'
       AND description = 'Auto-created from environment config'
       AND COALESCE(mock, 0) = 0
       AND last_connected_at IS NULL
       AND (serial IS NULL OR serial = '');
    """,
    49: """
    -- First-run setup wizard state (docs/setup-wizard-design.md §2):
    -- pending | done_real | done_demo | skipped.
    --
    -- Existing installs must not see the wizard: anyone whose real gateway has
    -- ever connected is done_real, an install with only mocks is done_demo.
    -- A fresh database has no gateways yet and starts pending. (An install that
    -- configures its aGate through MODBUS_HOST is treated as done at read time,
    -- since startup fills the host in after migrations run.)
    INSERT OR IGNORE INTO app_config (key, value)
    SELECT 'setup_state',
           CASE
             WHEN EXISTS (SELECT 1 FROM gateways
                           WHERE COALESCE(mock, 0) = 0
                             AND last_connected_at IS NOT NULL) THEN 'done_real'
             WHEN EXISTS (SELECT 1 FROM gateways
                           WHERE COALESCE(mock, 0) = 1) THEN 'done_demo'
             ELSE 'pending'
           END;
    """,
    50: """
    -- "Default Gateway" was only the label the first gateway row was created
    -- with, and it carries no meaning for the user (setup-wizard-design §4).
    -- Name it by what it is: "aGate" plus the last four of its serial when
    -- known, as the setup wizard does. A name the user chose is left alone.
    UPDATE gateways
       SET name = CASE
                    WHEN COALESCE(serial, '') <> ''
                    THEN 'aGate ' || substr(serial, -4)
                    ELSE 'aGate'
                  END
     WHERE id = 'default'
       AND name = 'Default Gateway';
    """,
    51: """
    -- SunSpec Explorer and Sequencer now default to OFF for new installs
    -- (gateway/modules.py). An existing install has been using them, so pin
    -- them ON where nobody chose otherwise: json_insert only adds a key that
    -- isn't already there, so an explicit on/off survives. A fresh database
    -- has no gateways yet when migrations run, so it is left alone.
    INSERT OR IGNORE INTO app_config (key, value)
    SELECT 'modules_enabled', '{}'
     WHERE EXISTS (SELECT 1 FROM gateways);
    UPDATE app_config
       SET value = json_insert(COALESCE(NULLIF(value, ''), '{}'),
                               '$.explorer', json('true'),
                               '$.sequencer', json('true'))
     WHERE key = 'modules_enabled'
       AND EXISTS (SELECT 1 FROM gateways);
    """,
    52: """
    -- control_state, one row PER GATEWAY.
    --
    -- The table was created single-row (id INTEGER PRIMARY KEY CHECK (id = 1))
    -- and later given a gateway_id column without dropping the CHECK, so any
    -- gateway other than the primary failed to save its active-dispatch state
    -- (logged only as a warning) — crash recovery covered the primary gateway
    -- alone. Non-primary ids were also derived from Python's hash(), which
    -- changes every process, so even without the CHECK each restart would have
    -- added a row. Key it by gateway_id instead, keeping the primary's row.
    CREATE TABLE control_state_new (
        gateway_id TEXT PRIMARY KEY,
        active INTEGER NOT NULL DEFAULT 0,
        action TEXT NOT NULL DEFAULT '',
        power_w INTEGER NOT NULL DEFAULT 0,
        started_at REAL NOT NULL DEFAULT 0,
        watchdog_s INTEGER NOT NULL DEFAULT 3600,
        updated_at REAL NOT NULL DEFAULT 0
    );
    INSERT OR REPLACE INTO control_state_new
        (gateway_id, active, action, power_w, started_at, watchdog_s, updated_at)
    SELECT COALESCE(NULLIF(gateway_id, ''), 'default'), active, action, power_w,
           started_at, watchdog_s, updated_at
      FROM control_state
     ORDER BY updated_at;
    DROP TABLE control_state;
    ALTER TABLE control_state_new RENAME TO control_state;
    """,
    53: """
    -- Home load register is now an explicit per-gateway choice (#35):
    -- 'standard' = documented 15506 (100 W steps), 'high_res' = undocumented
    -- 16000 (~1 W, sanity-checked against 15506). New gateways start on
    -- 'standard'. A gateway that has already been polled has been showing
    -- 16000 (the library preferred it silently), so keep it on 'high_res' —
    -- its numbers must not change underneath its user. "Polled" = serial known;
    -- a fresh install's seeded default has none and stays 'standard'.
    -- (column added by MIGRATION_COLUMNS[53] first, so a re-run is safe)
    UPDATE gateways SET home_load_source = 'high_res'
     WHERE COALESCE(serial, '') <> '' AND COALESCE(mock, 0) = 0;
    """,
    54: """
    -- The active mode's reserve (#34) gets its own metrics column, so history
    -- keeps it in every mode (Backup included, where both per-mode columns
    -- are NULL). Backfill: before #34 both per-mode columns held the same
    -- 15508/15509 value; since #34 only the active mode's is set.
    -- (columns added by MIGRATION_COLUMNS[54] first, so a re-run is safe)
    UPDATE metrics SET active_reserve_pct = COALESCE(self_reserve_pct, tou_reserve_pct)
     WHERE active_reserve_pct IS NULL;
    UPDATE metrics_archive SET active_reserve_pct = COALESCE(self_reserve_pct, tou_reserve_pct)
     WHERE active_reserve_pct IS NULL;
    """,
    55: """
    -- Login record + audit. Until now a login was only a signed cookie, so a
    -- page that lost it could say nothing but "Disconnected" and the bridge
    -- had no trace of who logged in, from where, or why a login ended.
    -- auth_sessions: one row per login; ended_at/end_reason say why it ended.
    -- auth_events: login, failed login, logout and session-end audit trail.
    CREATE TABLE IF NOT EXISTS auth_sessions (
        id           TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL,
        username     TEXT NOT NULL,
        created_at   REAL NOT NULL,
        last_seen_at REAL NOT NULL,
        ip           TEXT,
        user_agent   TEXT,
        ended_at     REAL,
        end_reason   TEXT,
        ended_by     TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions (user_id);
    CREATE TABLE IF NOT EXISTS auth_events (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ts         REAL NOT NULL,
        event      TEXT NOT NULL,
        username   TEXT,
        user_id    TEXT,
        session_id TEXT,
        ip         TEXT,
        user_agent TEXT,
        detail     TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_auth_events_ts ON auth_events (ts);
    """,
    56: """
    -- One row per battery command, with how it ended (design PR #57 §5.1, §5.4).
    -- Until now a dispatch that failed or never took effect was audited "ok"
    -- (#25, #26, #56); this is the truthful record. ``requester`` says who
    -- asked (schedule:<entry id> / manual / ...), so a future gateway API can
    -- serve and arbitrate dispatches from it (§5.5.1).
    CREATE TABLE IF NOT EXISTS dispatch_outcomes (
        id           TEXT PRIMARY KEY,
        gateway_id   TEXT NOT NULL,
        requester    TEXT NOT NULL,
        client_ref   TEXT,
        action       TEXT NOT NULL,
        requested_w  INTEGER NOT NULL,
        created_at   REAL NOT NULL,
        updated_at   REAL NOT NULL,
        state        TEXT NOT NULL,
        reason       TEXT,
        actual_w     REAL,
        verified_at  REAL,
        ended_at     REAL
    );
    CREATE INDEX IF NOT EXISTS idx_dispatch_outcomes_created ON dispatch_outcomes (created_at);
    CREATE INDEX IF NOT EXISTS idx_dispatch_outcomes_gw ON dispatch_outcomes (gateway_id, created_at);
    """,
    46: """
    -- Every plan needs a real start date.
    --
    -- Migration 45 backfilled valid_from = 0 where a service had never
    -- recorded when its plan began. That made history resolvable, but it
    -- asserts the plan was in force in 1970, which is simply untrue and would
    -- price any historical query against a tariff nobody was on.
    --
    -- The honest floor is when this bridge started tracking billing at all.
    -- Prefer, in order: the service's own recorded plan start; the earliest
    -- billing period for that service; the earliest billing period recorded at
    -- all (billing_periods.service_id is NULL on rows written before
    -- attribution existed, so a per-service lookup alone misses them); the
    -- service's creation time; and failing all of that, now — the moment the
    -- feature arrived, which is the earliest defensible claim.
    UPDATE service_plans
       SET valid_from = COALESCE(
           (SELECT NULLIF(s.plan_started_at, 0) FROM services s
             WHERE s.id = service_plans.service_id),
           (SELECT MIN(bp.period_start) FROM billing_periods bp
             WHERE bp.service_id = service_plans.service_id
               AND bp.period_start > 0),
           (SELECT MIN(bp.period_start) FROM billing_periods bp
             WHERE bp.period_start > 0),
           (SELECT NULLIF(s.created_at, 0) FROM services s
             WHERE s.id = service_plans.service_id),
           CAST(strftime('%s', 'now') AS REAL)
       )
     WHERE valid_from IS NULL OR valid_from <= 0;
    """,
    45: """
    -- Tariff plans get a DATE RANGE and a history of their own.
    --
    -- A service row holds only the CURRENT plan, and start_new_plan()
    -- overwrites retailer/network on it, so a previous plan survived nowhere
    -- except inside already-closed billing_periods snapshots. Two things were
    -- therefore impossible:
    --
    --   * recording that a plan ran from X to Y at all, and
    --   * backdating a switch. plan_started_at was stamped with "now", but a
    --     real switch is discovered after the fact: the user moved from Amber
    --     Electric to AGL on 09 Sep 2026 and told the bridge later.
    --
    -- Consequence: a billing period spanning the switch was priced entirely by
    -- whichever plan happened to be current, silently attributing one
    -- retailer's energy to another. Cycle day is the 1st; real switches do not
    -- respect it.
    --
    -- valid_to NULL means "still in force". pricing is a JSON snapshot of the
    -- rates as they were, so editing today's rates cannot rewrite what a past
    -- period was charged.
    CREATE TABLE IF NOT EXISTS service_plans (
        id           TEXT PRIMARY KEY,
        service_id   TEXT NOT NULL,
        plan_version INTEGER NOT NULL DEFAULT 1,
        retailer     TEXT NOT NULL DEFAULT '',
        network      TEXT NOT NULL DEFAULT '',
        plan_type    TEXT NOT NULL DEFAULT '',
        valid_from   REAL NOT NULL,
        valid_to     REAL,
        pricing      TEXT NOT NULL DEFAULT '',
        note         TEXT NOT NULL DEFAULT '',
        created_at   REAL NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_service_plans_range
        ON service_plans(service_id, valid_from);

    -- Backfill one open plan per existing service from what it currently
    -- holds, so resolution works from day one rather than returning "no plan"
    -- for every historical timestamp.
    INSERT INTO service_plans
        (id, service_id, plan_version, retailer, network, plan_type,
         valid_from, valid_to, pricing, note, created_at)
    SELECT
        'plan_' || s.id || '_v' || COALESCE(s.plan_version, 1),
        s.id,
        COALESCE(s.plan_version, 1),
        COALESCE(s.retailer, ''),
        COALESCE(s.network, ''),
        COALESCE(s.plan_type, ''),
        COALESCE(NULLIF(s.plan_started_at, 0), s.created_at, 0),
        NULL,
        COALESCE(s.pricing, ''),
        'backfilled from the service row at migration 45',
        COALESCE(s.created_at, 0)
    FROM services s
    WHERE NOT EXISTS (SELECT 1 FROM service_plans sp WHERE sp.service_id = s.id);
    """,
    44: """
    -- Solar export and BATTERY export are different permissions with
    -- different sources, and one flag could not express either honestly.
    --
    -- Battery export is frequently banned on its own — a subsidy or rebate
    -- commonly forbids exporting subsidised battery energy while solar export
    -- stays permitted. That is the permission this bridge actually acts on: a
    -- force-discharge to grid depends on BATTERY export, not solar.
    --
    -- Both default to the existing export_allowed so nothing changes meaning
    -- for an install that already set it. export_allowed is kept as "any
    -- export permitted" rather than dropped, because automations already
    -- reference service.export_allowed.
    ALTER TABLE services ADD COLUMN solar_export_allowed INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE services ADD COLUMN battery_export_allowed INTEGER NOT NULL DEFAULT 1;
    -- Why it is restricted (subsidy scheme, network condition, plan term) —
    -- a bare unticked box tells the next person nothing.
    ALTER TABLE services ADD COLUMN export_restriction_note TEXT NOT NULL DEFAULT '';
    UPDATE services SET solar_export_allowed = export_allowed,
                        battery_export_allowed = export_allowed;
    """,
}


async def _rename_waves_to_time_periods(db: aiosqlite.Connection) -> int:
    """Rewrite pricing JSON from the pre-rename shape. Idempotent.

    Readers tolerate the old keys, so this is tidying rather than a fix — but
    leaving two shapes in the database means every future reader has to know
    about both, and eventually one won't.
    """
    db.row_factory = aiosqlite.Row
    changed = 0
    async with db.execute("SELECT id, pricing FROM services") as cur:
        rows = await cur.fetchall()
    for row in rows:
        try:
            pricing = json.loads(row["pricing"] or "{}")
        except (ValueError, TypeError):
            continue
        seasons = pricing.get("seasons")
        if not isinstance(seasons, list):
            continue
        touched = False
        for season in seasons:
            if not isinstance(season, dict):
                continue
            if "waves" in season:
                season["time_periods"] = season.pop("waves")
                touched = True
            for block in season.get("blocks") or []:
                if isinstance(block, dict) and "wave" in block:
                    block["time_period"] = block.pop("wave")
                    touched = True
        if touched:
            await db.execute(
                "UPDATE services SET pricing = ? WHERE id = ?",
                (json.dumps(pricing), row["id"]),
            )
            changed += 1
    if changed:
        await db.commit()
    return changed


async def get_schema_version(db: aiosqlite.Connection) -> int:
    """Get the current schema version, or 0 if no schema exists."""
    try:
        async with db.execute("SELECT MAX(version) FROM schema_version") as cursor:
            row = await cursor.fetchone()
            return row[0] if row and row[0] else 0
    except aiosqlite.OperationalError:
        return 0


#: Columns a migration adds, applied before its SQL only if missing. SQLite has
#: no ADD COLUMN IF NOT EXISTS, and a migration must survive being re-run
#: (tests re-apply from an earlier version against an up-to-date table).
MIGRATION_COLUMNS: dict[int, list[tuple[str, str, str]]] = {
    53: [("gateways", "home_load_source", "TEXT NOT NULL DEFAULT 'standard'")],
    54: [
        ("metrics", "active_reserve_pct", "INTEGER"),
        ("metrics_archive", "active_reserve_pct", "INTEGER"),
    ],
    58: [("users", "expires_at", "REAL")],
    59: [
        ("billing_periods", "pricing_kind", "TEXT NOT NULL DEFAULT 'static'"),
        ("billing_periods", "pricing_label", "TEXT NOT NULL DEFAULT ''"),
        ("billing_periods", "unpriced_import_kwh", "REAL NOT NULL DEFAULT 0"),
        ("billing_periods", "unpriced_export_kwh", "REAL NOT NULL DEFAULT 0"),
    ],
    63: [("gateways", "is_default", "INTEGER NOT NULL DEFAULT 0")],
    65: [("gateways", "home_load_source", "TEXT NOT NULL DEFAULT 'standard'")],
    67: [("notify_devices", "kind", "TEXT NOT NULL DEFAULT 'other'")],
    70: [("schedules", "start_date", "TEXT"), ("schedules", "end_date", "TEXT")],
    71: [("gateways", "apower_count", "INTEGER NOT NULL DEFAULT 1")],
    72: [("gateways", "pause_until", "REAL"), ("gateways", "pause_reason", "TEXT"),
         ("gateways", "pause_by", "TEXT")],
    73: [("billing_periods", "unreliable", "TEXT NOT NULL DEFAULT ''")],
}


async def _add_missing_columns(db: aiosqlite.Connection, version: int) -> None:
    for table, column, decl in MIGRATION_COLUMNS.get(version, []):
        async with db.execute(f"PRAGMA table_info({table})") as cur:
            existing = {row[1] for row in await cur.fetchall()}
        if column not in existing:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


async def run_migrations(db: aiosqlite.Connection) -> int:
    """Apply pending migrations. Returns the final schema version."""
    current = await get_schema_version(db)

    for version in sorted(MIGRATIONS.keys()):
        if version <= current:
            continue
        logger.info("Applying migration v%d", version)
        await _add_missing_columns(db, version)
        await db.executescript(MIGRATIONS[version])
        await db.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
            (version, time.time()),
        )
        await db.commit()

        # v8: seed default publishing groups from entity definitions
        if version == 8:
            await seed_default_groups(db)

    final = await get_schema_version(db)
    logger.info("Schema at v%d", final)
    return final


async def init_db(db_path: Path) -> aiosqlite.Connection:
    """Open the database, enable WAL + foreign keys, and run migrations."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = await aiosqlite.connect(str(db_path))
    # Set row_factory globally so all cursors return sqlite3.Row objects.
    # sqlite3.Row supports both integer index (row[0]) and string key (row["col"])
    # access, so all existing code works unchanged.  Setting it once here avoids
    # a race condition: the per-function set/finally-reset pattern was racy
    # because another coroutine could reset db.row_factory to None between
    # execute() and fetchone(), causing fetchone() to return a plain tuple.
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA foreign_keys=ON")
    await run_migrations(db)

    # Structural JSON rewrite that migration 43 pins the version for. Runs
    # after the DDL and is idempotent, so a repeat start is a no-op.
    try:
        renamed = await _rename_waves_to_time_periods(db)
        if renamed:
            logger.info("Renamed tariff waves -> time periods on %d service(s)", renamed)
    except Exception as exc:  # never block startup on tidying
        logger.warning("Tariff time-period rename skipped: %s", exc)

    # Safety: ensure metrics_archive exists even if v7 was applied before
    # the table was added to that migration's DDL.
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS metrics_archive (
            ts           REAL NOT NULL,
            battery_w    REAL,
            grid_w       REAL,
            solar_w      REAL,
            home_w       REAL,
            soc          REAL,
            sample_count INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_metrics_archive_ts
            ON metrics_archive(ts);
    """)

    return db


# ── Legal-notice acknowledgement ─────────────────────────────


async def has_acked_disclaimer(
    db: aiosqlite.Connection, user_id: str, version: str
) -> bool:
    """Whether this user has accepted THIS version of the notice.

    Version-scoped on purpose: consent to wording someone never read is not
    consent, so changing the notice materially re-prompts everyone.
    """
    async with db.execute(
        "SELECT 1 FROM disclaimer_acks WHERE user_id = ? AND version = ? LIMIT 1",
        (user_id, version),
    ) as cur:
        return await cur.fetchone() is not None


async def record_disclaimer_ack(
    db: aiosqlite.Connection,
    user_id: str,
    version: str,
    client_ip: str = "",
    user_agent: str = "",
) -> dict:
    """Record that a user accepted the notice. Idempotent per (user, version).

    Re-accepting does not write a second row — a user who clears their browser
    and sees the modal again has not consented twice, and duplicate rows would
    make the audit trail read as though they had.
    """
    if not await has_acked_disclaimer(db, user_id, version):
        await db.execute(
            "INSERT INTO disclaimer_acks (user_id, version, acked_at, client_ip, "
            "user_agent) VALUES (?, ?, ?, ?, ?)",
            (user_id, version, time.time(), client_ip, user_agent[:400]),
        )
        await db.commit()

    db.row_factory = aiosqlite.Row
    async with db.execute(
        "SELECT * FROM disclaimer_acks WHERE user_id = ? AND version = ? "
        "ORDER BY acked_at LIMIT 1",
        (user_id, version),
    ) as cur:
        row = await cur.fetchone()
    return dict(row) if row else {}


async def get_disclaimer_acks(db: aiosqlite.Connection, limit: int = 200) -> list[dict]:
    """The acknowledgement trail, most recent first."""
    db.row_factory = aiosqlite.Row
    async with db.execute(
        "SELECT * FROM disclaimer_acks ORDER BY acked_at DESC LIMIT ?", (limit,)
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def log_startup_event(db: aiosqlite.Connection, event: str, detail: str | None = None):
    """Write a startup log entry."""
    await db.execute(
        "INSERT INTO startup_log (ts, event, detail) VALUES (?, ?, ?)",
        (time.time(), event, detail),
    )
    await db.commit()


async def log_control_event(
    db: aiosqlite.Connection,
    event: str,
    action: str = "",
    power_w: int = 0,
    detail: str = "",
    hw_state: dict | None = None,
    gateway_id: str = "default",
) -> None:
    import json

    hw_json = json.dumps(hw_state) if hw_state else None
    await db.execute(
        "INSERT INTO control_log (ts, event, action, power_w, detail, hw_state_json, gateway_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (time.time(), event, action, power_w, detail, hw_json, gateway_id),
    )
    await db.commit()


async def save_control_state(
    db: aiosqlite.Connection,
    active: bool,
    action: str = "",
    power_w: int = 0,
    started_at: float = 0,
    watchdog_s: int = 3600,
    gateway_id: str = "default",
) -> None:
    # One row per gateway (migration 52).
    await db.execute(
        "INSERT INTO control_state "
        "(gateway_id, active, action, power_w, started_at, watchdog_s, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(gateway_id) DO UPDATE SET "
        "active=excluded.active, action=excluded.action, "
        "power_w=excluded.power_w, started_at=excluded.started_at, "
        "watchdog_s=excluded.watchdog_s, updated_at=excluded.updated_at",
        (gateway_id, int(active), action, power_w, started_at, watchdog_s, time.time()),
    )
    await db.commit()


async def load_control_state(
    db: aiosqlite.Connection,
    gateway_id: str = "default",
) -> dict:
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute(
            "SELECT * FROM control_state WHERE gateway_id=?", (gateway_id,)
        ) as cur:
            row = await cur.fetchone()
    finally:
        db.row_factory = aiosqlite.Row
    if row is None:
        return {"active": False, "action": "", "power_w": 0, "started_at": 0, "watchdog_s": 3600}
    return {
        "active": bool(row["active"]),
        "action": row["action"],
        "power_w": row["power_w"],
        "started_at": row["started_at"],
        "watchdog_s": row["watchdog_s"],
        "updated_at": row["updated_at"],
    }


# ── Gateway CRUD ──────────────────────────────────────────────

#: The row with ID 'default' owns the primary Home Assistant device and its
#: topics, and start-up recreates it; deleting it waits for the purge release
#: (D1, #296 item 43). Any other gateway, designated default or not, can go.
DEFAULT_ID_UNDELETABLE = (
    "The gateway with ID 'default' can't be deleted yet: it owns the primary "
    "Home Assistant device and topics. That waits for a later release."
)


async def get_gateways(db: aiosqlite.Connection) -> list[dict]:
    """List all gateways, the designated default first (#296 item 43).

    When none is marked (a fresh install creates its first gateway after the
    migrations run), the first in order is the default and is reported so.
    """
    db.row_factory = aiosqlite.Row
    try:
        rows = []
        async with db.execute(
            "SELECT * FROM gateways ORDER BY is_default DESC, display_order, id"
        ) as cursor:
            async for row in cursor:
                rows.append(dict(row))
        if rows and not any(r.get("is_default") for r in rows):
            rows[0]["is_default"] = 1
        return rows
    finally:
        db.row_factory = aiosqlite.Row


async def set_default_gateway(db: aiosqlite.Connection, gateway_id: str) -> bool:
    """Designate ``gateway_id`` the default; the mark moves off any other.
    Returns False if there is no such gateway."""
    if await get_gateway(db, gateway_id) is None:
        return False
    await db.execute(
        "UPDATE gateways SET is_default = CASE WHEN id = ? THEN 1 ELSE 0 END",
        (gateway_id,),
    )
    await db.commit()
    return True


async def get_gateway(db: aiosqlite.Connection, gateway_id: str) -> dict | None:
    """Get a single gateway by ID."""
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute("SELECT * FROM gateways WHERE id = ?", (gateway_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None
    finally:
        db.row_factory = aiosqlite.Row


async def create_gateway(
    db: aiosqlite.Connection,
    gateway_id: str,
    name: str,
    host: str,
    port: int = 502,
    unit_id: int = 1,
    description: str = "",
    poll_interval: int = 10,
    timeout: float = 10.0,
    mock: bool = False,
    device_type: str = "agate",
    publish_to_ha: bool = True,
) -> dict:
    """Create a new gateway. ``device_type`` is 'agate' (full battery system)
    or 'mac1' (Meter Adaptor Collar — metering only, far fewer models).
    ``publish_to_ha`` is set at creation, before the gateway first starts, so
    an opted-out gateway never reaches Home Assistant even briefly (#96)."""
    now = time.time()
    # Find next display_order
    async with db.execute("SELECT COALESCE(MAX(display_order), -1) + 1 FROM gateways") as cur:
        order = (await cur.fetchone())[0]

    await db.execute(
        "INSERT INTO gateways (id, name, host, port, unit_id, enabled, created_at, "
        "description, poll_interval, timeout, display_order, mock, device_type, "
        "publish_to_ha) "
        "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            gateway_id,
            name,
            host,
            port,
            unit_id,
            now,
            description,
            poll_interval,
            timeout,
            order,
            int(mock),
            device_type if device_type in DEVICE_TYPES else "agate",
            int(publish_to_ha),
        ),
    )
    await db.commit()
    return await get_gateway(db, gateway_id)  # type: ignore[return-value]


async def update_gateway(
    db: aiosqlite.Connection,
    gateway_id: str,
    **kwargs: object,
) -> dict | None:
    """Update gateway fields. Accepts any column name as keyword arg."""
    existing = await get_gateway(db, gateway_id)
    if existing is None:
        return None
    if not kwargs:
        return existing

    set_clause = ", ".join(f"{k} = ?" for k in kwargs)
    values = list(kwargs.values())
    values.append(gateway_id)
    await db.execute(
        f"UPDATE gateways SET {set_clause} WHERE id = ?",  # noqa: S608
        values,
    )
    await db.commit()
    return await get_gateway(db, gateway_id)


async def delete_gateway(db: aiosqlite.Connection, gateway_id: str) -> bool:
    """Delete a gateway, its catalog, and its metrics. Returns True if deleted.

    The FK children (``device_points`` → ``device_models`` → ``gateways``, and
    ``gateway_state``) have no ON DELETE CASCADE, so a gateway that captured a
    SunSpec catalog would otherwise fail with a FOREIGN KEY constraint error.
    Delete them in dependency order first, then purge metrics, then the row.
    """
    if gateway_id == "default":
        raise ValueError(DEFAULT_ID_UNDELETABLE)

    # device_points references device_models — delete points before models.
    with contextlib.suppress(aiosqlite.OperationalError):
        await db.execute(
            "DELETE FROM device_points WHERE model_db_id IN "
            "(SELECT id FROM device_models WHERE gateway_id = ?)",
            (gateway_id,),
        )
    # Remaining FK children + metrics (no FK, but clean them up too).
    for table in ("device_models", "gateway_state", "metrics", "metrics_archive",
                  "battery_ratings"):
        with contextlib.suppress(aiosqlite.OperationalError):
            await db.execute(
                f"DELETE FROM {table} WHERE gateway_id = ?",  # noqa: S608
                (gateway_id,),
            )

    cur = await db.execute("DELETE FROM gateways WHERE id = ?", (gateway_id,))
    # The designated default went: the next in order becomes the default.
    await db.execute(
        "UPDATE gateways SET is_default = 1 "
        "WHERE id = (SELECT id FROM gateways ORDER BY display_order, id LIMIT 1) "
        "AND NOT EXISTS (SELECT 1 FROM gateways WHERE is_default = 1)"
    )
    await db.commit()
    return cur.rowcount > 0


# ── Site config ───────────────────────────────────────────────


async def get_site_config(db: aiosqlite.Connection) -> dict:
    """Get site configuration."""
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute("SELECT * FROM site_config WHERE id = 1") as cur:
            row = await cur.fetchone()
            if row is None:
                return {
                    "name": "My Site",
                    "description": "",
                    "meter_number": "",
                    "account_number": "",
                    "ac_service_type": 1,
                    "aggregate_entities": True,
                }
            return {
                "name": row["name"],
                "description": row["description"],
                "meter_number": row["meter_number"],
                "account_number": row["account_number"],
                "ac_service_type": row["ac_service_type"],
                "aggregate_entities": bool(row["aggregate_entities"]),
                "updated_at": row["updated_at"],
                "full_backup": bool(row["full_backup"]) if "full_backup" in row.keys() else False,
                "grid_forming": bool(row["grid_forming"])
                if "grid_forming" in row.keys()
                else False,
                "generator_input": bool(row["generator_input"])
                if "generator_input" in row.keys()
                else False,
                "solar_type": row["solar_type"] if "solar_type" in row.keys() else "none",
                "solar_kwp": float(row["solar_kwp"]) if "solar_kwp" in row.keys() else 0.0,
                "load_shedding": bool(row["load_shedding"])
                if "load_shedding" in row.keys()
                else False,
                "nonbackup_loads": bool(row["nonbackup_loads"])
                if "nonbackup_loads" in row.keys()
                else False,
                "battery_label": row["battery_label"] if "battery_label" in row.keys() else "",
            }
    finally:
        db.row_factory = aiosqlite.Row


async def update_site_config(db: aiosqlite.Connection, **kwargs: object) -> dict:
    """Update site configuration fields."""
    if not kwargs:
        return await get_site_config(db)
    kwargs["updated_at"] = time.time()
    set_clause = ", ".join(f"{k} = ?" for k in kwargs)
    values = list(kwargs.values())
    await db.execute(
        f"UPDATE site_config SET {set_clause} WHERE id = 1",  # noqa: S608
        values,
    )
    await db.commit()
    return await get_site_config(db)


# ── Electricity Utility Services (Layer 1) ────────────────────────

# Mutable service columns. Billing/tariff params added in migration 33.
_SERVICE_FIELDS = (
    "name", "meter_number", "account", "ac_service", "rated_amps",
    "has_tou", "has_peak_demand", "has_export_bonus", "min_monthly_bill", "pricing_api",
    "demand_window", "bonus_window", "pricing",
    # plan description + what the plan permits (migration 36)
    "plan_type", "export_allowed", "export_limit_kw",
    # Solar vs BATTERY export are separate permissions (migration 44): a
    # subsidy commonly bans exporting battery energy while solar stays fine.
    "solar_export_allowed", "battery_export_allowed", "export_restriction_note",
    "charging_allowed", "discharging_allowed",
    # Lifecycle + supplier identity (migration 40). A retired service keeps its
    # history; retailer and network change independently of each other.
    "enabled", "retailer", "network", "plan_version", "plan_started_at",
    # Connection-level, granted by the network (migration 42).
    "pto_status", "pto_date", "pto_reference",
    # Where the service is billed (migration 38). Advisory: records the
    # timezone the plan's TOU windows are written in so it can be checked
    # against the clock the engine actually runs on.
    "country", "timezone",
)
_SERVICE_JSON_FIELDS = ("demand_window", "bonus_window", "pricing")


def _decode_service(row: dict) -> dict:
    """Decode the JSON billing columns to objects (None stays None)."""
    for f in _SERVICE_JSON_FIELDS:
        raw = row.get(f)
        if isinstance(raw, str) and raw:
            try:
                row[f] = json.loads(raw)
            except (ValueError, TypeError):
                row[f] = None
    return row


async def get_services(db: aiosqlite.Connection) -> list[dict]:
    """List all electricity utility services, in display order."""
    db.row_factory = aiosqlite.Row
    try:
        rows = []
        async with db.execute(
            "SELECT * FROM services ORDER BY display_order, created_at, id"
        ) as cur:
            async for row in cur:
                rows.append(_decode_service(dict(row)))
        return rows
    finally:
        db.row_factory = aiosqlite.Row


async def get_service(db: aiosqlite.Connection, service_id: str) -> dict | None:
    """Get a single service by ID."""
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute("SELECT * FROM services WHERE id = ?", (service_id,)) as cur:
            row = await cur.fetchone()
            return _decode_service(dict(row)) if row else None
    finally:
        db.row_factory = aiosqlite.Row


async def create_service(
    db: aiosqlite.Connection,
    name: str,
    meter_number: str = "",
    account: str = "",
    ac_service: int = 1,
    rated_amps: int = 0,
) -> dict:
    """Create a new utility service (core fields; billing set via update)."""
    import uuid

    service_id = f"svc_{uuid.uuid4().hex[:8]}"
    now = time.time()
    async with db.execute("SELECT COALESCE(MAX(display_order), -1) + 1 FROM services") as cur:
        order = (await cur.fetchone())[0]
    await db.execute(
        "INSERT INTO services "
        "(id, name, meter_number, account, ac_service, rated_amps, display_order, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (service_id, name, meter_number, account, int(ac_service), int(rated_amps), order, now),
    )
    # Open its first plan immediately. Migration 45 backfills services that
    # already existed, but without this a service created AFTERWARDS would have
    # no plan history at all — so plan_at() returns None for every instant and
    # a later switch has no predecessor to close. The invariant the resolver
    # relies on is "every service has at least one plan".
    await db.execute(
        "INSERT INTO service_plans (id, service_id, plan_version, valid_from, "
        "valid_to, note, created_at) VALUES (?, ?, 1, ?, NULL, ?, ?)",
        (f"plan_{service_id}_v1", service_id, now, "opened with the service", now),
    )
    await db.commit()
    return await get_service(db, service_id)  # type: ignore[return-value]


async def update_service(
    db: aiosqlite.Connection, service_id: str, **kwargs: object
) -> dict | None:
    """Update a service. Only known columns are applied; JSON billing fields are
    encoded (None → SQL NULL)."""
    existing = await get_service(db, service_id)
    if existing is None:
        return None
    updates = {k: v for k, v in kwargs.items() if k in _SERVICE_FIELDS}
    if not updates:
        return existing
    for f in _SERVICE_JSON_FIELDS:
        if f in updates and updates[f] is not None and not isinstance(updates[f], str):
            updates[f] = json.dumps(updates[f])
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values())
    values.append(service_id)
    await db.execute(
        f"UPDATE services SET {set_clause} WHERE id = ?",  # noqa: S608
        values,
    )
    await db.commit()
    return await get_service(db, service_id)


async def delete_service(db: aiosqlite.Connection, service_id: str) -> bool:
    """Delete a service. Returns True if a row was removed."""
    cur = await db.execute("DELETE FROM services WHERE id = ?", (service_id,))
    await db.commit()
    return cur.rowcount > 0


# ── Scheduler (SCH1) ──────────────────────────────────────────

# Mutable columns a PATCH may touch. id/created_at are immutable.
_SCHEDULE_FIELDS = (
    "name",
    "enabled",
    "when_spec",
    "action",
    "params",
    "target_type",
    "target_id",
    "release",
    "conflict",
    "priority",
    # v2 fields
    "trigger_kind",
    "trigger_spec",
    "entry_conditions",
    "exit_conditions",
    "duration_s",
    "release_policy",
    "missed_policy",
    "entry_hold_s",
    "ha_actions",
    "start_date",
    "end_date",
)
# Columns stored as JSON text but always surfaced as dicts (default {} when absent).
_SCHEDULE_JSON_FIELDS = ("when_spec", "params", "trigger_spec")
# JSON columns surfaced as lists (default [] when absent/NULL).
_SCHEDULE_LIST_JSON_FIELDS = ("ha_actions",)
# JSON columns that are meaningfully nullable: NULL decodes to None (not {}),
# because for a condition tree "no gate / disabled" differs from "empty tree".
_SCHEDULE_NULLABLE_JSON_FIELDS = ("entry_conditions", "exit_conditions")


def _decode_schedule(row: dict) -> dict:
    """Turn a raw DB row into an API-shaped dict (JSON fields → objects)."""
    d = dict(row)
    d["enabled"] = bool(d.get("enabled", 1))
    for f in _SCHEDULE_JSON_FIELDS:
        raw = d.get(f) or "{}"
        try:
            d[f] = json.loads(raw)
        except (ValueError, TypeError):
            d[f] = {}
    for f in _SCHEDULE_NULLABLE_JSON_FIELDS:
        raw = d.get(f)
        if raw in (None, ""):
            d[f] = None
        else:
            try:
                d[f] = json.loads(raw)
            except (ValueError, TypeError):
                d[f] = None
    for f in _SCHEDULE_LIST_JSON_FIELDS:
        raw = d.get(f)
        if raw in (None, ""):
            d[f] = []
        else:
            try:
                d[f] = json.loads(raw)
            except (ValueError, TypeError):
                d[f] = []
    return d


async def get_schedules(db: aiosqlite.Connection) -> list[dict]:
    """List all schedule entries, highest priority first then newest."""
    db.row_factory = aiosqlite.Row
    try:
        rows = []
        async with db.execute(
            # priority first, then OLDEST first: at equal priority the
            # longest-standing entry outranks one added later, so adding a rule
            # never silently displaces an established one. Reordering is done by
            # setting priority explicitly.
            "SELECT * FROM schedules ORDER BY priority DESC, created_at ASC, id"
        ) as cur:
            async for row in cur:
                rows.append(_decode_schedule(dict(row)))
        return rows
    finally:
        db.row_factory = aiosqlite.Row


async def get_schedule(db: aiosqlite.Connection, schedule_id: str) -> dict | None:
    """Get a single schedule by ID."""
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)) as cur:
            row = await cur.fetchone()
            return _decode_schedule(dict(row)) if row else None
    finally:
        db.row_factory = aiosqlite.Row


async def create_schedule(
    db: aiosqlite.Connection,
    name: str,
    when_spec: dict,
    action: str,
    params: dict | None = None,
    target_type: str = "gateway",
    target_id: str | None = None,
    enabled: bool = True,
    release: str = "release",
    conflict: str = "defer",
    priority: int = 0,
    *,
    trigger_kind: str | None = None,
    trigger_spec: dict | None = None,
    entry_conditions: dict | None = None,
    exit_conditions: dict | None = None,
    duration_s: int | None = None,
    release_policy: str = "release",
    missed_policy: str = "late_fire_remaining",
    entry_hold_s: int = 0,
    ha_actions: list | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """Create a schedule entry. Returns the created (decoded) row."""
    import uuid

    schedule_id = f"sch_{uuid.uuid4().hex[:8]}"
    now = time.time()
    await db.execute(
        "INSERT INTO schedules "
        "(id, name, enabled, when_spec, action, params, target_type, target_id, "
        " release, conflict, priority, created_at, updated_at, "
        " trigger_kind, trigger_spec, entry_conditions, exit_conditions, "
        " duration_s, release_policy, missed_policy, entry_hold_s, ha_actions,"
        " start_date, end_date) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            schedule_id,
            name,
            int(enabled),
            json.dumps(when_spec),
            action,
            json.dumps(params or {}),
            target_type,
            target_id,
            release,
            conflict,
            int(priority),
            now,
            now,
            trigger_kind,
            json.dumps(trigger_spec or {}),
            json.dumps(entry_conditions) if entry_conditions is not None else None,
            json.dumps(exit_conditions) if exit_conditions is not None else None,
            duration_s,
            release_policy,
            missed_policy,
            int(entry_hold_s or 0),
            json.dumps(ha_actions or []),
            start_date or None,
            end_date or None,
        ),
    )
    await db.commit()
    return await get_schedule(db, schedule_id)  # type: ignore[return-value]


async def update_schedule(
    db: aiosqlite.Connection, schedule_id: str, **kwargs: object
) -> dict | None:
    """Update a schedule. Only known columns are applied; dict fields JSON-encoded."""
    existing = await get_schedule(db, schedule_id)
    if existing is None:
        return None
    updates = {k: v for k, v in kwargs.items() if k in _SCHEDULE_FIELDS}
    if not updates:
        return existing
    for f in _SCHEDULE_JSON_FIELDS:
        if f in updates and not isinstance(updates[f], str):
            updates[f] = json.dumps(updates[f])
    for f in _SCHEDULE_LIST_JSON_FIELDS:
        if f in updates and not isinstance(updates[f], str):
            updates[f] = json.dumps(updates[f] or [])
    # Nullable JSON (condition trees): encode dicts, but leave None as SQL NULL.
    for f in _SCHEDULE_NULLABLE_JSON_FIELDS:
        if f in updates and updates[f] is not None and not isinstance(updates[f], str):
            updates[f] = json.dumps(updates[f])
    if "enabled" in updates:
        updates["enabled"] = int(bool(updates["enabled"]))
    updates["updated_at"] = time.time()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values())
    values.append(schedule_id)
    await db.execute(
        f"UPDATE schedules SET {set_clause} WHERE id = ?",  # noqa: S608
        values,
    )
    await db.commit()
    return await get_schedule(db, schedule_id)


async def delete_schedule(db: aiosqlite.Connection, schedule_id: str) -> bool:
    """Delete a schedule entry. Returns True if a row was removed."""
    cur = await db.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
    await db.commit()
    return cur.rowcount > 0


async def log_schedule_event(
    db: aiosqlite.Connection,
    schedule_id: str | None,
    action: str,
    target: str,
    result: str,
    detail: str = "",
) -> None:
    """Append an audit row to schedule_log."""
    await db.execute(
        "INSERT INTO schedule_log (ts, schedule_id, action, target, result, detail) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (time.time(), schedule_id, action, target, result, detail),
    )
    await db.commit()


async def get_schedule_log(
    db: aiosqlite.Connection,
    limit: int = 100,
    schedule_id: str | None = None,
    status: str | None = None,
) -> list[dict]:
    """Return the most recent schedule_log rows, newest first, optionally
    filtered by ``schedule_id`` and/or ``status`` (the audit ``result``)."""
    db.row_factory = aiosqlite.Row
    clauses, args = [], []
    if schedule_id is not None:
        clauses.append("schedule_id = ?")
        args.append(schedule_id)
    if status is not None:
        clauses.append("result = ?")
        args.append(status)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    args.append(limit)
    try:
        rows = []
        async with db.execute(
            f"SELECT * FROM schedule_log {where}ORDER BY ts DESC, id DESC LIMIT ?",  # noqa: S608
            args,
        ) as cur:
            async for row in cur:
                rows.append(dict(row))
        return rows
    finally:
        db.row_factory = aiosqlite.Row


# ── Generic app_config key/value ─────────────────────────────


async def set_app_config(db: aiosqlite.Connection, key: str, value: str) -> None:
    """Upsert a value into the generic app_config key/value store."""
    await db.execute(
        "INSERT INTO app_config (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    await db.commit()


async def get_app_config(
    db: aiosqlite.Connection, key: str, default: str | None = None
) -> str | None:
    """Read a value from the app_config key/value store, or ``default``."""
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT value FROM app_config WHERE key = ?", (key,)) as cur:
        row = await cur.fetchone()
        return row["value"] if row else default


# ── Billing-period history (tariff reporting, Phase C) ───────

_BILLING_PERIOD_FIELDS = (
    "gateway_id", "period_start", "period_end", "demand_peak_kw", "demand_charge",
    "reward_kwh", "reward_credit", "charge_kwh", "charge_net_kwh", "charge_cost",
    "fixed_charges", "net_total", "created_at",
    # Who supplied this period (migration 40), snapshotted at close.
    "service_id", "retailer", "network", "plan_version",
    # Consumption priced by the rate model (migration 41).
    "energy_cost", "energy_credit",
    # How the energy was priced + what had no price (migration 59, #89).
    "pricing_kind", "pricing_label", "unpriced_import_kwh", "unpriced_export_kwh",
    # Why the figures can't be right, or '' (migration 73, #581).
    "unreliable",
)


async def service_has_history(db: aiosqlite.Connection, service_id: str) -> int:
    """How many closed billing periods were produced by this service."""
    async with db.execute(
        "SELECT COUNT(*) FROM billing_periods WHERE service_id = ?", (service_id,)
    ) as cur:
        row = await cur.fetchone()
        return int(row[0]) if row else 0


async def start_new_plan(
    db: aiosqlite.Connection,
    service_id: str,
    *,
    retailer: str | None = None,
    network: str | None = None,
    started_at: float | None = None,
) -> dict | None:
    """Begin a new plan on this service: bump the version, stamp the start.

    Totals reset at this boundary because the CURRENT period is closed by the
    caller (the demand tracker) and the next one opens under the new version —
    a period must never span two price sets, or its cost is an average of
    tariffs that were never both in force.

    History is untouched: closed periods carry their own snapshot of retailer,
    network and plan_version, so they keep reading as what they were.

    CONNECTION-LEVEL fields are deliberately NOT touched: PTO, its date and
    reference, and the approved export limit are the network's grant against
    the connection point. They survive a change of retailer or plan, and a
    test pins that — previously they were preserved only because this function
    happened not to mention them.

    A ``service_plans`` row is written too. Without it this function — which is
    what the Settings "switch plan" button calls — would move the service row
    forward while leaving the plan history behind, so the dated history added in
    migration 45 would be complete only for switches recorded through the newer
    plans API and silently stale for every one made through the UI.
    """
    row = await get_service(db, service_id)
    if row is None:
        return None
    stamp = started_at if started_at is not None else time.time()
    updates: dict = {
        "plan_version": int(row.get("plan_version") or 1) + 1,
        "plan_started_at": stamp,
    }
    if retailer is not None:
        updates["retailer"] = retailer.strip()
    if network is not None:
        updates["network"] = network.strip()

    # Record the plan BEFORE the service row moves: record_plan_change derives
    # the new plan's version from the service's current one, so doing it after
    # the bump would skip a version.
    current = await plan_at(db, service_id, stamp)
    if current is not None and stamp <= float(current["valid_from"]):
        # The switch lands on the very instant the plan in force began — there
        # is no interval to split, and inserting a second plan there would be a
        # zero-length range record_plan_change rightly refuses. Amend that plan
        # instead; no history is lost because none elapsed.
        await db.execute(
            "UPDATE service_plans SET plan_version = ?, retailer = ?, network = ? "
            "WHERE id = ?",
            (
                updates["plan_version"],
                updates.get("retailer", current["retailer"]),
                updates.get("network", current["network"]),
                current["id"],
            ),
        )
        await db.commit()
    else:
        await record_plan_change(
            db,
            service_id,
            valid_from=stamp,
            retailer=updates.get("retailer"),
            network=updates.get("network"),
            note="switched via start_new_plan",
        )

    return await update_service(db, service_id, **updates)


async def insert_billing_period(db: aiosqlite.Connection, record: dict) -> None:
    """Persist one closed billing period. Idempotent on (gateway_id,
    period_start) — a re-snapshot of the same period is ignored. Fields the
    caller omits fall back to 0 (the columns are NOT NULL)."""
    cols = ", ".join(_BILLING_PERIOD_FIELDS)
    placeholders = ", ".join("?" for _ in _BILLING_PERIOD_FIELDS)
    # Per-field defaults: the numeric columns fall back to 0, but the supplier
    # columns are TEXT and would otherwise be written as the integer 0, which
    # then renders as "0" where a retailer name belongs.
    text_defaults = {
        "retailer": "", "network": "", "pricing_kind": "static", "pricing_label": "",
        "unreliable": "",
    }
    defaults: dict = {"service_id": None, "plan_version": 1, **text_defaults}
    await db.execute(
        f"INSERT INTO billing_periods ({cols}) VALUES ({placeholders}) "
        "ON CONFLICT(gateway_id, period_start) DO NOTHING",
        tuple(record.get(f, defaults.get(f, 0)) for f in _BILLING_PERIOD_FIELDS),
    )
    await db.commit()


async def mark_billing_period_unreliable(
    db: aiosqlite.Connection, period_id: int, reason: str
) -> None:
    """Flag one closed billing period as not reliable, with the reason (#581).
    Its figures stay as recorded; the reporting views leave it out."""
    await db.execute("UPDATE billing_periods SET unreliable = ? WHERE id = ?", (reason, period_id))
    await db.commit()


async def get_billing_periods(
    db: aiosqlite.Connection, gateway_id: str = "default", limit: int = 36
) -> list[dict]:
    """Closed billing periods for a gateway, most-recent first."""
    db.row_factory = aiosqlite.Row
    rows = []
    async with db.execute(
        "SELECT * FROM billing_periods WHERE gateway_id = ? "
        "ORDER BY period_start DESC LIMIT ?",
        (gateway_id, limit),
    ) as cur:
        async for row in cur:
            rows.append(dict(row))
    return rows


# ── HA instances (multi-HA entity access) ────────────────────

_HA_FIELDS = ("name", "base_url", "token", "is_default", "enabled")


def _decode_ha(row: dict) -> dict:
    d = dict(row)
    d["is_default"] = bool(d.get("is_default", 0))
    d["enabled"] = bool(d.get("enabled", 1))
    return d


async def get_ha_instances(db: aiosqlite.Connection) -> list[dict]:
    db.row_factory = aiosqlite.Row
    rows = []
    async with db.execute("SELECT * FROM ha_instances ORDER BY is_default DESC, name") as cur:
        async for row in cur:
            rows.append(_decode_ha(dict(row)))
    return rows


async def get_ha_instance(db: aiosqlite.Connection, ha_id: str) -> dict | None:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM ha_instances WHERE id = ?", (ha_id,)) as cur:
        row = await cur.fetchone()
        return _decode_ha(dict(row)) if row else None


async def create_ha_instance(
    db: aiosqlite.Connection,
    name: str,
    base_url: str,
    token: str | None = None,
    is_default: bool = False,
    enabled: bool = True,
    ha_id: str | None = None,
) -> dict:
    import uuid

    ha_id = ha_id or f"ha_{uuid.uuid4().hex[:8]}"
    now = time.time()
    if is_default:  # only one default
        await db.execute("UPDATE ha_instances SET is_default = 0")
    await db.execute(
        "INSERT INTO ha_instances "
        "(id, name, base_url, token, is_default, enabled, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (ha_id, name, base_url.rstrip("/"), token, int(is_default), int(enabled), now, now),
    )
    await db.commit()
    return await get_ha_instance(db, ha_id)  # type: ignore[return-value]


async def update_ha_instance(db: aiosqlite.Connection, ha_id: str, **kwargs: object) -> dict | None:
    existing = await get_ha_instance(db, ha_id)
    if existing is None:
        return None
    updates = {k: v for k, v in kwargs.items() if k in _HA_FIELDS}
    if not updates:
        return existing
    if "base_url" in updates and isinstance(updates["base_url"], str):
        updates["base_url"] = updates["base_url"].rstrip("/")
    for f in ("is_default", "enabled"):
        if f in updates:
            updates[f] = int(bool(updates[f]))
    if updates.get("is_default"):
        await db.execute("UPDATE ha_instances SET is_default = 0")
    updates["updated_at"] = time.time()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = [*updates.values(), ha_id]
    await db.execute(f"UPDATE ha_instances SET {set_clause} WHERE id = ?", values)  # noqa: S608
    await db.commit()
    return await get_ha_instance(db, ha_id)


async def delete_ha_instance(db: aiosqlite.Connection, ha_id: str) -> bool:
    cur = await db.execute("DELETE FROM ha_instances WHERE id = ?", (ha_id,))
    # Cascade: drop the instance's exposed-entity allowlist too.
    await db.execute("DELETE FROM ha_exposed_entities WHERE instance_id = ?", (ha_id,))
    # ...and its notification devices, which can't send without it.
    await db.execute("DELETE FROM notify_devices WHERE instance_id = ?", (ha_id,))
    await db.commit()
    return cur.rowcount > 0


# ── Notification devices (#296 item 48) ──

_NOTIFY_DEVICE_FIELDS = ("alias", "instance_id", "service", "enabled", "kind")


def _decode_notify_device(row: dict) -> dict:
    d = dict(row)
    d["enabled"] = bool(d.get("enabled", 1))
    return d


async def get_notify_devices(db: aiosqlite.Connection) -> list[dict]:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM notify_devices ORDER BY alias, id") as cur:
        return [_decode_notify_device(dict(r)) async for r in cur]


async def get_notify_device(db: aiosqlite.Connection, device_id: str) -> dict | None:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM notify_devices WHERE id = ?", (device_id,)) as cur:
        row = await cur.fetchone()
        return _decode_notify_device(dict(row)) if row else None


async def create_notify_device(
    db: aiosqlite.Connection, alias: str, instance_id: str, service: str, enabled: bool = True,
    kind: str = "other",
) -> dict:
    """Raises aiosqlite.IntegrityError when that service on that instance is already saved."""
    import uuid

    device_id = f"nd_{uuid.uuid4().hex[:8]}"
    now = time.time()
    await db.execute(
        "INSERT INTO notify_devices (id, alias, instance_id, service, enabled, kind, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (device_id, alias, instance_id, service, int(enabled), kind, now, now),
    )
    await db.commit()
    return await get_notify_device(db, device_id)  # type: ignore[return-value]


async def update_notify_device(
    db: aiosqlite.Connection, device_id: str, **kwargs: object
) -> dict | None:
    existing = await get_notify_device(db, device_id)
    if existing is None:
        return None
    updates = {k: v for k, v in kwargs.items() if k in _NOTIFY_DEVICE_FIELDS}
    if not updates:
        return existing
    if "enabled" in updates:
        updates["enabled"] = int(bool(updates["enabled"]))
    updates["updated_at"] = time.time()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    await db.execute(
        f"UPDATE notify_devices SET {set_clause} WHERE id = ?",  # noqa: S608
        [*updates.values(), device_id],
    )
    await db.commit()
    return await get_notify_device(db, device_id)


async def delete_notify_device(db: aiosqlite.Connection, device_id: str) -> bool:
    cur = await db.execute("DELETE FROM notify_devices WHERE id = ?", (device_id,))
    await db.commit()
    return cur.rowcount > 0


# ── HA exposed-entity allowlist (which entities become ha:* sensors) ──


async def get_exposed_entities(db: aiosqlite.Connection, instance_id: str) -> set[str]:
    """Entity ids exposed for one instance."""
    db.row_factory = aiosqlite.Row
    out: set[str] = set()
    async with db.execute(
        "SELECT entity_id FROM ha_exposed_entities WHERE instance_id = ?", (instance_id,)
    ) as cur:
        async for row in cur:
            out.add(row["entity_id"])
    return out


async def get_all_exposed_entities(db: aiosqlite.Connection) -> dict[str, set[str]]:
    """All allowlists keyed by instance_id → {entity_id, ...}."""
    db.row_factory = aiosqlite.Row
    out: dict[str, set[str]] = {}
    async with db.execute("SELECT instance_id, entity_id FROM ha_exposed_entities") as cur:
        async for row in cur:
            out.setdefault(row["instance_id"], set()).add(row["entity_id"])
    return out


# ── Persisted application logs ───────────────────────────────


async def insert_logs(db: aiosqlite.Connection, rows: list[dict]) -> int:
    """Batch-insert log rows (dicts: ts, level, name, message, gateway_id)."""
    if not rows:
        return 0
    await db.executemany(
        "INSERT INTO logs (ts, level, name, message, gateway_id) VALUES (?, ?, ?, ?, ?)",
        [
            (r.get("ts"), r.get("level"), r.get("name"), r.get("message"),
             r.get("gateway_id") or "")
            for r in rows
        ],
    )
    await db.commit()
    return len(rows)


async def query_logs(
    db: aiosqlite.Connection,
    *,
    start_ts: float | None = None,
    end_ts: float | None = None,
    level: str | None = None,
    gateway_id: str | None = None,
    source: str | None = None,
    search: str | None = None,
    limit: int = 200,
    offset: int = 0,
    max_limit: int = 2000,
) -> dict:
    """Filtered log history (newest first) + total match count for pagination.

    ``limit`` is capped at ``max_limit``: 2000 for the Logs tab, more for an export.
    """
    db.row_factory = aiosqlite.Row
    where: list[str] = []
    params: list = []
    if start_ts is not None:
        where.append("ts >= ?")
        params.append(start_ts)
    if end_ts is not None:
        where.append("ts <= ?")
        params.append(end_ts)
    if level:
        where.append("level = ?")
        params.append(level.upper())
    if gateway_id:
        where.append("gateway_id = ?")
        params.append(gateway_id)
    if source:
        where.append("name = ?")
        params.append(source)
    if search:
        where.append("message LIKE ?")
        params.append(f"%{search}%")
    clause = (" WHERE " + " AND ".join(where)) if where else ""

    async with db.execute(f"SELECT COUNT(*) AS n FROM logs{clause}", params) as cur:  # noqa: S608
        total = (await cur.fetchone())["n"]
    rows = []
    async with db.execute(
        f"SELECT ts, level, name, message, gateway_id FROM logs{clause} "  # noqa: S608
        "ORDER BY ts DESC LIMIT ? OFFSET ?",
        [*params, max(1, min(limit, max_limit)), max(0, offset)],
    ) as cur:
        async for row in cur:
            rows.append(dict(row))
    return {"logs": rows, "total": total}


async def purge_logs(db: aiosqlite.Connection, older_than_ts: float) -> int:
    """Delete log rows older than a cutoff (retention). Returns rows removed."""
    cur = await db.execute("DELETE FROM logs WHERE ts < ?", (older_than_ts,))
    await db.commit()
    return cur.rowcount


async def log_sources(db: aiosqlite.Connection) -> list[str]:
    """Distinct logger names present (for the Source filter dropdown)."""
    db.row_factory = aiosqlite.Row
    out = []
    sql = "SELECT DISTINCT name FROM logs WHERE name IS NOT NULL ORDER BY name"
    async with db.execute(sql) as cur:
        async for row in cur:
            out.append(row["name"])
    return out


# ── Users (multi-user Phase 1) ───────────────────────────────

_USER_FIELDS = ("username", "password_hash", "role", "enabled", "expires_at")


def _decode_user(row: dict) -> dict:
    d = dict(row)
    d["enabled"] = bool(d.get("enabled", 1))
    return d


def user_expired(user: dict, now: float | None = None) -> bool:
    """True once the account's ``expires_at`` (epoch s, None = never) has passed."""
    exp = user.get("expires_at")
    return exp is not None and (time.time() if now is None else now) >= exp


async def count_users(db: aiosqlite.Connection) -> int:
    async with db.execute("SELECT COUNT(*) AS n FROM users") as cur:
        return (await cur.fetchone())[0]


async def get_users(db: aiosqlite.Connection) -> list[dict]:
    db.row_factory = aiosqlite.Row
    rows = []
    async with db.execute("SELECT * FROM users ORDER BY username") as cur:
        async for row in cur:
            rows.append(_decode_user(dict(row)))
    return rows


async def get_user(db: aiosqlite.Connection, user_id: str) -> dict | None:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM users WHERE id = ?", (user_id,)) as cur:
        row = await cur.fetchone()
        return _decode_user(dict(row)) if row else None


async def get_user_by_username(db: aiosqlite.Connection, username: str) -> dict | None:
    """Look a user up by name, ignoring case ("Admin" logs in as "admin").

    The column's UNIQUE constraint is case-sensitive, so an older database can
    hold both "Admin" and "admin"; an exact match wins then. New names that
    differ only in case are refused at creation (users_api), not by an index,
    because adding one would stop such a database from starting.
    """
    db.row_factory = aiosqlite.Row
    async with db.execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE "
        "ORDER BY (username = ?) DESC LIMIT 1",
        (username, username),
    ) as cur:
        row = await cur.fetchone()
        return _decode_user(dict(row)) if row else None


async def create_user(
    db: aiosqlite.Connection,
    username: str,
    password_hash: str,
    role: str = "viewer",
    enabled: bool = True,
    expires_at: float | None = None,
) -> dict:
    import uuid

    user_id = f"user_{uuid.uuid4().hex[:8]}"
    now = time.time()
    await db.execute(
        "INSERT INTO users (id, username, password_hash, role, enabled, created_at, "
        "updated_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, username, password_hash, role, int(enabled), now, now, expires_at),
    )
    await db.commit()
    return await get_user(db, user_id)  # type: ignore[return-value]


async def update_user(db: aiosqlite.Connection, user_id: str, **kwargs: object) -> dict | None:
    existing = await get_user(db, user_id)
    if existing is None:
        return None
    allowed = (*_USER_FIELDS, "last_login_at")
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return existing
    if "enabled" in updates:
        updates["enabled"] = int(bool(updates["enabled"]))
    updates["updated_at"] = time.time()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    await db.execute(
        f"UPDATE users SET {set_clause} WHERE id = ?",  # noqa: S608
        [*updates.values(), user_id],
    )
    await db.commit()
    return await get_user(db, user_id)


async def delete_user(db: aiosqlite.Connection, user_id: str) -> bool:
    cur = await db.execute("DELETE FROM users WHERE id = ?", (user_id,))
    await db.commit()
    return cur.rowcount > 0


async def set_entity_exposed(
    db: aiosqlite.Connection, instance_id: str, entity_id: str, exposed: bool
) -> bool:
    """Add/remove one entity from an instance's allowlist. Returns the new state."""
    if exposed:
        await db.execute(
            "INSERT OR IGNORE INTO ha_exposed_entities (instance_id, entity_id, added_at) "
            "VALUES (?, ?, ?)",
            (instance_id, entity_id, time.time()),
        )
    else:
        await db.execute(
            "DELETE FROM ha_exposed_entities WHERE instance_id = ? AND entity_id = ?",
            (instance_id, entity_id),
        )
    await db.commit()
    return exposed


# ── Connectivity outages (scheduler v2 Phase 2) ──────────────

_OUTAGE_JSON_FIELDS = ("missed_job_ids", "catchup_run_ids")


def _decode_outage(row: dict) -> dict:
    d = dict(row)
    for f in _OUTAGE_JSON_FIELDS:
        raw = d.get(f) or "[]"
        try:
            d[f] = json.loads(raw)
        except (ValueError, TypeError):
            d[f] = []
    return d


async def create_outage(
    db: aiosqlite.Connection,
    gateway_id: str,
    start_ts: float,
    reason: str = "stale_reads",
) -> str:
    """Open a new outage for a gateway. Returns the new outage id."""
    import uuid

    outage_id = f"out_{uuid.uuid4().hex[:8]}"
    await db.execute(
        "INSERT INTO outages (id, gateway_id, start_ts, reason) VALUES (?, ?, ?, ?)",
        (outage_id, gateway_id, start_ts, reason),
    )
    await db.commit()
    return outage_id


async def close_outage(db: aiosqlite.Connection, outage_id: str, end_ts: float) -> dict | None:
    """Close an outage: set end_ts and duration_s. Returns the decoded row."""
    row = await get_outage(db, outage_id)
    if row is None:
        return None
    duration = max(0.0, end_ts - float(row["start_ts"]))
    await db.execute(
        "UPDATE outages SET end_ts = ?, duration_s = ? WHERE id = ?",
        (end_ts, duration, outage_id),
    )
    await db.commit()
    return await get_outage(db, outage_id)


async def get_outage(db: aiosqlite.Connection, outage_id: str) -> dict | None:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM outages WHERE id = ?", (outage_id,)) as cur:
        row = await cur.fetchone()
        return _decode_outage(dict(row)) if row else None


async def get_open_outage(db: aiosqlite.Connection, gateway_id: str) -> dict | None:
    """The currently-open (end_ts NULL) outage for a gateway, if any."""
    db.row_factory = aiosqlite.Row
    async with db.execute(
        "SELECT * FROM outages WHERE gateway_id = ? AND end_ts IS NULL "
        "ORDER BY start_ts DESC LIMIT 1",
        (gateway_id,),
    ) as cur:
        row = await cur.fetchone()
        return _decode_outage(dict(row)) if row else None


async def get_recent_outages(
    db: aiosqlite.Connection, limit: int = 50, gateway_id: str | None = None
) -> list[dict]:
    """Most recent outages (newest first), optionally filtered by gateway."""
    db.row_factory = aiosqlite.Row
    if gateway_id is not None:
        sql = "SELECT * FROM outages WHERE gateway_id = ? ORDER BY start_ts DESC LIMIT ?"
        args: tuple = (gateway_id, limit)
    else:
        sql = "SELECT * FROM outages ORDER BY start_ts DESC LIMIT ?"
        args = (limit,)
    rows = []
    async with db.execute(sql, args) as cur:
        async for row in cur:
            rows.append(_decode_outage(dict(row)))
    return rows


async def set_outage_catchup(
    db: aiosqlite.Connection,
    outage_id: str,
    missed_job_ids: list[str],
    catchup_run_ids: list[str],
) -> None:
    """Record which jobs an outage caused to be missed and their catch-up runs."""
    await db.execute(
        "UPDATE outages SET missed_job_ids = ?, catchup_run_ids = ? WHERE id = ?",
        (json.dumps(missed_job_ids), json.dumps(catchup_run_ids), outage_id),
    )
    await db.commit()


# ── PICS compliance ──────────────────────────────────────────

PICS_VALID_STATUSES = frozenset("STFUX")


async def get_pics_compliance(db: aiosqlite.Connection) -> list[dict]:
    """Return all PICS compliance rows."""
    db.row_factory = aiosqlite.Row
    try:
        rows = []
        async with db.execute(
            "SELECT model_id, point_name, status, notes, updated_at "
            "FROM pics_compliance ORDER BY model_id, point_name"
        ) as cursor:
            async for row in cursor:
                rows.append(
                    {
                        "model_id": row["model_id"],
                        "point_name": row["point_name"],
                        "status": row["status"],
                        "notes": row["notes"],
                        "updated_at": row["updated_at"],
                    }
                )
        return rows
    finally:
        db.row_factory = aiosqlite.Row


async def set_pics_status(
    db: aiosqlite.Connection,
    model_id: int,
    point_name: str,
    status: str,
    notes: str | None = None,
) -> None:
    """Upsert a PICS compliance status for a model point."""
    if status not in PICS_VALID_STATUSES:
        raise ValueError(f"Invalid PICS status '{status}', must be one of {PICS_VALID_STATUSES}")
    await db.execute(
        "INSERT INTO pics_compliance (model_id, point_name, status, notes, updated_at) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(model_id, point_name) DO UPDATE SET "
        "status=excluded.status, notes=excluded.notes, "
        "updated_at=excluded.updated_at",
        (model_id, point_name, status, notes, time.time()),
    )
    await db.commit()


MQTT_CONFIG_COLUMNS = (
    "host",
    "port",
    "username",
    "password",
    "tls_mode",
    "enabled",
    "client_id",
    "qos",
    "retain_discovery",
    "topic_prefix",
    "discovery_prefix",
)

MQTT_CONFIG_DEFAULTS = {
    "host": "localhost",
    "port": 1883,
    "username": None,
    "password": None,
    "tls_mode": "off",
    "enabled": True,
    "client_id": "franklinwh_bridge",
    "qos": 0,
    "retain_discovery": True,
    "topic_prefix": "franklinwh",
    "discovery_prefix": "homeassistant",
}


async def get_mqtt_config(db: aiosqlite.Connection) -> dict:
    """Read the singleton MQTT config row, returning defaults if absent."""
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute("SELECT * FROM mqtt_config WHERE id = 1") as cursor:
            row = await cursor.fetchone()
    finally:
        db.row_factory = aiosqlite.Row

    if row is None:
        return dict(MQTT_CONFIG_DEFAULTS)

    result = {}
    for col in MQTT_CONFIG_COLUMNS:
        val = row[col]
        if col in ("enabled", "retain_discovery"):
            val = bool(val)
        result[col] = val
    return result


async def set_mqtt_config(db: aiosqlite.Connection, updates: dict) -> dict:
    """Update MQTT config fields. Returns the full config after update."""
    allowed = set(MQTT_CONFIG_COLUMNS)
    filtered = {k: v for k, v in updates.items() if k in allowed}
    if not filtered:
        return await get_mqtt_config(db)

    for col in ("enabled", "retain_discovery"):
        if col in filtered:
            filtered[col] = int(bool(filtered[col]))

    set_clause = ", ".join(f"{k} = ?" for k in filtered)
    values = list(filtered.values())
    await db.execute(
        f"UPDATE mqtt_config SET {set_clause} WHERE id = 1",  # noqa: S608
        values,
    )
    await db.commit()
    return await get_mqtt_config(db)


# ── Publishing Groups ──────────────────────────────────────────

DEFAULT_GROUPS: list[dict] = [
    {
        "slug": "battery",
        "name": "Battery",
        "description": "SOC, SOH, power, and charge state",
        "sort_order": 0,
    },
    {
        "slug": "capacity",
        "name": "Battery Capacity",
        "description": "Total/available capacity and max charge/discharge rates",
        "sort_order": 1,
    },
    {
        "slug": "power",
        "name": "Power",
        "description": "Grid, home load, and per-phase active power",
        "sort_order": 2,
    },
    {
        "slug": "energy",
        "name": "Energy",
        "description": "Grid import/export, solar, and battery energy counters",
        "sort_order": 3,
    },
    {
        "slug": "solar",
        "name": "Solar",
        "description": "Solar power and PV string breakdown",
        "sort_order": 4,
    },
    {
        "slug": "status",
        "name": "Status & Diagnostics",
        "description": "Voltages, frequency, temperatures, control status, timers",
        "sort_order": 5,
    },
    {
        "slug": "control",
        "name": "Control",
        "description": "Writable entities: operating mode, reserves, battery commands",
        "sort_order": 6,
    },
]


async def seed_default_groups(db: aiosqlite.Connection) -> None:
    """Populate default publishing groups from entity state_group values.

    Called once after migration v8 DDL.  Imports entity definitions lazily
    to avoid circular import at module level.
    """
    from franklinwh_bridge.publish.entities import BRIDGE_ENTITIES

    now = time.time()

    for grp in DEFAULT_GROUPS:
        await db.execute(
            "INSERT OR IGNORE INTO publishing_groups "
            "(slug, name, description, enabled, is_default, sort_order, created_at, updated_at) "
            "VALUES (?, ?, ?, 1, 1, ?, ?, ?)",
            (grp["slug"], grp["name"], grp["description"], grp["sort_order"], now, now),
        )

    # Map each entity to its state_group
    for ent in BRIDGE_ENTITIES:
        await db.execute(
            "INSERT OR IGNORE INTO publishing_group_members (group_slug, entity_slug) "
            "VALUES (?, ?)",
            (ent.state_group, ent.slug),
        )

    await db.commit()
    logger.info("Seeded %d default publishing groups", len(DEFAULT_GROUPS))


async def get_publishing_groups(db: aiosqlite.Connection) -> list[dict]:
    """List all publishing groups with member counts."""
    db.row_factory = aiosqlite.Row
    try:
        rows = []
        async with db.execute(
            "SELECT g.*, "
            "(SELECT COUNT(*) FROM publishing_group_members m "
            " WHERE m.group_slug = g.slug) AS member_count "
            "FROM publishing_groups g ORDER BY g.sort_order, g.slug"
        ) as cursor:
            async for row in cursor:
                rows.append(
                    {
                        "slug": row["slug"],
                        "name": row["name"],
                        "description": row["description"],
                        "enabled": bool(row["enabled"]),
                        "is_default": bool(row["is_default"]),
                        "sort_order": row["sort_order"],
                        "member_count": row["member_count"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                )
        return rows
    finally:
        db.row_factory = aiosqlite.Row


async def get_publishing_group(db: aiosqlite.Connection, slug: str) -> dict | None:
    """Get a single publishing group with its member slugs."""
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute("SELECT * FROM publishing_groups WHERE slug = ?", (slug,)) as cursor:
            row = await cursor.fetchone()
    finally:
        db.row_factory = aiosqlite.Row

    if row is None:
        return None

    members: list[str] = []
    async with db.execute(
        "SELECT entity_slug FROM publishing_group_members "
        "WHERE group_slug = ? ORDER BY entity_slug",
        (slug,),
    ) as cursor:
        async for mrow in cursor:
            members.append(mrow[0])

    return {
        "slug": row["slug"],
        "name": row["name"],
        "description": row["description"],
        "enabled": bool(row["enabled"]),
        "is_default": bool(row["is_default"]),
        "sort_order": row["sort_order"],
        "members": members,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


async def create_publishing_group(
    db: aiosqlite.Connection,
    slug: str,
    name: str,
    description: str = "",
    enabled: bool = True,
    members: list[str] | None = None,
) -> dict:
    """Create a new (non-default) publishing group."""
    now = time.time()
    # Find next sort_order
    async with db.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM publishing_groups"
    ) as cursor:
        row = await cursor.fetchone()
        sort_order = row[0] if row else 0

    await db.execute(
        "INSERT INTO publishing_groups "
        "(slug, name, description, enabled, is_default, sort_order, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 0, ?, ?, ?)",
        (slug, name, description, int(enabled), sort_order, now, now),
    )
    if members:
        await db.executemany(
            "INSERT OR IGNORE INTO publishing_group_members (group_slug, entity_slug) "
            "VALUES (?, ?)",
            [(slug, m) for m in members],
        )
    await db.commit()
    return await get_publishing_group(db, slug)  # type: ignore[return-value]


async def update_publishing_group(
    db: aiosqlite.Connection,
    slug: str,
    *,
    name: str | None = None,
    description: str | None = None,
    enabled: bool | None = None,
) -> dict | None:
    """Update mutable fields of a publishing group."""
    updates: dict[str, object] = {}
    if name is not None:
        updates["name"] = name
    if description is not None:
        updates["description"] = description
    if enabled is not None:
        updates["enabled"] = int(enabled)
    if not updates:
        return await get_publishing_group(db, slug)

    updates["updated_at"] = time.time()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values())
    values.append(slug)
    await db.execute(
        f"UPDATE publishing_groups SET {set_clause} WHERE slug = ?",  # noqa: S608
        values,
    )
    await db.commit()
    return await get_publishing_group(db, slug)


async def delete_publishing_group(db: aiosqlite.Connection, slug: str) -> bool:
    """Delete a non-default publishing group. Returns True if deleted."""
    async with db.execute(
        "SELECT is_default FROM publishing_groups WHERE slug = ?", (slug,)
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return False
    if row[0]:
        raise ValueError(f"Cannot delete default group '{slug}'")

    await db.execute("DELETE FROM publishing_groups WHERE slug = ?", (slug,))
    await db.commit()
    return True


async def get_group_members(db: aiosqlite.Connection, slug: str) -> list[str]:
    """Return curated-entity slugs belonging to a group (excludes promoted points)."""
    members: list[str] = []
    async with db.execute(
        "SELECT entity_slug FROM publishing_group_members "
        "WHERE group_slug = ? AND member_type = 'entity' ORDER BY entity_slug",
        (slug,),
    ) as cursor:
        async for row in cursor:
            members.append(row[0])
    return members


async def set_group_members(
    db: aiosqlite.Connection, slug: str, entity_slugs: list[str]
) -> list[str]:
    """Replace a group's curated-entity members (promoted points untouched)."""
    await db.execute(
        "DELETE FROM publishing_group_members WHERE group_slug = ? AND member_type = 'entity'",
        (slug,),
    )
    if entity_slugs:
        await db.executemany(
            "INSERT INTO publishing_group_members "
            "(group_slug, entity_slug, member_type) VALUES (?, ?, 'entity')",
            [(slug, s) for s in entity_slugs],
        )
    await db.execute(
        "UPDATE publishing_groups SET updated_at = ? WHERE slug = ?",
        (time.time(), slug),
    )
    await db.commit()
    return await get_group_members(db, slug)


async def add_group_point_member(
    db: aiosqlite.Connection,
    slug: str,
    ref: str,
    disp_name: str | None = None,
    disp_unit: str | None = None,
) -> None:
    """Promote a catalog point (``ref`` = "model.point") into a group."""
    await db.execute(
        "INSERT OR REPLACE INTO publishing_group_members "
        "(group_slug, entity_slug, member_type, disp_name, disp_unit) "
        "VALUES (?, ?, 'point', ?, ?)",
        (slug, ref, disp_name, disp_unit),
    )
    await db.execute(
        "UPDATE publishing_groups SET updated_at = ? WHERE slug = ?",
        (time.time(), slug),
    )
    await db.commit()


async def remove_group_point_member(db: aiosqlite.Connection, slug: str, ref: str) -> None:
    """Remove a promoted point from a group."""
    await db.execute(
        "DELETE FROM publishing_group_members "
        "WHERE group_slug = ? AND entity_slug = ? AND member_type = 'point'",
        (slug, ref),
    )
    await db.commit()


async def get_group_point_members(db: aiosqlite.Connection, slug: str) -> list[dict]:
    """Return a group's promoted-point members with optional display overrides."""
    db.row_factory = aiosqlite.Row
    try:
        rows: list[dict] = []
        async with db.execute(
            "SELECT entity_slug AS ref, disp_name, disp_unit "
            "FROM publishing_group_members "
            "WHERE group_slug = ? AND member_type = 'point' ORDER BY entity_slug",
            (slug,),
        ) as cursor:
            async for row in cursor:
                rows.append(dict(row))
        return rows
    finally:
        db.row_factory = aiosqlite.Row


async def add_group_member(db: aiosqlite.Connection, slug: str, entity_slug: str) -> None:
    """Add a single entity to a group (idempotent)."""
    await db.execute(
        "INSERT OR IGNORE INTO publishing_group_members (group_slug, entity_slug) VALUES (?, ?)",
        (slug, entity_slug),
    )
    await db.execute(
        "UPDATE publishing_groups SET updated_at = ? WHERE slug = ?",
        (time.time(), slug),
    )
    await db.commit()


async def remove_group_member(db: aiosqlite.Connection, slug: str, entity_slug: str) -> None:
    """Remove a single entity from a group."""
    await db.execute(
        "DELETE FROM publishing_group_members WHERE group_slug = ? AND entity_slug = ?",
        (slug, entity_slug),
    )
    await db.execute(
        "UPDATE publishing_groups SET updated_at = ? WHERE slug = ?",
        (time.time(), slug),
    )
    await db.commit()


async def get_disabled_entity_slugs(db: aiosqlite.Connection) -> set[str]:
    """Return curated-entity slugs whose every group is disabled.

    An entity is disabled if every group it belongs to is disabled. Point
    members are excluded (they use the inverse rule — see
    ``get_enabled_promoted_points``).
    """
    slugs: set[str] = set()
    async with db.execute(
        "SELECT m.entity_slug "
        "FROM publishing_group_members m "
        "JOIN publishing_groups g ON g.slug = m.group_slug "
        "WHERE m.member_type = 'entity' "
        "GROUP BY m.entity_slug "
        "HAVING SUM(g.enabled) = 0"
    ) as cursor:
        async for row in cursor:
            slugs.add(row[0])
    return slugs


async def get_enabled_promoted_points(db: aiosqlite.Connection) -> list[dict]:
    """Promoted point refs (model.point) in >=1 ENABLED group, with overrides."""
    db.row_factory = aiosqlite.Row
    try:
        rows: list[dict] = []
        async with db.execute(
            "SELECT m.entity_slug AS ref, "
            "MAX(m.disp_name) AS disp_name, MAX(m.disp_unit) AS disp_unit "
            "FROM publishing_group_members m "
            "JOIN publishing_groups g ON g.slug = m.group_slug "
            "WHERE m.member_type = 'point' "
            "GROUP BY m.entity_slug "
            "HAVING SUM(g.enabled) > 0"
        ) as cursor:
            async for row in cursor:
                rows.append(dict(row))
        return rows
    finally:
        db.row_factory = aiosqlite.Row


async def get_point_catalog_meta(
    db: aiosqlite.Connection, gateway_id: str, model_id: int, point_name: str
) -> dict | None:
    """Catalog metadata (type/unit/label/access) for one model.point, or None."""
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute(
            "SELECT dp.type, dp.unit, dp.label, dp.access "
            "FROM device_points dp JOIN device_models dm ON dm.id = dp.model_db_id "
            "WHERE dm.gateway_id = ? AND dm.model_id = ? AND dp.point_name = ? LIMIT 1",
            (gateway_id, model_id, point_name),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None
    finally:
        db.row_factory = aiosqlite.Row


async def get_catalog_points(db: aiosqlite.Connection, gateway_id: str = "default") -> list[dict]:
    """All catalog points for a gateway with metadata + a ``published`` flag."""
    enabled = {p["ref"] for p in await get_enabled_promoted_points(db)}
    db.row_factory = aiosqlite.Row
    try:
        rows: list[dict] = []
        async with db.execute(
            "SELECT dm.model_id, dp.point_name, dp.label, dp.type, dp.unit, "
            "dp.access, dp.addr "
            "FROM device_points dp JOIN device_models dm ON dm.id = dp.model_db_id "
            "WHERE dm.gateway_id = ? ORDER BY dm.model_id, dp.addr",
            (gateway_id,),
        ) as cursor:
            async for row in cursor:
                d = dict(row)
                d["ref"] = f"{d['model_id']}.{d['point_name']}"
                d["published"] = d["ref"] in enabled
                rows.append(d)
        return rows
    finally:
        db.row_factory = aiosqlite.Row


# ── Tariff plan history (migration 45) ────────────────────────


async def get_service_plans(
    db: aiosqlite.Connection, service_id: str
) -> list[dict]:
    """Every plan recorded for a service, oldest first."""
    async with db.execute(
        "SELECT * FROM service_plans WHERE service_id = ? "
        "ORDER BY valid_from, plan_version",
        (service_id,),
    ) as cur:
        cur.row_factory = aiosqlite.Row
        return [dict(r) for r in await cur.fetchall()]


async def plan_at(
    db: aiosqlite.Connection, service_id: str, ts: float
) -> dict | None:
    """The plan in force at ``ts``, or None if no plan covers that instant.

    None rather than "the nearest plan": pricing energy with a tariff that was
    not in force is worse than declining to price it, and the caller can say so.
    Ranges are half-open — ``valid_from <= ts < valid_to`` — so the instant a
    plan ends belongs to its successor and a period boundary cannot be counted
    twice.
    """
    async with db.execute(
        "SELECT * FROM service_plans WHERE service_id = ? AND valid_from <= ? "
        "AND (valid_to IS NULL OR valid_to > ?) "
        "ORDER BY valid_from DESC LIMIT 1",
        (service_id, ts, ts),
    ) as cur:
        cur.row_factory = aiosqlite.Row
        row = await cur.fetchone()
    return dict(row) if row else None


async def plans_overlapping(
    db: aiosqlite.Connection, service_id: str, start_ts: float, end_ts: float
) -> list[dict]:
    """Plans covering any part of ``[start_ts, end_ts)``, oldest first.

    More than one means a billing period spans a switch, and its cost is an
    average of tariffs that were never both in force. The caller decides
    whether to split or to report the span — but it can no longer be unaware.
    """
    async with db.execute(
        "SELECT * FROM service_plans WHERE service_id = ? AND valid_from < ? "
        "AND (valid_to IS NULL OR valid_to > ?) ORDER BY valid_from",
        (service_id, end_ts, start_ts),
    ) as cur:
        cur.row_factory = aiosqlite.Row
        return [dict(r) for r in await cur.fetchall()]


def _pricing_text(value: object) -> str:
    """Coerce a pricing value to the TEXT the column actually stores.

    ``get_service()`` decodes ``pricing`` to an object, so anything inheriting
    the service's pricing gets a dict back, not the JSON string SQLite can
    bind. Re-encode rather than letting the driver reject the parameter.
    """
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value)


async def record_plan_change(
    db: aiosqlite.Connection,
    service_id: str,
    *,
    valid_from: float,
    retailer: str | None = None,
    network: str | None = None,
    plan_type: str | None = None,
    pricing: str | dict | None = None,
    note: str = "",
) -> dict | None:
    """Close the plan in force at ``valid_from`` and open a new one there.

    ``valid_from`` may be in the PAST — a switch is usually discovered after it
    happened, and stamping it with "now" is what made Amber-to-AGL on 09 Sep
    unrepresentable. The predecessor's ``valid_to`` is set to exactly the new
    plan's ``valid_from``, so the two abut with no gap and no overlap.

    Returns the new plan row, or None if the service does not exist.
    """
    # Every plan needs a real start. 0/epoch is what migration 45 used as a
    # placeholder for "unknown", and migration 46 exists to clean that up —
    # accepting it here would just recreate the problem.
    if not valid_from or valid_from <= 0:
        raise ValueError("valid_from must be a real timestamp, not 0/None")

    svc = await get_service(db, service_id)
    if svc is None:
        return None

    prior = await plan_at(db, service_id, valid_from)
    if prior is not None:
        # Abut, don't overlap. A plan that would be closed before it opened is
        # a nonsense range, so refuse rather than write it.
        if valid_from <= float(prior["valid_from"]):
            raise ValueError(
                f"valid_from {valid_from} is not after the prior plan's start "
                f"{prior['valid_from']} — plans must not overlap"
            )
        await db.execute(
            "UPDATE service_plans SET valid_to = ? WHERE id = ?",
            (valid_from, prior["id"]),
        )

    # The new plan is not necessarily the latest. Recording history you did not
    # capture at the time means inserting BEFORE existing plans, so bound the
    # new one by whichever plan starts next — otherwise two open-ended plans
    # overlap and plan_at() silently returns whichever the index yields first.
    async with db.execute(
        "SELECT MIN(valid_from) FROM service_plans WHERE service_id = ? "
        "AND valid_from > ?",
        (service_id, valid_from),
    ) as cur:
        successor_start = (await cur.fetchone())[0]

    version = int(svc.get("plan_version") or 1) + 1
    now = time.time()
    plan_id = f"plan_{service_id}_v{version}_{int(valid_from)}"
    await db.execute(
        "INSERT INTO service_plans (id, service_id, plan_version, retailer, "
        "network, plan_type, valid_from, valid_to, pricing, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            plan_id, service_id, version,
            (retailer if retailer is not None else svc.get("retailer") or "").strip(),
            (network if network is not None else svc.get("network") or "").strip(),
            (plan_type if plan_type is not None else svc.get("plan_type") or ""),
            valid_from,
            successor_start,
            _pricing_text(pricing if pricing is not None else svc.get("pricing")),
            note, now,
        ),
    )
    await db.commit()

    async with db.execute(
        "SELECT * FROM service_plans WHERE id = ?", (plan_id,)
    ) as cur:
        cur.row_factory = aiosqlite.Row
        row = await cur.fetchone()
    return dict(row) if row else None


async def correct_plan_start(
    db: aiosqlite.Connection, plan_id: str, valid_from: float
) -> dict | None:
    """Move a plan's start date, keeping it from overlapping its neighbours.

    Needed because a backfilled plan has ``valid_from = 0`` — migration 45 has
    nothing better to use when a service never recorded when its plan began,
    and 0 at least covers all prior time rather than leaving history
    unresolvable. But it also means there is no earlier instant at which to
    insert a predecessor, so the real start has to be settable: "AGL began on
    09 Sep" first, THEN Amber can be recorded before it.

    The predecessor, if any, is closed at the new start so the two still abut.
    """
    async with db.execute(
        "SELECT * FROM service_plans WHERE id = ?", (plan_id,)
    ) as cur:
        cur.row_factory = aiosqlite.Row
        row = await cur.fetchone()
    if row is None:
        return None
    plan = dict(row)

    if not valid_from or valid_from <= 0:
        raise ValueError("valid_from must be a real timestamp, not 0/None")

    if plan["valid_to"] is not None and valid_from >= float(plan["valid_to"]):
        raise ValueError(
            f"valid_from {valid_from} is not before this plan's end "
            f"{plan['valid_to']}"
        )

    # Any plan that ended at the old start must follow it to the new one, or a
    # gap opens where no plan resolves.
    await db.execute(
        "UPDATE service_plans SET valid_to = ? WHERE service_id = ? "
        "AND valid_to = ? AND id != ?",
        (valid_from, plan["service_id"], plan["valid_from"], plan_id),
    )
    await db.execute(
        "UPDATE service_plans SET valid_from = ? WHERE id = ?",
        (valid_from, plan_id),
    )
    await db.commit()

    async with db.execute(
        "SELECT * FROM service_plans WHERE id = ?", (plan_id,)
    ) as cur:
        cur.row_factory = aiosqlite.Row
        row = await cur.fetchone()
    return dict(row) if row else None
