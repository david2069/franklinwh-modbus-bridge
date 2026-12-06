/**
 * Logs Tab — filterable log viewer with pagination and level summaries
 */
function logsTab() {
  return {
    logs: [],
    loading: false,
    autoRefresh: true,
    _refreshInterval: null,

    // Filters
    searchQuery: '',
    levelFilter: '',
    sourceFilter: '',
    gatewayFilter: '',
    // Filters collapse on a phone (the row of selects cost ~370px before a
    // single log line was visible). Desktop never sees the toggle — the panel
    // is `hidden sm:flex`, so it's always open there.
    filtersOpen: false,
    get activeFilterCount() {
      return [this.levelFilter, this.sourceFilter, this.gatewayFilter]
        .filter(Boolean).length + (this.rangePreset !== '24h' ? 1 : 0);
    },

    // Time range (server-side, over persisted logs)
    rangePreset: '24h',   // 1h | 6h | 24h | 7d | 30d | all | custom
    customStart: '',      // datetime-local
    customEnd: '',
    _rangeSeconds: { '1h': 3600, '6h': 21600, '24h': 86400, '7d': 604800, '30d': 2592000 },

    // Pagination
    page: 0,
    pageSize: 100,

    // Summary counts
    summary: { DEBUG: 0, INFO: 0, WARNING: 0, ERROR: 0, CRITICAL: 0 },

    // Level config
    // chipBg tints the chip only when the count is non-zero — severity should
    // still read at a glance now that the totals are chips rather than cards.
    levels: [
      { name: 'DEBUG',    color: 'text-slate-400',   chipBg: 'bg-slate-500/10' },
      { name: 'INFO',     color: 'text-emerald-400', chipBg: 'bg-emerald-500/10' },
      { name: 'WARNING',  color: 'text-amber-400',   chipBg: 'bg-amber-500/15' },
      { name: 'ERROR',    color: 'text-red-400',     chipBg: 'bg-red-500/15' },
      { name: 'CRITICAL', color: 'text-red-500',     chipBg: 'bg-red-500/20' },
    ],

    async init() {
      await this.loadLogs();
      this.startAutoRefresh();
    },

    destroy() {
      this.stopAutoRefresh();
    },

    startAutoRefresh() {
      this.stopAutoRefresh();
      this._refreshInterval = setInterval(() => {
        const app = Alpine.store('app');
        if (this.autoRefresh && app.activeTab === 'logs' && app.logsSection === 'app') {
          this.loadLogs();
        }
      }, 5000);
    },

    stopAutoRefresh() {
      if (this._refreshInterval) {
        clearInterval(this._refreshInterval);
        this._refreshInterval = null;
      }
    },

    _rangeParams() {
      const p = {};
      if (this.rangePreset === 'all') return p;
      if (this.rangePreset === 'custom') {
        // Custom range is typed in the bridge's zone, like every shown time (#79).
        if (this.customStart) p.start_ts = bridgeTime.fromInput(this.customStart) / 1000;
        if (this.customEnd) p.end_ts = bridgeTime.fromInput(this.customEnd) / 1000;
        return p;
      }
      const secs = this._rangeSeconds[this.rangePreset];
      if (secs) p.start_ts = Math.floor(Date.now() / 1000) - secs;
      return p;
    },

    setRange(preset) { this.rangePreset = preset; this.page = 0; this.loadLogs(); },
    applyCustomRange() { this.rangePreset = 'custom'; this.page = 0; this.loadLogs(); },

    async loadLogs() {
      this.loading = this.logs.length === 0; // only show spinner on first load
      const params = new URLSearchParams({ limit: '2000', ...this._rangeParams() });
      const data = await fetchJSON(`api/logs?${params.toString()}`);
      if (data && data.logs) {
        this.logs = data.logs;
        this.computeSummary();
      }
      this.loading = false;
    },

    // Export (#320): the same filter the table shows, fetched server-side so
    // it isn't limited to the 2000 lines loaded here. fetch + Blob, so it works
    // under HA ingress.
    async exportLogs(format) {
      const params = new URLSearchParams({ format, ...this._rangeParams() });
      if (this.levelFilter) params.set('level', this.levelFilter);
      if (this.sourceFilter) params.set('source', this.sourceFilter);
      if (this.gatewayFilter) params.set('gateway', this.gatewayFilter);
      if (this.searchQuery) params.set('search', this.searchQuery);
      try {
        const resp = await fetch(`api/diagnostics/logs?${params.toString()}`,
                                 { credentials: 'same-origin' });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const name = (resp.headers.get('Content-Disposition') || '').match(/filename=([^;]+)/);
        const blob = await resp.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = name ? name[1] : `bridge_log.${format === 'json' ? 'json' : 'txt'}`;
        a.click();
        URL.revokeObjectURL(url);
      } catch (e) {
        Alpine.store('app').toast(`Export failed: ${e.message}`, 'error');
      }
    },

    computeSummary() {
      const s = { DEBUG: 0, INFO: 0, WARNING: 0, ERROR: 0, CRITICAL: 0 };
      for (const entry of this.logs) {
        const lvl = entry.level || 'INFO';
        if (lvl in s) s[lvl]++;
      }
      this.summary = s;
    },

    toggleLevelFilter(level) {
      this.levelFilter = this.levelFilter === level ? '' : level;
      this.page = 0;
    },

    // ── Computed ────────────────────────────────────────────

    get filteredLogs() {
      let result = this.logs;

      if (this.levelFilter) {
        result = result.filter(e => e.level === this.levelFilter);
      }

      if (this.gatewayFilter) {
        const gf = this.gatewayFilter;
        result = result.filter(e =>
          (e.gateway_id || '') === gf ||
          (e.message || '').includes(`Gateway ${gf}`)
        );
      }

      if (this.searchQuery) {
        const q = this.searchQuery.toLowerCase();
        result = result.filter(e =>
          (e.message || '').toLowerCase().includes(q)
        );
      }

      if (this.sourceFilter) {
        // Exact match against the full raw logger name -- sourceFilter is
        // now populated from a dropdown of real values (availableSources),
        // not free text, so no need for substring matching.
        result = result.filter(e => e.name === this.sourceFilter);
      }

      // Most recent first
      return result.slice().reverse();
    },

    get totalPages() {
      return Math.max(1, Math.ceil(this.filteredLogs.length / this.pageSize));
    },

    get paginatedLogs() {
      const start = this.page * this.pageSize;
      return this.filteredLogs.slice(start, start + this.pageSize);
    },

    prevPage() {
      if (this.page > 0) this.page--;
    },

    nextPage() {
      if (this.page < this.totalPages - 1) this.page++;
    },

    // ── Formatters ─────────────────────────────────────────

    formatTs(ts) {
      if (!ts) return '--';
      // In the bridge's zone, so a line reads the same as `docker logs` (#79);
      // the column header carries the zone label.
      const ms = ts * 1000;
      const time = bridgeTime.time(ms, true);
      // Show a date prefix for anything not from today (persisted logs span days).
      return bridgeTime.sameDay(ms, Date.now()) ? time : `${bridgeTime.dayMonth(ms)} ${time}`;
    },

    levelChipClass(level) {
      switch (level) {
        case 'DEBUG':    return 'muted';
        case 'INFO':     return 'ok';
        case 'WARNING':  return 'warn';
        case 'ERROR':
        case 'CRITICAL': return 'error';
        default:         return '';
      }
    },

    // Every logger name is prefixed "franklinwh_bridge." (or is exactly
    // "franklinwh_bridge") -- that's always true for this app, so it's dead
    // weight in the display. Filtering still matches the full raw name
    // (see availableSources/sourceFilter) to avoid any ambiguity.
    shortSource(name) {
      if (!name) return '';
      if (name === 'franklinwh_bridge') return name;
      return name.startsWith('franklinwh_bridge.') ? name.slice('franklinwh_bridge.'.length) : name;
    },

    // ── Source dropdown (distinct loggers actually present) ───
    get availableSources() {
      const seen = new Set();
      for (const entry of this.logs) {
        if (entry.name) seen.add(entry.name);
      }
      return [...seen].sort();
    },
  };
}

/** Modbus write audit trail (#342): the last writes, newest first, plus downloads. */
// M704 register names at base 0 (DER AC Controls), for the start of each write.
const M704_REGISTERS = {
  318: 'WSetEna', 319: 'WSetMod', 320: 'WSet', 322: 'WSetRvrt', 324: 'WSetPct',
  325: 'WSetPctRvrt', 326: 'WSetEnaRvrt', 327: 'WSetRvrtTms', 329: 'WSetRvrtRem',
};

function modbusWrites() {
  return {
    rows: [],
    error: '',

    async load() {
      const data = await fetchJSON('api/diagnostics/modbus-writes?limit=200');
      if (!data || !Array.isArray(data.writes)) {
        this.error = 'Could not load the write audit trail.';
        return;
      }
      this.error = '';
      this.rows = data.writes.slice().reverse();
    },

    stamp(ts) {
      const ms = ts * 1000;
      return `${bridgeTime.dayMonth(ms)} ${bridgeTime.time(ms, true)}`;
    },

    // Which aGate a write went to: the gateway's name and its serial (each
    // gateway is locked to its aGate's serial). A removed gateway shows its ID.
    gw(id) {
      const g = (Alpine.store('app').gatewayList || []).find(x => x.id === id);
      return { name: g ? (g.name || id) : (id || '--'), serial: g ? (g.serial || '') : '' };
    },

    regLabel(addr) {
      const name = M704_REGISTERS[addr];
      return name ? `${addr} ${name}` : String(addr);
    },

    async download(format) {
      try {
        const resp = await fetch(`api/diagnostics/modbus-writes?limit=100000&format=${format}`,
                                 { credentials: 'same-origin' });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const blob = await resp.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `modbus_writes.${format}`;
        a.click();
        URL.revokeObjectURL(url);
      } catch (e) {
        Alpine.store('app').toast(`Download failed: ${e.message}`, 'error');
      }
    },
  };
}

/**
 * Health sub-tab (#296 item 51): the daily bridge-health report, made at 07:00 site time,
 * and the weekly battery report (Monday 07:00), one at a time by the Daily | Weekly choice.
 * Green, amber or red with the reason first; then workers, the gateway link, alerts, log
 * patterns and housekeeping. Past reports from the list. Admins can run one now and switch
 * the daily report off. Results show here, not as toasts.
 */
const HEALTH_LEVELS = {
  green: { label: 'Green', fg: '#34d399', bg: 'rgba(16,185,129,0.15)' },
  amber: { label: 'Amber', fg: '#fbbf24', bg: 'rgba(245,158,11,0.15)' },
  red:   { label: 'Red',   fg: '#f87171', bg: 'rgba(239,68,68,0.15)' },
  info:  { label: 'Weekly', fg: '#94a3b8', bg: 'rgba(148,163,184,0.15)' },
};

function healthReport() {
  return {
    kind: 'daily',      // 'daily' | 'weekly'
    loaded: false,
    error: '',
    current: null,      // {id, ts, level, headline, report}
    past: [],           // [{id, ts, level, headline}]
    pick: '',
    daily: true,
    dailyAt: '07:00',
    weekly: true,
    weeklyAt: 'Monday 07:00',
    busy: false,
    note: '',

    async load() {
      try {
        const [latest, list, settings] = await Promise.all([
          fetchJSON(`api/health/report?kind=${this.kind}`),
          fetchJSON(`api/health/reports?kind=${this.kind}&limit=60`),
          fetchJSON('api/health/settings'),
        ]);
        this.current = latest && latest.report ? latest : null;
        this.past = list.reports || [];
        this.pick = this.current ? String(this.current.id) : '';
        this.daily = settings.daily;
        this.dailyAt = settings.daily_at;
        this.weekly = settings.weekly;
        this.weeklyAt = settings.weekly_at;
        this.error = '';
      } catch (e) {
        this.error = `Could not load the health report: ${e.message}`;
      }
      this.loaded = true;
    },

    setKind(k) {
      if (k === this.kind) return;
      this.kind = k;
      this.current = null;
      this.loaded = false;
      this.note = '';
      this.load();
    },

    async show(id) {
      try {
        this.current = await fetchJSON(`api/health/reports/${id}`);
        this.error = '';
      } catch (e) {
        this.error = `Could not load that report: ${e.message}`;
      }
    },

    async runNow() {
      this.busy = true;
      this.note = '';
      try {
        const r = await fetchJSON(`api/health/report?kind=${this.kind}`, { method: 'POST' });
        await this.load();
        this.note = `Report made at ${bridgeTime.time(r.ts * 1000)}. Nothing was sent.`;
      } catch (e) {
        this.note = `Could not make a report: ${e.message}`;
      }
      this.busy = false;
    },

    // The switch for the report on show: daily or weekly.
    get on() { return this.kind === 'weekly' ? this.weekly : this.daily; },
    get at() { return this.kind === 'weekly' ? this.weeklyAt : this.dailyAt; },
    get name() { return this.kind === 'weekly' ? 'Weekly battery report' : 'Daily report'; },

    async setOn(on) {
      this.note = '';
      try {
        const s = await fetchJSON('api/health/settings',
                                  { method: 'PUT', body: JSON.stringify({ [this.kind]: on }) });
        this.daily = s.daily;
        this.weekly = s.weekly;
        this.note = on ? `${this.name} on: made ${this.kind === 'weekly' ? 'every ' : 'at '}${this.at}.`
                       : `${this.name} off.`;
      } catch (e) {
        this.note = `Could not save: ${e.message}`;
      }
    },

    get r() { return this.current ? this.current.report : null; },
    // The badge shows the level, so the daily headline drops its "Amber: ".
    get headline() {
      const h = (this.current && this.current.headline || '').replace(/^(Green|Amber|Red): /, '');
      if (this.kind === 'weekly') return h;
      return h.charAt(0).toUpperCase() + h.slice(1);
    },
    get lv() { return HEALTH_LEVELS[this.current && this.current.level] || HEALTH_LEVELS.green; },
    levelOf(l) { return HEALTH_LEVELS[l] || HEALTH_LEVELS.green; },

    stamp(ts) {
      const ms = ts * 1000;
      const today = bridgeTime.ymd(Date.now()) === bridgeTime.ymd(ms);
      return `${today ? 'Today' : bridgeTime.dayMon(ms)} ${bridgeTime.time(ms)}`;
    },
    pastLabel(p) { return `${this.stamp(p.ts)} · ${this.levelOf(p.level).label}`; },
    // A number with its unit, or a dash when the report has none.
    n(x, unit = '') { return x === null || x === undefined ? '–' : `${x}${unit}`; },
    weekLabel(w) { return `${bridgeTime.dayMon(Date.parse(w.from + 'T12:00:00'))} to ${bridgeTime.dayMon(Date.parse(w.to + 'T12:00:00'))}`; },

    pct(x) {
      if (x === null || x === undefined) return '–';
      return x === 0 ? '0%' : `${(x * 100).toFixed(x < 0.1 ? 1 : 0)}%`;
    },
    bytes(n) {
      if (n === null || n === undefined) return '–';
      return n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.round(n / 1024)} kB`;
    },
    ago(ts) {
      if (!ts) return 'none';
      const d = Math.floor((Date.now() / 1000 - ts) / 86400);
      return `${this.stamp(ts)} (${d === 0 ? 'today' : d === 1 ? '1 day ago' : d + ' days ago'})`;
    },
  };
}

// Connections to the aGate (owner 2026-12-06): this bridge's Modbus TCP (:502)
// connections per running real gateway, from api/gateways/{id}/connections.
const CONNECTION_PARTS = {
  poller: 'Poller', startup: 'Start-up', health: 'Health check', test: 'Test',
  diagnostics: 'Diagnose', library_reconnect: 'Library reconnect',
};

function connectionsCard() {
  return {
    rows: [],
    loaded: false,
    busy: false,
    _at: 0,

    async load(force = false) {
      if (this.busy || (!force && Date.now() - this._at < 5000)) return;
      this.busy = true;
      try {
        // Running real gateways only (as Settings' gwRunning): the API 404s the rest.
        const gws = (Alpine.store('app').gatewayList || []).filter(g => !g.mock
          && !['stopped', 'paused', 'disabled', 'unconfigured'].includes(g.health));
        const got = await Promise.all(gws.map(g =>
          fetchJSON(`api/gateways/${encodeURIComponent(g.id)}/connections`).catch(() => null)));
        this.rows = got.filter(r => r && r.gateway_id);
        this.loaded = true;
        this._at = Date.now();
      } finally {
        this.busy = false;
      }
    },

    parts(byPart) {
      return Object.entries(byPart).sort((a, b) => b[1] - a[1])
        .map(([k, n]) => `${CONNECTION_PARTS[k] || k} ${n}`).join(' · ');
    },

    dur(s) {
      s = Math.round(s);
      if (s < 60) return `${s} s`;
      if (s < 3600) return `${Math.floor(s / 60)} min`;
      const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
      return h < 48 ? `${h} h ${m} min` : `${Math.floor(h / 24)} d ${h % 24} h`;
    },
  };
}
