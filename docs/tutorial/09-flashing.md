# Flashing

*[← 8 · Release artifacts](08-release-artifacts.md) · [Index](00-introduction.md) · [10 · Erase & bootloader →](10-erase-and-bootloader.md)*

---

`openmv-ota flash` pushes the artifacts `build` produced onto a connected board,
picking the right programming backend per board. Every verb covers every
supported board. Flash one board at a time — the device you have plugged in,
named with `-b`:

```
openmv-ota flash firmware ./my-product -b OPENMV4
openmv-ota flash romfs    ./my-product -b OPENMV4
openmv-ota flash factory  ./my-product -b OPENMV4
```

| command | flashes | from |
| --- | --- | --- |
| `flash firmware` | the firmware image | `<board>-firmware.bin`; on a board with a boot stub, the stub and firmware together (`<board>-firmware-with-stub.bin`) and, where the board has one, the firmware's second region (`<board>-firmware-text2.bin`) |
| `flash romfs` | the app romfs image | `<board>-romfs.img` |
| `flash factory` | firmware **+** the factory image (the manufacturing program) | the firmware files, `<board>-factory-romfs.img` |
| `flash register` | nothing: registers the keys of a camera already flashed | — |
| `flash erase` | the onboard filesystem | — (no artifact) |
| `flash read` | nothing: reads a partition back as stored (OPENMV_RT1060) | — |
| `flash bootloader` | the bootloader | `<board>-bootloader.bin` |
| `flash list` | *(query)* connected boards + the state each is in | — |

The firmware files are flashed only as this machine's `build firmware` (or `build stub`) wrote
them, from the firmware commit the lock pins: one it has no record of, or one changed since, is
refused by name before anything is written, and the tool writes a private copy of the bytes
that were checked. The romfs images are signed and need no record.

A multi-partition write (`flash factory`) resets the board only after the final
write, so it stays in the bootloader between steps — and every flash resolves
its tool and its artifacts first, before it touches the board, so a missing
file or a missing `dfu-util` fails fast instead of leaving the board in its
bootloader or half-programmed.

## Getting into the bootloader

You don't have to put the camera in its bootloader first — `flash` does it. It
finds a board running its firmware, resets it into the bootloader (OpenMV
boards over the IDE protocol, as OpenMV IDE does, and then via
`machine.bootloader()` on their REPL; Arduino boards via a 1200-baud touch), and
flashes it once its bootloader is listed on USB. A locked camera (a closed chip,
or a project with `[ota].lockdown = true`) has no REPL, and takes the protocol's
request. If several of the same board
are connected, pass `--serial <SN>` to pick which one to reset; if the board is
already in its bootloader, it's flashed as-is — pass `--in-bootloader` to skip
the detect/reset step entirely.

The first write waits (up to 60 s) for the bootloader to be *listed* and then
settles briefly before it starts, rather than handing the wait to
`dfu-util -w`, which can open the device before it has finished enumerating.

An Arduino app that arms a short watchdog can reboot before the 1200-baud touch
takes effect. `flash` watches the port and touches again the moment the app
re-enumerates, before it can re-arm; it keeps that up for 90 s and then says
so: double-tap the board's reset button to enter the bootloader and rerun with
`--in-bootloader`. A write that fails because the bootloader has wedged is
retried once from a fresh entry.

## What each board uses

Each board's `flash` block in `boards.json` is the source of truth; `--dry-run`
prints the exact commands for yours.

| Board | backend | vid:pid | firmware | romfs | notes |
| --- | --- | --- | --- | --- | --- |
| OPENMV2 | dfu (alt) | 37c5:9202 | alt 2 | alt 3 | |
| OPENMV3 | dfu (alt) | 37c5:9203 | alt 2 | alt 3 | |
| OPENMV4 | dfu (alt) | 37c5:9204 | alt 2 | alt 3 | |
| OPENMV4P | dfu (alt) | 37c5:924a | alt 2 | alt 4 | |
| OPENMVPT | dfu (alt) | 37c5:9205 | alt 2 | alt 4 | |
| OPENMV_N6 | dfu (alt) | 37c5:9206 | alt 1 | alt 3 | |
| OPENMV_AE3 | dfu (alt) | 37c5:96e3 | alt 1 (HP) | alt 6 | + HE fw alt 2, coprocessor romfs alt 3 — cores never flash separately: `firmware` writes both, `factory` all four |
| ARDUINO_PORTENTA_H7 | dfu (addr) | 2341:035b | 0x08040000 | 0x90B00000 | + CYW4343 wifi/bt blobs (collected by `build firmware`); 1200-baud touch-to-reset |
| ARDUINO_GIGA | dfu (addr) | 2341:0366 | 0x08040000 | 0x90B00000 | + CYW4343 wifi/bt blobs (collected by `build firmware`); 1200-baud touch-to-reset |
| ARDUINO_NICLA_VISION | dfu (addr) | 2341:035f | 0x08040000 | 0x90B00000 | + CYW4343 wifi/bt blobs (collected by `build firmware`); 1200-baud touch-to-reset |
| OPENMV_RT1060 | imx | blhost | 0x60040000 | 0x60800000 | through the resident secure bootloader (`machine.bootloader()`); `factory --provision` is the blank-board ROM path (sdphost + SBL jumper) |

On an alt-addressed board, each partition is one `dfu-util` call:

```
$ openmv-ota flash factory ./my-product -b OPENMV4 --dry-run
would run: dfu-util -d ,37c5:9204 -a 2 -D build/OPENMV4-firmware.bin
would run: dfu-util -w -d ,37c5:9204 -a 3 --reset -D build/OPENMV4-factory-romfs.img
would run: send 'OMVKEYS ...' to the camera's console at boot
would run: register its keys, signed by the desk key
```

An Arduino board flashes by address, wifi/bt blobs first:

```
$ openmv-ota flash factory ./my-product -b ARDUINO_PORTENTA_H7 --dry-run
would run: dfu-util -d ,2341:035b -a 1 -s 0x90F00000 -D build/cyw4343_7_45_98_102.bin
would run: dfu-util -w -d ,2341:035b -a 1 -s 0x90FC0000 -D build/cyw4343_btfw.bin
would run: dfu-util -w -d ,2341:035b -a 0 -s 0x08020000 -D build/ARDUINO_PORTENTA_H7-firmware-text2.bin
would run: dfu-util -w -d ,2341:035b -a 0 -s 0x08040000 -D build/ARDUINO_PORTENTA_H7-firmware-with-stub.bin
would run: dfu-util -w -d ,2341:035b -a 1 -s 0x90B00000:leave -D build/ARDUINO_PORTENTA_H7-factory-romfs.img
would run: send 'OMVKEYS ...' to the camera's console at boot
would run: register its keys, signed by the desk key
```

The RT1060 goes through the resident secure bootloader every shipped camera
has, entered with `machine.bootloader()` like the other boards:

```
$ openmv-ota flash factory ./my-product -b OPENMV_RT1060 --dry-run
would run: blhost -u 0x15A2,0x0073 -t 120000 -- flash-erase-region 0x60040000 ...
would run: blhost -u 0x15A2,0x0073 -- write-memory 0x60040000 build/OPENMV_RT1060-firmware-with-stub.bin
would run: blhost -u 0x15A2,0x0073 -t 120000 -- flash-erase-region 0x60800000 ...
would run: blhost -u 0x15A2,0x0073 -- write-memory 0x60800000 build/OPENMV_RT1060-factory-romfs.img
would run: blhost -u 0x15A2,0x0073 -- reset
would run: send 'OMVKEYS ...' to the camera's console at boot
would run: register its keys, signed by the desk key
```

`flash factory` ends, on the boards that have keys, by provisioning them. The
camera makes its keys if it has none while booting its new factory image,
before the app runs, and for a moment answers a request on its console with
both public keys and its id, signed together with a fresh challenge. The tool
verifies that signature and prints both keys; a camera whose keys fail the
check fails the flash.

A camera whose chip is closed boots no release older than one it has already
run (its *lock floor*). Flashed one, it boots nothing and stays off USB, and
`flash factory` fails once it has waited out the first boot, naming that cause.

## Registering cameras

A camera's keys mean something to the update server only once they are
**registered**: tied, by a signature the server can check, to the account that
owns the camera. Registering is how a camera is claimed. A registered camera signs
its check-ins, can open releases encrypted for it alone, and is a device of your
account and no other; an Arduino board is served update offers and nothing more
until it is registered.

`flash factory` registers the camera right after it checks its keys. The record
is signed with a **desk key** — the key of wherever cameras are first flashed,
kept with the project — and uploaded with your login. The server takes a desk key
only through its chain of trust: the project's issuer certified it, and a root the
account is pinned to certified the issuer. So set three things up once: your login,
the account's roots, and the desk:

```
openmv-ota client login
openmv-ota project keys roots push ./my-product
openmv-ota project keys desk create bench-1 ./my-product
openmv-ota project keys desk push ./my-product
```

Then every `flash factory` ends with the camera's keys and its registration (the
keys are 130 hex digits each, cut short here):

```
$ openmv-ota flash factory ./my-product -b OPENMV4
Flashed OPENMV4-firmware.bin -> alt 2 (OPENMV4)
Flashed OPENMV4-factory-romfs.img -> alt 3 (OPENMV4)
keys present: identity 0409db07199d217f..., exchange 04e50a0adc6c8289... (OPENMV4)
registered OPENMV4:343630333436510C80010010 (key dce6b17942bcce38) (OPENMV4)
```

The `key` is the start of the identity key's fingerprint, the one the audit log
records. A camera registered before with other keys — reflashed with
`flash bootloader`, which erases them — says `replacing its old keys`.

`flash register` registers a camera that is already flashed, without flashing it:
one flashed with `--no-register`, or before its desk was set up. It runs the same
exchange and prints the same two lines. The camera answers only while it boots its
factory image, so one that has installed an update is flashed again with
`flash factory` instead.

```
openmv-ota flash register ./my-product -b OPENMV4
```

## Options

| Flag | Effect |
| --- | --- |
| `-o, --output DIR` | Where the artifacts are (default `<project>/build`). |
| `--dry-run` | Print the exact commands without running them. |
| `--no-reset` | Don't reboot the board after flashing (stay in the bootloader). |
| `--in-bootloader` | The board is already in its bootloader; skip the detect/reset step. On the RT1060 it waits up to 60 s for the resident secure bootloader. |
| `--serial SN` | USB serial number of the camera to flash (when several are attached). |
| `--mpremote PATH` | How to run mpremote (default `python -m mpremote`). |
| `--dfu-util PATH` | Use a specific `dfu-util` (default: the SDK's, else `PATH`). |
| `--sdk-home DIR` | Find the SDK's flashing tools (`dfu-util`, `blhost`) here (default: the project's SDK — `[sdk].home` in `openmv-ota.local.toml`, else `~/openmv-sdk-<SDK_VERSION>`, as a build finds it). |
| `--provision` | `factory` only, i.MX only: provision a blank board over the ROM serial download (SBL jumper). |
| `--no-register` | `factory` only: don't register the camera's keys (a bench with no server). |
| `--desk LABEL` | `factory`, `register`: the desk key to sign the registration with (default: the newest usable one). |
| `--server URL` | `factory`, `register`: the server to register with (default: the project's). When the project names a server other than the one your saved login is for, the saved token is not sent there: pass `--server` or `--token` to say which is meant. |
| `--token TOKEN` | `factory`, `register`: a token with the `register` scope (default: your login). |
| `--key-passphrase-file F` | `factory`, `register`: the project passphrase, which unlocks the desk key. |

## Listing connected boards

`flash list` enumerates every connected board it can identify and the state
each is in — which board is which, what to pass `--serial`, did it actually
enter the bootloader:

```
$ openmv-ota flash list
OPENMV4              running    /dev/ttyACM0       208237AD3548
OPENMV_AE3           recovery   /dev/ttyUSB0        -
OpenMV STM32         recovery   system DFU         3648335A3138
OPENMV_RT1060        recovery   system flashloader  -
```

State is **`running`** (firmware up), **`bootloader`** (the normal DFU the
flash verbs use), or **`recovery`** (the by-hand ROM/maintenance modes you
enter to flash a *bootloader*). A
board that looks identical to others in a shared ROM mode is reported under a
generic label, and each scanner degrades on its own when its tool is missing.
`--json` prints the same as a machine-readable array. It uses the same SDK
tools as the flash verbs: the project's SDK when run inside one, otherwise the
newest installed `~/openmv-sdk-*`.

## Typical use

```
# Manufacturing — provision a fresh board (firmware + the factory image), registered:
openmv-ota build firmware       -b OPENMV4
openmv-ota build factory-romfs  -b OPENMV4
openmv-ota flash factory        -b OPENMV4
openmv-ota client release publish . -b OPENMV4 -o build/factory   # once: the fleet's first delta base

# Iterate on the app image on a dev board:
openmv-ota build romfs  -b OPENMV4
openmv-ota flash romfs  -b OPENMV4

# See exactly what would run before committing to a flash:
openmv-ota flash factory -b OPENMV4 --dry-run
```

## See also

- [Device keys](../reference/device-keys.md) — which boards keep keys where, the
  registration record, desk keys, and what claiming is bounded by.

---

*[← 8 · Release artifacts](08-release-artifacts.md) · [Index](00-introduction.md) · [10 · Erase & bootloader →](10-erase-and-bootloader.md)*
