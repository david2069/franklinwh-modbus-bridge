# Changelog

What changed in the **FranklinWH Modbus Bridge** add-on, newest first. Home
Assistant shows this file as the add-on's **Changelog** link.

The developer changelog, with every change in detail, is
[CHANGELOG.md](https://github.com/david2069/franklinwh-modbus-bridge/blob/main/CHANGELOG.md)
in the repository.

## 0.2.80 — 2026-12-17

### Added
- **A battery charge or discharge sent through the FranklinWH "Modbus extensions" registers (17000) is now
  seen.** Another controller can send one this way, for example the Direct Connect bridge, a VPP or another
  tool, and this bridge used to miss it. It now shows **FORCED** in the top bar and an **Other:** row under
  Battery control, e.g. *Force Charge (Modbus extensions) · 1000 W · target 80%*. It also logs the start and
  end and sends the **Battery dispatch started / ended** notifications. This bridge only watches it: it can't
  release a dispatch it didn't send. Checked on a real aGate: start seen 13 s after it began, end 4 s after.

### Changed
- **System view is a page, not an overlay**, as in the Direct Connect bridge. It opens from the top bar, the
  sidebar or the phone's **More** sheet, and has a **Full screen** button (Esc to leave).
- **Fewer connections to the aGate.** The Modbus library update (0.20.1) opens one connection when the bridge
  connects instead of three. On a real aGate, an hour's run opened 2 connections in all, against 7 at start before.

### Fixed
- **The running version is easy to find on a phone**: it's now at the bottom of the **More** sheet.

## 0.2.79 — 2026-12-15

### Fixed
- **Wrong readings after a slow reply from the aGate should stop.** When the aGate answered a read late,
  the bridge could take that late answer as the reply to its next read. Values stayed wrong until it
  reconnected: a battery level of 30066 %, or an export total in the quadrillions of kWh. Each reply is now
  matched to its own request, and a late one is dropped. This comes with the Modbus library update to
  0.20.0. It is the likely fix for both readings, not yet confirmed over time on a real aGate.
- **A read that simply times out no longer drops the connection** to the aGate.

## 0.2.78 — 2026-12-14

### Changed
- **The add-on is no longer built on your Home Assistant machine.** It now downloads a ready-made image,
  so installs and updates are faster and need no build on the host. Standalone Docker gets a ready-made
  image too (`docker compose pull`), pinned to the release: it never updates by surprise.
- **One Installing page** in the documentation, with a section for each way to install.

### Fixed
- **Gateway Start, Stop and Restart show their progress** (Settings → Site & Gateways). A dialog shows each
  step and stays until the gateway really reads from the aGate or has stopped, with the last connection
  error while it waits. A time-out says so; it is never shown as success. The switch is amber while a
  gateway is still connecting. Pressing Start on a gateway that is already running no longer restarts it.
- **Toasts are short and say what was tried and when.** The same message again updates the toast already
  on screen (×N) instead of stacking; at most 3 are shown and errors go after 15 s.
- **A failed battery command is logged as an error** (was a warning): the command did not run.
- **Warnings from the phone-notification part are logged properly**, with date, time and level, and appear
  in **Logs → App log**.

## 0.2.77 — 2026-12-07

### Added
- **Connections to the aGate** (Logs → Health): for each gateway, the bridge's connections to the aGate's
  Modbus port open now, how long the current one has been open, the most at once and the number opened in
  the last hour, by part.
- **Operating mode and active reserve changes are logged**, whatever made them (the FranklinWH app, Storm
  Hedge, a schedule), and can notify you: **Operating mode changed** is on by default, **Active reserve
  changed** off (Settings → Home Assistant → notifications).
- **Gateway devices are listed under the FranklinWH Modbus Bridge device** in Home Assistant (Connected
  devices). Names, entity IDs and history are unchanged.
- **SunSpec Explorer:** the FranklinWH extension registers show the Modbus library's names, scale factor
  and status (measured, inferred, unknown). The bridge also reads 15040–15043.

### Changed
- Updated the Modbus library (`franklinwh-modbus`) to 0.17.0: a command the aGate refuses no longer makes
  the library reconnect and rescan.

### Fixed
- **No second connection to the aGate while it's polled.** The aGate serves one Modbus client, but the
  60-second health check, Test, Diagnose and Force Healthcheck each opened another connection. While a
  gateway polls they now use its own connection. Diagnose checks port 9000 (the Direct Connect bridge's)
  only when you tick it.
- **A gateway that can't connect at start is retried** (5 s, doubling to every 60 s), for example while
  another client holds the aGate. It used to stay down until restarted.
- **Reconnects slow down while the aGate doesn't answer** (10, 20, 40, then every 60 s) instead of every
  10 s for the whole outage.
- Diagnose's Modbus check can no longer overlap a poll, and stopping a gateway while it's connecting leaves
  no connection open.

## 0.2.76 — 2026-12-05

### Added
- **Pause a gateway's Modbus connection.** Settings → Edit gateway → **Pause…** disconnects from the aGate
  for 15 min, 30 min, 1 h or until a time (at most 24 h), so another Modbus client can use it. The bridge
  reconnects by itself at the end, or press **Resume now**. A pause lasts across a restart and is refused
  while a battery command runs (**Release and pause** releases it first). A scheduled battery command
  due during a pause is logged as missed and isn't run afterwards.
- **A mock gateway can have 1, 2 or 3 aPowers** (Add/Edit gateway → **aPowers**).

### Changed
- Updated the Modbus library (`franklinwh-modbus`) to 0.16.0. Polling, battery commands and modes work
  as before.

### Fixed
- **No phone alert from a garbled reading** (one said "SoC 30066%"). Such a reading is dropped and logged.
  Every notification title now starts with "FranklinWH Modbus Bridge:".
- **The aGate's all-zero start-up reading isn't shown, recorded or sent to Home Assistant** after a
  reboot or reconnect.
- **MQTT TLS Mode is used.** It was saved but every broker connection was plain text, including the
  password. As an add-on, the broker's `ssl` setting turns TLS on.
- **Battery 2 and 3 entities reach Home Assistant** on a site with more than one aPower.
- **Power History export has the date and seconds** in its time column.
- The Edit gateway dialog no longer logs console errors when it closes.

## 0.2.75 — 2026-12-04

### Changed
- **Battery values the aGate doesn't report now show as *unknown* instead of 0.** On current aGate
  firmware this covers battery temperature, battery current, and each battery's power, voltage and
  temperature. Home Assistant shows them as *unknown*, and the bridge's own pages show `--`.
- Updated the Modbus library (`franklinwh-modbus`) to 0.15.0. Polling, battery commands and modes work
  as before.

## 0.2.74 — 2026-11-26

### Fixed
- **A lost connection to the aGate is noticed and recovered.** When the aGate stops answering,
  the bridge no longer shows the last cached values (such as SoC) as current, and it reconnects.
  The gateway shows as disconnected, with the reason, within about 30 s, and as connected again
  at the first good reading.
- **A schedule skipped because a reading is missing says so.** The Activity Log says *reading
  unknown*, and the entry's notify targets get one *SKIPPED* message per window.

## 0.2.73 — 2026-11-26

### Fixed
- **Force Charge on aGate V12 firmware now says why it's refused.** This firmware refuses
  charge commands over Modbus (discharge works). The message now says so, and a note
  appears under Battery Command until a Force Charge is accepted. Nothing is blocked, so
  firmware that accepts charge just works.

## 0.2.72 — 2026-11-20

### Fixed
- **A schedule's mode or reserve change that didn't take is logged *failed***, not *ok*.
  The bridge reads the setting back after writing it. If the aGate didn't apply it, the
  Activity Log says *not applied* with the reason, you're notified, and it isn't sent
  again in that window. Other failures, such as a timeout, are retried.

## 0.2.71 — 2026-11-20

### Added
- **System view: gateways on one service are drawn as one site**, as in the Direct Connect
  bridge: the grid and the service meter, then one row per aGate, the chosen one
  highlighted. Link the gateways to the same service in Settings → Site & Gateways.

### Fixed
- **System view: Options ▾ works** (zoom, Customise diagram, what to show), and the top
  bar's gateway picker chooses the gateway; the view's own gateway buttons are gone.

## 0.2.70 — 2026-11-18

### Added
- **Put the previous mode back when the window ends**, a tick-box on an Operating Mode
  schedule (off by default). The old mode goes back only if the mode is still the one the
  schedule set; a change since is kept. Each outcome is in the Activity Log.

### Changed
- **A schedule's notification goes to a saved device by its name** (*DSH iPhone*), as in
  the Direct Connect bridge. It follows the device's on/off switch. **Other HA notify
  service…** still lists every notify service.

### Fixed
- **The schedule editor asks before throwing away your changes.** A click outside no
  longer closes it; Cancel, ✕ and Escape ask when anything changed.
- **Chosen phones for a schedule's question:** a phone that is switched off is no longer
  asked, and one removed since can be unticked.

## 0.2.69 — 2026-11-17

### Fixed
- **Solar "won't fill the battery" only while the sun is up.** After sunset the Solar
  Forecast card still warned that the solar left wouldn't fill the battery. The warning,
  and the *Solar won't fill the battery today* notification, now show only in daylight
  while the solar is still generating, and never when the battery is full.

## 0.2.68 — 2026-11-17

### Fixed
- **{x} Insert a value fits the screen and closes again.** On a tablet or computer it
  filled the page, with its close button off the top. Some other small layout details
  added since mid-October (widths, spacing, colours) now show as intended too.

## 0.2.67 — 2026-11-17

### Added
- **Auto-notifications** (Settings → Home Assistant → Notifications), as the Direct
  Connect bridge has: aGate offline/online, off-grid (with about how long the battery
  lasts), battery dispatch, SoC low/full, bridge started/stopped and the scheduler's
  failed, missed, aborted and no-reply runs. Each has a switch and Send to.
- **Schedule editor as the Direct Connect bridge's:** Target SoC, a guard that works like
  a condition, **{x} Insert a value** in notifications, greyed sensors that aren't set
  up, a start and end date, **Advanced (raw service)** for any Home Assistant service,
  and guide links.
- **Questions with buttons** on a schedule's notification: the run waits for Yes or No
  from the phone.
- **Critical alerts on the phones with Acknowledge**, and **Test critical alert** to
  check it.
- **Solar Forecast card:** one chart over today and tomorrow, with today's actual solar
  and the forecast temperature, and a note when the solar left today won't fill the
  battery. A new auto-notification says so too (off by default).

### Fixed
- **The dashboard shows when the aGate is unreachable**, with the time of the last
  reading, instead of looking live.
- **+ guard** in the schedule editor works again.
- A schedule can send a notification without an exposed entity.

### Changed
- A schedule's notifications follow the **Push notifications** switch and are listed in
  Recent notifications.

## 0.2.66 — 2026-11-13

### Fixed
- **Deleting a gateway, or switching off Publish to Home Assistant, leaves nothing on
  the MQTT broker.** Its entities were removed from Home Assistant, but its last values
  stayed stored on the broker. They are now cleared too, including values an older
  version left. To uninstall without leaving anything behind: switch off Publish for
  each gateway, then **Settings → Home Assistant → Unpublish**, then uninstall.

## 0.2.65 — 2026-11-12

### Fixed
- **Stop stays stopped after a restart.** If you pressed Stop on a schedule (or it ended
  early) and the add-on restarted while its window was still open, the battery command
  started again. Now it waits for the next window.
- **Always schedules follow their conditions.** A force charge or discharge on an
  *Always evaluate* schedule now stops when its conditions stop holding, and starts again
  the next time they hold. Before, it kept running, and once it had stopped it never ran
  again until the add-on restarted.
- **One-off schedules keep their time.** Opening a one-off schedule (for example an
  imported one) and saving it lost its date and time, so it never ran. The editor now has
  **One-off at date and time**, and a schedule that could never run can't be saved as
  enabled.

## 0.2.64 — 2026-11-11

### Fixed
- **Failed schedules now raise an alert**, in the bridge and in Home Assistant's
  notifications, even if the schedule has no notification of its own:
  - **Scheduled action failed:** a window ended without its battery command ever going
    through, the aGate kept dropping the setpoint, or one of the schedule's Home
    Assistant actions failed.
  - **Battery command not confirmed:** a scheduled force charge or discharge was
    accepted, but the battery still wasn't moving after a re-send.

## 0.2.63 — 2026-11-11

### Security
- **Backups and the Logs tab are for admins only.** Other accounts (user, viewer, api)
  could list and download backups, which hold every password and token the bridge
  stores, and read the app log.
- **The first admin password is no longer shown in the logs.** On the add-on, open the
  bridge from the Home Assistant sidebar and set a password in Settings → Admin → Users
  if you want to sign in on port 8099. A password line an older version stored is
  deleted when the add-on starts.

## 0.2.62 — 2026-11-09

### Fixed
- **History charts and CSV export**: no more missing days. If you changed how long
  full-detail data is kept (Settings → Storage), longer charts and exports could skip
  several days of history. They now join full-detail and older data without a gap.
- **Archive Now** follows your full-detail setting instead of always using 7 days.
- **Storage** card: the database size now includes SQLite's write-ahead log (`-wal`) file,
  so it matches the health report.

## 0.2.61 — 2026-11-09

### Fixed
- **Wholesale spot price (AEMO NEM)**: works again. AEMO switched off the price feed the
  bridge used on 7 November, so every fetch failed and the log warned about it. Prices now
  come from AEMO's public market data site, NEMWeb, still with no key. The feature stays
  off unless you choose a region.

## 0.2.60 — 2026-11-08

### Fixed
- **Health report**: an alert that has already cleared, or a one-off event, no longer turns
  the daily report red or amber just because nobody acknowledged it. Only problems still
  going on count.

## 0.2.59 — 2026-11-08

### Added
- **Health check** under **Logs → Health**. It only reads; it never talks to the battery.
  - **Daily report** at 07:00: green, amber or red, with the reason first. Looks at the
    bridge's tasks, the link to the aGate, alerts, and warnings and errors in the log.
    Amber and red reports also go to your phones.
  - **Weekly battery report** on Mondays at 07:00: state of health and its trend,
    round-trip efficiency, full cycles, charge cycles by depth, and the week's energy.
  - **Unusual changes**: yesterday compared with the 4 weeks before. A drop in state of
    health or efficiency turns the daily report amber; other changes are listed.
  - The bridge keeps one small snapshot a day for these. The reports need a few days
    (unusual changes: a week) of snapshots before they show figures.

## 0.2.58 — 2026-11-07

### Changed
- **Customise**: the gear opens one dialog for the top bar and the Dashboard cards. Each
  row has a drag handle (works with a finger), big ⌃ / ⌄ buttons and an on/off switch;
  changes save at once, with **Undo**. The Dashboard's **Cards** link opens it too.
- **Top bar**: Grid shows ↑ exporting, ↓ importing, – idle or ✕ not connected, and its kW
  without a sign, so the bar no longer shifts. Battery's % is coloured by level (red at or
  below 5%, amber at or below the reserve, else green), with ↑ charging, ↓ discharging or
  – idle beside it.

### Fixed
- **AEMO price feed failures** no longer fill the log: one warning, a reminder each hour
  while it keeps failing, and a line when it works again. Tries back off to every 15
  minutes.

## 0.2.57 — 2026-11-07

### Changed
- **Companion devices** work as in the FranklinWH Direct Connect Bridge. **Discover** lists
  each device by the name Home Assistant gives it, with its `notify.…` service and when it
  was last seen; picking one fills in the alias. The Add dialog has a **Type** (phone,
  tablet, TV, speaker, other) and **Send test** before you save. Devices you already
  added keep working and get a type.

## 0.2.56 — 2026-11-06

### Fixed
- **Point history** now keeps the battery-power register 15013 while charging. Before,
  every charging reading was dropped from the history (the live value was fine).
  History from before this update can't be filled in.

## 0.2.55 — 2026-11-06

### Added
- **Notifications** in Settings → Home Assistant: one **Push notifications** switch,
  with **Status notices** under it; a **Notifications check** that says whether a
  notification would reach you; **Companion devices** to add your phone (the Home
  Assistant Companion app) with **Discover**, **Test** and **Test with buttons**; a
  **Broadcast**; and **Recent notifications**. Alerts to your phone come in a later
  release.

### Changed
- **Status notices** now also follow the Push notifications switch.
- **SunSpec Explorer** names the FranklinWH extension registers the franklinwh-modbus
  library has confirmed (solar power, home load, battery power, grid voltage, grid energy
  in and out, battery charge).

## 0.2.54 — 2026-11-04

### Changed
- **Home Load Register setting is back** in Add and Edit Gateway. *Standard*
  (the documented register, 100 W steps) is the default; *High-res* (about 1 W)
  is checked against Standard on every reading. A line on the forms says what
  changing it does to your Home figures.
- If you updated from before 0.2.53, your earlier choice is kept. If you
  installed 0.2.53 fresh, or chose *High-res* before 0.2.53 and then updated to
  0.2.53, your gateways are on *Standard*: choose *High-res* again if you want it.

## 0.2.53 — 2026-11-03

### Changed
- **Home load** is now always the aGate's most precise reading (about 1 W). The
  *Home Load Register* setting in Add and Edit Gateway is gone. Gateways that were
  set to *Standard* now show the finer value too.
- **System view** no longer draws smart circuits and the generator, which the bridge
  can't read. A generator you mark as *Fitted* in Customise is still drawn.

### Added
- **System view** draws your solar as soon as the aGate reports it installed, idle
  until it produces.

## 0.2.52 — 2026-11-02

### Added
- **System view: Customise**: rename the items in the diagram to suit your site.
- **System view: site name and weather**, from the forecast location in
  Settings → Site & Gateways.
- **System view on a phone**: now named in the **More** sheet.

### Fixed
- **System view follows the gateway picker**: it opens on the gateway chosen in
  the top bar, and choosing a gateway in either one changes the other.
- **System view on a phone**: a tap no longer leaves a tip box covering the ✕,
  so the details panel can be closed.
- **Sidebar logo lines up** with the top bar when the top bar takes two rows.

## 0.2.51 — 2026-11-01

### Added
- **System view**: a picture of your site over the dashboard: the grid, the
  aGate, the home, the batteries and each solar input, with live values and
  flows. Open it from the top bar or the sidebar; *Start on System view* opens
  it whenever the page loads. Smart circuits and the generator aren't shown:
  they can't be read over Modbus.

## 0.2.50 — 2026-10-31

### Added
- **Setup wizard: search other Modbus ports**: *Search my network* has a
  **Modbus port(s)** field, 502 by default, or a list and ranges such as
  `502, 5020-5025` (up to 8).
- **Setup wizard: search results in groups**: *New aGates found*, *Already set
  up here* and *Other devices*, each aGate with its manufacturer, model,
  firmware and serial as read.

### Fixed
- **Vendor values were missing on an aGate that serves one Modbus client**
  (Emergency Backup reserve, high-resolution home load, PV energy totals). The
  bridge now reads them over its one connection.
- Discovery goes out on every MQTT connection, so a gateway added after start
  always gets its entities.

## 0.2.49 — 2026-10-31

### Added
- **Status notices in Home Assistant**: a notification when the bridge starts
  (which gateways it polls, and how often), when it stops, and when a gateway is
  paused (Stop) or polling again (Start). On by default; switch them off in
  **Settings → Home Assistant → Status notices**.

### Changed
- **Logs → Battery-control writes shows which gateway** each write went to:
  its name, with the aGate serial below.
- **A refused gateway stays visible**: if a different aGate answers at a
  gateway's address, its row in Settings → Site & Gateways shows a red
  **serial refused** label, with the reason on hover.
- The API's MQTT topic list must name its gateway, like the rest of the API.
  The status page lists every gateway instead of only the first.

### Fixed
- **Removing a gateway now takes its device and entities out of Home Assistant
  at once**; before, they stayed until the add-on restarted. A page showing the
  removed gateway moves to the default gateway.
- A failed AEMO price fetch now says why in the log, even after a timeout.
- The log export no longer hides the word "mock" for the demo gateway.

## 0.2.48 — 2026-10-30

### Added
- **A default gateway.** **Make default** in Edit Gateway marks one gateway as
  the default. It's listed first with a **default** tag, and the page opens on it.
  Removing it makes the next gateway the default.

### Changed
- **Every API request must name its gateway.** A request that names none is
  refused with the reason, instead of quietly using the first gateway. The web
  pages already name it. Scripts that call the API without a gateway must add one.
- **Logs has two sub-tabs**, **App log** and **Battery-control writes**, each
  with its own link.

### Fixed
- Removing the gateway with ID `default` is refused before anything is stopped.
- The Sequencer listed the default gateway twice.

## 0.2.47 — 2026-10-30

### Fixed
- **Schedule conditions: the grip that widens the sensor column can be seen**
  and caught with a finger: a **⋮** handle just right of the field.
- **The sensor list in a condition can be resized**: drag the **◢** corner at
  its bottom right. Your browser remembers the size.

### Changed
- Mode and reserve writes are documented as a known defect with no known
  workaround.

## 0.2.46 — 2026-10-29

### Added
- **Each gateway is locked to its aGate's serial.** If a different aGate answers
  at its address, or another gateway already has that serial, the bridge stops
  talking to it and says why in the log.
- **The API takes a gateway's ID or its serial**, and explains a wrong one.

### Changed
- **All gateways** in the gateway picker replaces "Site (All Gateways)": an
  overview of every gateway and the site total, for viewing only. Click a
  gateway to make it the active one; controls always act on the active gateway.

## 0.2.45 — 2026-10-29

### Added
- **Stop or start polling a gateway** from its Edit Gateway dialog.

### Changed
- **Run now is followed like a scheduled run**: the Monitor shows it, its exit
  conditions end it, and **Stop now** works outside the window too.
- **The Activity Log says who ended a run**: a Release from the top bar, Stop,
  the window end or exit conditions.

### Fixed
- **A Run now the aGate rejects** is logged as failed.
- **No errors for a stopped gateway**: the page no longer asks for its data.

## 0.2.44 — 2026-10-28

### Added
- **Hide anything on the top bar**: every item has a switch in the gear menu.
- **Top-bar icons with live values** for Grid, Solar, Load and Battery; hover
  for what each one is.
- **Drag the condition sensor column wider** in the schedule editor; the
  browser remembers the width.

### Changed
- **One clock**, in the bridge's timezone only.
- **Colours mean the same everywhere**: red is critical (SoC at or below 5%),
  amber is a warning (SoC at or below the reserve, grid off, a command
  running), orange is energy drawn, green active, grey inactive. See the new
  Colours page in the docs.
- **Home Assistant entities show by friendly name** in schedules.

## 0.2.43 — 2026-10-28

### Added
- **Scheduler Monitor** on the Schedule tab: watch every check of every enabled
  entry live, with the condition that's blocking it and the sensor's value.
- **Explain an entry** in plain words (⋯ → Explain / details), short or in full.

### Changed
- **Dropdowns on the dashboard open upwards** when there's no room below, so
  every option shows on an iPad.
- **Schedule dialogs size to Default, Medium or Full**, fit the visible screen
  on iPhone and iPad, and the notification message box grows as you type.
- **Long sequence names wrap** in the Sequencer header.

## 0.2.42 — 2026-10-27

### Added
- **Import sequences** in the Sequencer from the GitHub samples, a link or
  pasted text. You see the steps and writes first; nothing runs on import.
- **This bridge's entities in Home Assistant**, on the Home Assistant page: each
  entity's id in HA, and which are missing, disabled or have an older id.
- **Admin actions are recorded.** Poll interval changes and gateway start, stop
  and restart are logged with who did it.

### Changed
- **Poll interval changes apply straight away.** Below 5 seconds, you're asked
  first.
- **Gateway stop and restart ask first**, naming anything running.
- **Grid connection and inverter state** show with the other sensors in Home
  Assistant, not under Diagnostic.
- **Publishing groups** ask before adding or removing entities in Home
  Assistant, and each change is logged.
- **Phones:** the Explorer and Sequencer lists fold away, live-point tiles fit,
  and the Preferences panel stays on screen.

## 0.2.41 — 2026-10-24

### Fixed
- **Force Discharge works again on aGate firmware V12.** The battery is now
  commanded in watts, so a 5000 W discharge runs. V12 still refuses Force Charge
  over Modbus; the bridge says so.
- **A schedule the aGate refuses is not retried all evening.** You get one
  notification, and the next window tries again.

### Changed
- **Power %** is now that share of your battery's rating, sent in watts (50 % of
  5000 W is 2500 W). Like watts, it needs a battery rating.
- **WSet Mode** shows Pct or Watts, as the aGate reports it.

## 0.2.40 — 2026-10-24

### Fixed
- **Logs:** some lines were filed under the wrong gateway, so the gateway filter
  and the export showed them wrongly.

## 0.2.39 — 2026-10-23

### New
- **Export the app log:** **Export text** and **Export JSON** on the Logs page
  download the log for the filters you've set. Serial numbers and IP addresses
  are masked. Admins only.

## 0.2.38 — 2026-10-23

### Fixed
- **Dialogs and forms:** errors and results now show inside the open dialog or
  form and stay there, instead of a pop-up that vanished. The setup wizard no
  longer moves on when confirming the timezone fails.
- **Bridge heartbeat** no longer reads "unknown" for the first minute after a
  restart.

## 0.2.37 — 2026-10-22

### New
- **Alerts:** the bridge now raises an alert when a battery command is refused,
  when the aGate stops answering, when live data stops arriving, or when one of
  its own background tasks stops.
- **Home Assistant notifications:** every critical alert also appears in HA's
  notifications (the bell). Acknowledging it in the bridge removes it from HA.
- **New device "FranklinWH Modbus Bridge"** with two sensors, **Bridge problem**
  and **Bridge heartbeat**. See the new docs page *Alerts and health sensors*
  for two automations that tell you if the bridge stops.
- The alert pop-up and the notifications screen come in a later release.

## 0.2.36 — 2026-10-21

### New
- **Battery-control writes** at the bottom of **Logs**: every command the
  bridge sent to the aGate, the exact value, the aGate's reply and who sent
  it, with **Download CSV / JSON**.

### Fixes
- The **battery power register 15013** now shows a signed value (e.g. -40 W,
  not 65496 W).
- The **15016** description no longer claims "off-grid".

## 0.2.35 — 2026-10-21

### Fixes
- **HA shows the bridge offline if it stops unexpectedly**, rather than
  showing frozen values as if they were live.
- **A failed battery command says what went wrong in plain words**, and
  whether anything ran, e.g. "Rejected by the aGate (Modbus exception 3:
  illegal data value …). The command did not run; the battery carries on as
  before."

### Docs
- New guide: alerts on your phone, the bridge on your home screen, reaching
  it away from home, and backups off the premises.

## 0.2.34 — 2026-10-21

### Fixes
- **Solar, home load, mode and reserves no longer go missing after a network
  drop.** The bridge now notices within about 30 seconds, reconnects to the
  aGate and logs a warning. Before, they could stay missing until a restart.
- **The library's own warnings** now appear in the bridge's Logs.

### Changes
- **Guide** in the sidebar, and **Discussions** links in the app and the
  docs: ask anything there.

## 0.2.33 — 2026-10-21

### Fixes
- **Active reserve in Emergency Backup** now shows the reserve the aGate
  reports for that mode, not the self-consumption reserve.
- **Events lists** on the Dashboard show register addresses as Base-0
  (e.g. 76, not 40076), labelled as such.

## 0.2.32 — 2026-10-21

### Fixes
- **Works with aGate firmware V12R02B60D00.** The new firmware also answers
  at a second set of Modbus addresses; the bridge now stays on the aGate's
  usual ones, so battery commands and the SunSpec Explorer's addresses are
  as before. Update before restarting the bridge on the new firmware.
- **Firmware version follows an aGate update** without restarting the
  bridge (status, SunSpec export, support bundle).

## 0.2.31 — 2026-10-19

### Changes
- **Power % is back** for Force Charge and Force Discharge: on the
  dashboard (W / % switch), in schedules (W or %) and in Home Assistant
  (Command Power %). A % is sent to the aGate as that exact percentage of
  what it can do, so it works on any system without a battery rating.

### Fixes
- Two example sequences labelled "charge" actually discharged; fixed.

## 0.2.30 — 2026-10-19

### Changes
- **SunSpec Explorer has tabs: Models, FranklinWH extensions and Modbus
  reader.** Each fills the page, so the reader is no longer hidden below the
  extension registers. Export… works from any tab.

## 0.2.29 — 2026-10-19

### Fixes
- **The Modbus reader runs while a battery command is active**, like the
  original reader.

## 0.2.28 — 2026-10-19

### Changes
- **SunSpec Explorer: Modbus reader** (admins). Runs the franklinwh-modbus
  reader against your aGate: read a raw register range, scan models, read a
  point, show only non-zero values, or match raw values against SunSpec
  points. It only reads. A register the aGate doesn't answer shows the Modbus
  error. Polling pauses for the few seconds it runs.

### Fixes
- **The bridge no longer leaves old connections open to the aGate** when it
  reconnects. The aGate serves one Modbus client at a time.

## 0.2.27 — 2026-10-19

### Changes
- **Documentation links open the formatted user guide**
  (david2069.github.io/franklinwh-modbus-bridge) instead of the GitHub
  README: the sidebar's Docs (at the page for the tab you're on), the legal
  notice, and this add-on's page.

## 0.2.26 — 2026-10-19

### Fixes
- **The Sequencer comes with its example sequences.** They were left out of
  the installed package, so the Sequencer started empty.

## 0.2.25 — 2026-10-19

### Fixes
- **Both reserves show what the aGate reports.** Self Reserve shows register
  15508 and TOU Reserve register 15509, as read, on the dashboard, in Home
  Assistant and in schedules. 0.2.19's "unknown" and its note are gone, and
  the SunSpec Explorer's descriptions of these registers are back to the
  originals.

## 0.2.24 — 2026-10-19

### Changes
- **SunSpec Explorer uses Modbus's own terms for addresses.** Base-0 is the
  address sent (and FranklinWH's PICS numbering), Base-1 the register number,
  and **4xxxx** the holding-register reference (40001 = register 1). Exports
  now include the 4xxxx reference too.

## 0.2.23 — 2026-10-19

### Fixes
- **SunSpec Explorer: Base-0 is how FranklinWH's official SunSpec PICS
  numbers registers.** 0.2.21 said Base-1 matched FranklinWH's spreadsheet;
  that was wrong. Base-0 stays the default; Base-1 is now described as the
  numbering some Modbus tools use.

## 0.2.22 — 2026-10-19

### Fixes
- **SunSpec Explorer: put back what 0.2.17–0.2.21 removed.** The extension
  registers' own JSON / CSV buttons, the "SunSpec 4xxxx" address view (with a
  note that the aGate doesn't answer those addresses), and "This model" in
  Export… are back, alongside the new options.

## 0.2.21 — 2026-10-19

### Fixes
- **SunSpec Explorer shows register addresses your aGate actually answers.**
  The default view was the conventional 40001+ numbering, which the aGate
  rejects. It now shows **Base-0** (the address you send) by default, or
  **Base-1** (as in FranklinWH's spreadsheet). Exports carry both, with a note.

## 0.2.20 — 2026-10-19

### Changes
- **The battery rating is the aGate's nameplate.** Force charge and
  discharge use the rating the aGate reports over SunSpec (Model 702) as soon
  as the bridge reads it; calibrating is optional. The bridge still stops
  using a rating if the battery is seen running well above it.
- **SunSpec Explorer → Export… can include the FranklinWH extension
  registers**, in their own section marked as not SunSpec. The extensions
  panel's separate JSON / CSV buttons are gone.

## 0.2.19 — 2026-10-19

### Fixes
- **The top bar no longer hides things on narrower screens.** It wraps onto
  a second line instead, at every width. Before, some widths (an iPad mini)
  lost the Grid / Solar / Load indicators.
- **The reserve of the mode that isn't active shows as unknown**, with no
  slider. The aGate only reports the active mode's reserve over Modbus;
  before, the other one showed a slider in the middle with an empty box, and
  moving it could change the active reserve. Set it in the FranklinWH app.

## 0.2.18 — 2026-10-18

### Changes
- **A phone layout, like the Direct Connect bridge.** On a phone (including
  the Home Assistant app) a bar at the bottom replaces the sidebar; **More**
  holds the other pages, the **Guide** and **Support**. The top bar wraps
  instead of cutting off the page title and hiding the status dots. Tablets
  and desktops are unchanged.

## 0.2.17 — 2026-10-18

### Changes
- **The dashboard's device bar shows the battery SoC** instead of the
  firmware version. Firmware is now under **Info**, and in Support info.
- **SunSpec Explorer: Export… is at the top of the page**, next to Refresh
  Catalog. Export all models, the models the list is showing, or the ones you
  pick.
- **Support info includes the battery's rated charge and discharge power**
  (as the aGate reports it) and the rating the bridge sizes force commands
  against.

### Fixes
- **SunSpec Explorer shows the TOU reserve register (15509)** in every mode;
  it was blank outside TOU. Register 16002 is relabelled: it is not the TOU
  reserve (it matches the backup SoC, `BBBackupSoc`).

## 0.2.16 — 2026-10-17

### Fixes
- **0.2.15's fix is now actually included.** The 0.2.15 add-on was built
  from the 0.2.14 code by mistake, so it didn't contain the change below.
  This release does.

## 0.2.15 — 2026-10-17

### Fixes
- **No more "You have been logged out" inside Home Assistant.** Home
  Assistant signs you in, but when its session for the add-on page lapsed
  (a sleeping laptop, a background tab) the bridge showed its own logout
  message, and its **Log in** button led to "page not found". Now the page
  waits for Home Assistant to renew the session. If that takes more than
  90 seconds, a small banner offers **Reload**. Opening the bridge directly,
  outside Home Assistant, works as before.

## 0.2.14 — 2026-10-17

### Fixes
- **A force with a time limit now ends once, cleanly.** The Modbus library
  also ran its own timer, which ended the command a second time without
  coordinating with the bridge's readings, and without an entry in the
  Activity Log. Only the bridge's timer is used now.

## 0.2.13 — 2026-10-17

### Fixes
- **Connecting to the aGate no longer changes its mode and reserves.** Each
  time the bridge started or reconnected, the Modbus library briefly wrote
  test values to the operating mode (it could switch to Emergency Backup for a
  moment) and both reserves, then put them back. If putting them back failed,
  the aGate kept the test value. That test is now turned off.

## 0.2.12 — 2026-10-17

### Fixes
- **Force Charge and Force Discharge can no longer go out in the wrong
  direction after a reconnect.** If the bridge reconnected to the aGate just as
  a force command was sent, and your calibrated battery rating was higher than
  the aGate's nameplate rating, the command could go out reversed at full rate.
  A single aPower calibrated at its nameplate rating was not affected.

### New
- **SunSpec Explorer → Export…**: export this model, chosen models or all of
  them as JSON or CSV, with a preview. The serial number is redacted unless you
  turn that off.
- **Save as Gist** on the export and on Settings → Admin → Support info.
- Extension registers: an **All / Identified / Unknown** filter.

## 0.2.11 — 2026-10-17

### Fixes
- **Switching off the Control group now stops MQTT commands.** It removed the
  controls from Home Assistant, but the bridge still obeyed commands published
  to its MQTT command topics, so anything that could publish to your broker
  could still command the battery. It now stops listening while Control is
  off, and starts again when you switch it back on.
- With more than one gateway, switching a publishing group off now removes
  that group's entities for every gateway, not only the first.

## 0.2.10 — 2026-10-17

### Fixes
- **The `log_level` option now works.** Set `DEBUG` when diagnosing; it had no
  effect before.

### Docs
- New pages: Developer Guide, Home Assistant setup (instance and notification
  device), and battery dispatch best practice.
- The rest of 0.2.10 fixes the Docker install; nothing else changes for the
  add-on.

## 0.2.9 — 2026-10-16

### Fixes
- **A schedule whose force command was refused showed "ok".** It now shows
  **failed** with the reason (e.g. battery power rating not confirmed), notifies
  you, and retries.
- **Schedules with an empty Power** now run at your battery's full (confirmed)
  rating. Before, they used whatever power was last set by hand.

### Docs
- New documentation site: https://david2069.github.io/franklinwh-modbus-bridge/

## 0.2.8 — 2026-10-16

### Fixes
- **Force charge/discharge on systems with several batteries could run at full
  power regardless of the setting** (#133). Commands are now sized against a
  battery power rating that has been confirmed. Until then they're refused,
  with a message saying how to calibrate.
  - **Single-battery sites that have already run a full-power dispatch** (e.g.
    a daily scheduled discharge) are confirmed automatically from their history.
  - **Others:** Settings → your gateway → **Battery power rating** →
    **Calibrate**, then run a TOU battery dispatch in the FranklinWH app.
- The power sliders are no longer capped at 5000 W; they follow your
  battery's rating.

### Removed
- **Command Power %.** Use Command Power in watts. Schedules saved with a % keep
  working until you edit them.

### Changed
- The sidebar entry is now called **Modbus Bridge**.

## 0.2.7 — 2026-10-16

### Security
- **Only Home Assistant's own sidebar panel (ingress) is trusted without a
  login.** Before, any other add-on on your Home Assistant, and anyone on your
  network once port 8099 was published, could use the bridge as an admin,
  including battery control, with no password. Update now.
- If you published port 8099, it now asks for a bridge login. Use the admin
  password from the add-on's first-start log, or create a user in **Settings →
  Admin** from the sidebar panel.

## 0.2.6 — 2026-10-16

### Fixes
- **Power History no longer drops samples above 15 kW.** A second 15 kW limit,
  in the history recorder, threw away every sample above it, so large arrays
  had gaps at high output. Root cause: a 15 kW "nothing residential is bigger"
  assumption added to filter corrupt readings; solar arrays can be any size.
- **Unpublish now stays unpublished** until you press Republish (it used to
  undo itself within a second), and covers every gateway.
- **Old devices from earlier versions are cleaned up automatically**: stale
  entries on the broker, and empty old "FranklinWH …" devices in Home
  Assistant. Other integrations' devices are never touched.

## 0.2.5 — 2026-10-16

### Fixes
- **Several aGates: each one now appears as its own Home Assistant device.**
  Extra gateways connected after start-up were never published, so only the
  first aGate showed in Home Assistant.
- **Every device is named "FranklinWH Modbus <short serial>"**, including extra
  gateways.
- **Large solar arrays (over 15 kW) now show their real output.** Readings above
  15 kW were replaced with an old value.
- **No more night-time "Rejected corrupted pv_total" warnings.** A small negative
  standby reading is shown as 0 W.

## 0.2.4 — 2026-10-15

### Home Assistant
- **Its own Home Assistant device: "FranklinWH Modbus <short serial>".** It is
  no longer merged with FWHAI's or the Local Bridge's device for the same aGate.
  After updating, delete the old empty device if one is left.
- **Choose the MQTT namespace.** New installs use `fwh_mb`, which keeps this
  bridge's device and entities apart from other FranklinWH integrations on the
  same Home Assistant (FWHAI, the Local Bridge). Existing installs keep
  `franklinwh` until you change it in **Settings → Home Assistant → MQTT
  Broker → Change namespace…**, which removes only the entries this bridge
  published.
- **Each install has its own MQTT client id**, so two integrations on one
  broker no longer knock each other's connection off.
- **Publishing to Home Assistant is opt-in per gateway** and switches on or off
  at once. A demo gateway is not published unless you choose to.
- **Dashboard card:** copy-paste YAML of exactly the entities this bridge
  publishes, with ids read from Home Assistant.
- The setup wizard's Home Assistant step can be skipped, explains the two links,
  and the "HA Entities" tab is now called **Home Assistant**.

### Energy and automations
- **Solar forecast** from Open-Meteo (free, no key) with a Dashboard card and
  `weather.*` / `solar_forecast.*` automation sensors.
- **Wholesale spot price** from AEMO NEM (Australia), or your retailer's price
  from Home Assistant (e.g. Amber), as automation sensors.
- **Dynamic (live) tariffs** in billing, priced from the spot or Home Assistant
  price as energy is used.

### Battery control and safety
- Scheduled dispatches are **verified** on the aGate, retried, re-asserted and
  reported if they don't take effect.
- **Command replies report what the command actually did**; an unknown command
  is refused.
- **Only admins can change settings.** New `api` role for REST-only access,
  with account expiry, sign-in activity and a lockout after repeated failed
  logins.

### Support and diagnostics
- **Support info for a GitHub issue** (Settings → Admin): a redacted summary of
  your setup to preview, copy and paste into the new GitHub issue form.
- SunSpec Explorer names the extension registers identified so far (marked
  unconfirmed). Link-health and extra register recording for diagnostics.

### Fixes
- Times are shown in the bridge's timezone, labelled.
- The Solar Forecast card is readable in Light mode.
- MQTT broker settings saved in Settings are used; **Save & Reconnect** applies them.
- Top bar indicators stay visible on medium windows; dropdowns are styled; the
  chart modal opens full-screen on a phone.

## 0.2.3 — 2026-10-08

### Setup wizard
- **Asks you to confirm the timezone** as one of its steps (it was a separate
  banner behind the wizard), and says where to change it if it's wrong.
- **One aGate found is ticked for you**, so *Next* works straight away.
- **Suggests the network of aGates you've already set up**, and explains what
  to type for an aGate you reach over Tailscale or a VPN.
- **The Home Assistant checklist counts only your current gateways' entities**,
  and tells you about any left over from removed gateways and where to delete them.
- **The top bar says *No gateway yet*** until an aGate or demo gateway exists.

### Battery control
- **The Release panel reads correctly:** WSetPct as *100%* (not *1000%*),
  *No limit* for a dispatch without a time limit (not *0m 0s* in red), and a
  new *Target SoC* row.
- **The control log records the right gateway** for each command, logs target
  SoC changes, and notes each command's time limit and target SoC.
- **Crash recovery covers every gateway**, not just the first one.

### Other
- Settings → Admin → Feature modules: corrected wording (turning a feature off
  removes it from the sidebar).

## 0.2.2 — 2026-10-08

### Fixed
- **The aGate's address now shows** on the Dashboard (it read *IP --*) and in
  the SunSpec Explorer (*GATEWAY :502*) when the aGate was set up with the
  setup wizard or in Settings.
- **Settings → Home Assistant → MQTT Broker shows the broker actually in use**
  (Mosquitto), not *localhost / (anonymous)*.
- **Light mode:** the timezone confirmation and *can't reach the bridge*
  banners were almost unreadable. They're now readable.

### Changed
- **The SunSpec Explorer follows the gateway selector**, so each aGate has its
  own catalog.
- **SunSpec Explorer and Sequencer start switched off on new installs.**
  They're expert tools, and the Sequencer writes directly to the battery's
  registers. Turn them on in Settings → Admin → Feature modules. If you
  already use them, they stay on after updating.

## 0.2.1 — 2026-10-07

### Fixed
- **Sequencer:** a run that took longer than 8 seconds reported *couldn't
  reach the bridge*, even though it carried on and completed. The page now
  waits for as long as the sequence can take, and shows its output.
- **Blank Settings and missing gateway names after an update.** The browser
  could keep using the previous version's scripts. Pages are now always
  re-checked after an update. If you saw this on 0.2.0, reload once.
- **The add-on Log tab now shows the bridge's own messages**, with a date and
  time on every line and the version on the first one. Routine requests are
  no longer logged unless `log_level` is DEBUG.
- **The user badge shows your Home Assistant name** instead of "(ingress)".

### New
- **Connection outages are logged.** When the *can't reach the bridge*
  banner clears, the bridge's log records how long it lasted and the last
  error.

## 0.2.0 — 2026-10-07

### New
- **Setup wizard.** On a fresh install the bridge asks what you want to do:
  connect your aGate, or explore with a demo gateway. It then:
  - searches your network for the aGate, or tests an address you type in;
  - names each aGate from its nameplate, for example *aGate 0091*;
  - waits for the first live reading;
  - ends with a Home Assistant checklist.

  You can run it again from **Settings → Gateways → Run setup again**.
- **Home Assistant entity access sets itself up.** The Home Assistant this
  add-on runs in is connected automatically, with no URL or token to create.
- **MQTT sets itself up, and Mosquitto is no longer required to install.**
  Without a broker the add-on waits and shows an *Install Mosquitto* prompt.
  It connects as soon as Mosquitto is running, without a restart.
- **Demo (mock) gateways simulate controls.** Force charge/discharge, mode and
  reserves change the demo's data, never a real battery. Their entities and
  controls appear in Home Assistant.
- **Settings is split into sections:** Gateways, Home Assistant, Energy &
  Automation, Data & Backup, and Admin.
- **Store page:** this changelog, a Documentation tab, and an icon.

### Fixed
- **No more phantom gateway.** An install with no aGate configured used to poll
  a made-up 192.168.1.100 forever, and you couldn't delete it. It now waits
  for an address.
- **Mock gateways reach Home Assistant**, and the commands HA sends them go to
  that gateway. Previously they always went to the first one.
- **Release** works on demo gateways.
- **Error messages stay on screen** until you dismiss them, and refused
  commands are logged.

### Changed
- **"Default Gateway" is renamed** to *aGate* plus the last four digits of its
  serial. A name you chose yourself is kept. MQTT topics and Home Assistant
  entity IDs don't change.
- Uses franklinwh-modbus 0.9.5.

## 0.1.0

First add-on release.
