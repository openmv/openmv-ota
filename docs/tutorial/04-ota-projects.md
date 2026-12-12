# OTA projects

*[← 3 · The lock](03-the-lock.md) · [Index](00-introduction.md) · [5 · Signing keys →](05-signing-keys.md)*

---

By default a project builds a single image that fills the whole ROMFS partition.
Pass `--ota` at `project new` to declare an **over-the-air** project instead — one whose
images a camera can download, verify, and fall back from.

## What `--ota` changes

- **Partition split.** Each partition is split into the two **slots** from the
  introduction — A and B — so each image gets half the partition, less the slot's
  two 4 KiB control sectors (the trial status — which also carries the
  anti-rollback floor in its tail — and the signed trailer: 8 KiB).
  `build romfs` enforces that halved budget for an OTA project and the full
  partition otherwise; `show` reports which mode a project is in. The mode is
  recorded as `[ota] enabled` in `openmv-ota.toml` and mirrored into the lock;
  changing it re-resolves the project, so set it at `new` time.

  Not every board can host two slots. A board whose ROMFS lives in a single large
  internal-flash sector — OpenMV2/3/4, where the erase block *is* the whole
  partition — builds in **single-image mode** instead: one slot spanning the
  partition, no on-flash fallback (a failed update there is re-downloaded by
  firmware-resident recovery).
  Two-slot boards keep their ROMFS in external NOR/OSPI flash (4 KiB erase
  blocks) or MRAM.

- **A trust store the firmware can carry.** Recovery needs TLS anchors in the
  firmware itself. On the OpenMV N6, AE3, and RT1062 the firmware is large
  enough to hold the full public bundle, so nothing needs configuring. The
  OpenMV Cam M4, M7, and H7 need none either. On every other board
  the bundle does not fit. There, without `--ca`, `new --ota` scaffolds
  `certs/root.pem` with the roots of the hosted OpenMV Cloud (a few KB) and sets
  `[ota].ca = "certs/root.pem"`, so the hosted cloud works out of the box.
  Self-hosting? Replace `certs/root.pem` with your server's root, or pass
  `--ca` with it at `new`.

  The OpenMV Cam H7 is discontinued. Without `--ca` it connects to
  the server **without verifying its certificate**, and logs
  `tls: server not verified (this camera has no trust anchors)` the first time
  it does. Anyone on the network path can then read or alter that camera's
  traffic: its check-ins, logs, telemetry, and Live video, and the per-device
  grants the server issues it for those. They still cannot put code on it: every
  update is signed and checked on the camera against keys baked into its
  firmware, anti-rollback still applies, and the image stays encrypted. Pass
  `--ca` (or set `[ota].ca`) and it verifies like every other board.
  The OpenMV Cam M4 (also discontinued) does not reach the server at all: to fit
  its RAM, its runtime leaves out the network stack, so it updates over USB.

- **Keys provisioned.** `new --ota` generates the product's whole signing key
  set up front and writes it under `keys/`.

- **The product id is enforced.** Every build stamps the scaffolded `product_id`
  into the image; an OTA
  device bakes its own copy in and rejects any image whose id doesn't match — the
  **cross-flash guard**. Keep the id once devices ship (a later change would
  reject updates on fielded devices); `build romfs` refuses an id of `0` (guard
  off) unless the project sets `platform`, and warns if two boards collide on one
  id.

(The starter `app/` — including the `app_version` the build stamps into the image
— is scaffolded for every project, not just OTA.)

### The version and the rollback floor

The build reads `app_version` from `app/settings.json` and stamps it into the
image, making that file the one place a version is defined:

```json
{
  "app_version": "1.0.0",
  "vendor": "Acme Robotics"
}
```

Anti-rollback needs no configuration. Every device keeps a **rollback floor** —
the highest version it has ever *kept* — and refuses anything older than it: the
installer rejects an offered update below the floor before erasing anything, and
at boot an *unproven* image below the floor is rejected too. The floor starts at
the factory image's version and rises by itself each time your app calls
`confirm()`, so a replayed old release — even a validly signed one — cannot come
back. (A camera built with `product_id = 0`, which a platform's stock hardware is,
orders images by a different number for the same purpose.)

How the floor survives is the one place the two modes differ:

- **A/B.** Either slot can be erased by the next install, so the floor is
  recorded in *both* slots and the device takes the highest; the installer
  copies the current floor into every slot it writes. Your own fallback is never
  locked out: a slot this device already ran and kept stays bootable after the
  floor rises past it — the floor gates what may be *installed* and what may run
  *unproven*, not the proven release behind you.
- **Single-image.** Same records, one slot: the installer carries the floor into
  the slot it rewrites, which is what lets the floor survive the erase of the
  only slot that held it.

### OTA options at `new`

| Flag | Effect |
|---|---|
| `--ota` | Declare the project over-the-air: split each partition into slots and provision the signing keys. |
| `--watchdog` | Arm the camera's hardware watchdog, so a camera that stalls resets instead of hanging until someone power-cycles it: `device/openmv_wdt.py` is scaffolded with `ENABLED = True` (built into the firmware), and `app/main.py` arms it once the camera is set up and feeds it every 20 ms. Goes with `--ota`. |
| `--ca PEM` | TLS roots the device trusts for OTA downloads, copied into the project and frozen into the firmware. Unset fetches the public Mozilla bundle when every board's firmware can carry it (N6, AE3, RT1062); otherwise it scaffolds the hosted OpenMV Cloud's roots as `certs/root.pem`. The H7 needs neither, and connects unverified without it; the M4 and M7 have no network updates. |

## Files an OTA project adds

On top of the files a plain project writes (settings, `.gitignore`, `README.md`,
and the starter `app/`), `new --ota` creates the keys and extends the config:

```
my-product/
├── openmv-ota.toml          # gains an [ota] section
├── app/lib/openmv_ota/      # the device OTA runtime library (status/confirm/sync/install)
│   └── data/
│       └── installer.py     # the installer, shipped as source (exec'd into RAM)
├── certs/
│   └── ca.pem               # TLS trust store, frozen into the firmware by `build
│                            # firmware` (fetched fresh at `new`; `--ca` copies here;
│                            # root.pem = the hosted cloud's roots on smaller boards)
├── compliance/              # EU CRA/RED fill-in templates (conformity checklist,
│                            # EU DoC, disclosure policy, security.txt) — see
│                            # docs/compliance/cra-red-alignment.md
├── device/
│   ├── openmv_log.py               # the OTA debug logger
│   └── openmv_wdt.py               # the watchdog helper
└── keys/
    ├── root_keys.json       # committed: the two roots baked into firmware
    ├── trusted_keys.json    # committed: the signing keys, each with its certificate
    ├── issuer.json          # committed: the issuer (certified by root 0; it certifies desk keys)
    ├── desk_keys.json       # committed, once a desk exists: the desk keys + their certificates
    └── private/             # GITIGNORED: the private keys (PKCS#8 PEM)
        ├── root-0.pem, root-1.pem      # the roots -- keep these OFFLINE
        ├── factory-0001.pem … factory-0008.pem
        ├── ota-0100.pem     … ota-011f.pem
        └── issuer-<id>.pem, desk-<id>.pem
```

The generated `.gitignore` already excludes `keys/private/` (and `keys/*.pem`,
`keys/*.key`). **Commit `keys/root_keys.json` and `keys/trusted_keys.json`; never commit
`keys/private/`** —
only the signing machine holds the private keys, and there is no recovery if they
leak (an attacker could sign images your devices would trust) or are lost (you can
rotate to another key in the pool only while you hold its private half).
Back the private keys up out-of-band.

The `[ota]` section records the mode, the current signing key, and the server
recovery reaches (`server_url`, the hosted cloud's by default — the same URL the
generated `main.py` checks in to, so a self-hoster changes both):

```toml
[ota]
enabled = true            # each partition holds two updatable slots (A/B)
signing_key_id = 256      # current OTA signing key (in keys/trusted_keys.json)
server_url = "https://ota.cloud.openmv.io"
max_attempts = 3          # boots a trial gets to confirm (optional; frozen into the firmware)
# lockdown = true         # force the device lockdown (no REPL, no script injection over USB)
#                         # on an open bench camera; a closed chip locks down on its own
# platform = true         # only for a fleet whose cameras are built with product_id 0 and
#                         # move between products: every build then takes the account's
#                         # next publish counter from the server (no offline build) -- see
#                         # Integrating as a platform
```

## The device runtime library (`openmv_ota`)

`new --ota` also scaffolds `app/lib/openmv_ota/` — the device-side OTA helpers your app
imports on the camera (`build romfs` compiles + packs them to `/rom/lib`). The short
version: call **`confirm()`** once your app is healthy (so a new update is kept rather
than rolled back on the next boot), **`sync()`** early (to apply any resources
bundled in the image), and **`status()`** to inspect the trial state:

```python
import openmv_ota
openmv_ota.sync()        # apply any resources bundled in this image
# ... once your app has validated itself healthy:
openmv_ota.confirm()     # keep the update (no-op if it isn't a trial)
```

It also exposes **`install(url)`** — fetch a new image over HTTPS, or from a file
path, and install it.
The installer ships as source in `data/installer.py` (so the device can `exec` it into
RAM while it overwrites the slot it runs from), and `certs/ca.pem` is the TLS trust
store: **`new --ota` downloads a fresh Mozilla root bundle into it** (this step needs
network, like the SDK download) and `build firmware` freezes it, so the device reads
its anchors straight out of flash. You can replace it with your provider's roots.
It is a snapshot from the day `new --ota` ran: when a root is withdrawn (as eMudhra's
was in October 2026), download the current bundle over it and rebuild the firmware:

```sh
curl -o certs/ca.pem https://curl.se/ca/cacert.pem
openmv-ota build firmware .
```

What `install()` downloads is produced by `build ota-romfs`.

`new --ota` also scaffolds two **opt-in** helpers under `device/`, each frozen into
the firmware by `build firmware` (as `openmv_log` / `openmv_wdt`) and off by
default. **`openmv_log.py`** is a debug logger built on the standard `logging`
module, shared by `boot.py`, the installer, and this lib, and exposed to your app
as `openmv_ota.log`; edit it to enable + pick your board's UART, then rebuild
firmware. **`openmv_wdt.py`** is a watchdog helper — `openmv_wdt.feed()` from your
main loop, `with openmv_wdt.relax():` around long blocking ops (a timer ISR feeds
through them) — and `install()` uses it automatically. `new --watchdog` scaffolds it
switched on, with an app that arms and feeds it.

### Bringing the libraries up to date

These libraries are the project's own files from the moment `new --ota` copies them in, so
a newer openmv-ota does not change them. After an upgrade, see which of them differ from
the version you have and replace those:

```sh
openmv-ota project lib status
openmv-ota project lib update
```

`update` replaces each file that differs from this version's and adds any it lacks. It
keeps the settings you changed in `device/openmv_log.py` and `device/openmv_wdt.py` (a
top-level `NAME = value` line, such as `ENABLED` or `UART`) and names each one. Each
file it replaces is copied first to `build/lib-backup/<time>/`, so edits of your own
can be put back. A file the project has and this version does not ship is left alone. The
`app/lib` files reach your cameras with your next release. `device/` is frozen into the
firmware, so `build firmware` and release it to send those.

`build firmware` freezes this version's `boot.py` and installer next to your `device/`
modules, and refuses a `device/` module that lacks something they call, naming each one:
that firmware would stop on an `AttributeError` at boot. `project lib update` is the fix.

## What a release reaches on each board

A release updates the app on every board. On a board with a **boot stub** it carries the
firmware too, and the stub installs it before the app runs;
on a board without one the firmware is flashed over USB and a release carries the app
alone. Whether a failed update has a fallback depends on the ROMFS partition: two slots
fit on every board but the three discontinued classics, whose single slot re-downloads
(or needs USB) instead. It is read off the board
table, written as a comment above `boards` in the scaffolded `openmv-ota.toml`, said at
`build` and `publish`, and shown per camera and per release on the cloud (`openmv-ota
romfs boards <board>` prints the same line).

| Board | What a release reaches |
|-------|------------------------|
| OPENMV_N6 | app + firmware, A/B slots of 12.0 MiB |
| OPENMV_AE3 | app + firmware, A/B slots of 12.0 MiB |
| OPENMV_RT1060 | app + firmware, A/B slots of 4.0 MiB |
| OPENMV4P | app + firmware, A/B slots of 4.0 MiB |
| OPENMVPT | app + firmware, A/B slots of 4.0 MiB |
| ARDUINO_PORTENTA_H7 | app + firmware, A/B slots of 2.0 MiB |
| ARDUINO_GIGA | app + firmware, A/B slots of 2.0 MiB |
| ARDUINO_NICLA_VISION | app + firmware, A/B slots of 2.0 MiB |
| OPENMV4 | app only, one 120 KiB slot (no fallback); firmware over USB |
| OPENMV3 | app only, one 248 KiB slot (no fallback); firmware over USB |
| OPENMV2 | app only, one 120 KiB slot (no fallback); firmware over USB; no network, so the app updates over USB too |

The M4, M7 and H7 also connect to the server without verifying its certificate unless
`[ota].ca` is set (see above), and the M4's runtime has no network at all.

## What each board does on the hosted cloud

Each board has a **cloud level**: how much of the hosted OpenMV Cloud it runs. Smaller
boards run less, so the app keeps its RAM. `build firmware` stamps the level into the
firmware, and the cloud SDK (`openmv_cloud`) on the camera never starts a feature its
level leaves out. Your app code stays the same on every board, and the website hides
the views a board will never fill.

| Level | OTA updates | Console logs and telemetry | Live video |
|-------|-------------|----------------------------|------------|
| `full` | yes | yes | yes, capped at the board's Live frame size |
| `no-live` | yes | yes (history only, no live console tail) | no |
| `ota-only` | yes | no | no |

| Board | Level | Live frame size |
|-------|-------|-----------------|
| OPENMV_N6 | `full` | QVGA |
| OPENMV_AE3 | `full` | QVGA |
| OPENMV_RT1060 | `full` | QVGA |
| OPENMV4P | `full` | QVGA |
| OPENMV4 | `full` | QVGA |
| ARDUINO_PORTENTA_H7 | `full` | QVGA |
| ARDUINO_GIGA | `full` | QVGA |
| ARDUINO_NICLA_VISION | `full` | QVGA |

The other boards have no level and are not offered on the hosted cloud. The OpenMV Cam
M4 (OPENMV2) updates over USB only (see above). The OpenMV Cam M7 (OPENMV3) does too: with
its 50 KB heap a TLS session cannot be opened once an app is running, even with Live and
the datalake left out.

On a lower level the SDK calls stay safe:

- **`no-live`.** `csi.CSI()` is the plain camera: `await snapshot()` works, but nothing is
  streamed and no relay connection is opened. `logs.enable()` sends lines to the
  datalake only.
- **`ota-only`.** `logs.enable()` and `datalog.enable()` do nothing and allocate
  nothing. `datalog.post()` drops the record and returns `False`. Logging still
  goes wherever `openmv_log` sends it on the camera.
- **Live frame size.** When the app captures frames larger than the board's Live
  frame size, Live scales each frame down as it encodes the JPEG. The app still
  gets full-size frames from `snapshot()`.

`openmv_ota.cloud_level()` returns the level on the camera, and every check-in reports
it as `cloud_level`.

## Multi-core boards (a coprocessor partition)

On a multi-core board only the
**main** partition is OTA. It is built from `app/`, OTA-wrapped like any other;
the coprocessor partition stays a *plain* romfs — the helper core has no mbedtls
and can't verify signatures, so it is never updated on its own.

**Writing the helper partition at runtime.** For an OTA project, `build romfs` also
**nests** the coprocessor image inside the main one, at
`/rom/lib/openmv_ota/data/coprocessor.romfs`, with a `resources.json` manifest. So an
OTA update to the main carries the matching helper image, and your app calls
[`openmv_ota.sync()`](#the-device-runtime-library-openmv_ota) early in `main.py` to
write it into the helper partition (only when it differs). Because the nested image
travels *with* the main, `sync()` always writes the helper image that matches the main
that's actually running — so it stays consistent even across a rollback to the previous
image. (The standalone `-coprocessor-romfs.img` is for flashing the helper partition
directly at the factory; the nested copy is byte-identical.)

## See also

- [Integrating as a platform](25-platform-integration.md) — cameras that move between products, and the publish counter that orders their images.
- [Building](06-building.md) — what a release carries on a board with a boot stub.
- [2 · Projects](02-projects.md) — where the scaffolded `product_id` comes from, the starter `app/` folder, and multi-core boards.

---

*[← 3 · The lock](03-the-lock.md) · [Index](00-introduction.md) · [5 · Signing keys →](05-signing-keys.md)*
