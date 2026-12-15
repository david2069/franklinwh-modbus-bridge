# Installing

There are three ways to run the bridge. Each section below opens with **what** you get, **where** it comes from and **how** to install it, then covers checking, updating and uninstalling.

| Install | Best for | What you get | Where it comes from |
|---|---|---|---|
| [Home Assistant add-on](#home-assistant-add-on) | Home Assistant OS or Supervised | The bridge inside HA: sidebar, no second login, MQTT set up for you | A prebuilt image for your hardware, `ghcr.io/david2069/{arch}-franklinwh-modbus-bridge` |
| [Docker](#docker) | A NAS, a small server, or HA Container | The bridge and an MQTT broker in two containers | A prebuilt image, `ghcr.io/david2069/franklinwh-modbus-bridge`, amd64 and arm64 |
| [Python](#python) | A machine without Docker, or development | The bridge as a command, `bridge run` | PyPI, `franklinwh-modbus-bridge`, or a clone of this repository |

Every release publishes all three, with the same version number. The images and the PyPI package are built and checked by the release itself, so nothing is compiled on your machine unless you choose to build from source.

!!! tip "Back up first: regularly, and always before a big change"
    Turn on Home Assistant's automatic backups (**Settings → System → Backups**), daily if
    you can. Take one by hand **before** installing something new or making a major change:
    a new add-on or app (this bridge included), a Home Assistant or OS update, or a network
    change. Keep a copy off the premises too; see
    [Backups off the premises](phone-and-remote-access.md#backups-off-the-premises).

**For every install** you need your aGate's **IP address**, with **Modbus TCP enabled** on the aGate (an installer setting), and **no other Modbus client** polling the same aGate (see [One Modbus client per aGate](../index.md#what-you-need)). Or none: the [setup wizard](setup-wizard.md) can add a demo gateway to try it first.

What each install does to Home Assistant devices, entities and MQTT topics when you update, reinstall or uninstall is set out in the [install lifecycle](../install-lifecycle.md).

---

## Home Assistant add-on

**What:** the bridge runs as a Home Assistant add-on ("app" from HA 2026.10). Its UI opens from the sidebar through HA ingress, with no second login. MQTT configures itself from the Mosquitto broker add-on, and the timezone comes from HA.

**Where:** Home Assistant downloads a prebuilt image for your hardware (aarch64 or amd64) from GitHub's container registry, `ghcr.io/david2069/{arch}-franklinwh-modbus-bridge:<version>`. Nothing is compiled on your HA host.

**How:** add this repository to the App store, install, start.

### Before you start

- **Home Assistant OS or Supervised.** It needs the Supervisor; HA Container can't install add-ons, so use [Docker](#docker) there.
- A **64-bit** host: amd64 or aarch64 (e.g. Raspberry Pi 4/5 on 64-bit HAOS). 32-bit (armv7) isn't supported.
- An **MQTT broker** so entities reach HA. Install the **Mosquitto broker** add-on, before or after this one; the bridge finds it by itself.

### 1. Add the repository

Home Assistant 2026.10 and later:

1. **Settings → Apps → Install app** (bottom right). That opens the **App store**.
2. **⋮** (top right) → **Repositories**.
3. Press **+ Add** (bottom right), paste
   `https://github.com/david2069/franklinwh-modbus-bridge` and press **Add**.
4. Close the Repositories page. The store now lists **FranklinWH Modbus Bridge**.

!!! note "Older Home Assistant"
    In versions before 2026.10 this is **Settings → Add-ons → Add-on Store → ⋮ →
    Repositories**: paste the URL into the dialog and press **Add**.

!!! note "The 'Add repository' button"
    The my.home-assistant "Add repository" badge (in INSTALL.md) opens an **Add app
    repository?** dialog: press **Add**. On HA 2026.10 the dialog sometimes doesn't
    appear (#148); then use the steps above.

### 2. Install and start

1. In the App store, open **FranklinWH Modbus Bridge** → **Install**.
2. **Configuration** tab (all optional):

    | Option | Meaning |
    |---|---|
    | `gateway_host` | aGate IP, e.g. `192.0.2.50`. Leave it empty to find the aGate with the setup wizard. |
    | `gateway_port` | Modbus TCP port, normally `502`. |
    | `gateway_unit_id` | Modbus unit id, normally `1`. |
    | `poll_interval` | Seconds between polls. `10` is a good default. |
    | `log_level` | `INFO` normally; `DEBUG` when diagnosing. |

3. **Info** tab → **Start**.
4. Turn on **Show in sidebar**. A new add-on has it off, so it won't appear in the sidebar until you do.
5. Open **Modbus Bridge** from the sidebar, or press **Open Web UI**. On a fresh install you see the **Unofficial software** notice first (tick the box, **Continue**), then the [setup wizard](setup-wizard.md).

!!! tip "Sidebar still says 'FranklinWH'?"
    Before 0.2.8 the sidebar entry was called **FranklinWH**. HA keeps the old name
    until the entry is re-created: turn **Show in sidebar** off and on again.

### Check it works

- The add-on's **Log** tab shows `Bridge started (env=ha_addon, v…)` and `MQTT connected`.
- After the wizard: **Settings → Devices & services → MQTT** lists the bridge's device, once a gateway is published.

### What the add-on does for you

- **No second login.** The UI is served through HA ingress, and HA has already signed you in.
- **MQTT configures itself** from the Supervisor's Mosquitto service.
- **Timezone** comes from HA (Settings → System → General). The wizard asks you to confirm it.
- **Logging**: the `log_level` option has no effect yet; the bridge logs at INFO.

### Updating

When a new version is released, HA offers **Update** on the add-on's page and downloads that version's image. Use **Update**, not uninstall and reinstall.

!!! danger "Uninstalling deletes the add-on's data"
    Until #153 is fixed, the bridge keeps its database in the add-on's private
    storage, which Home Assistant deletes on **every** uninstall, even if you choose
    to keep data. Schedules, history, calibration and settings are lost. Update in
    place instead.

!!! info "An update restarts the bridge"
    A restart releases any active battery command and re-runs a schedule whose
    window is open. Update when nothing is running, e.g. not during your evening
    discharge.

### Uninstalling

!!! danger "This deletes the bridge's database"
    See the warning under [Updating](#updating). Take a backup first if you might come back
    (**Settings → Data & Backup → Create Backup**, then download it).

1. In the bridge, **Settings → Home Assistant → Publish to Home Assistant**: switch off each gateway. That removes its device and entities from HA, and its last values from the MQTT broker.
2. **Settings → Home Assistant → [Unpublish](ui/settings-home-assistant.md#republish-and-unpublish)**: removes the bridge's own device (Bridge problem, Bridge heartbeat).
3. **Settings → Apps → FranklinWH Modbus Bridge → Uninstall**.
4. Optional: remove the repository (**⋮ → Repositories**).

Up to 0.2.65, switching a gateway off left its last values retained on the broker (`fwh_mb/<gateway>/…`, #182). If you uninstalled an older version, remove them with an MQTT client such as MQTT Explorer. See [Fixing, moving and removing entities](home-assistant-entities.md).

### Optional: direct port 8099

The bridge's port 8099 is off by default; the UI works through HA ingress. If you
publish it (add-on **Configuration → Network**), it asks for a **bridge login**
(since 0.2.7). Use the admin password from the add-on's first-start log
(`Seeded admin user 'admin' with a GENERATED password: …`), or create a user in
**Settings → Admin**. `/api/status` stays open without a login.

Locked out of the direct port? Sign in through the sidebar (ingress needs no
bridge password) and reset the account in **Settings → Admin → Users**. The
`docker exec` recovery in [admin recovery](../admin-recovery.md) needs Docker
access to the HA host, which the official SSH add-on doesn't give.

---

## Docker

**What:** the bridge and an MQTT broker (Mosquitto) as two containers, started by Docker Compose. For running without Home Assistant's Supervisor: a NAS, a small server, or next to HA Container.

**Where:** a prebuilt image for each release, for amd64 and arm64 (e.g. Raspberry Pi 4/5, Apple silicon): `ghcr.io/david2069/franklinwh-modbus-bridge:<version>`. `docker-compose.yml` names the release's version; there is no `latest` tag, so you only move to a new version by choice.

**How:** clone the repository for its compose file, set `.env`, `docker compose pull` and `up -d`. Or, mainly for developers and testers, [pull the image by hand](#pull-the-image-by-hand-no-compose) and `docker run` it.

### Before you start

- **Docker with Compose v2** (`docker compose version` works). For Podman, see [Podman](#podman) below.
- **Git**, to fetch the compose file and `.env.example`.
- About **3 GB** of disk for the first start (see [What it starts](#what-it-starts)).
- Free host ports **8100** (web UI) and **1886** (the bundled MQTT broker).

### 1. Get the compose file and make `.env`

```bash
git clone https://github.com/david2069/franklinwh-modbus-bridge.git
cd franklinwh-modbus-bridge
cp .env.example .env
```

Edit `.env` **before the first start**. These are read once, on first start:

| Setting | Set it to | Why |
|---|---|---|
| `TZ` | Your zone, e.g. `Europe/London` | **Required.** Schedules and tariff windows run on this clock. Compose won't start until it's set. Changing it later raises a *TIMEZONE CHANGED* error until you confirm. |
| `ADMIN_PASSWORD` | A password of your own | If empty, a password is generated and printed once in the log. |
| `ADMIN_USERNAME` | Optional | Defaults to `admin`. |

And these whenever they apply:

| Setting | Set it to |
|---|---|
| `MQTT_HOST` | `mosquitto` for the broker this compose file starts, or your own broker's address. **Not** `localhost`: inside the container that is the bridge itself. |
| `MQTT_PORT`, `MQTT_USERNAME`, `MQTT_PASSWORD` | Your broker's, if it isn't the bundled one. |
| `MODBUS_HOST` | Your aGate's IP, to connect straight away. Leave it empty to use the [setup wizard](setup-wizard.md). |
| `LAN_SUBNET` | e.g. `192.0.2.0/24`, if the wizard should search a LAN and you open the UI through `localhost` or a proxy. |

!!! warning "MQTT is set in `.env`, not in the UI"
    The shipped compose file always passes `MQTT_HOST` to the bridge, so
    **Settings → Home Assistant → MQTT broker → Edit** refuses a new host:
    *"Set by MQTT_HOST in the bridge's environment; change it there and restart"*.
    Change `.env` and run `docker compose up -d`.

### 2. Pull and start

```bash
docker compose pull
docker compose up -d
```

!!! note "Building from source instead"
    To run a branch or an unreleased change, build the image on your machine with the
    build overlay (a few minutes):
    `docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build`.

### 3. Sign in

Open `http://<host>:8100` and sign in with `ADMIN_USERNAME` / `ADMIN_PASSWORD`. If you left the password empty, find the generated one:

```bash
docker compose logs app | grep -i password
```

Change it under **Settings → Admin → Users**.

You'll see, in order: the **Unofficial software** notice (tick and **Continue**), then the [setup wizard](setup-wizard.md). Use the wizard's timezone step, or the **Confirm the bridge's timezone** banner, to confirm `TZ`.

`ALLOW_INSECURE_AUTH=1` (on in the shipped compose file) lets you sign in over plain HTTP on your LAN. It doesn't bypass the login. Behind TLS, set `ALLOW_INSECURE_AUTH=0` and `SESSION_COOKIE_SECURE=1` in `.env`.

Locked out? See [admin recovery](../admin-recovery.md).

### Check it works

```bash
docker compose ps                                 # fwhbridge-app and fwhbridge-mosquitto Up
curl -s http://localhost:8100/api/status          # "status":"ok","environment":"docker"
docker compose logs app | grep -E "Bridge started|MQTT connected"
```

You want `Bridge started (env=docker, v…)` and `MQTT connected to mosquitto:1883`. A repeating `MQTT error: [Errno 111] Connection refused` means `MQTT_HOST` is wrong (usually `localhost`).

### What it starts

| Container | Port | What |
|---|---|---|
| `fwhbridge-app` | 8100 → 8099 | The bridge. Data in the `app-data` volume. |
| `fwhbridge-mosquitto` | 1886 → 1883 | An MQTT broker, anonymous access, for the bridge and HA. |

The compose file also has a throwaway Home Assistant for testing (`fwhbridge-homeassistant`, port 18125). It isn't part of an install and starts only with `docker compose --profile ha up -d`.

To point your own HA at the bundled broker, add the MQTT integration with host `<docker host>` and port `1886`. To connect the bridge to your HA's entities, use **Settings → Home Assistant → + Add Home Assistant**.

### Updating

```bash
git pull                 # docker-compose.yml now names the new version
docker compose pull
docker compose up -d
```

Data lives in the `app-data` volume and survives updates. Migrations are forward-only, so take a backup first (**Settings → Data & Backup → Create Backup**).

!!! info "An update restarts the bridge"
    It releases any active battery command and re-runs a schedule whose window is
    open. Update when nothing is running.

### Uninstalling

1. Remove the bridge's entities from Home Assistant first: see [Fixing, moving and removing entities](home-assistant-entities.md). Once the bridge is gone, nothing clears its retained MQTT topics.
2. Stop and remove the containers and **all their data**:

    ```bash
    docker compose down -v
    ```

    Without `-v` the volumes (database, broker data) stay, ready for a later `up`.
3. Remove the images if you want the disk back: `docker image ls` shows `ghcr.io/david2069/franklinwh-modbus-bridge` (or, if you built from source, `franklinwh-modbus-bridge-app`), `eclipse-mosquitto` and `home-assistant`.
4. Delete the `franklinwh-modbus-bridge` folder.

### Pull the image by hand (no Compose)

Mainly for developers and testers. You can run a release, or a different one, without cloning the repository or using Compose, so it is quicker to set up. You start only the bridge: there is no bundled MQTT broker, so point it at your own.

**Pick the version you need.** There is no `latest` tag. The tags are the release versions, listed on the [package page](https://github.com/david2069/franklinwh-modbus-bridge/pkgs/container/franklinwh-modbus-bridge) and in the [releases](https://github.com/david2069/franklinwh-modbus-bridge/releases). Take the release you mean to test or run. A bug report should name the version it was seen on. The images are public, so no `docker login` is needed. One tag covers amd64 and arm64, and Docker pulls the one that matches your machine.

```bash
docker pull ghcr.io/david2069/franklinwh-modbus-bridge:0.2.79

docker run -d --name fwhbridge-app --restart unless-stopped \
  -p 8100:8099 \
  -v fwhbridge-data:/data \
  -e TZ=Europe/London \
  -e ADMIN_PASSWORD=choose-one \
  -e MQTT_HOST=192.0.2.10 \
  ghcr.io/david2069/franklinwh-modbus-bridge:0.2.79
```

- **Required:** `TZ`. The image has no zone of its own, and schedules run on this clock.
- **Optional:** the rest of the [`.env` settings](#1-get-the-compose-file-and-make-env) work the same way as `-e NAME=value`, or put them in a file with `--env-file .env`. Leave out `MQTT_HOST` to run without Home Assistant.
- **Data:** your data lives in the `fwhbridge-data` volume, so keep the same `-v` on every run.

Check it is the version you pulled:

```bash
curl -s http://localhost:8100/api/status        # "version":"0.2.79","environment":"docker"
docker inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' \
  ghcr.io/david2069/franklinwh-modbus-bridge:0.2.79   # the commit it was built from
```

**To change version:** take a backup first (**Settings → Data & Backup → Create Backup**). Then pull the new tag, `docker rm -f fwhbridge-app`, and run the same `docker run` with the new tag. Going back to an older version after a newer one has migrated the database is not supported: restore the backup into a fresh volume instead.

!!! warning "One client per aGate"
    The aGate serves one Modbus client at a time. Don't point a test container at an aGate
    that another bridge (the add-on, a Compose install) is already polling. Stop that one
    first, or leave `MODBUS_HOST` empty and use the [setup wizard's demo gateway](setup-wizard.md).

The Home Assistant add-on images (`ghcr.io/david2069/{arch}-franklinwh-modbus-bridge`) are built for the Supervisor. To run the bridge outside HA, use this standalone image.

### Podman

Tested with Podman 6 (`podman machine` on macOS, arm64) and `podman-compose` as the compose provider. It works with these differences:

- `podman compose` needs a provider: `docker-compose` or `podman-compose` on the `PATH`.
- Use the commands above with `podman` in place of `docker`, including for [admin recovery](../admin-recovery.md).
- An image built with Podman is OCI, which drops the image's `HEALTHCHECK`, so `ps` shows no health for the bridge.
- The wizard may propose Podman's own network (`10.89.0.0/24`) as your LAN (#183). Use **Enter address**, or set `LAN_SUBNET`.
- Run the image through the compose file, so the `/data` volume and settings are in place.

### Troubleshooting

| Symptom | Fix |
|---|---|
| `MQTT error: [Errno 111] Connection refused` in the log | `MQTT_HOST` in `.env` is `localhost`. Set it to `mosquitto` (bundled broker) or your broker, then `docker compose up -d`. |
| *TIMEZONE CHANGED* error in the log | `TZ` changed since first start. Confirm the new zone in the banner, or set `TZ` back. |
| Can't change the broker in Settings | Expected: set `MQTT_*` in `.env`. |
| *login requires HTTPS* | `ALLOW_INSECURE_AUTH` is off and you're on `http://`. Use HTTPS, or set it to `1` on a trusted LAN. |

---

## Python

**What:** the bridge as a Python package in a virtual environment, started with `bridge run`. No container. For a bridge that controls your battery every day, the [add-on](#home-assistant-add-on) or [Docker](#docker) is easier to keep running.

**Where:** PyPI, as [`franklinwh-modbus-bridge`](https://pypi.org/p/franklinwh-modbus-bridge), with the `franklinwh-modbus` library it needs. Or a clone of this repository, for development.

**How:** `pip install franklinwh-modbus-bridge` into a venv, then `bridge run`.

### Before you start

- **Python 3.11 or later.** On macOS, `python3` is often 3.9 from Apple; use Homebrew's `python3.12` (or similar).
- Port **8099** free on the machine.
- An MQTT broker if you want Home Assistant entities. The bridge runs without one.

### 1. Install

From PyPI:

```bash
mkdir franklinwh-bridge && cd franklinwh-bridge
python3.12 -m venv venv
source venv/bin/activate
pip install franklinwh-modbus-bridge
```

Or from a clone, to work on the bridge:

```bash
git clone https://github.com/david2069/franklinwh-modbus-bridge.git
cd franklinwh-modbus-bridge
python3.12 -m venv venv
source venv/bin/activate
pip install -e ".[dev]"
```

An older Python fails here with *"editable mode currently requires a setuptools-based build"* or *"requires a different Python"*, neither of which mentions the version you need. Don't install a different version of `franklinwh-modbus` by hand: the bridge needs the version it asks for.

### 2. Start it

Start it from the same folder each time, because the bridge keeps its data in `./data` under the folder you start it from.

```bash
export ALLOW_INSECURE_AUTH=1   # sign in over plain http://; see below
bridge run
```

It listens on port **8099** on every interface (`bridge run --port 8100 --host 127.0.0.1` to change that).

### 3. Sign in

Open `http://localhost:8099`.

- The first start creates the user **admin** with a generated password and prints it once:
  `Seeded admin user 'admin' with a GENERATED password: …`. To choose your own, set `ADMIN_PASSWORD` before the **first** start. It is ignored once a user exists.
- Without `ALLOW_INSECURE_AUTH=1` the sign-in page refuses plain HTTP: *"login requires HTTPS — set ALLOW_INSECURE_AUTH=1 for a LAN-only setup, or TRUSTED_PROXIES to your TLS proxy's address"*. It doesn't bypass the login. Behind TLS, leave it unset and set `SESSION_COOKIE_SECURE=1`.
- Lost the password? `bridge recovery reset-admin-password --allow-host`, run from the same folder. See [admin recovery](../admin-recovery.md).

Then the [setup wizard](setup-wizard.md) opens.

### Check it works

```bash
bridge status                              # environment dev, data dir, schema version
curl -s http://localhost:8099/api/status   # "status":"ok"
```

### Settings you set yourself

| What | How |
|---|---|
| aGate | The [setup wizard](setup-wizard.md), or `MODBUS_HOST` before starting. |
| MQTT broker | **Settings → Home Assistant → MQTT broker**. Until one is set the log repeats `MQTT error: [Errno 61] Connection refused` (it tries `localhost:1883`); that's harmless. |
| Timezone | The machine's own clock. The bridge records it on first start and asks you to confirm it. |
| Log level | `LOG_LEVEL=DEBUG`, or `logging: {level: DEBUG}` in a `config.yaml` in the start folder. The environment variable wins. |

### Updating

Stop the bridge (Ctrl+C), then, from PyPI:

```bash
pip install --upgrade franklinwh-modbus-bridge
```

or from a clone:

```bash
git pull
pip install -e ".[dev]"
```

Start it again from the same folder. Migrations run at start and are forward-only, so take a backup first (**Settings → Data & Backup → Create Backup**).

### Uninstalling

Remove the bridge's entities from Home Assistant first: see [Fixing, moving and removing entities](home-assistant-entities.md). Then stop the bridge and delete the folder. That deletes `./data` too: the database, backups and settings.

### Running it as a service

Not tested yet. If you run it under systemd or launchd, start it from the same folder (`WorkingDirectory=`) so it finds `./data`, and stop it with SIGTERM so it releases any active battery command cleanly.
