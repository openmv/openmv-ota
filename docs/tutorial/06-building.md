# Building

*[← 5 · Signing keys](05-signing-keys.md) · [Index](00-introduction.md) · [7 · Factory & firmware →](07-factory-and-firmware.md)*

---

This page is `build romfs` — the build engine every other `build` verb runs
internally. For a **plain project it is the whole build**: the image it packs is
what you flash. For an **OTA project** it writes the signed bundle the factory
and release artifacts are composed from — you will usually run those commands
instead, and meet this machinery through them.

## build romfs

`build romfs` reads a project, compiles the app the way the pegged firmware
expects, and packs a ROMFS image for each target board:

```bash
openmv-ota build romfs ./my-product
```

For a **non-OTA** project the output is the ROMFS body,
`<project>/build/<board>-romfs.img`. An **OTA** project writes a signed bundle,
`<board>-romfs.zip`, instead. A multi-core board also builds its coprocessor
partition as a plain `<board>-coprocessor-romfs.img`, and an OTA build nests that
image inside the main one for
`openmv_ota.sync()`
to apply on-device. On a board with a boot stub (the N6, the AE3, the RT1062, the H7 Plus, the Pure Thermal and the Arduino boards) an OTA image also carries
the firmware its stub installs, taken from `build/<board>-firmware.bin`, so run
`build firmware` first; `build romfs` refuses to sign
without it. It signs only a binary `build firmware` wrote on this machine, from the firmware
commit the lock pins: one that came with a project handed over as a directory or an archive,
one changed since, and one built before the lock moved are refused by name, and the build
names each binary it packs with its sha256. With `-o DIR` the firmware is read from `DIR` and
nowhere else, so build it there too (`build firmware -o DIR`).

Every image carries the generated, read-only
`/rom/system.json` — identity and
provenance, composed from the config and the lock. Capacity is the whole partition
for a plain project and the OTA slot budget
otherwise; the build summary reports usage against whichever bound applies.

The app source defaults to `<project>/app`; pass `--app` for another directory.

An OTA project's app is also checked against what its board's OTA firmware carries: on
the OpenMV Cam H7 the OTA firmware has no `find_barcodes()`, `find_datamatrices()`,
`find_displacement()`, `find_lbp()`, `linpolar()`, `logpolar()`, `get_similarity()`,
`find_keypoints()`, `match_descriptor()`, `load_descriptor()` or `save_descriptor()`; on the
OpenMV Cam H7 Plus no `find_datamatrices()`, `find_displacement()` or `find_lbp()`; on the
OpenMV AE3 none of those three, and no `find_keypoints()` or descriptor functions; on the OpenMV
Cam M7 none of those three either; and on the OpenMV Cam M4 no `lens_corr()`. An app that calls
any of them is refused here, with the file and line, instead of raising on the camera the
first time a frame reaches that call. Taking the method without calling it
(`fix = img.lens_corr`) is refused the same way. A mention in a comment or a string is
not a call, and neither is the app's own function or attribute of that name. An app
shared between boards that guards the call itself (`if hasattr(img, "lens_corr"):`) ends
that line with `# openmv-ota: allow`.

The pegged firmware checkout must match the lock and be clean. The app is
compiled with that checkout's own tools — the `.mpy` bytecode must match the
firmware it will run on — and the image stamps the lock's provenance, so a
drifted tree would build an image whose claims don't describe its bytes.
`build romfs` refuses it; `project status` shows the difference and
`project sync` re-pegs. This is distinct from `openmv-ota romfs pack`, which
packs a directory verbatim with no compilation.

### Compiling

`.py` files are compiled to `.mpy` with the project's mpy-cross; models
(`.tflite`, `.lite`, `.onnx`) are converted for the board's NPU with the
project's Vela (AE3) or ST Edge AI (N6). A model that is already converted is
packed unchanged.

mpy-cross is the binary the firmware build produced when present, else a
pip-installed `mpy_cross` (as the IDE uses — no C compiler needed).
`project setup` installs the matching version; to install it yourself, match the
firmware's MicroPython version (`project show` reports it):

```bash
pip install mpy-cross==1.28.0
```

If neither is available, `build romfs` prints that command.

### Tool arguments

The compilers run with the board's pegged arguments; add your own with the
per-tool flags (repeatable — use the `=` form for a value that begins with `-`):

```bash
openmv-ota build romfs ./my-product --vela-arg=--verbose-all --mpy-arg=-O2
```

| Flag | Effect |
|---|---|
| `-b, --board NAME` | Build only this board (repeatable; default: all targets). |
| `--app DIR` | Main app source directory (default: `<project>/app`). A coprocessor partition always builds from `<project>/app-coprocessor`. |
| `-o, --output DIR` | Output directory (default: `<project>/build`). |
| `--no-compile-py` | Pack `.py` as source instead of compiling. |
| `--no-convert-models` | Pack models as-is instead of converting. |
| `--mpy-arg ARG` | Extra mpy-cross argument (repeatable). |
| `--vela-arg ARG` | Extra Vela argument (repeatable). |
| `--stedgeai-arg ARG` | Extra ST Edge AI argument (repeatable). |
| `--vela-optimise {Performance,Size}` | Vela optimisation mode (default: Performance). |
| `--stedgeai-optimization {0,1,2,3}` | ST Edge AI level (default: 3 = max). |
| `-f, --firmware PATH` | Firmware checkout override. |
| `--allow-oversize` | Warn instead of failing when an image exceeds the budget. |
| `--keep-build-dir` | Keep the staging directory for inspection. |
| `--key-passphrase-file FILE` | Passphrase (read from FILE) that decrypts the signing key (else the `OPENMV_OTA_KEY_PASSPHRASE` environment variable, or a prompt). |
| `--allow-dev-key` | Allow signing with a throwaway `--dev` key (refused by default for a production image). |

## See also

- [Factory and firmware](07-factory-and-firmware.md) — `build firmware`, which a release on a boot-stub board needs first, and why each board's OTA firmware leaves those methods out.
- [2 · Projects](02-projects.md#systemjson-generated-read-only) — what `system.json` holds.
- [4 · OTA projects](04-ota-projects.md) — the OTA slot budget, and the coprocessor partition `openmv_ota.sync()` writes.

---

*[← 5 · Signing keys](05-signing-keys.md) · [Index](00-introduction.md) · [7 · Factory & firmware →](07-factory-and-firmware.md)*
