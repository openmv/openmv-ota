# Device keys

Every camera that has keys holds two P-256 private keys that never leave it:

- the **identity key**, which signs. A signature from it proves which camera is talking;
- the **exchange key**, which only does ECDH. With it a server can wrap something that only
  this camera can open.

One key, one job: the identity key never does ECDH and the exchange key never signs.

Where the keys live depends on the board. Some boards have a **hard secure element**, a
separate chip that holds the keys and does the signing and the ECDH itself. The rest have a
**soft secure element**: the camera keeps the keys in its own flash and the firmware's mbedtls
does the cryptography. Both look the same to code on the camera, through `openmv_ota.se`.

## Per board

| Board | Kind | Identity key | Exchange key |
| --- | --- | --- | --- |
| OpenMV Cam RT1062 | hard: NXP SE050 | NXP's factory key `0xF0000000`, with NXP's certificate at `0xF0000001` | `0x4F4D0002`, generated on the chip |
| Arduino Nicla Vision, Portenta H7 | hard: NXP SE050 | as above | as above |
| Arduino Giga R1 | hard: Microchip ATECC608 | slot 2, generated on the chip | slot 3, generated on the chip |
| OpenMV Cam M4, M7, H7, H7 Plus, Pure Thermal | soft | the key area at the end of the boot partition | the same record |
| OpenMV Cam N6 | soft, sealed by the chip | the key area in the boot partition of its NOR flash | the same record |
| OpenMV Cam AE3 | soft | the key area in MRAM, past the bootloader | the same record |

On the SE050 the exchange key's policy allows key agreement and reading its public half only:
it can't sign, and it can't be deleted or regenerated. The factory identity key can't be
erased either.

## On the camera

```python
from openmv_ota import se

keys = se.open()                  # None on a board without keys
keys.public_key()                 # 65 bytes, 04 || X || Y: the identity key
keys.certificate()                # the chip maker's DER certificate (SE050), or None
keys.sign(digest)                 # DER ECDSA over a 32-byte SHA-256 digest
keys.random(32)                   # bytes from the hardware RNG
keys.ecdh_public_key()            # 65 bytes: the exchange key
keys.ecdh(peer)                   # 32 bytes: the ECDH secret with a peer's public key

blob = se.seal(data, aad=b"records")    # bytes only this camera can open (see "Sealing data")
data = se.unseal(blob, aad=b"records")  # ValueError if altered, or not this camera's
```

`se.open()` only reads. On a camera that was never provisioned it raises `NotProvisioned`, and
on damaged keys it raises `OSError`. An application never creates keys, and a camera in the
field never changes its identity on its own: it either has its keys or it fails.

This code is part of the firmware, not the romfs: recovery runs when the romfs is gone, and it
uses the camera's keys too. The firmware carries only the module for the board's own kind of
keys (one chip driver, or `soft`), about 3.5 KB. `openmv_ota.se` is that module under the name
applications use; on a board with no keys, `se.open()` returns None.

### When a reset interrupts the chip

A camera that resets in the middle of an exchange with its secure element (a watchdog, or a
reset button pressed while it signs a check-in) can leave the chip refusing to answer until its
power is cut. Each board handles it without anyone at the camera:

- **Portenta H7 and Nicla Vision (SE050):** the chip has an enable pin, and the camera cuts its
  power every time it opens the keys.
- **OpenMV Cam RT1062 (SE050):** the chip has no enable pin, but a deep sleep cuts its power.
  When boot finds the chip not answering, the camera deep sleeps for 2 seconds and boots again.
  It does this before an update's trial boot is counted, so the extra boot costs the trial
  nothing, and only once: if the chip still does not answer, the camera runs without its keys
  and `se.open()` raises `OSError`. A boot that a deep sleep started (the application's own
  included) is never checked: the sleep has just cut the chip's power. After a recovery,
  `machine.reset_cause()` reports `machine.DEEPSLEEP_RESET`; the warning logged before the sleep
  names the reset that wedged the chip. The deep sleep needs firmware whose `reset_cause()`
  reports `DEEPSLEEP_RESET` (MicroPython #19619); on older firmware the camera skips it.
- **Arduino Giga R1 (ATECC608):** the chip's own watchdog sends it back to sleep within 1.3
  seconds, and the camera waits that out once when the chip does not wake.

## Provisioning

Keys are made once, at a desk, by `se.provision()`, and the only place that calls it on the
camera is `boot.py`, booting a **factory image**. A factory image is written only by `openmv-ota
flash factory` and is signed with a factory key; an OTA update never installs one. Booting it,
before the app runs, the camera makes its keys if it has none (never replacing keys it has).

For up to two seconds of that boot the camera also listens on its USB console for the flashing
tool: `flash factory` sends `OMVKEYS <challenge>` from the moment the camera is back on USB until
it answers with both public keys and its id, signed together with the challenge. The signature is
over the SHA-256 of `omv-keys-v1\n` followed by the challenge, the identity key, the exchange key
and the id, each after its length (two bytes, little-endian), so nothing between the camera and the
desk can swap a key or the id, and the identity key never signs bytes the desk chose as they came.
The tool verifies the signature against the identity key and prints both keys:

```
Flashed OPENMV2-firmware.bin -> alt 2 (OPENMV2)
Flashed OPENMV2-factory-romfs.img -> alt 3 (OPENMV2)
keys made: identity 041591b4aef12b0f98f456477bdb7c246b0d5c2262ec3db94febf4856b871ac01217fd3856f9b0af3ffe6ba5f2cc6fab0f635a3fef7d3e28e4debe322fd4fc0a93, exchange 04e3e3e35592ada9f6cd5e02aa4d816612d3cd93c3513aaaf6c630917491eee6b76ab3d3e4743bc132b8cd724341a84c190bb7c49c762bb861018880543616bcd3 (OPENMV2)
```

On STM32 boards, a boot with no host holding the console open stops listening after under a
second, so the app starts as soon as it always has. If the tool opens the console too late for
that window, it soft-resets the camera (Ctrl-C, then Ctrl-D) with the console still open, and
the next boot waits for it. If the camera drops off USB meanwhile (a watchdog the app armed
biting during the reboot), the tool reopens the console and keeps asking.

Apart from that soft reset, nothing interrupts the app, so this works with an app that arms a
watchdog as it starts. A camera that already has keys keeps them and reports `keys present`; a
camera whose keys are damaged fails the flash. `flash firmware` and `flash romfs` don't write a
factory image and don't provision.

What provisioning does per kind:

- **SE050:** generates the exchange key on the chip. The identity key is NXP's.
- **ATECC608:** the chip leaves Microchip's factory blank. Provisioning writes Arduino's
  configuration (ArduinoECCX08's `ECCX08_DEFAULT_TLS_CONFIG`), reads it back and compares it,
  locks the configuration and the data zone, generates both keys, and writes a record of them
  to slot 8. The locks are one-way for the life of the chip; the keys are not, since slots 2
  and 3 allow key generation after the lock. A chip someone else configured is refused.
  Arduino Cloud onboarding regenerates the key in slot 0 every time it runs and never touches
  slots 2, 3 or 8, so the board can still be onboarded there without changing the camera's
  identity. `flash` notes when it configures a blank chip.
- **Soft:** draws both keys from the hardware RNG and writes one record to the key area.

## Registration

A camera's keys mean something to a server only once they are registered: tied, by a signature
the server can check, to the account that owns the camera. `flash factory` does that right after
it checks the keys. It writes a **registration record**, signs it with a **desk key**, and
uploads it:

```json
{"v": 1, "account": "acct_...", "device_id": "OPENMV_N6:0036...", "board": "OPENMV_N6",
 "identity": "04...", "exchange": "04...", "desk": 1, "issued": "2026-10-10T12:00:00Z"}
```

The server stores the record exactly as signed. It can't write one itself: that takes a desk
key, which only the project holds. So a server that has been broken into can't swap a camera's
keys for its own.

A **desk** is wherever cameras are first flashed: a bench, a factory station. Each desk gets its
own key, so one can be revoked without touching the others:

```
openmv-ota project keys desk create bench-1 .     # a new key for the desk "bench-1"
openmv-ota project keys desk push .               # tell the server about it
openmv-ota project keys desk list .               # each key's id
openmv-ota project keys desk renew <id> .         # another 90 days
openmv-ota project keys desk revoke <id> .        # stop trusting it, at once
```

The public halves are in `keys/desk_keys.json`, the private halves in `keys/private/`, encrypted
with the project passphrase (or in an HSM or KMS, like the signing keys). A desk key never signs
firmware. Its id comes from the key itself, so every project in an account can make its own desk
keys without their ids clashing on the server.

### What makes a desk key trusted

Not the token that pushed it. A desk key carries a **certificate chain**, the same idea a
signing key's certificate is to a camera: the project's **issuer key** certifies each desk key
when it is made, and root 0 certified the issuer once, when the project was made
(`keys/issuer.json`, its private half in `keys/private/issuer-<id>.pem`). The server records a
desk key only if that chain ends at the roots the account is **pinned** to, so someone holding
the account's admin token can neither add a desk of their own nor register cameras with it.

```
openmv-ota project keys roots push .          # pin the account to this project's roots (once)
openmv-ota project keys roots show .          # the server's pinned roots against this project's
openmv-ota project keys issuer show .         # the issuer: id, key, root-signed certificate
openmv-ota project keys issuer create .       # a project from before issuers (needs root-0.pem)
openmv-ota project keys issuer revoke <id> .  # stop trusting an issuer this one replaced
openmv-ota project keys desk certify .        # certify desk keys made before the issuer existed
```

Pinning is set-once. The first push on a fresh account sets its roots; the same roots again
change nothing; a different set is refused unless the push carries a statement signed by one of
the roots the account already has (`roots push --rotation-key keys/private/root-1.pem`). The
issuer is the one key besides the root that can introduce desks, so it lives like a signing
key: a passphrase-encrypted PEM, or the same HSM or KMS the signing keys moved to
(`project keys backend provision` mints it there too). Replacing it
(`project keys issuer replace`) is one root ceremony; every desk key keeps the certificates it
has, because each entry carries its issuer's certificate beside its own, and `keys/issuer.json`
keeps the issuer it replaced. If that one may have leaked, revoke it: `project keys issuer revoke
<id>` (ids from `issuer show`) tells the server, which from then on takes no desk key it
certifies and lets none it certified register a camera, and revokes those desk keys in the
project too. Cameras they registered stay registered. The current issuer can't be revoked:
replace it first.

Desk keys **expire** after 90 days unless renewed. An expired key stops registering cameras;
every camera it registered stays registered. The server only takes a record from a desk key that
is unrevoked and unexpired, and only one issued within the last hour, so an old key can't
back-date records.

Uploading takes an API token with the `register` scope (a `manage` token also works). A token
that can only register is what belongs on a factory station. `flash factory` takes the server and
token like the other commands (`--server`, `--token`) and the desk with `--desk <label>` (default:
the newest usable key); `--no-register` skips registration.

Registering a camera that is already registered to the account with different keys -- it was
reflashed with `flash bootloader`, which erases its keys -- replaces its record, and the audit log
records it as `device.rekeyed` with the old key's fingerprint. A camera registered to one account
can't be registered by another, under its own board name or a sibling's: the H7, the H7 Plus and
the Pure Thermal are one STM32H743, and the registrar counts `OPENMV4:X`, `OPENMV4P:X` and
`OPENMVPT:X` as one camera, so this server does too. One that another account has only bound (`POST
/api/v1/admin/devices/{device_id}/account`, which takes the caller's word) is taken by the
registration, and the other account's audit log records `device.released` with the reason
`registered_elsewhere`.

`GET /api/v1/admin/devices/{device_id}/registration` returns a camera's record, its identity
key's fingerprint (the SHA-256 of the key), and how its signed check-ins are going.

### Claiming

Registering a camera is how an account claims it, so the server bounds it:

- only a known board type;
- a camera new to the account only while the account is under its device limit (a 403
  otherwise). The camera takes its seat when it registers, before its first check-in;
- a rate per account and per address (a 429 past it).

A camera that is already flashed registers without flashing again:

```
openmv-ota flash register . -b OPENMV_N6     # same --desk, --server, --token as flash factory
```

It runs the key exchange `flash factory` ends with, so the camera must still be booting its
factory image. One that has installed an update is flashed again with `flash factory`.

Arduino boards are never in the board registry. One checking in under an account that hasn't
claimed it gets update offers and nothing else, and shows in the account's unclaimed list:

```
openmv-ota client device unclaimed
```

An account gives up a camera with:

```
openmv-ota client device release --device-id OPENMV_N6:0036...
```

Its registration, its account binding and its fleet row go; its data stays. Another account can
then register it. The server's root token can release any account's camera, which is how a
disputed board is settled: whoever has it in hand then registers it.

## Signed check-ins

A registered camera signs every check-in with its identity key, once its clock is set. The
signature goes in one header:

```
X-OMV-Signature: v=1;ts=1791720000;sig=3045...
```

`sig` is a DER ECDSA P-256 signature over `SHA-256("omv-checkin-v1\n" + ts + "\n" + body)`,
with `ts` the camera's Unix time and `body` the exact bytes of the check-in. The server checks
it against the identity key in the camera's registration, and takes it only within five minutes
of its own clock, so a recorded check-in can't be replayed later.

The M4 (OPENMV2) has no room in its firmware for this, or for opening lockboxes: it checks in
unsigned, so the server answers it with update offers only, and it can't install a release
encrypted for each camera.

A camera that has just booted cold has no clock yet: its first check-in goes unsigned, and the
server's reply (its `Date` header) sets the clock for the next one. Recovery does the same: it
signs once its clock is set, trying NTP before its first check-in.
A camera whose clock kept counting while it was off trusts it at boot; if it drifted more
than five minutes, that first check-in is signed at a **stale** time, and the reply corrects
the clock the same way. On a board that does not verify the server's certificate the reply is
anyone's on the path, so there it only ever moves the clock forward; a clock that runs ahead
is corrected by NTP.

What the server does with a check-in:

| Check-in | What it gets |
| --- | --- |
| Signed, verifies | the full treatment: fleet row, telemetry, Live and ingest; noted |
| Unsigned | update offers only: no fleet row, telemetry, Live or ingest |
| Signed at a stale time | update offers only; counted |
| Signature doesn't verify | nothing; counted |

Offers stay open to unsigned check-ins because they are safe to anyone: an update is signed, and
installs only on the camera it was built for. A refusal is counted on the camera's registration
with its reason (`bad signature`, `stale`, `malformed`, `unknown version`), and the audit log
records `device.checkin_refused` for the first one and then at most once a day, not on every
poll. A signature from a
camera with no registration gets nothing and leaves no trace.

## Lockboxes

A release encrypted for each camera reaches a camera with a **lockbox**: the release's key,
wrapped for that camera's exchange key. It is 145 bytes:

```
ephemeral public key (65) || iv (16) || AES-256-CBC(k_enc, release key) (32) || HMAC-SHA256 (32)
```

with `k_enc || k_mac = HKDF-SHA256(ECDH(exchange key, ephemeral key), info="omv-lockbox-v1")`
and the HMAC, under `k_mac`, over everything before it. The camera computes the ECDH secret
with its exchange key (`keys.ecdh`), checks the HMAC, and only then decrypts; a lockbox made
for another camera, or altered, fails the check and the update is rejected before anything is
erased. The code that opens it is frozen into the firmware with the rest of the key code, so
recovery can open one too.

## The soft key area

The key area is 4 KB at the end of the boot partition, past the bootloader. Firmware and romfs
updates never touch the boot partition, so the keys stay where they are, and a later lockdown's
read protection covers them there. The build refuses a bootloader that would grow into it.

| Board | Key area | Bootloader may use |
| --- | --- | --- |
| M4 (STM32F427), M7 (STM32F765) | `0x08007000`–`0x08007FFF` | 28 KB |
| H7, H7 Plus, Pure Thermal (STM32H743) | `0x0801F000`–`0x0801FFFF` | 124 KB |
| N6 (STM32N657) | NOR `0x7F000`–`0x7FFFF`, its own 4 KB sector | 252 KB (the backup bootloader slot starts at `0x40000`) |
| AE3 (Alif E3) | MRAM `0x8001F000`–`0x8001FFFF` | 124 KB (the firmware starts at `0x80020000`) |

**Flashing the bootloader erases the camera's keys.** On the STM32 boards the key area shares a
flash sector with the bootloader. On the AE3 the Alif tools write only the bytes they're given,
so `flash bootloader` writes the key area as well, blank. `flash bootloader` warns about it. The
next `flash` provisions new keys: a new identity, to be registered again. A flash-encryption
key kept in the area goes with them, and the camera makes a new one on its next boot.

The AE3's MRAM has no erased state: the Secure Enclave's MRAM erase writes zeros, so blank there
is `0x00` rather than flash's `0xFF`. Each 16-byte MRAM write runs with interrupts off, since an
interrupt during an MRAM write hangs the chip until a power cycle.

### Format

The area holds sixteen 256-byte slots. The lowest is reserved (on the AE3, the H7 Plus and
the Pure Thermal it holds the camera's flash-encryption key); the other fifteen hold key
records, filled from the top of the area down. Flash here is
written once and never erased, so a record can't be changed in place: a later record goes in
the next blank slot, and the newest complete record is the camera's keys. Slot 0 is the area's
last 256 bytes.

A record is eight 32-byte words. 32 bytes is the largest flash write unit among these boards
(the H7's, where each 32-byte word can be programmed only once), and every field is aligned to
its own size:

| Word | Offset | Contents |
| --- | --- | --- |
| 0 | `0x00` | description: `OMVK`, version `01`, protection (`00` plain, `01` sealed), key count, a reserved byte, then one type byte per key (`01` identity, `02` exchange) |
| 1–5 | `0x20` | the keys, 32 bytes each, in the order of their types |
| 6 | `0xC0` | sealed records only: GCM IV (bytes 0–11) and tag (bytes 16–31) |
| 7 | `0xE0` | check: SHA-256 of words 0–6 exactly as stored |

Bytes and words with nothing in them are left blank (`0xFF`; `0x00` on the AE3) and never
programmed. The keys
and word 6 are written first; the check is written **last**, and it is what commits the record.

The M4's record, read back over SWD:

```
08007F00 = 4F 4D 56 4B 01 00 02 FF 01 02 FF FF FF FF FF FF
```

### Opening a slot

| The slot's check word | Meaning | What happens |
| --- | --- | --- |
| blank | the write stopped before its last step; its keys were never used | skipped |
| SHA-256 of words 0–6 | a complete record | the newest one is the camera's keys |
| anything else | damaged, or cut off during the final write | an error; never new keys |

A complete record whose version, protection or key types this firmware doesn't know is an
error ("from newer firmware"), never skipped, so an older firmware can't mistake a newer
identity for none. The check is SHA-256 over words 0–6 in every version, for the same reason.

A power cut can only interrupt provisioning at a desk. On the H7, H7 Plus and Pure Thermal it
can leave a flash word with an error the flash's ECC can't correct. Such a word reads as unreadable
rather than crashing the camera, and counts like any other cut-off write: before the check word,
the slot is skipped and the keys are made in the next one; in the check word, or under a check
that can't be verified, the record is damaged.

### In RAM for one job only

The private keys never pass through Python once they are written. The camera opens a record by
its description and its check word; the check itself is hashed where the record lies. Each job
with a key -- its public half, a signature, an ECDH -- is done by the key store's C module, given
the record and the key's place in it: the module reads the key (on the N6, unseals it) into a
buffer on its stack, does the job and wipes the buffer before it returns. Python's heap keeps
what it held until the memory is used again, so a key there would stay in RAM for as long as
the camera ran.

That matters where a probe can still read RAM on a locked camera. Readout protection level 1,
the H7 Plus's and the Pure Thermal's lock, keeps a debug probe off the flash but not off the RAM
of a running camera. There a probe now finds a key only if it reads RAM during the job. The H7
Plus's and the Pure Thermal's flash key is read out of the key area for each use as well, and
wiped after it.

Still in RAM for longer: the ECDH secret a job returns, and what is derived from it (a
lockbox's key, the [sealing](#sealing-data-for-this-camera) secret once an app has sealed or
opened a blob), which Python holds as it holds any other bytes. `provision` holds the new keys,
once, at a desk.

## Sealed keys on the N6

The N6 has no internal flash. Its key area is in the external NOR it boots from, and that chip
can be read off the board with the N6 not involved. So the N6 seals its keys: they are stored
encrypted with AES-256-GCM in the N6's SAES engine, keyed by the **DHUK**, a key derived in
hardware from a secret ST programs into every chip and that no code can read. The record's
description is authenticated with them. The NOR alone opens nothing, and neither does a copy of
it on another N6.

- The AES-GCM is ST's HAL driver; the camera's code only sets it up.
- Before using the DHUK the camera checks that the chip reports it valid (`BSEC_SR.HVALID`).
  Without it, SAES would silently use a fixed key, so the camera refuses instead.
- The DHUK depends on the chip's hide level (HDPL) and security state. The firmware always
  uses it as it runs: secure, privileged, at HDPL 1. A firmware that ran at another level would
  derive another key and could not unseal the record.
- A record that can't be unsealed is an error, like a damaged one. It is unsealed inside each
  job with a key, and checked once when the camera opens it.

## Sealing data for this camera

`se.seal(data, aad=b"")` returns bytes that only this camera can turn back into `data`, with
`se.unseal(blob, aad=b"")`, and that fail to open -- `ValueError`, never wrong data -- if a
single byte was changed. It is for anything an application must keep on the camera but not
readable off it: a record on `/flash`, which is host-mountable by design (any PC that plugs in
can read and edit it), a token, a setting. Seal it instead of encrypting it under something
guessable, like the camera's serial number.

- **The key is the camera's.** It is derived from the exchange key, so a blob is as well kept
  as that key: inside the chip on a board with a secure element (the SE050's and ATECC608's
  ECDH never shows the key), sealed under the N6's hardware key, and in the key area --
  readable until lockdown -- on the other soft-key boards. No key is stored for this; the camera
  derives the same one every boot, from the keys it already has.
- **`aad` is the purpose.** `b"records"`, `b"wifi"`: it goes into the derived keys, so a blob
  sealed for one purpose does not open under another. A camera with one purpose can leave it
  empty.
- **The format is the lockbox's** (`cryptolib` has no GCM): one version byte, a 16-byte IV
  from the hardware RNG, AES-256-CBC over the padded data, and an HMAC-SHA256 tag over all of
  it. The tag is checked before anything is decrypted. A blob is the data rounded up to 16
  bytes, plus 49.
- **It needs keys and AES.** A camera with no keys raises `ValueError` (`NotProvisioned` if it
  was never provisioned); a firmware with no `cryptolib` -- no TLS, so no AES: the classic
  boards -- raises `ImportError`.
- **Nothing in the trailer or the romfs is affected.** Sealing is an application-level tool.
  Getting sealed data *off* the camera is the application's job too: unseal it and send it over
  TLS, or wrap it for a recipient with `keys.ecdh`.

```python
import json
from openmv_ota import se

record = json.dumps({"reading": 1234}).encode()
with open("/flash/record.sealed", "wb") as f:
    f.write(se.seal(record, aad=b"records"))

with open("/flash/record.sealed", "rb") as f:
    record = json.loads(se.unseal(f.read(), aad=b"records"))   # ValueError if edited from a PC
```

`examples/secure_element/seal_record.py` runs that on a camera and shows a tampered copy being
refused.

## What each kind protects against

| Threat | Hard (SE050, ATECC608) | Soft, plain (M4, M7, H7, H7 Plus, Pure Thermal, AE3) | Soft, sealed (N6) |
| --- | --- | --- | --- |
| Reading the key out of the camera's flash | the key is never in flash | readable until lockdown | the NOR holds only sealed keys |
| Copying the keys to another camera | not possible | possible until lockdown | the sealed keys open on this chip only |
| Code running on the camera using the keys | possible | possible | possible |
| Code running on the camera reading the keys | not possible | possible | possible |
| A debug probe reading the camera's RAM as it runs | the key is never in RAM | the key is there during one job only | the key is there during one job only |
| Opening data the camera sealed, on another camera or a PC | not possible | possible until lockdown | not possible |

Code on the camera is trusted: anything running there can ask for a signature. Hiding keys
from it is not a goal of this design; keeping them in the camera and out of reach of anyone
holding only its flash is.
