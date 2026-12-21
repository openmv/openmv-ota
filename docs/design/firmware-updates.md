# Firmware updates over the air — design

## Context

Before this, OpenMV cameras could update their ROMFS app over the air, but not
the C firmware. The Arduino boards (Portenta H7, Giga, Nicla Vision) have bootloaders we
cannot change, so firmware updates must work from where the firmware normally
starts. The design: a small C **stub** at the firmware address installs the firmware
carried inside the active ROMFS slot, so one signed ROMFS release becomes the
complete thing a camera runs (platform + app), riding the A/B, delta, trial and
confirm machinery that exists. The same mechanism hosts at-rest encryption
([flash-encryption.md](flash-encryption.md)).

Every board whose firmware an update reaches has a stub.

Status: **built on every stub board** (design approved 2026-10-20).

## Settled decisions

1. **The stub is flashed over USB only and never updates itself.** Verify,
   decompress, copy, jump. Its interface (trailer, status-sector marks, install
   record) is permanent; the fleet will carry mixed stub versions forever.
2. **Firmware inside the ROMFS slot, LZMA-compressed by the tool** (raw LZMA1
   stream, 256 KB dictionary; Python `lzma.FORMAT_RAW` + `FILTER_LZMA1`), once
   per firmware build, bit-identical across releases shipping the same firmware.
   Not compressed on the device (the image is signed as compressed). LZMA over
   deflate to give the ROMFS slots back as much space as possible: measured N6
   1951 → 1066 KB (55 %) vs deflate 1263 KB (64 %); Nicla 1608 → 902 KB vs
   1051 KB; ~150–190 KB per blob, twice per board. The stub has a flash sector to
   itself, so the decoder's extra ~6 KB of code is free; decoder = `LzmaDec.c`
   from the LZMA SDK (public domain), dictionary in RAM during the install only.
3. **The compressed bytes are the source of truth.** The stub verifies the slot's
   signature and the blob's hash, then decompresses those exact bytes to the
   destination; nothing else runs in between.
4. **Space comes out of the ROMFS partition**, not `/flash` (bootloader partition
   tables are fixed). Each A/B slot shrinks by one compressed firmware; the
   firmware area shrinks by the stub's sector.
5. **Portenta and Giga need the LAB LUT off** (192 KB) to fit beside the stub. The
   build forces that imlib flag off. The tool refuses to sign a release whose
   firmware does not fit its destination window.
6. **Delta compression keeps working.** A blob is immutable bytes whose position
   may move every release; the delta's seek makes a moved-but-unchanged blob one
   copy. Changed firmware = full blob download (~1 MB); unchanged = ~1 KB
   (measured 1.2 KB vs 1.22 MB on two AE3 builds).
7. **Trailer = a component list.** Each component is *destination address,
   source offset, size, decompressed size, format, hash*. The stub is a loader:
   it decompresses bytes to an address and checks only that the destination lies
   inside the install window its board config allows. It does not know what the
   bytes are (main firmware, second core, Wi-Fi blob…). The stub hashes the blobs
   it installs, and the filesystem (`body_sha256`) of the slot it is about to boot:
   a slot whose filesystem does not verify is not booted (an install a reset cut
   short mid-erase leaves the slot's trailer and blobs over an erased filesystem,
   and `boot.py`, which hashes it too, would mount the other slot's app on that
   slot's firmware). The slot after it is a repair.
8. **Decisions stay in `boot.py`.** The stub reads two existing marks in a slot's
   status sector — *pending* (trial requested) and *confirmed* — plus the attempt
   marks. Its whole rule: boot the pending slot with
   attempts left (burning one attempt), else the confirmed slot; install first if
   the destinations do not already hold that slot's components; if nothing
   verifies, boot what is installed.
9. **State lives in the slots' existing status sectors**, write-once marks only
   (programmed without erase; a torn write reads as "not marked"). One exception:
   the stub's *install record* lives in the firmware area it describes, because it
   must be erased together with that firmware. The install record is also how
   `boot.py` learns which slot the stub chose: **no RAM handoff**.
10. **Trust = one offline root key + certificates.** Stub and firmware embed only
    the root public key (plus a backup root). Every signing key arrives as a
    certificate in the trailer, signed by the root. Revocation = an epoch number
    the stub refuses to go below. Replaces the 32+8 pre-provisioned key pool.
    *Done:* the update **manifest** (header v2) carries the signing key's certificate
    too, the installer verifies it against `ROOT_KEYS` the way `boot.py` verifies a
    trailer's, and the firmware embeds no key table at all.
11. **Watchdog and debug UART chosen by the project, used by the stub.** The
    signed header carries the UART (id, baud) and the watchdog (id, timeout) to
    use. The build fills them from the project's device modules — `openmv_log`
    (`ENABLED`, `UART`, `BAUD`) and `openmv_wdt` (new `STUB_WDT_ID`,
    `STUB_TIMEOUT_MS`; its existing WWDG settings are a 100 ms feed cadence that
    cannot span a boot, so the stub's watchdog is a second one, and
    `openmv_wdt.feed()` services both) — so those modules stay the one place a
    project configures them; ids are the firmware's `machine.UART`/`machine.WDT`
    numbering, mapped by a small per-board table in the stub (unknown ids are
    ignored). The other device modules (`openmv_rtc`, `openmv_netcfg`,
    `openmv_cloud`, `openmv_recovery`, `openmv_se`) run inside the firmware and
    need nothing from the stub. A non-zero timeout makes the stub arm that watchdog before jumping,
    so the whole boot and the app are covered, on trial boots and normal ones
    alike. *Done:* the firmware never arms it; the `stub_wdt` C module (built in on a
    stub board) reads whether it runs and reloads it, `openmv_wdt` takes it over at import
    (boot.py's first line), and `feed()` and the `relax()` ISR reload it from then on. The
    stub reloads a watchdog already running while it installs and hashes. The build takes
    id 0 only and a timeout from 5 s up to the board's `stub.wdt_max_ms`. The project's `openmv_wdt` today uses the WWDG (deep-sleep safe,
    but a 167 ms window on the N6 and cleared by reset), which cannot span a boot;
    an IWDG keeps running once started, and whether it freezes in stop/standby is
    a per-chip option byte — a deep-sleeping product leaves it off. `machine.WDT()`
    on the stm32 port reprograms a running IWDG, so the Python API keeps working:
    constructing a WDT over the stub's just changes the timeout. The attempt
    counter still catches crash loops when the watchdog is off.
12. **The IDE is unaware of all this.** Stock firmware over the stub removes OTA
    cleanly; writing ROMFS from the IDE wipes the slots.
13. **Security bar:** anything in writable flash is hostile (slot state included).
    State chooses *among* images that verify, never skips verification. Offsets,
    sizes and destinations come only from the signed trailer and are
    bounds-checked. Only verified bytes reach the decompressor. JTAG/flash-
    programmer access is out of scope.
14. **Debug output.** `boot.py` logs through `openmv_log` (standard `logging`,
    off by default; a build-time flag points it at a `machine.UART`). The stub
    gets a tiny polled UART driver on the UART the trailer names (none = silent); it
    clocks that UART the way the firmware does, from the firmware's board macros
    (on the N6 the board's oscillators and PLL3/PLL4, IC14 from PLL1), because the
    bootloader's clock tree leaves the USART kernel-clock mux without a clock. Both the stub and `boot.py` show state on the status LED every
    camera has: one pattern per phase (verifying, installing, trial boot, stopped
    with nothing to boot).
15. **Order:** N6 first (our bootloader, reliable DFU, spare flash; firmware is in
    the same external flash as the ROMFS, XIP at 0x70000000), then AE3 and RT1062,
    then the Arduino and OpenMV H7 boards. Per-chip-family install backends;
    shared formats.

## Slot layout

```
slot start                                                           slot end
| filesystem image | blob 0 | blob 1 | … | 0xFF pad | status (4K) | trailer (4K) |
  ^ body_size
```

- The status sector and trailer sit at the slot end, located from the geometry
  the firmware already knows (`_status_offset` in `boot.py` never used
  `pad_size`). `pad_size` goes; each component carries its own offset and size.
- `body_sha256` covers the filesystem image only (what `boot.py` mounts).
- Blob offsets are absolute in the slot and may move every release.
- On a board whose stub keeps the slots encrypted (the N6, the RT1062, the AE3, the
  H7 Plus and the Pure Thermal), the filesystem image and
  the blobs, rounded up to the cipher's 4 KiB grain, are stored as ciphertext; the pad,
  the status sector and the trailer stay in the clear. The manifest names that range
  (`crypt_size`) and the trailer hash the slot's tweak is derived from (`trailer_sha256`);
  see [flash-encryption.md](flash-encryption.md).

## Trailer v4

A new fixed header (96 bytes, little-endian, 16-byte aligned fields), then the
component table and the certificate, then the JSON meta. Everything before the
signature is signed. Codec: `src/openmv_ota/ota/trailer.py`.

```
[ header (96) ][ components (n × 80) ][ certificate (160) ][ json_meta ][ signature ][ crc32 ]
└─────────────────────── signed region ──────────────────────┘
```

Header, 96 bytes: framing, versions, stub resources, identity, one reserved
word, digest. Every field is naturally aligned; the u64s sit together.

| Offset | Field | Meaning |
|---|---|---|
| 0 | `magic:4s` | `OMVR` |
| 4 | `header_version:u32` | `4` |
| 8 | `body_size:u32` | filesystem image length |
| 12 | `comp_count:u32` | number of component entries |
| 16 | `meta_size:u32` | JSON blob length |
| 20 | `min_stub:u32` | oldest stub version that can install this image; the tool refuses to build below the fleet's oldest stub |
| 24 | `payload_version:u32` | app version, anti-rollback input, as today |
| 28 | `uart_en:u8` | 1 = the stub logs on the debug UART |
| 29 | `uart_id:u8` | debug UART, in the firmware's `machine.UART` numbering |
| 30 | `wdt_en:u8` | reserved: a watchdog the stub arms before jumping (not acted on yet) |
| 31 | `wdt_id:u8` | watchdog, in the firmware's `machine.WDT` numbering |
| 32 | `baud:u32` | debug UART baud rate |
| 36 | `wdt_timeout_ms:u32` | watchdog timeout |
| 40 | `product_id:u64` | cross-flash guard, as today |
| 48 | `publish_seq:u64` | account publish counter, as today |
| 56 | `reserved:u64` | 0 |
| 64 | `body_sha256:32s` | hash of the filesystem image |

The signature's algorithm and length come from the certificate (`alg`), which the
verifier reads first; the v3 `sig_alg`/`sig_size` fields are gone.

Component entry, 80 bytes. Every blob is raw LZMA1 (fixed lc/lp/pb, 256 KB
dictionary); a different codec would be a `header_version` bump.

| Offset | Field | Meaning |
|---|---|---|
| 0 | `dest:u32` | absolute flash address the decompressed bytes are written to |
| 4 | `offset:u32` | blob start, relative to slot start |
| 8 | `size:u32` | compressed size |
| 12 | `installed_size:u32` | decompressed size; `dest..dest+installed_size` must lie inside the stub's install window |
| 16 | `sha256:32s` | hash of the compressed blob bytes |
| 48 | `installed_sha256:32s` | hash of the decompressed bytes; the stub checks the decoder's output against it and names it in the install record |

Certificate, 160 bytes:

| Offset | Field |
|---|---|
| 0 | `magic:4s` = `OMVC` |
| 4 | `version:u32` = 1 |
| 8 | `kind:u32` — 0 = OTA signing key, 1 = factory key. Replaces today's "factory key ids are < 0x100": only a factory-signed image's first boot opens the 2 s device-key provisioning window, so a fielded OTA image can never be tricked into re-provisioning keys |
| 12 | `root_id:u32` — which embedded root signed this: 0 or 1 (primary / backup) |
| 16 | `epoch:u32` — anti-revocation counter (no RTC, so a counter; it moves only when a key is retired, so u32 is plenty) |
| 20 | `alg:i32` — COSE id of the signing key (ES256) |
| 24 | `pubkey:65s` + 7 pad — uncompressed P-256 point |
| 96 | `sig:64s` — root's ECDSA over bytes 0..95 |

Verification order (stub and `boot.py` alike): certificate signature against the
embedded root → `epoch ≥` stored epoch → image signature against the certificate's
key → component hashes. Confirming a release raises the stored epoch. The root
signs certificates offline; the everyday (KMS) key signs images. Rotate = new
certificate; retire = higher epoch.

*Settled (2026-11-02):* desk keys are certified by an **issuer** key that root 0
certifies once at project creation (certificate kinds `ISSUER` = 2 and `DESK` = 3, which
a camera's parser rejects, so neither ever passes as an image's). The server pins each
account to its project's roots, set once and replaced only under a statement a current
root signs, and records a desk key only through the chain root → issuer → desk. The
alternatives were rejected: the root signing desks directly would bring it out for every
bench, and the everyday KMS key signing desks would let a release key mint desks.

## Status sector marks

Today (per slot, 4 KiB, 16-byte stride; `src/openmv_ota/build/device/boot.py`):
`pending` @0, `tried` @16, `confirmed` @32, install counter @64, attempt marks
@80 (64 × 16), rollback-floor entries after. With the stub:

| Offset | Mark | Written by | Meaning to the stub |
|---|---|---|---|
| 0 | `pending` (exists) | the installer | trial requested: boot this slot next, installing its components first |
| 32 | `confirmed` (exists) | `boot.py`/app on confirm | known good |
| attempt region | `attempt` (exists) | the **stub** (boards with a stub) | one per trial boot; `max_attempts` from the firmware build, default 3 |
| floor region | epoch entries (new): the rollback floor's own `u64 key ‖ u64 ~key` entries, in a second region right after the first's 64 | `boot.py` on confirm; the installer carries it; the factory image seeds it | the certificate epoch floor |

`boot.py` on a stub board never burns an attempt itself; it reads the install
record to learn the running slot.

### The lock floor

The floors above are marks beside each slot, and a confirmed slot skips them. On a locked
camera the bootloader still writes those sectors over DFU (it takes images there; the stub
checks what boots), so whoever holds the camera could wipe a slot's floors with it and write
an older release, signed and so bootable: one from before the device lockdown has its REPL,
which reads the camera's keys. So on a chip that runs only signed code (`port_secure_boot()`),
the stub keeps one more floor where no DFU partition reaches: the key area's second slot
(`stub/common/lockfloor.c`; `openmv_se.soft` leaves it and the third, its key records taking
the top thirteen). It refuses every slot below it, confirmed or not (cause `lock-floor`).

It trails one release, so the A/B fallback stands. Each boot that boots a slot, the stub raises
it to the older of the slots that are confirmed and verify (what a fallback could still boot),
key and certificate epoch alike, never lower. A raise appends one 32-byte entry (`"OMVF"`, the
key and its complement, the epoch and its complement); a torn entry counts as none, and is not
written again. Eight entries, then the floor stays where it is. The key is the rollback floor's:
the payload version, or the publish counter on a platform stub.

The N6 (the NOR's key-area sector, past the bootloader's DFU partition), the AE3 (MRAM, where
blank reads as zeros) and the H7 Plus and the Pure Thermal (the end of the bootloader's flash
sector) keep one. The RT1062 keeps its keys in its secure element and has no key area, so its
floor has a flash sector of its own: the last of the bootloader's 256 KiB (0x6003F000), before
the stub. The ROM loads and authenticates only the bootloader's boot image (48 KiB from the
flash's start), the host erases only what it writes, and on a closed chip the bootloader's
command filter refuses any erase or write that reaches a byte of that sector, so only the stub
writes it.

### The stub pin

The bootloader checks the stub against the project's roots, and a factory key the project has
retired still has a valid certificate: whoever holds one could seal a stub of their own and
write it over USB to a locked camera, whose bootloader takes images there. Holding the stub to
the lock floor's epoch would refuse that one, and every camera's own stub with it: the stub
never updates in the field, so once its factory key is retired each camera's stub is below the
floor.

So the stub pins itself. In the 256 bytes after the lock floor's entries (the key area's third
slot; on the RT1062, in the same sector), on a chip that runs only signed code, each boot that
boots a slot appends its own code hash (the first 24 bytes of the hash its footer names) when
the last pin is another stub's or there is none. An entry is 64 bytes, two write units: `"OMVP"`,
the 24 bytes, 4 zero bytes, their complement, 8 zero bytes; a torn one fails its complement and
counts as none. The last valid entry is the pin. Four entries: the first locked boot and three
stubs written at a desk since; then the last pin stays, and any other stub runs on its epoch.

The bootloader runs the pinned stub whatever the lock floor's epoch, and any other only if its
certificate's epoch is the lock floor's or above: a stub sealed with the project's keys now
runs, and pins itself; one sealed by a retired factory key does not run. The window is the one
every revocation has: until the camera confirms a release at the new epoch, its floor is below
it. The bootloader reads the area an entry at a time, and an entry it cannot read is none, as
in the stub: on the H7 Plus and the Pure Thermal a word a power cut tore faults its ECC, so the
bootloader reads it with bus faults ignored and brings an NMI handler for the read.

## Install record

Last 4 KiB of the firmware area, written after all components are installed.
32-byte fixed part, then one entry per component, then the CRC:

| Offset | Field | Meaning |
|---|---|---|
| 0 | `magic:4s` | `OMVI` |
| 4 | `record_version:u32` | `1` |
| 8 | `stub_version:u32` | the stub that wrote this record; the firmware reports it in the check-in, and the tool compares `min_stub` against the fleet's oldest |
| 12 | `slot:u32` | which slot's components are installed (0 = A, 1 = B) |
| 16 | `comp_count:u32` | number of hashes that follow |
| 20 | `reason:u32` | why the stub installed: 0 normal, 1 trial, 2 reverted (the other slot failed its trial), 3 reinstalled (the firmware area was corrupt), 4 repaired (a newer slot verified but its body, a blob or its install did not, so this slot was installed in its place). The list only grows; a reader names a number it does not know `unknown-<n>` and still follows the record. Written once per install -- a later boot that takes the fast path leaves it; per-boot facts come from the status sectors and the boot journal |
| 24 | `reserved:u64` | 0 |
| 32 | `entries[comp_count]`, 40 bytes each: `dest:u32`, `installed_size:u32`, `installed_sha256:32s` | the installed components, in trailer order: where, how much, and what the installed bytes hash to |
| 32 + 40·n | `crc32:u32` | over everything before it |

- Boot path: if the chosen slot's components' installed hashes equal the record's
  and the destinations hash to them (one SHA-256 over ~2 MB, tens of ms), jump.
  Otherwise install.
- A power cut mid-install leaves no record → install again (idempotent).
- No slot verifies at all (the IDE wrote a plain ROMFS over the slots): the stub
  boots what the record vouches for, or, with no record either, whatever sits at the
  firmware address if it looks like a vector table — what the plain bootloader does
  today. Recovery is over USB either way.
- **On a chip with a secure boot key, neither of those boots.** The record carries a CRC,
  not a signature, and the look of a vector table proves nothing, so firmware that no
  verified slot vouches for is firmware anyone with a USB cable could have written. The
  stub logs `secure boot: no verified slot, nothing boots`, journals the event
  (`unsigned-refused`) and stops with its LED blinking. The way back is a signed factory
  image over USB: its slots verify, and the stub installs from them. "A secure boot key"
  is the port's to read (`port_secure_boot`): on the N6, the key-table hash in fuse words
  160-167 or the `secure_boot` bits in fuse word 18. None of those words is shadowed: the
  chip holds an unshadowed word in its register only after software reloads it from the
  fuse array, and the read clears it again, so each is reloaded just before it is read
  (`ports/stm32/secure_gate.c`); a word that cannot be reloaded counts as set. Ports that
  cannot tell answer no.
  `[ota].secure_boot = "always"` builds a stub that answers yes on any board, for a bench
  that cannot burn fuses; the fleet's `no_slot_secure` leg runs the N6 that way and ends
  with that factory flash.
- `boot.py` reads `slot` to know which slot to mount, and `reason` for why the
  install happened, instead of a RAM handoff. The record is derived from
  verified bytes and needs no signature. A record is followed whenever the slot
  it names passes `boot.py`'s verification (signature, certificate, board, body
  hash) **even if `boot.py`'s own mark policy would refuse it** (attempt budget,
  floors, pending/confirmed): that policy is the stub's call — it burned the
  attempt and installed — and the stub and the firmware carry independently
  updated copies of those constants. Measured on the bench: a firmware built with
  `max_attempts = 3` refused the slot a stub built with 20 had just installed and
  mounted the *other* slot's app over its firmware. Not when the stub booted no
  slot: its newest boot-journal entry says so (slot 0xFF), and the record then
  still names the slot it installed last, which the stub has since refused too.
  Following it would mount a spent trial on every boot; the choice runs as usual
  instead.
- Versions: the stub identifies components by hash only and never reads a
  firmware version. The running firmware knows its own version as today
  (`omv.version_string()`, `os.uname()`) and reports it in the check-in; the
  release's firmware version and commit are in the trailer's JSON meta
  (`"firmware": {"version", "commit"}`) for the host and the server. The stub's
  own version comes from the record's `stub_version`: Python reads the record and
  never the stub binary.


## Boot journal

The install record says what is installed. The boot journal says what the stub decided on
the boots since: a slot refused, the firmware area repaired from the other slot, a flash
chip that needed a second reset. Without it those lines reach the stub's UART and nothing
else.

The journal is the second half of the install record's 4 KiB block, offset 2048 to the
end. The stub appends one 16-byte entry at the jump, and only when the boot was worth one:

- it installed, or
- an event happened (the table below), or
- the slot booted, the reason, or either slot's cause differs from the last entry.

A boot that finds what the last entry describes and does nothing writes nothing.

| Offset | Field | Meaning |
|---|---|---|
| 0 | `tag:u8` | `0x01`, this layout. An entry with any other tag is skipped |
| 1 | `slot:u8` | the slot booted (0 = A, 1 = B), `0xFF` when the stub booted none |
| 2 | `reason:u8` | why it booted: the install record's list, plus 5 (no slot verifies: the installed firmware runs) and 6 (nothing to boot) |
| 3 | `cause_a:u8` | why slot A was not the one booted; 0 when it verified |
| 4 | `cause_b:u8` | the same for slot B |
| 5 | `reserved:u8` | 0 |
| 6 | `seq:u16` | counts entries over the camera's life, wrapping |
| 8 | `events:u32` | one bit per thing that happened and is not one slot's fate |
| 12 | `crc32:u32` | over bytes 0–11. An entry that fails it is a torn write, and is skipped |

Causes: 0 ok, 1 read, 2 magic (an empty slot), 3 crc, 4 framing, 5 version, 6 size,
7 board, 8 components, 9 comp-bounds, 10 comp-window, 11 comp-overlap, 12 cert,
13 cert-alg, 14 cert-sig, 15 root, 16 sig, 17 epoch, 18 min-stub, 19 rollback, 20 status,
21 trial-failed, 22 body, 23 convert, 24 erased, 25 attempt-mark, 26 blob, 27 install,
28 install-verify, 29 lock-floor.

Event bits: 0 area-encrypted, 1 slot-converted, 2 clear-slot-erased, 3 area-scrubbed,
4 flash-reset-retry, 5 stray-fault (reserved: no stub sets it), 6 scrub-failed,
7 map-restore-failed, 8 journal-restarted, 9 journal-full, 10 unsigned-refused (secure boot:
no verified slot, so the installed firmware was not booted), 11 fuse-key-suspect (the RT1062's
key, as burnt into its fuses, does not look random; the camera uses it all the same).

- **The numbers are permanent.** A reason, a cause or an event bit is given once and never
  moved or reused; a new one takes the next free number. Nothing is keyed on the stub's
  version. A reader that meets a number it does not know names it `unknown-<n>`.
  `tests/build/test_boot_journal_c.py` holds the stub's C and the Python list together.
- **Step.** An entry takes a whole write unit: 16 bytes, or 32 on the H7's internal flash
  (a flash word is written once), where 16 bytes after each entry stay erased. That is 128
  entries, or 64. The journal ends at the first erased entry; a reader that does not know
  the step walks by 16 and stops at the second erased step in a row.
- **Installs erase it.** The block is erased by each install, with the record. The stub
  reads the journal before that and, at the jump, writes its last 8 entries back ahead of
  the install's own. A power cut between the erase and that write loses them: the next
  entry starts again at `seq` 0 with `journal-restarted` set.
- **Full.** The last entry that fits carries `journal-full`; later boots are not recorded
  until the next install makes room.
- **A journal that cannot be written never stops a boot.**
- **To the server.** The firmware reads the newest 8 entries once per boot and sends them
  in every check-in as `stub.journal`, each `[seq, slot, reason, cause_a, cause_b, events]`.
  The server keeps the last `seq` it has seen for the camera and writes one `device.boot`
  audit event for each entry after it, or for all of them when that `seq` is no longer
  among them. Audit events reach the account's webhooks.

## Stub image footer

The stub is flashed over USB and never updates itself. Its image carries a signature so
that the bootloader can check it under the project's root (see [The bootloader checks the
stub](#the-bootloader-checks-the-stub)). `build firmware` and `build stub` write
`<board>-stub.bin` as the stub's whole sector (up to the firmware's start in `boards.json`): the code,
0xFF padding, and a 512-byte footer at the sector's end. The stub itself never reads it.

```
[ stub code (image_size) ][ 0xFF pad ][ footer (512) ]
                                       ^ stub_max - 512
```

Footer, little-endian (`openmv_ota.ota.stub_footer`):

| Offset | Field | Meaning |
|---|---|---|
| 0 | `magic:4s` | `OMVS` |
| 4 | `version:u32` | `1` |
| 8 | `image_size:u32` | bytes of stub code from the sector start |
| 12 | `stub_version:u32` | the stub's `STUB_VERSION`, the value its install record carries |
| 16 | `product_id:u64` | the cross-flash guard the stub was built for |
| 24 | `reserved:u64` | 0 |
| 32 | `image_sha256:32s` | hash of the stub code |
| 64 | `certificate:160s` | the signing key's certificate, as in a trailer |
| 224 | `signature:64s` | the certified key's ECDSA over bytes 0..224 |
| 288 | `crc32:u32` | over bytes 0..288 |
| 292 | | 0xFF to 512 |

The key is the project's **factory** key, the one that signs the factory image the stub
is flashed with (`--factory-key` on `build stub` picks another; a `--dev` project's key
needs `--allow-dev-key`, as for every signing build). Verification is the trailer's
two-step check plus the hash: root over the certificate, certified key over the signed
region, SHA-256 over `image_size` bytes of the sector. `build inspect <board>-stub.bin`
decodes the footer and `build verify <board>-stub.bin` checks it against
`keys/root_keys.json`. A sealed stub is already its whole sector, so the
`stub ‖ 0xFF ‖ firmware` image for the FIRMWARE partition pads nothing before the firmware.

### The bootloader checks the stub

On the N6 the OpenMV bootloader that `build firmware` makes checks the stub's footer before
it jumps to it, on a chip that holds a secure boot key (the same `port_secure_boot` the stub
asks) or in a project with `[ota].secure_boot = "always"`. The firmware tree is not edited:
the check (`stub/common/boot_verify.c`) is built from the stub's sources with the stub's
keys header into one object, the build's board overlay adds that object to the bootloader's
link (`INPUT()` in `board_config.h`, under the guards only the bootloader's link script
defines) and turns the bootloader's jump target into a call to it (`OMV_BOOT_JUMP`). It runs
after the bootloader has handed back USB and memory-mapped the flash.

A stub the bootloader runs has a footer whose framing and CRC are good, whose certificate is
a **factory** certificate from one of the project's roots (an OTA, issuer or desk key does
not seal a stub), whose signature the certified key made, whose product id is this project's
(0 bakes no guard, as in the stub), whose `stub_version` is at least the `STUB_VERSION` the
bootloader was built with, and whose code hashes to what it names. Anything else and the
bootloader writes its own "stay in DFU" request (`OMV_BOOT_MAGIC_ADDR`, mirrored in the
board's `stub_config.h`; the build refuses a tree whose bootloader listens elsewhere) and
resets: it then waits in DFU, without its timeout, until a download ends with a reset. DFU
stays open on a closed chip; what it takes still has to verify. A chip without a secure boot
key jumps as it always has.

Where the board keeps a lock floor, the stub must also be the one the camera pinned, or one
certified at the lock floor's epoch or above (cause `stub-epoch`; [the stub
pin](#the-stub-pin)). Without that, a factory key the project had retired would still seal a
stub the bootloader runs, and a stub runs before everything else, keys and all.

Nor does it read anything back there. A DFU upload gives the host a partition as stored,
with nothing to unlock, so on a closed chip every upload is a short frame of four zeros, which
the host reads as the end of an empty partition, as the bootloader ends a real one. Not an
empty frame: the AE3's USB driver takes an empty control IN for the status stage and never
sends the data stage, so the host's read hangs and the bootloader takes no more requests while
it stays in DFU. The object takes
TinyUSB's upload callback (`tud_dfu_upload_cb`), and the overlay's `boot_config.h` renames
the bootloader's own, which the object calls on an open chip only. A tree whose bootloader
answers uploads some other way does not link.

Measured on the AE3 secure node (2026-12-15, a provisioned chip, its bootloader rewritten over
the SE-UART with the camera's keys kept). One USB session, caught at power-on, read block 0 of
each of the bootloader's eight alts twice: upload, status, abort. With the empty frame, the
first upload hung until the bootloader's DFU timeout (1.49 s) and every request after it
failed. With the frame, all sixteen came back as four zero bytes, status OK, dfuIDLE, in 14 ms.
Both times the firmware came up 4.4 s after power-on. dfu-util's read of alt 1 received 4
bytes and exited 0.

Measured on the N6 secure node (2026-12-07, an unfused chip, bootloader written with the
J-Link's flash download): built `always`, a stub with one signature byte flipped (its CRC
made good) and one with a code byte flipped each held the board in DFU for 30 s; the good
stub, written the same way, booted. Built as the fuses say, the bootloader booted the stub
with the bad signature: the gate read the chip as open.

A fresh N6 was then closed (2026-12-08: the table hash burned, locked and read back, then
DFT_DISABLE and the life cycle, word 18 = 0x1FF; the debug-lock fuse untouched), its
bootloader built as the fuses say. After a power cycle the ROM ran the signed bootloader
(its verdict in the scratch register: signature verified, which on a closed chip includes the
table against the fuse words, burned big-endian), the bootloader the stub and the stub the
firmware; the J-Link attached, halted the core and read memory. With the hash burned the gate reads the chip as
secure: the two bad stubs, written over DFU, each held the board in DFU for 30 s, and the good
stub booted.

What the ROM of that closed chip takes was measured with the good bootloader in the flash's
second slot (0x40000), where the ROM goes when it refuses the first: a bootloader with one byte
changed, an unsigned one and one signed whole with another table's keys were each passed over
for it (2026-12-09; the ROM's context gives slot 2).

Its debug port is open, though ST's manuals (RM0486 4.3.11, UM3451) have it shut on a closed chip
until signed code opens it. Held in the bootloader's DFU window from a power-on, before the
bootloader writes anything to the BSEC (BSEC_SCRATCHR0, which that code sets and only a power-on
clears, reads 0), BSEC_DBGCR already reads 0xB4B4B400 and BSEC_AP_UNLOCK 0xB4, and J-Link halts
the core. So `[ota].debug` does not decide it: the debug_lock fuses do (word 18, bits 22 to 25).

On a board that keeps the camera's private keys in flash, `build firmware` ends the bootloader's
own DFU partition at the key area, in the overlay's `boot_config.h`: an upload of it read the
keys out over USB, measured on the AE3 secure node provisioned, and no longer does there.

A closed N6's bootloader is written by the bootloader, over USB. With a boot ROM key table
`build firmware` also makes that partition writable. A new bootloader starts the camera over, as on
every board, so `flash bootloader` writes far enough to have the bootloader erase the 64 KiB block
the keys are in; it cannot write them, being past the partition's end. What is written there runs only if the ROM accepts its
signature. `flash bootloader --resident` downloads it to the one in the flash. When that one
does not run the ROM finds no bootloader it accepts and comes up in its own DFU (0483:df11), as it
does with BOOT0 held: `flash bootloader` sends it the same signed file to run from RAM, and
downloads to that. Measured on the closed N6 secure node (2026-12-09): both ways, the second eight
times running from a bootloader with its signature broken. J-Link does not attach while the ROM
is in its DFU.

ST's loader (OpenBootloader), which CubeProgrammer has the ROM load on an open chip, is unsigned,
and the closed one refused it. Signed with the project's key it ran, and gave the host the whole
flash part and the fuses over DFU. A file that does that on every camera a key signs for is
not one to make, so `build firmware` does not sign it.

On the RT1062 the bootloader is NXP's MCU flashloader as openmv_rt_bootloader keeps it,
which the ROM boots from flash at 0x60001000, with two hooks this package adds. The package
carries it as one relocatable object (`data/flashloaders/OPENMV_RT1060/flashloader.o`) and its
linker script, both rebuilt byte for byte by `source/build.sh` beside them from upstream at a
pinned commit, `source/bl_omv_hooks.patch` and an out-of-tree Makefile; `build firmware` links it with the same check, built for the RT, and wraps it
as the ROM boots it (an IVT and boot data, the code at 0x20002000):
`build/OPENMV_RT1060-bootloader.bin`, which the ROM-side `flash` ops write where the bundled
flashloader went. The flashloader asks two hooks (its `bl_omv_hooks.h`), weak in the object
and the check's in the link:

- `omv_sbl_app_ok`, before it jumps to the stub: the same footer check, and the vector table
  it jumps through (+0x2000) inside what the footer hashes. A stub that fails leaves it
  serving the host, without its timeout.
- `omv_sbl_command_allowed`, before each host command: on a closed chip, get-property,
  reset, and erase and write within the flash. Nothing that reads memory, runs code (execute,
  call), reaches RAM or a peripheral, or touches a fuse.

The gate is the stub's: the SRK hash fuses burned, or HAB closed (SEC_CONFIG[1]). The check
sits in the flashloader's `jump_to_application`, which every path to the stub goes through:
its wait for a host jumps on its timeout even when it found the application not ready.

Measured on the RT1062 secure node (2026-12-07, an unfused chip, everything written by the
CLI): the project's bootloader went on with `flash bootloader --resident` through the
bundled one, and a camera reset through it came back on USB in 5.8 s. Built `always`, a stub
with one signature byte flipped (its CRC made good) held the board in the bootloader, on USB
as the blhost device for as long as it was watched (60 s); get-property and reads of the stub
and the romfs answered, reads of RAM, the filesystem and the fuse controller, both fuse reads,
`call`, `execute` and `fill-memory` were refused (kStatus_SecurityViolation); `flash firmware
--in-bootloader` then wrote the good stub through it, and the camera booted.

The same chip was then closed (2026-12-08: the SRK hash burned, then SEC_CONFIG[1], debug
fuses untouched). Its first boot after `close` ended in the ROM's serial downloader: HAB logged
an SNVS engine failure at its entry, because a probe had been used on the chip since power-on.
After a power cycle with no probe the ROM ran the HAB-signed bootloader, the bootloader the
stub and the stub the firmware; HAB reported success, closed configuration, trusted state, no
event; and `flash firmware` through the bootloader wrote new firmware that booted.

A closed RT1062 recovered over USB runs only a RAM flashloader HAB authenticates. With HAB
keys, `build firmware` signs the same linked code a second time as the ROM's serial download
runs it (the IVT at 0x20001C00, the code at 0x20002000, as NXP's RAM flashloader has it):
`build/<board>-sdp-loader.bin`, which the ROM-side `flash` ops load in place of NXP's unsigned
one. On a closed chip its command filter also takes the two commands that set the flash up
from RAM: `fill-memory` of one word at 0x2000 (ITCM, which the flashloader neither runs from
nor keeps data in) and `configure-memory` of the FlexSPI NOR from that word. Measured on the
closed RT1062 secure node (2026-12-08), entering the ROM's serial download from the firmware
(the ROM API's `runBootloader`, 0xEB110000) so no probe had touched the chip: NXP's unsigned
flashloader was written and its jump refused (the ROM stayed in serial download, HAB status
0x33333333); the signed one ran and answered; `fill-memory` and `configure-memory` passed at
0x2000 and were refused elsewhere, as were reads of RAM; and `flash bootloader` through it
erased and rewrote the FCB and the bootloader, after which the camera booted with HAB's verdict
a success with no event.

On the AE3 the SE checks the bootloader: `build firmware` signs its TOC entry with the
project's Alif keys (`project keys rom`). Measured on the AE3 secure node (2026-12-08, DM life
cycle, HBK1 blank, SE firmware 1.104), with TOCs written over DFU (alt 4) and the board then
power-cycled (a reset of the main core alone does not make the SE read the TOC again): the
stock TOC rebuilt from the board's own images matched it but for its signatures; the same TOC
with the bootloader's entry signed by the node's keys booted; one signed over a bootloader one
byte different booted nothing, the SE listing the entry unverified and the main core not
started, and the board came up on its SE-UART, through which the good TOC went back. The SE
enforces signatures, and the root's hash, only once a chip is provisioned (its SE life cycle),
which also closes its debug port.

The SE does not check the stub: on the same node, a TOC with a signed entry over the stub's 32
KiB booted with that entry signed over a stub one byte different, whether the entry only named
the region or had the SE load it into RAM; only a failed entry the SE boots (HP_BOOT) stops it.
So the AE3's bootloader checks the stub, as the N6's does, gated on the SE's life cycle: the
check (`stub/ports/alif/secure_gate.c`, linked into openmv's bootloader) brings the
bootloader's SE services up again after it has shut them down for the jump, asks the SE for its
device data, and treats any life cycle past DM (or none read) as closed. It leaves the answer
for the stub in the HP core's DTCM past the stub's RAM (0x200FFFF8), which the stub reads for its
own gate: on a closed chip the SE runs only a bootloader the project signs, so nothing else
runs before the stub to write that word.

Measured on the secure node, still in DM with SE firmware 1.104. The bootloader went in over
the SE-UART with the Alif toolkit that matches that firmware, which writes only the images it
is given (`flash bootloader` updates the SE firmware first, to 1.112); the firmware and the
factory slots went in over its DFU with `flash firmware` and `flash factory`. It boots the
stub, the stub boots slot B, and the firmware reads 0x4F4D4C01 at 0x200FFFF8 ("OML", DM) and
still reaches the SE (`alif.info()`). A bench build of it that took DM for SE, never kept,
left 0x4F4D4C05: it booted the signed stub, which booted the signed slot; with one bit of the
stub flipped (an interrupt vector at 0x200, inside the signed image) it held in DFU, 45 s and
counting against its usual 1.5 s window, until the good stub went back over that DFU.

The stub's gate, on the same node with no slot that verifies (slot B's app body damaged, slot A
blank) and the flash unchanged between boots: under the bootloader that leaves 0x4F4D4C01 the
stub ran the installed firmware (boot journal reason 5), and under the bench build it booted
nothing and logged the refusal (reason 6, event 0x400). The bootloader's DFU window comes first
on every power-on, so a camera that refuses this way is still recovered over USB.

What a provisioned SE does with the rest of the TOC (Alif's toolkit guide, v1.112): secure boot
is mandatory, with an error for an entry that is not signed, and the chip's firewall is on, so
that a core reaches only the memory and peripherals the TOC's DEVICE entry opens. openmv's AE3
device config opens nothing, which makes no difference before provisioning. So with the project's keys `build firmware` signs the
DEVICE entry as well, with the rules Alif ships (every master, all of the SRAMs and peripherals:
what a chip that is not provisioned allows), and leaves out the HP and HE images' `deferred`
entries: the SE skips those, the firmware starts the HE core by address
(`se_services_boot_cpu`), and an update replaces the images they name. Measured on the secure
node (2026-12-09, DM): the SE listed the unsigned DEVICE entry as skipped (`s`) and the signed
one as verified (`V`), with regions in firewall components 4, 5, 11 and 12 that the stock TOC
does not set up; under them the camera booted, and its sensor's DMA, Wi-Fi, flash and HE core
worked.

Provisioned (2026-12-09, SE firmware 1.112, HBK1 the node's own), the same node runs on those
rules, the HE core still starts by address, and the bootloader leaves 0x4F4D4C05 for the stub. A
TOC signed whole with another root's keys, one whose bootloader entry is not signed, and one
whose bootloader signature is damaged each booted nothing; a stub one bit different held the
bootloader in DFU. J-Link, which attached before, finds the debug port and no core behind it. A
debug request signed with the node's keys over the SE's challenge opens it until the next reset;
one with a damaged signature does not.

The way back from a TOC that does not boot is the SE-UART, where the board then comes up, and
there a provisioned SE takes only signed writes. So `build firmware` leaves a signature beside
each image `flash bootloader` writes (the bootloader, the blank key area, the TOC): Key1, Key2
and a content certificate, as Alif's `app-sign-image` makes them, which `flash bootloader` sends
with the toolkit's `-a`. A chip that is not provisioned checks what it is sent, so this is
measured on the secure node: with the TOC's bootloader signature damaged the board came up on its
SE-UART, `flash bootloader` (but for its update of the SE firmware, left out) wrote all three,
and the board booted; with one image's signature altered the SE refused that image. The toolkit
exits 0 on that refusal, and 1 on the write that went well (the board boots, and its bootloader
takes the USB port from the SE-UART), so the flash reads what it printed. SE firmware 1.112 does
not answer at the 55000 baud the toolkit opens the port at, so a run it never answered is tried
again at 57600.

Provisioned, the node took the three signed images the same way. An unsigned write is refused
before any of it is written (`ISP_NOT_ALLOWED`). A write with a signature that is the project's
but another image's is refused after: the bytes are in the MRAM by then. What boots is checked
from there on, so it does not run as the bootloader or the stub. The write blanks the key area,
and a closed stub boots nothing it cannot verify, so a provisioned camera's app does not start
again until `flash factory` writes it one.

The H7 Plus and the Pure Thermal (STM32H743) have no boot ROM that checks anything and no fuse
for a key. Their gate is readout protection (`stub/ports/stm32/secure_gate.c`): closed at any
RDP level but 0 (0xAA in `FLASH_OPTSR_CUR` bits 15:8), which `flash lockdown --step close` sets
to level 1. Level 1 is an option byte: the debug port and the ROM's DFU no longer reach the
flash, to read it or to write it, and going back to level 0 erases the whole flash. That keeps
the bootloader the project's only because the bootloader keeps itself: its DFU partition is
read-only and ends at the camera's keys. The stock bootloader writes any stub over DFU and jumps
to it, so a stub that read the keys out would run on a locked chip; the one `build firmware`
makes there checks the stub as the N6's does (`STUB_BOOT_MAGIC_ADDR` in the boards'
`stub_config.h`, where their bootloader listens), and on a closed chip gives out nothing over
DFU. The stub reads the same option byte, and on a closed chip boots only a slot it verified.
`close` refuses a camera whose bootloader is not the project's (the camera hashes as many bytes
of its flash as the project's bootloader has), and `--step open` takes level 1 back from the
ROM's DFU: dfu-util's read-unprotect, then a read of the flash's first bytes, which the ROM
gives only on an open chip and which must come back erased.

The M4 (STM32F427) has the same gate, in `FLASH_OPTCR` (where the RDP byte, the option lock and
the start bit share one register, and a new level protects from the next reset), and no stub.
Its bootloader jumps to whatever firmware DFU wrote, so a check of what it wrote would have
nothing to check with. On a closed chip it writes nothing over DFU instead: the bootloader an OTA
build makes for it links `stub/common/boot_gate.c` (built from the stub tree, which has a board
directory for the M4 with only that gate and the lockdown in it), which takes TinyUSB's download
and upload callbacks, answers a download with errWRITE and an upload with nothing, and calls the
bootloader's own, renamed in the overlay's `boot_config.h`, only on an open chip. The build reads
TinyUSB's object afterwards for both callbacks, as it does for the upload alone on the others. A
locked M4 changes only through its firmware until `--step open`. Its firmware links the device
lockdown too, with three channel copies: its CCM holds the data, the stack and the heap, and had
some 370 bytes to spare.

### The firmware refuses the REPL and script injection

Secure boot decides what a camera boots. It says nothing about what the firmware, once booted,
does for whoever holds the USB cable, and OpenMV's firmware offers two ways to run code of
theirs: the REPL on its serial port (friendly, raw and raw-paste: all of Python, which reads and
writes any memory), and the IDE protocol (`protocol/omv_protocol.c`), whose host writes a script
into the stdin channel (`CHANNEL_WRITE`, or the channel's `STDIN_EXEC`, `STOP` and `RESET`
ioctls) and has it run. A closed camera's firmware shuts both: an object `build firmware` links
into the firmware (`stub/common/lockdown.c`, built from the stub's sources with the port's
`secure_gate.c` by the stub Makefile's `lockdown` target, for every board whose port reads its
fuses), under the linker's `--wrap` of four of the firmware's symbols:

- `pyexec_friendly_repl` and `pyexec_raw_repl`: on a locked camera the wrapper resets the board
  instead. An app that ends, or dies on Ctrl-C, starts the camera over; mpremote's raw-REPL
  handshake does the same.
- `omv_protocol_init_default`, which registers the firmware's default channels: the wrapper lets
  it, then registers over the stdin channel's slot a copy with `write`, `ioctl` and `exec`
  cleared and the write flag off. `omv_protocol_register_channel`, for a channel the firmware or
  the app adds later: the same copy, from a fixed pool of eight (`OMV_OTA_LOCKDOWN_CHANNELS`; a
  full pool refuses the channel). A channel with nothing to strip (stdout) is registered as it
  is, and one registered again (`protocol.init` registers the default channels a second time)
  shares the copy it already has: the firmware's own channels take three copies, and the pool
  costs ~700 bytes of RAM, where one copy per registry slot (32) overflowed the H7 Plus's SRAM1
  by 1.3 KB. The transport channel, which the protocol itself reads and writes through, is
  passed through whole. A host's reads (the frame
  buffer, stdout, channel lists and statistics) answer; its writes and ioctls get
  `STATUS_INVALID`. `SYS_RESET` and `SYS_BOOT` are system commands the parser handles itself
  and are left alone: a reset starts the app over, and the bootloader a closed chip boots into
  writes only signed images and reads nothing back.

On an open camera every wrapper calls straight through to the symbol it wraps. What stays on a
locked camera: the `/flash` drive, whose `boot.py` and `main.py` are not run (the firmware's
frozen `boot.py` runs the app from `/rom`), and everything the cloud SDK does over the network.

"Locked" is `port_secure_closed()`, a read beside the stub's gate in each port's `secure_gate.c`:
the N6's fuse word 18, bits 3:0 (the life cycle, which `flash lockdown --step close` burns), the
RT1062's SEC_CONFIG[1], the AE3's SE life cycle past DM, each failing closed when it cannot be
read, and the STM32H743's and the M4's readout protection at any level but 0. Not `port_secure_boot()`, which the stub's gate also takes on the key hash alone: with the
hash burned and the ROM still open, whoever holds the camera reflashes it with firmware of their
own, so a lockdown there protects nothing, and `flash lockdown` has its `close` step still to run
over the REPL. So `close` is the last command a camera takes over its REPL, and `--step status`
reads a camera that is not yet closed. `[ota].lockdown = true` builds the object with
`OMV_OTA_LOCKDOWN_FORCE`, which answers locked on any chip: the bench path, apart from
`secure_boot = "always"`, so a bench can test secure boot with its REPL and the lockdown without
fuses.

The link: the overlay's `board_config.h` adds `INPUT(lockdown.o)` under the guards only the
firmware's link script defines (`LINKER_SCRIPT`, not `BOOTLOADER`: the bootloader keeps its own
protocol), and the `--wrap` flags ride on one hook in the tree, `LDFLAGS +=
$(OMV_OTA_EXTRA_LDFLAGS)` in each port's makefile, which `build firmware` carries as
`firmware_carry/openmv/lockdown-ldflags-hook.patch` until it is upstream (the ports set `LDFLAGS`
with `=`, so the overlay cannot append to them). An unreferenced `__wrap_` function is dropped by
`--gc-sections`, so the build reads the final ELF for all four names: a tree whose link went
around the object fails there.

`flash` asks a running camera for its bootloader over the protocol first (`SYS_BOOT`, framed as
the firmware checks it: the sync word, a CRC16 over the header, after a `PROTO_SYNC`), then over
the REPL as before; a locked camera takes the first and is reflashed, erased and read (nothing)
like an open one.

Measured on the N6 secure node (2026-12-11; the chip closed on 2026-12-08, its firmware built as
the fuses say, with `debug = "open"`), over the protocol on its USB serial port. Before, with the
firmware it had: `mpremote exec` answered, and `CHANNEL_WRITE` of a script to the stdin channel,
then its `EXEC` and `STOP` ioctls, were each acknowledged. `flash factory` wrote the new firmware
and factory image (2 min 41 s) and the camera booted. After: `SYS_INFO`, `CHANNEL_LIST` and the
stdout channel's `CHANNEL_SIZE` answered with their data; the channel list showed stdin's write
flag gone (flags 0x06 before, 0x04 after); the same `CHANNEL_WRITE`, `EXEC` and `STOP` were each
refused with `STATUS_INVALID`. `mpremote exec` got `Input/output error` from a port that had gone:
the camera reset, passed through its bootloader's DFU window and was back on USB running its app
within 3 s. `flash firmware`, which asks over the protocol, put it in its bootloader and wrote
the firmware (18 s), and it booted.

The same on the RT1062 secure node (HAB closed 2026-12-08) and the AE3 secure node (provisioned
2026-12-09), each built as its fuses say, the same day: before, the REPL answered and the script
was taken; after `flash factory` (4 min 11 s through the resident bootloader on the RT1062, 3 min
51 s over DFU on the AE3) the reads answered, stdin's write flag was gone, the three injection
requests were refused with `STATUS_INVALID`, and `mpremote exec` got `Input/output error` from a
port that had gone, the camera coming back through its bootloader (the RT1062's resident
bootloader, the AE3's DFU window) and running its app. `flash firmware` over the protocol
landed on both: the RT1062's catcher claimed the resident bootloader it was sent into (53 s in
all; the camera was back on USB within a minute), the AE3 took both cores' images over DFU
(23 s) and booted. On the AE3 the gate is the bootloader's note of the SE life cycle in the HP
core's DTCM, which the firmware still finds.

## Stub algorithm

1. Read both slots' trailers; parse; verify certificate + signature; check product
   id, epoch floor, version floor; check every component's destination is inside
   the install window. Discard any slot that fails.
2. Pick: a `pending` slot with attempts left → burn an attempt, it is the target.
   Else the `confirmed` slot. Else: whatever is installed, if the install record
   verifies; else stop, blink, log over the debug UART (recovery needs USB).
3. If the install record does not match the target's components: verify each
   blob's hash, erase the destinations, decompress into them (sector by sector,
   skipping sectors that already match), write the install record. Then hash the
   installed components as the firmware will read them, through the memory map;
   an area that does not hash is not jumped into, and the next slot is tried.
4. (Planned: if the chosen slot's trailer has `wdt_en` set, arm that watchdog. The stub
   does not do this yet.)
5. Reset peripherals/clocks to reset state, set VTOR, jump.

Failure cases: an ECC fault reading a torn flash word (STM32H7) is caught and
treated as "corrupt → reinstall". A bad blob fails verification before anything is
erased.

## Per-board flash maps

### OPENMV_N6 (first target)

External flash, XIP at 0x70000000. Partitions fixed by our bootloader
(`boards/OPENMV_N6/boot_config.h`):

| Partition | Range | Today | With the stub |
|---|---|---|---|
| BOOTLOADER | 0x000000–0x080000 | OpenMV bootloader | unchanged |
| FIRMWARE | 0x080000–0x400000 (3.5 MB) | firmware | stub @0x080000 (64 KB budget) · install window 0x090000–0x3FF000 · install record @0x3FF000 |
| FILESYSTEM | 0x400000–0x800000 | `/flash` | unchanged |
| ROMFS0 | 0x800000–0x2000000 (24 MB) | A/B, 12 MB each | A/B, 12 MB each, ~1.05 MB of each now the firmware blob |

The stub reuses the bootloader's XSPI flash driver (16-byte write unit on the
octal-DTR part; memory-mapped reads only outside programming).

The install window is ciphertext at rest: the stub derives a key from the chip's
hardware key, has the memory cipher engine in front of the flash decipher the
window, and encrypts what it installs
([flash-encryption.md](flash-encryption.md)). `boards.json` marks such a board
with `"encrypted": true` in its `stub` entry; a board that encrypts only its slots
(the AE3, the H7 Plus, the Pure Thermal) carries `"slots_encrypted": true`.

Provisioning over USB: `build firmware` emits the stub beside the firmware (sealed
with its [footer](#stub-image-footer), so `<board>-stub.bin` is the whole sector), and
`flash firmware` / `flash factory` download `stub ‖ 0xFF ‖ firmware` as one image
to the FIRMWARE partition (`<board>-firmware-with-stub.bin`) — the firmware is linked
to run behind the stub, so neither is flashable alone.

### STM32H7 boards (OpenMV Cam H7 Plus, Pure Thermal; Arduino Portenta H7, Giga, Nicla Vision)

Firmware in the internal flash (2 MB, two banks of eight 128 KB sectors), ROMFS on
the QSPI part the firmware memory-maps at 0x90000000. The bootloader (ours on the
OpenMV boards, Arduino's MCUboot on theirs) jumps to 0x08040000 and that cannot
move, so the stub takes that sector and the firmware moves up one. The sector
below it, the internal filesystem's, is unused on every one of these boards (the
filesystem is on the QSPI part), so the firmware gets it back as a **second text
region**: the stub's install window spans both, with the stub's own sector refused
in the middle.

| Area | Range | Today | With the stub |
|---|---|---|---|
| BOOTLOADER | 0x08000000–0x08020000 | bootloader (+ the soft-SE key area in its last 4 KB) | unchanged |
| FFS | 0x08020000–0x08040000 | unused (filesystem on QSPI) | the firmware's second text region, component 2 |
| FIRMWARE | 0x08040000–0x08200000 (1792 KB) | firmware | stub @0x08040000 (one 128 KB sector) · firmware 0x08060000–0x081FF000 (1660 KB), component 1 · install record @0x081FF000 |
| ROMFS0 | QSPI 0x91800000, 8 MB (H7 Plus/PT) · 0x90B00000, 4 MB (Arduino) | A/B | A/B, ~1 MB of each now the firmware blobs |

1660 + 128 KB is 4 KB less than the stock window, so no board drops a feature.
The record takes the last 4 KB of the last sector, as on the N6; `firmware_max`
stops short of it. Erase block 128 KB, write unit one 32-byte flash word
(`STUB_WRITE_UNIT`). A flash word whose programming was cut short reads back as a
double ECC error: the stub's NMI/BusFault handlers count it and the read fails,
so a torn record or firmware block is "corrupt" and installs again.

**The second region is the tool's doing, not the firmware's.** `build firmware`
runs the firmware's own build with FLASH_TEXT sized for both regions together (that
link only measures), then reads the linker map it produced, packs whole
objects (text + rodata) into the 128 KB biggest-first with a 2 KB alignment
margin, never the startup objects, and re-runs the build's own link command (the
one `make -n` prints) with the generated linker script plus a `FLASH_TEXT2`
region and a `.text2` output section ahead of `.text` that claims those objects.
The ELF is cut in two: `<board>-firmware.bin` (the main window) and
`<board>-firmware-text2.bin` (the region); `build romfs` lists both as
components, `flash` writes the second to its own partition or address. A board's
table may name object patterns to place first or never move (`text2.prefer` /
`text2.exclude`); none does today. Branch range covers the whole 2 MB and both
regions are the same flash, so correctness does not depend on the choice.

The stub keeps the QSPI in indirect mode throughout (there is no memory map to
inherit: both bootloaders leave the controller reset), 1-line commands at
≤ 40 MHz, 4-byte addressing on the 32 MB part, and resets the chip and the
controller before the jump — the state the firmware's own driver starts from. It
runs from AXI SRAM with the small buffers in DTCM; the D-cache stays off (the
install reads back what it just programmed). The head disables the MPU and the
caches before the copy to SRAM, since MCUboot does not hand over with them off.

Before the controller's first use the stub runs PLL2 for a millisecond when it is off, then
turns it off again and restores its registers. The firmware clocks the controller from PLL2.
A system reset turns PLL2 off and sets the controller's kernel-clock selector
(RCC `D1CCIPR.QSPISEL`) back to the bus clock at once, and the selector lets go of its old
input only on that input's own edges. When none are left it never finishes the switch: the
controller has no clock, an instruction never shifts out, `BUSY` stays set, and a peripheral
reset changes nothing, although every register reads as it should. On the Portenta that
happened on 4 of 65 resets of the running firmware. Of the recoveries tried on a wedged boot
(the data pins as the firmware sets them, the sample shift, memory-mapped mode entered and
aborted, a chip-select pulse, the controller off and on, another clock asked of the
selector) only PLL2 running again brought the flash back, and it stayed back with PLL2 off.
With the pulse: 0 of 120.

Measured (stock firmware text): H7 Plus 1811 KB, Portenta/Giga ≈ 1760 KB, Nicla
1722 KB with the OTA additions (76 KB: 45 KB of frozen Python, the ECDSA and
key-store modules, the mbedtls speed options). All fit the two regions together;
`build romfs` refuses a release whose firmware does not.

### OPENMV_AE3 (Alif Ensemble E3)

Two Cortex-M55 cores with their firmware in the on-chip MRAM (5.5 MB, memory-mapped
at 0x80000000, written in 16-byte lines, **no erase**), the ROMFS slots on the OSPI
part the firmware maps at 0xA0000000. Our bootloader runs on the HP core and jumps
to 0x80020000; the HE core is started later by the HP firmware
(`openamp.RemoteProc(0x80320000).start()`, through the Secure Enclave), so the HE
image is just bytes at a fixed address until then.

| Partition | Range | Today | With the stub |
|---|---|---|---|
| BOOT | 0x80000000–0x80020000 | bootloader (+ the soft-SE key area in its last 4 KB) | unchanged |
| HP | 0x80020000–0x80320000 (3 MB) | HP firmware | stub @0x80020000 (32 KB) · HP firmware 0x80028000–0x80320000 (3040 KB), component 1 |
| HE | 0x80320000–0x8047E000 (1400 KB) | HE firmware | HE firmware 0x80320000–0x8047D000 (1396 KB), component 2 · install record @0x8047D000 |
| ROMFS1 | 0x8047E000–0x8057E000 | the HE core's romfs | unchanged (the main core writes it, as today) |
| ROMFS0 | OSPI 0x800000–0x2000000 (24 MB) | A/B, 12 MB each | A/B, ~1.3 MB of each now the two firmware blobs |

The install window spans both partitions, the stub's own 32 KB refused at its start.
The record takes the last 4 KB of the **HE** partition — the last install window —
so `boards.json` names it (`stub.record`) instead of the "sector after the firmware
window" default; the HE component is `stub.coprocessor` (`dest`, `max`), packed
from the build's `firmware-M55_HE.bin` as the AE3's `flash.file` map names it, the
HP image from `firmware-M55_HP.bin`. The two text windows are relinked the same
way as everywhere else: the relink finds the `OMV_FLASH_ORIGIN` define whose value
is the stub's origin (the HP core's; the HE core's keeps 0x80320000) and moves it
up with the length that follows.

MRAM has no erase blocks: `STUB_FLASH_BLOCK` is 4 KB, the granularity the installer
compares and programs at, and an "erase" writes 0xFF (so the record's sector is
really gone before an install and the last partial block really pads with 0xFF).
Each 16-byte line is two 64-bit stores back to back with interrupts off — an
interrupt between the two wedges the MRAM controller and only a power cycle
recovers (Alif's driver note; the fleet found it in the coprocessor-romfs write,
PR #90). The stub maps the MRAM write-through, so the stores reach the array in
order and nothing sits dirty in a cache; the firmware programs it the same way.

The slots are read through the OSPI controller in 1-line SPI (READ 0x13 / PAGE
PROGRAM 0x12, 4-byte addresses, 50 MHz), after a hardware reset of the part — the
bootloader's driver, and the state it leaves the part in. The stub never uses the
XIP window, and erases the part only when it converts a factory slot to ciphertext: status
marks are 16-byte programs. Before
the jump the controller is turned off and the part reset again, as the bootloader
does; the firmware's own driver brings up octal DDR XIP from there. The stub runs
from SRAM0 with its data in DTCM and the decoder in SRAM1, caches on (the
bootloader hands over with them on), and gives the firmware the bootloader's MPU
view back (the MRAM read-only, one region).

Debug UART ids follow `machine.UART` (1, 3, 4, 5; the HIL's marker UART is 1,
P0_5), the watchdog id 0 is the HP core's (`WDT_HP`, counting the 400 MHz core
clock: at most ≈ 10.7 s, which `machine.WDT` refuses to exceed and the stub clamps
to). Every reset the firmware can cause — `machine.reset()`, the watchdog's NMI
handler, the bench's nRST — goes through the Secure Enclave and resets the whole
SoC, HE core included, so the stub never rewrites an HE image a running HE core
is executing.

Measured: stock HP image 2.90 MB, HE 1.15 MB; with the OTA additions (~76 KB, HP
only) both fit their windows with room.

### OPENMV_RT1060 (i.MX RT1062)

One 16 MB QSPI NOR part on FlexSPI, memory-mapped at 0x60000000 (XIP) and holding
everything: the boot chain, the firmware, `/flash` and the ROMFS slots. The chip's
ROM reads the FCB at the start of the part and runs NXP's MCU bootloader from
0x60001000 (the "SBL" `flash factory --provision` writes); the SBL checks the vector
table at **0x60042000** — the FLASH_ISR slot of a firmware image laid out from
0x60040000 (FCB copy at +0, IVT at +0x1000, vectors at +0x2000, text at +0x3000) —
and jumps to it with the caches on, the MPU off and interrupts enabled.

| Region | Range | Today | With the stub |
|---|---|---|---|
| FCB + SBL | 0x60000000–0x60040000 | ROM config block, MCU bootloader | unchanged |
| FIRMWARE | 0x60040000–0x60400000 (3.75 MB) | firmware image, vectors at 0x60042000 | stub region 0x60040000–0x60050000 (64 KB; its head at 0x60042000, the 8 KB before it blank) · firmware 0x60050000–0x603FF000 (3772 KB, same internal layout, vectors at 0x60052000) · install record at 0x603FF000 |
| /flash | 0x60400000–0x60800000 | FAT | unchanged |
| ROMFS0 | 0x60800000–0x61000000 (8 MB) | A/B, 4 MB each | A/B, 4 MB each, ~1.1 MB of each now the firmware blob |

The stub region starts where the image started, so the board table's `origin` is
0x60040000 and the stub binary begins with 8 KB of 0xFF (`.flash_pad`, the FCB and
IVT slots the SBL never reads); the composed `stub ‖ pad ‖ firmware` image is
written at 0x60040000 by `blhost` exactly as the bare firmware was. The relink moves
**two** origin defines: `OMV_FLASH_APP_ORIGIN` (the image, found by value) and
`OMV_FLASH_TXT_ORIGIN` (its text, 0x3000 in), the general rule being that every
`OMV_FLASH*_ORIGIN` inside the stub's old span moves with the image, keeps its
offset, and gets a LENGTH that ends at the firmware window's end. The stub jumps to
`STUB_FIRMWARE_ADDR` = install start + 0x2000, sets VTOR there and takes the
firmware's own stack pointer from its table, as the SBL does.

**Remap vs copy, settled: copy.** The RT1062 does have FlexSPI address remapping
(IOMUXC_GPR30–32), but the slot holds the firmware LZMA-compressed, so there is
nothing to remap execution onto; and one install model for every board is worth
more than a copy saved on one. (Remap would only pay with uncompressed blobs, which
would cost ~1 MB of each slot.)

Flash is programmed through the chip ROM's FlexSPI NOR driver (`fsl_romapi`, a table
of function pointers in the ROM) fed the FCB the ROM itself booted from — the one
configuration known to describe the part — brought up on the first erase or mark and
never on the fast path. Erase unit 4 KB (one sector, `STUB_FLASH_BLOCK`), page 256 B;
a 16-byte status mark is a page program padded with 0xFF, which clears no bits
around it. Each operation runs with interrupts off from OCRAM, then flushes the
controller's AHB read buffer and the D-cache lines over the range. The stub lives in
OCRAM2 (0x20200000, a fixed 512 KB bank: code, data, stack, the decoder's 348 KB)
and never touches the FlexRAM banks, whose partition the firmware's own reset
handler rewrites. The head turns the D-cache off before the copy to OCRAM (the
default map has it write-back: a copy left dirty in the cache is not what the
I-cache fetches), `port_init` turns both caches on again, and the jump hands the
firmware caches off and clean, as the SBL does.

Debug UART ids follow `machine.UART` (1 = LPUART1 on P4, the HIL's marker UART;
0 = LPUART3), clocked from the 24 MHz oscillator so they work whatever PLL state the
SBL leaves. Watchdog id 0 is WDOG1: half-second units, 0.5–128 s; its enable and mode
bits are write-once, and the stub writes the same values `machine.WDT(0)` does, so
the firmware's own `WDT()` later just reprograms the timeout. `machine.reset()`
and a WDOG1 bite reset the whole chip through the SRC, so every boot comes through
the ROM, which re-reads the FCB and reinitialises FlexSPI from scratch: the stub
always finds the controller as the ROM left it (no "part left in another mode"
case, unlike the STM32 boards' QSPI).

### Others

- **OPENMV4 (H7, no QSPI), OPENMV3, OPENMV2:** ROMFS in internal flash — no room
  for a firmware blob. Stay on app-only updates.

## Open questions

1. (settled: desk-key certification, see Trailer v4)
2. (settled: RT1062 copies like every other board; see its section)
3. Write-protect the stub's sector? (little gain: MicroPython cannot easily write
   internal flash)
4. Monotonic counter in the SE050/ATECC608 for the version/epoch floor — later.
5. (settled: LZMA1 via LzmaDec, 256 KB dictionary)
6. (built: the stub's per-board UART/WDT ids are in each board's `stub_config.h`)
7. IWDG stop/standby freeze option per chip, for products that deep sleep.

## Work plan (done)

1. Settle the formats here (trailer v4, certificate, marks, install record).
2. Tool: trailer v4 codec + component packing + LZMA blob + fit check +
   certificate issue/verify (`src/openmv_ota/ota/trailer.py`,
   `src/openmv_ota/build/romfs.py`, `src/openmv_ota/project/keys.py`); `boot.py`
   reads v4 and the install record. Host tests at 100 % coverage.
3. N6 stub: flash driver from the bootloader, verify (p256-m + SHA-256), LzmaDec,
   install, debug UART. Bench-tested on the N6 with nRST pulsed mid-install.
4. HIL: trial/revert/reinstall legs on the N6; bad signature; revoked epoch; old
   stub given a newer `min_stub`.
5. Server: nothing new beyond serving the bigger image; check-in reports stub
   version and installed component hashes.
6. AE3, RT1062, then the H7 boards.

## Verification

- Host: `pytest` (100 % coverage gate) + `ruff check .` in openmv-ota; round-trip
  tests of pack/parse for trailer v4 and certificates, and `boot.py`'s slot
  selection from the install record.
- Bench (N6): install from slot B, confirm, revert after a failed trial, reinstall
  after a corrupted firmware area, nRST pulsed at random points mid-install, 50+
  cycles each without a brick.
- HIL: the legs in work-plan step 4 on the N6 node, green before the next board.
