/**
 * Controls Tab — battery command, power, duration, operating mode, reserves
 */
function controlsTab() {
  return {
    command: 'Not Active',
    powerW: 0,
    powerPct: 0,
    powerUnit: 'W',   // 'W' or '%' (% sent as WSetPct unchanged)
    powerMaxW: 0,
    duration: 0,
    targetSoc: 0,
    operatingMode: '',
    selfReserve: 20,
    touReserve: 20,
    lastResult: '',
    sending: false,
    commandLog: [],

    init() {
      // Sync initial state from points (may not be loaded yet)
      this._syncFromPoints();
      // Re-sync when data refreshes. The $watch is sufficient: app.refresh()
      // REPLACES store.points wholesale every 10s, so the watcher fires on
      // every poll. A second 10s interval doing the same thing was redundant —
      // and unlike every other tab timer it was never stopped, so it kept
      // waking a hidden tab for the life of the page.
      this.$watch('$store.app.points', () => this._syncFromPoints());
    },

    _syncFromPoints() {
      const pts = Alpine.store('app').points;
      if (pts.battery_command_state) {
        this.command = pts.battery_command_state;
      }
      if (pts.battery_command_power_w != null) {
        this.powerW = pts.battery_command_power_w;
      }
      if (pts.battery_command_power_pct != null) {
        this.powerPct = pts.battery_command_power_pct;
        if (pts.battery_command_power_pct > 0) this.powerUnit = '%';
      }
      // Trusted battery ratings (#133): null until calibrated or confirmed.
      this.powerMaxW = Math.max(pts.battery_rating_charge_w || 0,
                                pts.battery_rating_discharge_w || 0);
      if (pts.battery_command_duration_s != null) {
        this.duration = pts.battery_command_duration_s;
      }
      if (pts.battery_command_target_soc != null) {
        this.targetSoc = pts.battery_command_target_soc;
      }
      if (pts.last_command_result) {
        this.lastResult = pts.last_command_result;
      }
      // Sync operating mode from live points
      if (pts.mode_name) {
        this.operatingMode = pts.mode_name;
      }
      // Sync reserve sliders from the live registers. Modbus only reads the
      // ACTIVE mode's reserve (15508/15509 quirk, #34), so the other mode's is
      // null = unknown; show it as blank rather than keep a stale number.
      if ('self_reserve_pct' in pts) {
        this.selfReserve = pts.self_reserve_pct;
      }
      if ('tou_reserve_pct' in pts) {
        this.touReserve = pts.tou_reserve_pct;
      }
    },

    _logEntry(slug, value, ok, message) {
      const ts = bridgeTime.time(Date.now(), true);  // bridge's zone (#79)
      const label = slug.replace(/^battery_command_/, '').replace(/_/g, ' ');
      this.commandLog.push({ ts, slug: label, value, ok, message });
      // Cap at 50 entries
      if (this.commandLog.length > 50) {
        this.commandLog.splice(0, this.commandLog.length - 50);
      }
      // Auto-scroll after Alpine renders
      this.$nextTick(() => {
        const el = this.$refs?.logScroll;
        if (el) el.scrollTop = el.scrollHeight;
      });
    },

    setMaxCharge() {
      // Trusted rating only (#133): no assumed 5000 W.
      const v = Alpine.store('app').points.battery_rating_charge_w;
      if (!v) return;
      this.powerW = v;
      this.sendCommand('battery_command_power', v);
    },

    setMaxDischarge() {
      const v = Alpine.store('app').points.battery_rating_discharge_w;
      if (!v) return;
      this.powerW = v;
      this.sendCommand('battery_command_power', v);
    },

    // What a command tried to do, in words: "Force Charge 10% (500 W)".
    _attempt(slug, value) {
      const pts = Alpine.store('app').points || {};
      if (slug === 'battery_command') {
        const pct = pts.battery_command_power_pct;
        const w = pts.battery_command_power_w;
        const power = pct ? `${pct}%${w ? ` (${w} W)` : ''}` : (w ? `${w} W` : '');
        return [value, power].filter(Boolean).join(' ');
      }
      const label = {
        battery_command_power: ['Set power', ' W'],
        battery_command_power_pct: ['Set power', '%'],
        battery_command_duration: ['Set duration', ' s'],
        battery_command_target_soc: ['Set target SoC', '%'],
        self_reserve_pct: ['Set self-consumption reserve', '%'],
        tou_reserve_pct: ['Set TOU reserve', '%'],
        operating_mode: ['Set operating mode', ''],
      }[slug];
      return label ? `${label[0]} ${value}${label[1]}` : `${slug.replace(/_/g, ' ')} ${value}`;
    },

    async sendCommand(slug, value) {
      if (this.sending) return;
      this.sending = true;

      const data = await fetchJSON(Alpine.store('app').commandUrl, {
        method: 'POST',
        body: JSON.stringify({ slug, value: String(value) }),
      });

      this.sending = false;

      if (data && data.ok) {
        this.lastResult = data.result || 'Sent';
        this._logEntry(slug, value, true, data.result || 'Sent');
        Alpine.store('app').toast(`${slug}: ${data.result}`, 'info');
      } else {
        this.lastResult = data?.result || data?.error || 'Failed';
        // The card's log keeps the full reason; the toast says what was tried
        // and why it failed, in one line (#580).
        this._logEntry(slug, value, false, this.lastResult);
        const why = data?.summary || data?.error || 'failed';
        Alpine.store('app').toast(`${this._attempt(slug, value)} failed: ${why}. Details in the command log.`, 'error');
      }

      // Refresh state
      setTimeout(() => Alpine.store('app').refresh(), 500);
    },
  };
}
