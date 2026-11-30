# Release artifacts

*[← 7 · Factory & firmware](07-factory-and-firmware.md) · [Index](00-introduction.md) · [9 · Flashing →](09-flashing.md)*

---

The factory image and the firmware that boots it are what a device ships with.
This page is what a camera downloads after that: the
publishable release set, plus the SBOM that documents a build's dependencies
and the read-only commands that check any built image.

## build ota-romfs

`build ota-romfs` produces the complete publishable set for a release, straight
from app source — it runs the `build romfs` engine
internally (same flags), then renders what a camera actually downloads:

```bash
openmv-ota build ota-romfs ./my-product
# -> build/<board>-ota.img.gz       the gzipped slot-sized image
#    build/<board>-ota.img.gz.enc   the same image, encrypted -- this is what you publish
#    build/<board>-manifest.bin     the signed manifest install() fetches first
```

### The signed image

The build stamps and signs a **trailer** onto the image, turning a bare ROMFS
body into a verifiable, anti-rollback OTA image. No extra flags — the signing
context comes from the project:

- **App version → payload version.** `app_version` from `app/settings.json` is
  encoded into the trailer's `payload_version` as
  `(major<<24)|(minor<<16)|(patch<<8)|build` — the fourth component is optional
  (`1.4.2.7`; omitted, it is zero) and exists for rebuilding a version many times
  without touching the number people see. This is what an ordinary camera orders
  images by. Bump it there for each release.
- **Publish counter (platform projects only).** A project that sets `platform`
  under `[ota]` builds cameras with `product_id = 0`, which order images by the
  account's **publish counter** (`publish_seq` in the trailer) instead. The build
  takes the next number from the server as it starts, so it needs a login and a
  reachable server.
- **Signed with the current OTA key.** The signer is `[ota].signing_key_id` from
  `openmv-ota.toml`; the trailer carries that key's root-signed certificate, which
  is how the device comes to trust it.
- **Carries the firmware.** On a board with a boot stub (the N6, the AE3, the RT1062, the H7 Plus, the Pure Thermal and the Arduino boards), the image is
  the filesystem followed by the firmware `build firmware` left in `build/`,
  LZMA-compressed and listed in the trailer as a component the stub installs. Build the firmware
  before the image, on the same machine: only a binary this machine's `build firmware` wrote,
  from the commit the lock pins, is signed in. A release is what a camera runs, platform and app
  together.
- **Identity + provenance stamped in.** `product_id` / `board_name` come from the
  `[targets.<BOARD>]` tables, versions and commits from the lock — exactly the
  `system.json` fields, and the trailer's metadata carries a **verbatim copy of
  `system.json`**, so host tools read an image's identity without mounting the
  ROMFS.

Every field in the trailer's header, components, certificate and metadata is
signed, and a trailing crc32 over the whole trailer catches plain corruption
before the slower signature check runs.

A signing build fails (exit 1) on an incomplete signing context — a missing or
unreadable `app/settings.json`, a missing or non-semver `app_version`, a
`signing_key_id` not in `keys/trusted_keys.json`, or a missing private key (only
the signing machine has `keys/private/`). A target whose `product_id` is `0` (the
cross-flash guard off) is refused unless the project sets `platform` — the one case
that means it; two boards colliding on one id only *warns* (the guard can't tell
them apart).

### The manifest

The **manifest** is the descriptor the device fetches before anything else: it
names the image's size and sha256 and the available representations, and binds
`product_id` / version / anti-rollback under the same ECDSA key as the image. Its
fields are rendered from the image's trailer, so manifest and image can never
disagree — nothing is hand-maintained.
Representation URLs inside it are **relative filenames**, resolved on-device
against the manifest's own location — host the artifacts beside each other and the
signed manifest moves between hosts without re-signing.

### Encryption

Signing says who made an image. It says nothing about who may **read** one — and an
account id is not a secret, so without encryption anyone holding one could ask the
server for the release it offers and read your application out of it.

So every artifact a camera downloads is encrypted, and the `.enc` file is the one
that gets published. There is nothing to turn on and no key to manage: the project
was created with a **board key** per board target, `build firmware` bakes it into
that board's firmware, and each artifact is encrypted under a fresh key wrapped for
whichever board keys are live. The plaintext `.gz` beside it stays on your build
machine.

Be clear about what this buys. It puts the store, the URL, a leaked bucket and a
copy of a backup out of reach — everything cheaper than holding one of your boards.
It does not survive someone reading the firmware out of a board: the key is a constant in
the firmware, and one firmware image serves a board type. The N6 and the RT1062 store
their firmware encrypted, so there it takes an open debug port; on the other boards a
flash dump is enough. That boundary is recorded
in the residual-threats register. Each camera
also holds keys of its own, made when it is flashed.

Two things follow from "the key lives in the firmware":

- **Back up `keys/private/`.** `project keys backup` archives the payload keys
  beside the signing PEMs. Without the board key you cannot publish anything the
  fielded fleet can read, and the only fix is a firmware update by hand.
- **A rotation is a firmware update.** `build firmware` bakes every live board key,
  and a release carries one wrap per live key, so a fleet keeps updating while the
  new firmware reaches it. Retire the old key once nothing is running it.

#### Encrypted for each camera

A project can instead give each camera its own way in, so that reading one camera's
flash opens nothing else:

```toml
[ota]
per_camera_encryption = true
```

On the hosted server the keykeeper's pin is built in. A self-hosted server adds
`keykeeper_pin = "1:04..."`, from `openmv-ota keykeeper pin` on its keykeeper.

```bash
openmv-ota project keys keykeeper sync .    # fetch and verify keykeeper's keys; commit keys/keykeeper.json
```

The file follows keykeeper's rotations, and every sync and every build verifies its chain
from the pin again: a `keys/keykeeper.json` edited by hand is refused, not trusted.

Each release then gets one fresh key, **sealed** to keykeeper together with your account
and your desk keys. When a camera is offered the release, the update server asks
keykeeper for a **lockbox**: the release key, wrapped for that camera's own exchange key. Keykeeper makes one only for a camera
one of your desks registered to your account, checking against what you sealed rather
than anything the server says. The camera opens it before it erases anything.

What changes:

- **No firmware holds a payload key.** `build firmware` leaves them out; your board keys
  stay in `keys/private/` so you can still read your own releases, for deltas.
- **Only registered cameras can be offered these releases.** A camera with no
  registration, or a server with no keykeeper, is simply not offered one.
- **Desks are sealed in.** A desk added later reaches cameras through releases built after
  it, so build a release after adding one.
- **Sync after keykeeper rotates.** A build refuses to seal once keykeeper has rotated
  since your last sync, and says so.

### Deltas (`--delta-from`)

```bash
openmv-ota build ota-romfs ./my-product --delta-from build/OPENMV_N6-factory-romfs.img
# -> additionally: build/OPENMV_N6-ota.delta-1.0.0.gz
```

A **delta** is a compressed patch from one specific older release — its **base** —
to this one. A camera running that base downloads just the changes instead of the
whole image; a camera with no matching delta takes the full image, which every
release always carries.

`--delta-from` names the base: a factory image, a previous release's
`-ota.img.gz`, or a directory of either. It is **repeatable**, because one delta
only reaches the devices running its base and a fleet mid-rollout is spread over
several versions — so a release ships one delta per version still in the field.
With no `--delta-from` at all, the bases are the factory image this project
recorded when `build factory-romfs` ran, plus the last three releases built in
this project — each build keeps a copy of its image under `build/releases/` for
exactly this. A device running an older version takes the full image; to cover
the versions the fleet is actually running, fetch them from the server.

Two properties keep deltas safe:

- **A base is exact bytes, not just a version.** Each delta records its base's
  `body_sha256`, and a device applies it only when its running slot carries
  exactly those bytes. Republishing a version therefore invalidates deltas built
  against its old bytes — the affected devices take the full image.
- **A delta is pure transport.** The reconstructed slot is verified against the
  manifest's sha256 and its own signed trailer, exactly like a full download — a
  bad patch cannot produce an installable image.
- **A delta is encrypted too.** It is a diff of two images, so it leaks the part
  that changed. `client release bases`, which pulls older releases back to build
  deltas against, decrypts them with the project's keys — which is why that verb
  takes a `--project`.

`--allow-republish` permits re-signing a version at or below this project's last
published one — a dev-loop convenience; the server enforces the same rule on
upload, with the same override.

`build ota-romfs` takes the flags of `build romfs`, and:

| Flag | Effect |
|---|---|
| `--delta-from PATH` | An image to build a delta against (repeatable): a factory image, a previous release's `-ota.img.gz`, or a directory of either. |
| `--allow-republish` | Allow a version at or below the last published one. |

## build sbom

```
openmv-ota build sbom .            # -> build/sbom.cdx.json
openmv-ota build sbom . -o -       # print to stdout
```

Exports the project's dependency **SBOM** as CycloneDX 1.5 JSON, rendered
entirely from the committed lock — the firmware commit, every submodule commit
and remote, the MicroPython version, and the resolved toolchain versions are
already the lock's job, so this is a renderer, not new data collection. It needs
only the committed project (config + lock + `app/settings.json`): no firmware
checkout, so CI can export it from a bare clone.

```
$ openmv-ota build sbom ./orchard-sentry
wrote orchard-sentry/build/sbom.cdx.json (10 components)
```

The root component is your product at its `app_version`; the openmv firmware and
every github-hosted submodule carry `pkg:github` purls pinned to exact commits,
and the toolchain (SDK, mpy-cross, vela, ST Edge AI) appears at its resolved
version. Output is **deterministic**: the BOM's timestamp is the lock's
`generated_at` and there is no serial number, so the same lock renders
byte-identical JSON — an SBOM that changes only when a dependency changes is
diffable evidence.

Publishing a release uploads it automatically, and the update server serves it
back per release — so the dependency evidence lives beside the exact bytes it
describes, not only on the build machine.

| Flag | Effect |
|---|---|
| `-o, --output FILE` | Where to write (default `<project>/build/sbom.cdx.json`; `-` prints to stdout). |

## Inspecting and verifying

For an OTA project, the `build romfs` engine's
output is the `<board>-romfs.zip` **bundle** — body and trailer as separate zip
entries, and what the download set above is *composed from*:

| Entry | What |
|---|---|
| `romfs.img` | the ROMFS body (mounted at `/rom`, written to the slot start) |
| `trailer.bin` | the signed trailer (written to the slot's last erase block) |

The bundle is a host-side convenience: one file to upload, inspect, and track.
Because a zip is random-access, host tools read `trailer.bin` — version /
`product_id` / signature / the `system.json` copy — without touching the
multi-MB body. The device never sees the zip: `build ota-romfs` lays the body
and trailer into the slot-sized image exactly as they sit on flash, and that is
what a device downloads, as a single stream.

Two read-only commands operate on any built artifact: the `<board>-romfs.zip`
bundle, the loose `romfs.img` / `trailer.bin`, a `<board>-factory-romfs.img`, a
signed `-manifest.bin`, or a `.delta.gz` patch. A factory image holds one slot
(single-image mode) or two (A/B): the commands locate each slot's trailer
(scanning block-aligned offsets, CRC-validating) and report or verify **each
slot** independently. A plain, unsigned romfs (a non-OTA `-romfs.img` or a
`-coprocessor-romfs.img`) has no trailer: `inspect` says so and exits 0, while
`verify` says there is nothing to verify and exits non-zero — never mistaken for
"verified".

### build inspect

```bash
openmv-ota build inspect build/OPENMV_N6-romfs.zip
openmv-ota build inspect build/OPENMV_N6-factory-romfs.img   # prints slots A + B
```

Decodes the signed trailer and prints it: product / board / `product_id` /
`board_name`, the app version (and the `payload_version` / `min_platform_version`
it encodes, shown as semver), the oldest boot stub that can install it (`min_stub`,
on a board with a stub), the publish counter when the image carries one, the
signing key and algorithm, the body size + SHA-256, and a provenance line. `--json` dumps the full structure for scripting.
It does no crypto — it just reads the trailer.

### build verify

```bash
openmv-ota build verify build/OPENMV_N6-romfs.zip
```

The host-side **authenticity + integrity** gate — the mirror of what the device's
`boot.py` checks, for CI or pre-publish. It confirms the trailer parses, the
signing key's **certificate chains to one of the project's roots**, the
**signature verifies**, and the body matches the signed size + SHA-256. Exit 0 on
success, 1 on a verification failure (with the reason), 2 on a bad argument. For
a factory image every slot is verified and any failing slot fails the command
(a two-slot image prints `A:` / `B:` prefixes). The roots come from `--root-keys`
(default `keys/root_keys.json`); a manifest chains to the same roots through the
certificate it carries, so running from a project root just works.

It deliberately does **not** check the device-relative fields — `product_id`
against a device, `payload_version` against the installed image — those need a
device, and remain `boot.py`'s job.

| Flag | Effect |
|---|---|
| `--root-keys FILE` | The roots an image's or manifest's certificate must chain to (default `keys/root_keys.json`). |
| `--base FILE` | For a delta: the base image it applies to. |
| `--target FILE` | For a delta: the expected new image, to confirm the delta reconstructs it. |

## See also

- [18 · Building deltas](18-building-deltas.md) — fetching the delta bases a live
  fleet is running (`client release bases --fleet`), and publishing the set.
- [Trailer format](../reference/trailer.md) — the on-flash layout of the signed trailer, component entries included.
- [6 · Building](06-building.md#build-romfs) — `build romfs`, the engine `build ota-romfs` runs.
- [25 · Integrating as a platform](25-platform-integration.md#versions-and-the-publish-counter) — the publish counter a platform project's cameras order images by.
- [Device keys](../reference/device-keys.md) — the keys each camera holds, including the exchange key a lockbox is wrapped for.
- [Residual threats](../compliance/residual-threats.md) — the register that records what artifact encryption does not cover.

---

*[← 7 · Factory & firmware](07-factory-and-firmware.md) · [Index](00-introduction.md) · [9 · Flashing →](09-flashing.md)*
