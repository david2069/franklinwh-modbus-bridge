/**
 * Energy Costs / Tariff Tab (Phase B) — read view over the Phase A tariff engine.
 *
 * Three sections: Setup (resolved config + per-service flags), This period
 * (live tariff / demand / bonus sensor values with end-of-period projection),
 * and Linked automations (schedules referencing tariff/demand sensors).
 */
function energyCostsTab() {
  return {
    overview: null,
    history: [],
    loading: false,
    error: '',
    _timer: null,

    async init() {
      // Only fetch when this tab is actually shown — the module is off by
      // default, so a page-load fetch would needlessly 403. The sidebar hides
      // the tab unless enabled, so activeTab can only be us when reachable.
      if (Alpine.store('app').activeTab === 'energy_costs') this.load();
      // Refresh live values while this tab is open; stop when navigating away.
      window.addEventListener('tab:changed', (ev) => {
        if (!ev.detail) return;
        if (ev.detail.tab === 'energy_costs') {
          this.load();
          this._timer = this._timer || setInterval(() => this.load(), 15000);
        } else if (this._timer) {
          clearInterval(this._timer);
          this._timer = null;
        }
      });
    },

    async load() {
      this.loading = true;
      const data = await fetchJSON('api/tariff/overview?gateway=' + encodeURIComponent(Alpine.store('app').activeGateway));
      this.loading = false;
      if (data && !data.error) {
        this.overview = data;
        this.error = '';
      } else {
        this.error = data?.error || 'Failed to load tariff overview';
      }
      this.loadHistory();
    },

    async loadHistory() {
      const data = await fetchJSON('api/tariff/history?gateway=' + encodeURIComponent(Alpine.store('app').activeGateway));
      if (data && Array.isArray(data.periods)) this.history = data.periods;
    },

    /** Same-origin CSV download (session cookie authorises it). */
    downloadCsv() {
      const base = document.querySelector('base')?.getAttribute('href')?.replace(/\/$/, '') || '';
      window.open(`${base}/api/tariff/history.csv?gateway=${encodeURIComponent(Alpine.store('app').activeGateway)}`, '_blank');
    },

    // ── live sensor accessors ──────────────────────────────
    /** Value of a live sensor id, or null. */
    val(id) {
      const s = (this.overview?.live || []).find((x) => x.id === id);
      return s ? s.value : null;
    },
    /** Formatted number with a fixed precision, or an em-dash for null. */
    num(id, digits = 2) {
      const v = this.val(id);
      return v == null || Number.isNaN(v) ? '—' : Number(v).toFixed(digits);
    },
    money(id) {
      const v = this.val(id);
      return v == null ? '—' : '$' + Number(v).toFixed(2);
    },
    bool(id) {
      return this.val(id) === true;
    },

    // ── billing-period projection ──────────────────────────
    get periodPct() {
      const p = this.overview?.period;
      if (!p || !p.days_total || p.days_elapsed == null) return 0;
      return Math.max(0, Math.min(100, (p.days_elapsed / p.days_total) * 100));
    },
    get periodLabel() {
      const p = this.overview?.period;
      if (!p || p.days_elapsed == null || !p.days_total) return 'No billing period configured';
      return `Day ${p.days_elapsed.toFixed(1)} of ${p.days_total.toFixed(0)}`;
    },
    /** Linear end-of-period projection of a live $ sensor, or null. */
    project(id) {
      const p = this.overview?.period;
      const v = this.val(id);
      if (v == null || !p || !p.days_total || !p.days_elapsed) return null;
      return (v / p.days_elapsed) * p.days_total;
    },
    projectMoney(id) {
      const v = this.project(id);
      return v == null ? '—' : '$' + v.toFixed(2);
    },

    // ── config / window formatting ─────────────────────────
    get demandCfg() { return this.overview?.config?.demand || null; },
    get bonusCfg() { return this.overview?.config?.bonus || null; },
    get chargeCfg() { return this.overview?.config?.charge || null; },

    /** "10:00–15:00 · Jan,Feb · Mon–Fri" from a {months,days,start,end} window. */
    fmtWindow(w) {
      if (!w) return '—';
      const MON = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
      const DAY = ['Mon','Tue','Wed','Thu','Fri','Sat','Sun'];
      const parts = [`${w.start || '00:00'}–${w.end || '23:59'}`];
      if (Array.isArray(w.months) && w.months.length && w.months.length < 12) {
        parts.push(w.months.map((m) => MON[m - 1] || m).join(','));
      }
      if (Array.isArray(w.days) && w.days.length && w.days.length < 7) {
        parts.push(w.days.map((d) => DAY[d] || d).join(','));
      } else {
        parts.push('every day');
      }
      return parts.join(' · ');
    },
    cents(rate) {
      if (rate == null) return '—';
      return (Number(rate) * 100).toFixed(2) + '¢/kWh';
    },

    /** Standing charges are configured when they accrue anything per day. */
    get hasFixed() { return Number(this.val('fixed.daily_charge') || 0) > 0; },

    get anyConfig() {
      return !!(this.demandCfg || this.bonusCfg || this.chargeCfg) || this.hasFixed
        || this.isDynamic;
    },

    // ── dynamic (live) pricing, #89 part B ─────────────────
    get pricing() { return this.overview?.pricing || {}; },
    get isDynamic() { return this.pricing.kind === 'dynamic'; },
    /** Import + export the plan had no rate for this period (kWh). */
    get unpricedKwh() {
      return Number(this.pricing.unpriced_import_kwh || 0)
        + Number(this.pricing.unpriced_export_kwh || 0);
    },
    /** #581: this period's totals reset because they were impossible. */
    get repairs() { return this.overview?.repairs || []; },
    repairText(r) {
      const what = { import: 'Import', export: 'Export', priced: 'Priced-energy' }[r.group] || r.group;
      return `${what} totals restarted ${bridgeTime.dayMon(r.ts * 1000)}: an impossible aGate reading (#581)`;
    },
    /** A closed period whose figures can't be right (#581): kept, never counted. */
    isUnreliable(p) { return !!(p && p.unreliable); },
    /** Money / kWh for a history cell; a not-reliable period shows a dash. */
    pd(p, v) { return this.isUnreliable(p) ? '—' : this.dollars(v); },
    pk(p, v, n = 1) { return this.isUnreliable(p) ? '—' : Number(v || 0).toFixed(n); },
    get reliableHistory() { return this.history.filter((p) => !this.isUnreliable(p)); },
    periodUnpriced(p) {
      return Number(p.unpriced_import_kwh || 0) + Number(p.unpriced_export_kwh || 0);
    },

    /** Net cost this period so far: charges + standing charges − export credit.
     *  Same composition as the stored history row's net_total. */
    get netSoFar() {
      const n = (id) => Number(this.val(id) || 0);
      return n('demand.period_charge') + n('tariff.export_charge_cost')
        + n('fixed.accrued_period') - n('bonus.period_credit');
    },
    /** End-of-period net: usage parts extrapolated, standing charges known. */
    get netProjected() {
      const pr = (id) => this.project(id) ?? Number(this.val(id) || 0);
      return pr('demand.period_charge') + pr('tariff.export_charge_cost')
        + Number(this.val('fixed.period_total') || 0) - pr('bonus.period_credit');
    },
    get linked() { return this.overview?.linked || []; },

    // ── history grouped by who supplied it ─────────────────
    // Periods carry a snapshot of retailer / network / plan_version taken when
    // they closed (migration 40), so a switch is visible in history rather
    // than silently blending two plans into one trend.
    get historyGroups() {
      const out = [];
      for (const p of this.history) {                     // newest first
        const key = `${p.retailer || ''}|${p.network || ''}|${p.plan_version || 1}`;
        const last = out[out.length - 1];
        if (last && last.key === key) {
          last.periods.push(p);
        } else {
          out.push({
            key,
            retailer: p.retailer || '',
            network: p.network || '',
            plan_version: p.plan_version || 1,
            periods: [p],
          });
        }
      }
      // Totals per plan, so "what did AGL cost me" is answerable without
      // adding up rows by eye.
      for (const g of out) {
        // A not-reliable period (#581) is left out: one corrupted reading must
        // not turn a plan's total into quadrillions.
        const ok = g.periods.filter((p) => !this.isUnreliable(p));
        g.unreliable = g.periods.length - ok.length;
        g.net = ok.reduce((t, p) => t + Number(p.net_total || 0), 0);
        g.energy = ok.reduce((t, p) => t + Number(p.energy_cost || 0), 0);
        g.credit = ok.reduce(
          (t, p) => t + Number(p.energy_credit || 0) + Number(p.reward_credit || 0), 0);
      }
      return out;
    },
    groupLabel(g) {
      const who = [g.retailer, g.network].filter(Boolean).join(' / ');
      if (!who) return `Plan ${g.plan_version} — provider not recorded`;
      return `${who} · plan ${g.plan_version}`;
    },

    // ── history / reporting ────────────────────────────────
    /** Periods oldest→newest for the chart (history arrives newest-first). */
    get historyChrono() { return [...this.history].reverse(); },
    /** Largest absolute net across history, for bar scaling (min 1 to avoid /0). */
    get maxAbsNet() {
      return Math.max(1, ...this.reliableHistory.map((p) => Math.abs(p.net_total || 0)));
    },
    /** Bar height as a percentage of ONE HALF of the plot, since bars grow from
     *  a centred zero line: cost upward, credit downward. The caller halves it. */
    barPct(p) {
      if (this.isUnreliable(p)) return 0;
      return Math.max(4, (Math.abs(p.net_total || 0) / this.maxAbsNet) * 100);
    },
    fmtDate(ts) {
      if (ts == null) return '—';
      return bridgeTime.dayMon(ts * 1000);   // bridge's zone (#79)
    },
    dollars(v) { return (v == null ? 0 : v) < 0 ? '-$' + Math.abs(v).toFixed(2) : '$' + Number(v || 0).toFixed(2); },

    // ── navigation ─────────────────────────────────────────
    goSettings() { Alpine.store('app').setTab('settings', { section: 'energy' }); },
    goSchedule() { Alpine.store('app').setTab('schedule'); },
  };
}
