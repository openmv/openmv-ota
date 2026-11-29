# Recovery

*[← 13 · Logging & the watchdog](13-logging-and-watchdog.md) · [Index](00-introduction.md) · [15 · The client →](15-the-client.md)*

---

When `boot.py` rejects **every** slot — a torn install interrupted at the worst
moment, corruption that fails both signatures — there is no image left to run.
The device hands off to **firmware-resident recovery**: a frozen flow that
brings up the network, **checks in with your server** the way a running app
does, and installs the release it is offered, then reboots into its trial. It
lives in the firmware, where no update can erase it, and reserves no flash of
its own. The OpenMV Cam M4 has no network, so its firmware carries no recovery:
a camera that loses both images halts at boot, and you flash it again over USB.

The check-in reports the device's id plus the board, product, and account
stamped into its firmware, with no installed version, so any release in an
active rollout for that product is newer and is offered. Recovery signs the
check-in with the camera's identity key once its clock is set — from NTP before
the first one, or else from the first reply's `Date` (forward only, on a board that does
not verify the server's certificate) — and a signed check-in puts
the camera on the fleet view as recovering. An unsigned one still gets the update
offer, so a camera with no clock yet is not held back.
When the server has nothing for it, or refuses it, recovery logs that and asks
again on its backoff.

Because there is nothing below it to fall back to, its rules differ from the
update path's:

- **It never gives up.** It retries forever, backing off so a fleet facing a
  dead server settles into a slow poll instead of a stampede: 5 s, 15 s, 60 s,
  5 min, then every 15 min — capped, so a device that has been down all day
  still notices the fix within minutes of it landing.
- **It assumes nothing is mounted.** `/rom` is gone or unbootable — that is why
  it is running — so it uses only frozen modules and constants stamped into the
  firmware.
- **It trusts nothing it downloads.** The image goes through the same signature,
  identity, and anti-rollback checks as any other install — the root keys and
  the floor are exactly the ones an ordinary update faces.

## What the firmware carries

Recovery mostly rides what the firmware already carries: the trusted signing
keys (`boot.py` verifies with them every boot) and the frozen installer. Two
more things are stamped in so nothing recovery needs depends on the romfs —
which is exactly what is gone:

| Stamped for recovery | From |
| --- | --- |
| the server URL | `server_url` in `openmv-ota.toml`'s `[ota]` table |
| the TLS trust store | the project's `[ota].ca` when set; otherwise the full public CA bundle (`certs/ca.pem`) — the same frozen store the runtime trusts by default, so it is there whether or not any romfs is |

**`server_url` is set for you.** It is the line recovery cannot function
without — a firmware built without it logs a critical error and stops, because
no amount of retrying fixes a build mistake. `project new --ota` writes the
hosted cloud's URL, the same one the generated `main.py` checks in to;
self-hosting, change both:

```toml
[ota]
server_url = "https://ota.cloud.openmv.io"   # self-hosting? change this AND the URL in app/main.py
```

The trust store has a working default: on the OpenMV N6, AE3, and RT1062 the
firmware is large enough to carry the full public CA bundle, so a server
behind a public CA needs no configuration at all. On the smaller boards the
~186 KB bundle does not fit in firmware, so `[ota].ca` points at a PEM file
holding the root(s) your server chains to — a few KB. `project new --ota`
scaffolds one for you: `certs/root.pem`, the roots of the hosted OpenMV Cloud.
Self-hosting? Replace that file with your server's root (or pass `--ca` at
`new`). `build firmware` refuses those boards with `[ota].ca` unset, rather
than ship a recovery with no trust anchors. The OpenMV Cam M7 and H7 are
the exception: with `[ota].ca` unset their firmware carries no anchors and
recovery connects unverified; the image it installs is still signature-checked.
Setting `[ota].ca` is never wrong on any board: your device talks to one
server, so its root is all it needs.

## The network settings file

The one thing a build cannot know is the **end user's network** — credentials
differ per device and change after it ships, which is precisely the situation
that strands a board. So they live in a hand-editable file on the user disk,
`/flash/openmv-recovery.txt`:

```
# OpenMV recovery network settings -- used ONLY if the device cannot update any other way.
# Safe to delete. Edit, save, eject the drive, power-cycle.
interface    = wifi          # wifi | eth
wifi.ssid    = MyNetwork
wifi.psk     = secret        # rewritten in an obfuscated form on the next boot
ipv4         = dhcp          # dhcp | static
# ipv4.address = 192.168.1.50
# ipv4.netmask = 255.255.255.0
# ipv4.gateway = 192.168.1.1
```

**Being user-visible is the point.** A device stranded after its owner changed
their WiFi is recoverable by dropping a file onto a drive that is already
mounted over USB — no reflash, no JTAG, no RMA. The format is `key = value`
with comments rather than JSON because a person edits it in a bad situation,
and the documented defaults tell them what to type.

**The Getting started app writes this file for you.** An app that joins Wi-Fi
with `openmv_ota.wifi()`, as the generated `main.py` does, saves that network
here after its first check-in that reaches the server, so recovery can use it
with no setup. It writes only when the network or passphrase changed, so a
device does not rewrite its flash every boot, and a passphrase that never
reached the server is never saved over one that did. With a watchdog armed,
the network is kept in the board's backup memory instead, and the next boot
writes the file before the app starts: a write to `/flash` erases flash, and
nothing can feed the watchdog through an erase. A board with no backup store
(an OpenMV Cam RT1062 before v6) saves nothing while armed. Editing the file by
hand still works, for a device whose app is gone or never joined Wi-Fi; a
running app saves its own network over the file again whenever the two differ.

Recovery tries the configured interface first but not only: a board with an
Ethernet cable is always worth one DHCP attempt (it needs nothing from the
user), and a file that names `interface = eth` but also carries `wifi.ssid`
credentials gets a WiFi attempt after it — the stranded device is exactly the
one whose primary plan turned out wrong. A static address applies only to the
interface it was written for.

The WiFi passphrase is rewritten in an **obfuscated** form on the next boot —
obfuscation, not security: it is keyed on the device's own id, so anyone who
can read the file can undo it. It still beats a passphrase sitting in
plaintext inside an image anyone can pull.

## The honest limit

Recovery needs the network. A device with no bootable slot *and* no way online
— wrong credentials, no cable, no coverage — needs a physical reflash
(`flash factory`). That is the cost single-image boards
accept in exchange for a whole slot of app room; A/B devices only ever reach
recovery if both slots are damaged at once.

## See also

- [4 · OTA projects](04-ota-projects.md) — `[ota].ca`, and the boards that connect unverified without it.
- [9 · Flashing](09-flashing.md) — `flash factory`, the physical reflash.
- [10 · Erase & bootloader](10-erase-and-bootloader.md) — `flash erase` and `flash bootloader`, for a camera that has to be flashed again over USB.

---

*[← 13 · Logging & the watchdog](13-logging-and-watchdog.md) · [Index](00-introduction.md) · [15 · The client →](15-the-client.md)*
