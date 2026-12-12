# Factory & firmware

*[← 6 · Building](06-building.md) · [Index](00-introduction.md) · [8 · Release artifacts →](08-release-artifacts.md)*

---

Two artifacts a device needs before it has ever taken an update: the full ROMFS
partition image written at manufacture, and the firmware that boots it.

## build factory-romfs

`build factory-romfs` produces the **whole partition image flashed at the
factory**, composed from the signed bundle (body + trailer) that an OTA
project's `build romfs` packs — run internally,
so this is still one command from app source. It requires an OTA project: a
plain project has nothing to compose — its image is budgeted against the whole
partition and is flashed as-is at manufacture.

```bash
openmv-ota build factory-romfs ./my-product
# -> build/<board>-factory-romfs.img          (sized to the exact partition)
# -> build/factory/<board>-ota.img.gz         (the same bytes in release form,
#    build/factory/<board>-manifest.bin        publishable as the fleet's first delta base)
```

The `build/factory/` pair is a step one is expected to complete: **publish it to the
update server once, right after manufacture** —

```bash
openmv-ota client release publish ./my-product -b OPENMV_N6 -o build/factory
```

— because it is the fleet's **first delta base**. Every device leaves the factory
running exactly these bytes, and the server can only build-plan deltas against images
it stores; skip this and the fleet's first update silently downloads in full instead
of as a small patch.

It composes the same compiled body into both slots:

| Slot | Status sector | Role |
|---|---|---|
| **A** | `confirmed`, install counter **2** | boots first (higher counter) |
| **B** | `confirmed`, install counter **1** | the fallback, and the target of the first update |

Both slots hold the **same signed image** in the **same shape** — neither is a
protected factory copy. Only the install counter tells them apart, so which one
boots is decided by exactly the rule that decides it after every later update, and
a device has a real fallback from its very first boot. The slots are equal-sized
(an OTA image must be installable into either), each ending in the
two control sectors with `0xFF` padding
before them; a partition whose half doesn't divide evenly leaves the sub-block
remainder unused. On a board too small for two slots, the same command writes one
slot spanning the partition (single-image mode) — everything above holds, minus
the fallback.

### Signed with a factory key

A factory image is signed with a **factory** key, not an OTA key — the signer
defaults to `0x0001`; pass `--factory-key 0x0002` to select another. The key must
be a `factory`-role entry in `keys/trusted_keys.json` with its private key
present; an `ota`-role key is refused.

**A factory key is *yours*, not the factory's.** You sign, and you ship the
manufacturer the finished `<board>-factory-romfs.img` — a flat binary they write
to flash. They never receive a private key, the project, or this tool; a contract
manufacturer is a flashing station, not a build host. If a third party genuinely
must sign on their own hardware, sign through a service or HSM where the key
never leaves your control.

The per-site key id is therefore for **attribution, not key isolation**: distinct
ids tell you which production run cut an image and let you `revoke` one run
without touching the others. It is *not* an anti-overproduction control — a
manufacturer holding a signed image can flash any number of boards; metering
units is per-device registration's job, separate from signing. Factory keys are
assigned and revocable but never rotated: you retire a compromised run's id, you
don't roll a live one.

`build factory-romfs` takes the flags of `build romfs`, and:

| Flag | Effect |
|---|---|
| `--factory-key ID` | The factory key to sign with (default `0x0001`). |
| `--no-account` | Silence the warning about provisioning devices with no `[product].account_id` (a self-host build). |

## build firmware

`build firmware` runs the firmware repo's own `make` in the pegged checkout, so
the result is byte-for-byte what the firmware build produces:

```bash
openmv-ota build firmware ./my-product
```

For each board it runs `make TARGET=<board>` and collects the results into
`<project>/build/`: an stm32 board's `firmware.bin` as `<board>-firmware.bin`, an
Alif board's per-core images as `<board>-firmware-M55_HP.bin` / `-M55_HE.bin`, and
— when the port builds one — `bootloader.bin` as `<board>-bootloader.bin` (plus,
on the AE3, the padded `firmware_pad.toc`, and with the project's Alif keys a `.sign` file
beside each image) for `flash bootloader`. Firmware is built per board, not per partition.

Each binary it writes is recorded in this machine's state directory
(`$XDG_STATE_HOME/openmv-ota/firmware`, or `~/.local/state/openmv-ota/firmware`) once the whole
board has built: its path, sha256 and size, the firmware commit the lock pins, the project, and
the digest of what the build fed the firmware. `build romfs`, `build ota-romfs`,
`build factory-romfs`, `flash firmware` and `flash factory` use a firmware binary only when it
matches its record and was built for this project, together with binaries from the same build,
so a project copied from elsewhere is built and flashed with firmware built here, never with
whatever its `build/` held.

The project's OTA flag steers the build automatically:

- **Non-OTA project:** just builds the firmware.
- **OTA project:** additionally freezes the OTA **`boot.py`** into the image —
  without touching the firmware tree. A generated *wrapper manifest* `include`s
  the board's own manifest, adds the boot script, and is passed as
  `make FROZEN_MANIFEST=<wrapper>`. The frozen `boot.py` runs after the board's
  stock `_boot.py` and does the slot selection, signature verification, and
  trial-boot machinery; its generated `_ota_config.py` (root keys, slot
  geometry, board/product ids) is frozen alongside it.

  It also bakes in this board's **payload keys** — the secret half of
  release encryption, which is why an OTA
  firmware build asks for the project passphrase (`--key-passphrase-file`, the
  `OPENMV_OTA_KEY_PASSPHRASE` env var, or a prompt). They go into the firmware and
  never into the romfs: the romfs is the thing being downloaded, so a key inside it
  would be a key anyone who can reach the artifact already has. On a multi-core board
  only the main core carries any of this — the helper core runs no OTA.

  On a board with a **boot stub** (the N6, the AE3, the RT1062, the H7 Plus, the Pure Thermal and the Arduino boards) the
  firmware runs from just past the stub, so it is linked there, from a temporary copy of the
  board directory with the flash origin moved (`make OMV_BOARD_CONFIG_DIR=<copy>`). openmv's
  linker-script generator, `tools/gen_linker.py`, reads `boards/<board>/board_config.h` instead
  of that copy on a checkout without its fix, so on such a checkout the build runs a corrected
  copy of the generator from the same temporary directory; the firmware tree is not touched.
  After the link the build checks the firmware starts where the stub runs it, and stops if not:
  flashed, it would never start.

  An OTA firmware build also **carries the upstream fixes** an OTA camera needs that openmv's
  MicroPython fork has not taken yet: the Nicla Vision's QSPI flash at 66 MHz (at 100 MHz it
  wedges under the sustained erase and program an install does), the SDIO wait that keeps the
  Arduino boards' Wi-Fi firmware load from failing while their QSPI leaves memory-mapped mode,
  and the RT1062's `machine.reset_cause()`. Each is a patch applied to the checkout for the build
  and reversed after it; one the checkout already has is skipped, so each goes quiet as openmv
  takes it, and a build that was killed half way is cleaned up by the next one before it checks
  the tree is clean. The
  build also produces `<board>-stub.bin`, the stub's whole flash sector: its code, then
  a signed footer that names the code's hash, the stub version and the product id under
  the project's factory key — the key that signs the factory image the stub is flashed
  with. The bootloader `build firmware` makes checks it before it jumps on the N6, the AE3 and
  the RT1062, on a chip with a secure boot key ([the
  design](../design/firmware-updates.md#the-bootloader-checks-the-stub)).
  The same passphrase opens that key, and a `--dev` project's throwaway key is refused
  without `--allow-dev-key`, as for every signing build. `openmv-ota build inspect
  build/<board>-stub.bin` decodes the footer; `build verify` checks it against
  `keys/root_keys.json`.

  On the **OpenMV Cam H7** (`OPENMV4`) the OTA firmware does not fit as-is — the frozen
  boot script, recovery installer and PEM parsing overflow its 1664 KB code region by
  about 45 KB — so the build turns off `find_barcodes()`, `find_datamatrices()`,
  `find_displacement()`, `find_lbp()`, `linpolar()`, `logpolar()`, `get_similarity()`,
  `find_keypoints()` and the descriptor functions (`match_descriptor()`, `load_descriptor()`,
  `save_descriptor()`), the methods with the least overlap with an OTA product. It does that with a temporary copy of the board directory
  (`make OMV_BOARD_CONFIG_DIR=<copy>`), so the firmware tree is still not touched. The
  stock firmware for that board keeps them (`find_datamatrices()` aside, which it too ships
  off); an app that calls any of them is
  refused by `build romfs` rather than failing
  on the camera. The **OpenMV Cam H7 Plus** (`OPENMV4P`) is a few steps behind: its OTA
  firmware turns off `find_datamatrices()`, `find_displacement()` and `find_lbp()` the same
  way. The **OpenMV AE3** (`OPENMV_AE3`, its main core) turns off those three,
  `find_keypoints()` and the descriptor functions, and the **OpenMV Cam M7** (`OPENMV3`)
  turns off the first three. The **OpenMV Cam M4**'s
  (`OPENMV2`) turns off `lens_corr()`, and leaves its add-on and network drivers out of the
  frozen set: `rtsp`, `mqtt`, `modbus`, `ssd1306`, `bno055`, `vl53l1x` and `tb6612`. An app
  that needs one ships it in `app/lib/`, copied from the firmware tree's `scripts/libraries/`;
  `build romfs` refuses an app that imports one it does not ship.

  On five boards the OTA firmware is also built with the firmware's small TensorFlow
  Lite Micro op set (`MICROPY_PY_ML_TFLM_SMALL`): the OpenMV Cam M7, the H7 Plus, the
  Pure Thermal, the Arduino Portenta H7 and the Arduino Giga. A model that uses a
  comparison op (`Equal`, `NotEqual`, `Greater`, `GreaterEqual`, `Less`, `LessEqual`),
  `SelectV2` or `SquaredDifference` does not load there. The stock firmware for those
  boards carries the full set. No build step can see which ops a model uses, so this
  one is not caught before the camera.

The build is **clean by default** (`make clean` first), so a stale tree can't
turn into a confusing link-time failure; pass `--incremental` to skip the clean
when the tree is known good. Even then the tool cleans when its *own* inputs to
the build changed since the last build of that board -- the board overlay, the
frozen manifest, the modules it injects -- because `make` cannot see those (they
are rewritten into the build directory on every build) and would otherwise keep objects compiled
against the old configuration. Building firmware needs the firmware toolchain
(`make` + the board's cross compiler).

| Flag | Effect |
|---|---|
| `-b, --board NAME` | Build only this board (repeatable; default: all boards). |
| `-o, --output DIR` | Output directory (default: `<project>/build`). |
| `-j, --jobs N` | Parallel make jobs (default: CPU count). |
| `--incremental` | Skip the clean rebuild (only when the tree is known good; the tool still cleans when its overlay/manifest inputs changed). |
| `--key-passphrase-file FILE` | Passphrase that decrypts the project's payload keys (OTA projects; else the env var or a prompt). |
| `-f, --firmware PATH` | Firmware checkout override. |
| `--allow-dev-key` | Allow the boot stub's footer to be signed with a throwaway `--dev` key (refused by default). |
| `--keep-build-dir` | Print the path of the generated wrapper dir (OTA builds): `build/openmv-ota-<board>/` in the firmware tree, left in place after every build. |

## build stub

```bash
openmv-ota build stub ./my-product -b OPENMV_N6
# -> build/OPENMV_N6-stub.bin
```

`build firmware` builds the boot stub as part of its own work. `build stub` builds the stub
alone, for a board that has one: the same `<board>-stub.bin`, without the firmware build, and
recorded the same way, so `flash firmware` and `flash factory` write it.

| Flag | Effect |
|---|---|
| `-b, --board NAME` | Build only this board (repeatable; default: all boards). |
| `-o, --output DIR` | Output directory (default: `<project>/build`). |
| `-j, --jobs N` | Parallel make jobs (default: CPU count). |
| `-f, --firmware PATH` | Firmware checkout override. |
| `--factory-key ID` | The factory key that signs the stub's footer (default: the first factory key, `0x0001`). |
| `--key-passphrase-file FILE` | Passphrase (read from FILE) that decrypts the signing key (else the `OPENMV_OTA_KEY_PASSPHRASE` environment variable, or a prompt). |
| `--allow-dev-key` | Allow signing with a throwaway `--dev` key (refused by default). |

## See also

- [The client](15-the-client.md) — `client release publish`.
- [4 · OTA projects](04-ota-projects.md#what---ota-changes) — the two control sectors that end each slot.
- [6 · Building](06-building.md#build-romfs) — `build romfs`, and its check of the app against what the OTA firmware carries.
- [8 · Release artifacts](08-release-artifacts.md#encryption) — what the payload keys encrypt.

---

*[← 6 · Building](06-building.md) · [Index](00-introduction.md) · [8 · Release artifacts →](08-release-artifacts.md)*
