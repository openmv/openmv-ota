"""The frozen OTA ``boot.py`` -- the module openmv runs at boot.

This is the file the firmware build freezes into the image as ``boot.py``; on the
camera it runs after the board's stock ``_boot.py``. It selects the NEWEST VALID
ROMFS slot -- A or B, ordered by install counter, with no privileged "golden" among
them -- verifies that slot's signed trailer (ECDSA over the firmware's mbedtls, via
an injected ``verify``), checks integrity / cross-flash / compatibility /
anti-rollback, runs the trial state machine, and mounts it.

The decision logic (``parse_trailer`` / ``evaluate_slot`` / ``OtaBoot``) is pure
and host-testable -- all flash I/O is injected. The **device entry** at the bottom
(``_main``) wires in ``vfs`` + the ECDSA C module + a build-generated ``_ota_config``
and auto-runs; on the host (and in tests) those imports are absent, so the module
stays inert and importable. So one file is both the camera's ``boot.py`` and a unit
under test -- there is no separate logic module on the device.

The on-flash format mirrors :mod:`openmv_ota.ota.trailer`, :mod:`openmv_ota.ota.status`,
and :mod:`openmv_ota.ota.geometry`. This module cannot import them (it runs under
MicroPython), so the constants are duplicated here and ``test_device_boot`` pins
them against the originals so they can't drift. Only struct/binascii/hashlib are
imported -- all present in CPython and MicroPython.

RAM BUDGET: this module runs inside your application, so its memory is your
memory. Every buffer here has a ceiling. Nothing is sized by a file's length, a
response body, a length field off the wire, or a queue that grows while the
network is down: reads use bounded windows of a few KB, anything larger is
streamed, and large data is aliased with memoryview/bytearray_at rather than
copied.
"""

import sys                             # a C built-in no file can stand in for: it comes first

if ".frozen" in sys.path:  # pragma: no cover  (MicroPython only: CPython has no such entry)
    # NOTHING ON A VOLUME SOMEONE CAN WRITE IS IMPORTED BEFORE A SLOT IS VERIFIED. The path the
    # firmware starts with is the current directory -- /flash, or the SD card when one is in --
    # and only then the frozen modules, so `openmv_log.py` (or `struct.py`, `hashlib.py`,
    # `_ota_config.py`) on a card ran as this firmware's code on every boot, ahead of every
    # check below. From here the frozen modules are the only ones there are; _main adds the
    # mounted slot, and that is the whole path the app starts with. An app that wants modules
    # from /flash or a card says so itself (sys.path.append), after it is running.
    # (Written this way round for size: the OpenMV Cam M4's firmware had 32 bytes fewer than
    # a test of sys.implementation.name cost.)
    sys.path[:] = [".frozen"]  # hil-residual: no marker of its own; every boot marker after it (boot.ready first) is this line's imports resolving from the frozen set

import binascii
import hashlib
import struct

try:                                   # the firmware freezes openmv_log beside boot.py
    from openmv_log import log
except ImportError:                    # host / tests / a build without logging -> a null logger,
    class _NullLog:                    # so call sites never need an `is not None` guard
        def debug(self, msg, *a):
            pass

        def info(self, msg, *a):
            pass

        def warning(self, msg, *a):
            pass

        def error(self, msg, *a):
            pass

        def critical(self, msg, *a):
            pass

    log = _NullLog()

# --- Trailer format (mirror of openmv_ota.ota.trailer) ----------------------

MAGIC = b"OMVR"                         # ROMFS application image
HEADER_VERSION = 4
_HEADER_STRUCT = "<4sIIIIIIBBBBIIQQII32s"
_HEADER_SIZE = struct.calcsize(_HEADER_STRUCT)   # 96
_COMP_STRUCT = "<IIII32s32s"              # dest offset size installed_size sha256 installed_sha256
_COMP_SIZE = struct.calcsize(_COMP_STRUCT)       # 80
_MAX_COMPONENTS = 16                             # a bound on an unverified count, not a budget
_CRC_SIZE = 4
# COSE alg id -> raw R||S signature length (mirror of openmv_ota.ota.algorithms).
_ALG_SIG_SIZE = {-7: 64, -35: 96, -36: 132}
_ES256 = -7

# --- Certificate format (mirror of openmv_ota.ota.certificate) -------------
# The key that signed the image, certified by one of the roots the firmware embeds
# (ROOT_KEYS). "7s" where the host writes "7x": MicroPython's struct has no pad code.
_CERT_MAGIC = b"OMVC"
_CERT_VERSION = 1
_CERT_STRUCT = "<4sIIIIi65s7s64s"
_CERT_SIZE = struct.calcsize(_CERT_STRUCT)       # 160
_CERT_SIGNED = 96                                # the root signs bytes 0..95
_KIND_OTA = 0
_KIND_FACTORY = 1

# --- The boot stub's install record (mirror of openmv_ota.ota.install_record) ---
# The last 4 KiB of the firmware area on a board with a stub: which slot's components the
# stub installed, and why it booted. boot.py mounts THAT slot and burns no attempt (the stub
# did). An erased or torn record simply means "no stub": the slot choice below runs as usual.
_RECORD_MAGIC = b"OMVI"
_RECORD_VERSION = 1
_RECORD_STRUCT = "<4sIIIIIQ"
_RECORD_FIXED = struct.calcsize(_RECORD_STRUCT)   # 32
_RECORD_ENTRY_STRUCT = "<II32s"                   # dest installed_size installed_sha256
_RECORD_ENTRY = struct.calcsize(_RECORD_ENTRY_STRUCT)   # 40
_RECORD_BLOCK = 4096
_REASON_TRIAL = 1
# The stub's boot journal, in the record block's second half (mirror of
# openmv_ota.ota.boot_journal): only whether this boot's entry says the stub booted no slot.
_JOURNAL_OFF = 2048
_JOURNAL_SLOT_NONE = 0xFF
_JOURNAL_FULL = 1 << 9                  # the entry that filled the journal: later boots write none

# --- Status markers (mirror of openmv_ota.ota.status) -----------------------

MARKER_SIZE = 16
_PENDING_OFF = 0
_TRIED_OFF = 16
_CONFIRMED_OFF = 32
# The offsets above (and the attempt/rollback strides below) describe the DEFAULT
# 16-byte control stride. A board whose flash programs in bigger one-shot ECC words
# (H7-classic internal flash: 32) spaces every record one word apart instead --
# _set_stride() rewrites the module geometry once, from _ota_config.CONTROL_STRIDE,
# before any sector is parsed. Record CONTENTS never change; only their spacing.
# --- v2 status fields -------------------------------------------------------
# Both live in the same status sector, past the four 16-byte markers (offset 64 on), and both are
# written WITHOUT erasing: the sector is blank (0xFF) after the slot erase and every write from
# then on only clears bits. That is what lets control data share an erase block with the body on
# the single-sector boards.
_COUNTER_OFF = 64                       # u32 value || u32 ~value -- a torn write is detectable
_COUNTER_LEN = 8
# ONE 16-BYTE MARKER PER BOOT ATTEMPT, not one byte.
#
# 16 is the portable flash write unit in this system -- it is exactly one AE3 MRAM write unit,
# and it is what every status marker already uses. A ONE-BYTE write is not portable, and the
# N6 proves it: its XSPI runs in octal DTR mode, which transfers two bytes per clock, and a
# single-byte program HARD FAULTS inside xspi_write_888_dtr_ext. That is a silent death -- no
# exception, no log line, no reset -- on the first boot of every trial, which is the worst
# possible place for it. Caught on hardware; the whole system otherwise only ever writes 8- or
# 16-byte units, so this was the one odd size in the tree.
_ATTEMPT_UNIT = 16
_ATTEMPTS_OFF = 80                      # 16-byte aligned, clear of the counter at 64..71
_ATTEMPTS_MAX = 64                      # ...capped; a slot that needs 64 boots is not coming back
DEFAULT_MAX_ATTEMPTS = 3                # boots a trial gets to confirm (openmv-ota.toml may lower it)


def _marker(label):
    return hashlib.sha256(b"openmv-ota.status." + label).digest()[:MARKER_SIZE]


PENDING = _marker(b"pending")
TRIED = _marker(b"tried")
CONFIRMED = _marker(b"confirmed")
ATTEMPT = _marker(b"attempt")           # written once per trial boot; see _ATTEMPT_UNIT
_BLANK_ATTEMPT = b"\xff" * _ATTEMPT_UNIT

# --- Anti-rollback floor (mirror of openmv_ota.ota.rollback) ----------------
# Entries live in the TAIL of the status sector, past the attempt region (the mirror of
# openmv_ota.ota.status.floor_offset) -- same writers, same 1->0 programming, and a sector
# cycle only ever holds one or two entries (the carried floor + one raise).
_ROLLBACK_ENTRY = 16                    # u64 key || u64 ~key (one flash write unit)
_ROLLBACK_STRIDE = 16                   # entry spacing; stride-sized on ECC-word flash
_MASK64 = 0xFFFFFFFFFFFFFFFF
_FLOOR_ENTRIES = 64                     # entries per floor region (openmv_ota.ota.status);
_MIN_SECTOR = 4096                      # ...fewer where two regions would not fit this
_FLOOR_OFF = 80 + 64 * 16               # attempts end; _set_stride re-derives
# The certificate-epoch floor: the same entries, right after the anti-rollback floor's
# region. confirm() raises it to the running image's certificate epoch; a certificate below
# the highest epoch across the slots is a retired signing key (evaluate_slot: "epoch").
_EPOCH_OFF = _FLOOR_OFF + 64 * 16


def _set_stride(stride):
    """Re-derive the module geometry for ``stride`` (no-op at the default 16)."""
    global _TRIED_OFF, _CONFIRMED_OFF, _COUNTER_OFF, _ATTEMPT_UNIT, _ATTEMPTS_OFF
    global _BLANK_ATTEMPT, _ROLLBACK_STRIDE, _FLOOR_OFF, _EPOCH_OFF
    _TRIED_OFF = stride
    _CONFIRMED_OFF = 2 * stride
    _COUNTER_OFF = 4 * stride
    _ATTEMPT_UNIT = max(16, stride)
    _ATTEMPTS_OFF = 5 * stride
    _BLANK_ATTEMPT = b"\xff" * _ATTEMPT_UNIT
    _ROLLBACK_STRIDE = max(_ROLLBACK_ENTRY, stride)
    _FLOOR_OFF = _ATTEMPTS_OFF + 64 * _ATTEMPT_UNIT
    entries = min(_FLOOR_ENTRIES, (_MIN_SECTOR - _FLOOR_OFF) // (2 * _ROLLBACK_STRIDE))
    _EPOCH_OFF = _FLOOR_OFF + entries * _ROLLBACK_STRIDE


def _rollback_floor_of(sector):
    """The highest valid key recorded in a rollback sector (0 if none)."""
    floor = 0
    i = 0
    n = len(sector)
    while i + _ROLLBACK_ENTRY <= n:  # entries sit _ROLLBACK_STRIDE apart
        key, check = struct.unpack_from("<QQ", sector, i)
        if (key ^ _MASK64) == check and key > floor:
            floor = key
        i += _ROLLBACK_STRIDE
    return floor


def rollback_key(t, product_id):
    """The number this camera orders images by.

    A camera built with a real ``product_id`` can never be offered another product's
    image -- the cross-flash guard refuses it -- so its own product's version sequence
    is a complete ordering, and that is what it has always used.

    ``PRODUCT_ID = 0`` turns that guard off, which is how stock hardware becomes some
    customer's unit after it ships. Such a camera CAN change product, and two product
    lines' version numbers have nothing to say about each other -- so it orders by
    ``publish_seq``, the account-wide publish counter, instead."""
    return t.publish_seq if product_id == 0 else t.payload_version


class OtaReject(Exception):
    """A slot was rejected. The message is a short, stable reason code."""


class Trailer:
    """Decoded, structurally-valid trailer (no crypto applied yet)."""


def parse_trailer(data):
    """Structurally parse + CRC-check a trailer block, returning a :class:`Trailer`.

    Validates only what can be checked without keys -- magic, header version, the
    component count, a well-formed P-256 certificate, framing, and the CRC. The header
    fields are NOT yet trustworthy: they become authentic only once :func:`evaluate_slot`
    verifies the certificate against a root and the signature over the signed region.
    Raises :class:`OtaReject` with a reason code on any malformation.
    """
    if len(data) < _HEADER_SIZE:
        raise OtaReject("trunc")
    (magic, header_version, body_size, comp_count, meta_size, min_stub, payload_version,
     uart_en, uart_id, wdt_en, wdt_id, baud, wdt_timeout_ms, product_id, publish_seq,
     built, _reserved, body_sha256) = struct.unpack_from(_HEADER_STRUCT, data, 0)
    if magic != MAGIC:
        raise OtaReject("magic")
    if header_version != HEADER_VERSION:
        raise OtaReject("version")
    if comp_count > _MAX_COMPONENTS:
        raise OtaReject("components")
    cert_off = _HEADER_SIZE + comp_count * _COMP_SIZE
    meta_end = cert_off + _CERT_SIZE + meta_size
    if meta_end > len(data):
        raise OtaReject("trunc")
    (cmagic, cversion, kind, root_id, epoch, alg, pubkey, _pad,
     cert_sig) = struct.unpack_from(_CERT_STRUCT, data, cert_off)
    # P-256 only: the 65-byte key slot and 64-byte root signature are sized for it.
    if cmagic != _CERT_MAGIC or cversion != _CERT_VERSION or alg != _ES256 \
            or kind not in (_KIND_OTA, _KIND_FACTORY) or pubkey[0] != 0x04:
        raise OtaReject("cert")
    sig_size = _ALG_SIG_SIZE[alg]
    body_end = meta_end + sig_size
    if body_end + _CRC_SIZE > len(data):
        raise OtaReject("trunc")
    crc_stored = struct.unpack_from("<I", data, body_end)[0]
    if (binascii.crc32(bytes(data[:body_end])) & 0xFFFFFFFF) != crc_stored:
        raise OtaReject("crc")

    t = Trailer()
    t.body_size = body_size
    t.product_id = product_id
    t.publish_seq = publish_seq
    t.payload_version = payload_version
    t.built = built
    t.min_stub = min_stub
    t.uart_en, t.uart_id, t.baud = uart_en, uart_id, baud
    t.wdt_en, t.wdt_id, t.wdt_timeout_ms = wdt_en, wdt_id, wdt_timeout_ms
    t.body_sha256 = bytes(body_sha256)
    t.components = [struct.unpack_from(_COMP_STRUCT, data, _HEADER_SIZE + i * _COMP_SIZE)
                    for i in range(comp_count)]        # (dest, offset, size, installed_size, sha, installed_sha)
    t.kind, t.root_id, t.epoch, t.sig_alg = kind, root_id, epoch, alg
    t.pubkey = bytes(pubkey)
    t.cert_region = bytes(data[cert_off:cert_off + _CERT_SIGNED])
    t.cert_signature = bytes(cert_sig)
    t.signed_region = bytes(data[:meta_end])
    t.signature = bytes(data[meta_end:body_end])
    return t


def parse_record(data):
    """``(stub_version, slot, reason, components)`` from the stub's install record --
    components as ``(dest, installed_size, installed_sha256)`` -- or None when the block
    holds no complete, CRC-valid record of a known version. Pure."""
    if data is None or len(data) < _RECORD_FIXED:
        return None
    magic, version, stub_version, slot, comp_count, reason, _r = struct.unpack_from(
        _RECORD_STRUCT, data, 0)
    if magic != _RECORD_MAGIC or version != _RECORD_VERSION or comp_count > _MAX_COMPONENTS \
            or slot not in (0, 1):
        return None
    end = _RECORD_FIXED + comp_count * _RECORD_ENTRY
    if end + _CRC_SIZE > len(data):
        return None
    if (binascii.crc32(bytes(data[:end])) & 0xFFFFFFFF) != struct.unpack_from("<I", data, end)[0]:
        return None
    components = []
    for i in range(comp_count):
        dest, size, h = struct.unpack_from(_RECORD_ENTRY_STRUCT, data, _RECORD_FIXED + i * _RECORD_ENTRY)
        components.append((dest, size, bytes(h)))
    return stub_version, slot, reason, components


def stub_booted_none(data):
    """True when the stub's newest boot-journal entry says it booted no slot: it found none it
    could boot and jumped to the firmware its install record vouches for. The stub writes an
    entry on every boot unlike the last, so the newest is this boot's -- unless the journal
    filled (its last entry says so, and no boot since has written one): then, as for a block
    with no entry at all, False. Steps by 16 bytes and ends at the second erased step in a
    row, as the check-in's reader does. Pure."""
    if data is None:
        return False
    last = None
    blanks = 0
    for at in range(_JOURNAL_OFF, len(data) - 15, 16):
        raw = bytes(data[at:at + 16])
        if raw == b"\xff" * 16:
            blanks += 1
            if blanks == 2:
                break
            continue
        blanks = 0
        if raw[0] == 1 and (binascii.crc32(raw[:12]) & 0xFFFFFFFF) == struct.unpack_from("<I", raw, 12)[0]:
            last = raw
    if last is None:
        return False
    return last[1] == _JOURNAL_SLOT_NONE and not struct.unpack_from("<I", last, 8)[0] & _JOURNAL_FULL


def _sha256(data):
    h = hashlib.sha256()
    mv = memoryview(data)
    for off in range(0, len(mv), 4096):       # chunk so a multi-MB XIP body streams
        h.update(mv[off:off + 4096])
    return h.digest()


def _markers(status):
    return (status[_PENDING_OFF:_PENDING_OFF + MARKER_SIZE] == PENDING,
            status[_TRIED_OFF:_TRIED_OFF + MARKER_SIZE] == TRIED,
            status[_CONFIRMED_OFF:_CONFIRMED_OFF + MARKER_SIZE] == CONFIRMED)


def install_counter(status):
    """This slot's install counter, or ``None`` if unwritten/torn.

    A/B ordering hangs on this rather than on the image version. The version cannot order two
    slots when the SAME version is legitimately installed twice -- a re-install, or a re-flash of
    the same release -- and that is a case worth supporting rather than blocking. The counter says
    which install happened later and nothing else; the version stays a human-facing fact and an
    anti-rollback input.

    ``u32 value || u32 ~value`` so a half-written counter is *detected* rather than believed: an
    install that lost power partway must not be able to claim it is the newest."""
    raw = bytes(status[_COUNTER_OFF:_COUNTER_OFF + _COUNTER_LEN])
    if len(raw) < _COUNTER_LEN:
        return None
    value = int.from_bytes(raw[:4], "little")
    check = int.from_bytes(raw[4:], "little")
    if (value ^ 0xFFFFFFFF) != check:
        return None
    return value


def attempts_used(status):
    """How many boot attempts this slot has consumed (see ``attempt_offset``)."""
    region = bytes(status[_ATTEMPTS_OFF:_ATTEMPTS_OFF + _ATTEMPTS_MAX * _ATTEMPT_UNIT])
    used = 0
    off = 0
    n = len(region)
    while off + _ATTEMPT_UNIT <= n:
        if region[off:off + _ATTEMPT_UNIT] == _BLANK_ATTEMPT:
            break
        used += 1
        off += _ATTEMPT_UNIT
    return used


def attempt_offset(status):
    """Offset of the next free attempt byte, or ``None`` when the region is full.

    An append region rather than a counter because flash cannot be incremented in place without
    an erase, and there is no erase available here -- the slot is erased once at install and every
    write after that is a 1->0 program. Consuming one byte per boot costs nothing and a torn write
    costs a single attempt instead of corrupting a count."""
    used = attempts_used(status)
    if used >= _ATTEMPTS_MAX:
        return None
    return _ATTEMPTS_OFF + used * _ATTEMPT_UNIT


def select_slot(candidates):
    """Pick which slot to boot from ``[(name, counter, confirmed), ...]`` -- already-validated
    slots only. Returns the winning name, or ``None`` when there is nothing bootable (recovery).

    Newest wins, and "newest" is the install counter: see ``install_counter`` for why the version
    cannot do this job. A slot whose counter is unreadable (blank or torn) is still bootable if it
    verified -- it just sorts last, because we cannot claim it is newer than something that says
    so. That matters for the very first boot after a factory flash, where nothing has a counter yet.

    Ties are possible in exactly two situations -- a factory flash that wrote both slots, and
    corruption -- so they get a defined answer rather than whatever order the caller passed:
    prefer a CONFIRMED slot (it is known to have run), then the first listed. Deliberately NOT the
    version: two slots holding the same version is the case this whole scheme exists to support."""
    best = None
    for name, counter, confirmed in candidates:
        if best is None:
            best = (name, counter, confirmed)
            continue
        bname, bcounter, bconfirmed = best
        # None sorts below any real counter
        if counter is None and bcounter is None:
            better = confirmed and not bconfirmed
        elif counter is None:
            better = False
        elif bcounter is None:
            better = True
        elif counter != bcounter:
            better = counter > bcounter
        else:
            better = confirmed and not bconfirmed
        if better:
            best = (name, counter, confirmed)
    return None if best is None else best[0]


def evaluate_slot(body, status, trailer_bytes, rollback_floor,
                  product_id, root_keys, verify,
                  max_attempts=DEFAULT_MAX_ATTEMPTS, epoch_floor=0):
    """Verify one slot and decide whether it may be mounted.

    Returns ``(trailer, consume_attempt)`` -- ``consume_attempt`` is True when this is a trial
    boot, telling the caller to burn one attempt byte before mounting.
    Raises :class:`OtaReject` (reason code) on any failure. ``body`` is the slot's
    body region (a memoryview on device); ``status`` is its status sector.

    Two signatures, in order: a root in ``root_keys`` (``{root_id: pubkey}``, the set the
    firmware embeds) over the trailer's certificate, then the certified key over the
    signed region. Only then is any header field trusted -- ``product_id``, sizes, and
    versions are acted on after both check out. ``epoch_floor`` is the certificate epoch
    this device has confirmed; an older certificate is a retired key.
    """
    t = parse_trailer(trailer_bytes)

    root = root_keys.get(t.root_id)
    if root is None:                                    # a root this firmware does not embed
        raise OtaReject("root")
    if not verify(_ES256, root, t.cert_signature, t.cert_region):
        raise OtaReject("cert-sig")
    if t.epoch < epoch_floor:                           # a retired key
        raise OtaReject("epoch")
    if not verify(t.sig_alg, t.pubkey, t.signature, t.signed_region):
        raise OtaReject("sig")
    # The header is authentic from here on.

    if product_id and t.product_id != product_id:             # cross-flash guard (0 = off)
        raise OtaReject("board")
    if t.body_size > len(body):
        raise OtaReject("size")
    if _sha256(memoryview(body)[:t.body_size]) != t.body_sha256:
        raise OtaReject("body-sha")

    pending, _tried, confirmed = _markers(status)   # `tried` is superseded by the attempt region

    # SYMMETRIC. v1 required BACK to be "exactly the golden factory shape: confirmed only",
    # because BACK *was* the factory image and only FRONT was ever written. Under A/B both slots
    # are real, updatable images and either may be the newest, so the same rule has to hold for
    # both -- and the caller decides which one wins via select_slot(), not this function.
    if confirmed:
        # ANTI-ROLLBACK DOES NOT APPLY TO A CONFIRMED SLOT, and this is the difference between
        # A/B working and A/B being pointless. The floor rises to the running version on every
        # confirm, so once an update is kept, the slot behind it is BELOW the floor by
        # construction -- and rejecting it there would delete the fallback at the exact moment
        # the device finished proving it did not need it. Caught on hardware: a Nicla that
        # confirmed 1.1.0 then logged `boot: rejected A:rollback`, leaving itself one bad
        # update from having nothing to fall back to.
        #
        # The floor's job is to gate what may be INSTALLED -- an attacker replaying an old
        # signed release -- and that is enforced where it belongs, pre-erase in the installer
        # and again on any slot that has NOT yet been confirmed (below). A slot marked
        # confirmed is one this device already ran and kept; refusing to return to it buys no
        # security (an attacker who can force a trial to fail can force that downgrade anyway,
        # which the plan states outright as inherent to A/B) and costs the whole safety net.
        return t, False                                 # ran and was kept; boot it, consume nothing
    if rollback_key(t, product_id) < rollback_floor:    # anti-rollback, for anything unproven
        raise OtaReject("rollback")
    if pending:
        # A trial gets max_attempts boots to confirm, not one. The costs are lopsided: a FALSE
        # rejection costs a full re-download + erase + write that the server then offers again,
        # while an extra attempt on a genuinely bad image costs one reboot. See the plan.
        if attempts_used(status) >= max_attempts:
            raise OtaReject("trial-failed")             # spent its attempts, never confirmed
        return t, True                                  # trial: caller consumes one attempt
    # Neither confirmed nor pending: nothing was ever installed here (a blank slot, or a status
    # sector lost to a torn write). Not bootable.
    #
    # v1 also rejected "confirmed with no pending" as `forged-confirm`, on the grounds that it was
    # BACK's shape appearing on FRONT. That check is meaningless now: both slots use one shape, and
    # a factory-flashed slot legitimately looks exactly like that. It never bought much anyway --
    # forging a confirm skips the TRIAL, not the signature, so it needs flash-write access to make
    # an already-validly-signed image skip its probation.
    raise OtaReject("status")


# The one evaluate_slot rejection that is this firmware's mark POLICY and the stub's call on a
# stub board: the slot's bytes are authentic and for this board, it carries a trial's marks, and
# only the ATTEMPT BUDGET says no -- a budget the stub reads from its own build (see
# OtaBoot.run). "rollback" and "status" were here too and are not the same thing: the stub
# reads the same floors and the same marks, so a slot it chose never fails either here. A slot
# that does is one the stub did NOT choose -- it found no slot and jumped by its record (which
# still names that slot), and what is in the slot now is whatever a failed install left: an
# old signed image with no marks would be mounted, below the floor.
_POLICY_REJECTS = ("trial-failed",)


class OtaBoot:
    """Wires the pure logic to a device's flash I/O and build-time constants.

    ``read``/``verify``/``mount``/``write_marker`` are the injected I/O; the rest
    are constants the firmware build bakes in (geometry + the root keys + this
    device's board id).
    """

    def __init__(self, read, verify, mount, write_marker, partition_size,
                 front_size, block, product_id, root_keys,
                 max_attempts=DEFAULT_MAX_ATTEMPTS, record=None, slot_crypt=False):
        self.read = read
        self.slot_crypt = slot_crypt         # the stub maps only the slot it boots (the N6)
        self.reread = None                   # set where slot bodies share ONE buffer (see _mount)
        self.verify = verify
        self.mount = mount
        self.write_marker = write_marker
        self.partition_size = partition_size
        self.front_size = front_size
        self.block = block
        self.product_id = product_id
        self.root_keys = root_keys
        self.max_attempts = max_attempts
        self.record = parse_record(record)   # the stub's install record block, if any
        # The stub booted no slot this time (its journal says so): the record still names the
        # slot it installed last, and what is in that slot now is whatever made the stub refuse it.
        self.stub_none = stub_booted_none(record)
        self.stub = None                     # (stub_version, reason) when the record was followed
        self._pending = {}

    def _slots(self):
        """``[(name, offset, size), ...]`` for this device's mode.

        A/B splits the partition into two slots OF EQUAL SIZE; SINGLE is one slot spanning all
        of it. Everything below is written against this list, so the two modes differ in exactly
        one place.

        Equal sizes are not cosmetic. One OTA image must be installable into EITHER slot -- the
        installer picks the target at run time -- and the image is slot-sized, with its trailer
        in the last block. A partition whose half does not divide evenly leaves a remainder
        below the split; that tail is deliberately unused (under one block per slot) rather
        than handed to B, which would make B's image a different size from A's."""
        if self.front_size <= 0 or self.front_size >= self.partition_size:
            return [("A", 0, self.partition_size)]          # SINGLE: one slot, whole partition
        return [("A", 0, self.front_size),
                ("B", self.front_size, self.front_size)]

    def _rollback_floor(self):
        """The anti-rollback floor: the highest version any slot has recorded as confirmed.

        v1 read this from BACK alone, which worked because BACK was the factory image and was
        never erased. Under A/B every slot is erased in turn, so a floor living in one slot would
        be lost the moment that slot is rewritten. Taking the max across both keeps it monotonic
        as long as an install carries the current floor into the slot it writes -- which is the
        installer's job (step 4), and the reason the floor is read from every slot here rather
        than from a designated one."""
        return self._floor(_FLOOR_OFF, _EPOCH_OFF)

    def _epoch_floor(self):
        """The certificate-epoch floor: the highest epoch any slot has recorded as confirmed.
        Kept the way the anti-rollback floor is, for the same reasons."""
        return self._floor(_EPOCH_OFF, self.block)

    def _floor(self, start, end):
        floor = 0
        for _name, offset, size in self._slots():
            status = self.read(offset + size - 2 * self.block, self.block)
            logged = _rollback_floor_of(status[start:end])
            if logged > floor:
                floor = logged
        return floor

    def _read_slot(self, offset, size):
        blk = self.block
        body = self.read(offset, size - 2 * blk)
        status = self.read(offset + size - 2 * blk, blk)
        trailer = self.read(offset + size - blk, blk)
        return body, status, trailer

    def run(self):
        """Mount the newest valid slot. Returns ``(slot, trailer, reason)`` where ``reason`` is
        the rejection of the slot NOT chosen (or None when there was only one candidate).

        Raises :class:`OtaReject('no-slot:...')` when nothing is bootable -- which under v2 is
        not the end of the road: there is no factory image to fall back to, so the caller hands
        to the firmware-resident recovery flow, which re-downloads until a working image exists.
        """
        floor = self._rollback_floor()
        epoch_floor = self._epoch_floor()
        if self.record is not None and self.slot_crypt:
            # On a board whose stub keeps the slots encrypted, the slot the record names is
            # the one the stub mapped under its cipher -- the only one this firmware can read
            # in the clear. The other slot is ciphertext here whatever it holds, so hashing it
            # says nothing about it and its "rejection" is not one. The record's slot is
            # evaluated alone; only when it does not hold up does the full choice run below.
            name = ("A", "B")[self.record[1]]
            for n, offset, size in self._slots():
                if n != name:
                    continue
                body, status, trailer = self._read_slot(offset, size)
                try:
                    t, consume = evaluate_slot(
                        body, status, trailer, floor, self.product_id, self.root_keys,
                        self.verify, self.max_attempts, epoch_floor)
                except OtaReject as e:
                    if str(e) not in _POLICY_REJECTS or self.stub_none:
                        break                                 # not this firmware's to run
                    t = parse_trailer(trailer)
                if self.record[3] == [(c[0], c[3], c[5]) for c in t.components]:
                    self._pending[name] = (offset, size, body, status, t, False)
                    self.stub = (self.record[0], self.record[2])
                    return self._mount(name, [])
                break
        candidates, rejects, policy = [], [], {}
        for name, offset, size in self._slots():
            body, status, trailer = self._read_slot(offset, size)
            try:
                t, consume = evaluate_slot(
                    body, status, trailer, floor, self.product_id, self.root_keys,
                    self.verify, self.max_attempts, epoch_floor)
            except OtaReject as e:
                rejects.append("%s:%s" % (name, e))
                if str(e) in _POLICY_REJECTS:
                    # Verified, but this firmware's mark policy says no. Kept for the record
                    # path below: a stub that installed this slot already applied ITS policy.
                    policy[name] = (offset, size, body, status, parse_trailer(trailer), False)
                continue
            _p, _tr, confirmed = _markers(status)
            candidates.append((name, install_counter(status), bool(confirmed)))
            self._pending[name] = (offset, size, body, status, t, consume)

        # A boot stub chose first: it installed one slot's components into the firmware area and
        # the firmware now running IS that slot's. Mount that slot -- mounting the other would run
        # an app on a firmware it was not built with -- and burn nothing: the stub burned the
        # attempt before it installed. Only a record naming exactly the components the slot's
        # trailer lists (destination, installed size and hash) counts; anything else (no
        # stub, an erased sector, a stale record, a slot that fails a signature or identity
        # check) falls through to the choice below. The slot's MARK policy is the stub's call,
        # not this firmware's: its attempt budget, the floors it read, "pending or confirmed"
        # all live in the stub that burned the attempt and installed, and the two binaries are
        # updated independently (seen: a firmware built with max_attempts 3 refusing the slot a
        # stub with 20 had just installed -- and mounting the OTHER slot's app over it).
        # The mark policy is the stub's only when the stub booted the slot: a stub that booted
        # none (its journal says so) refused it too, and mounting it would run a spent trial on
        # every boot after.
        if self.record is not None:
            stub_version, slot, reason, components = self.record
            name = ("A", "B")[slot]
            chosen = self._pending.get(name) or (None if self.stub_none else policy.get(name))
            if chosen is not None:
                t = chosen[4]
                if components == [(c[0], c[3], c[5]) for c in t.components]:
                    self._pending[name] = chosen[:5] + (False,)
                    self.stub = (stub_version, reason)
                    rejects = [r for r in rejects if not r.startswith(name + ":")]
                    return self._mount(name, rejects)
        # Try the newest, and if it cannot be ARMED fall through to the next-newest rather than
        # abandoning the boot. Failing to record an attempt is a reason to distrust that slot, not
        # a reason to strand a device that has another valid image sitting right there.
        while True:
            winner = select_slot(candidates)
            if winner is None:
                raise OtaReject("no-slot:%s" % (",".join(rejects) or "empty"))
            try:
                return self._mount(winner, rejects)
            except OtaReject as e:
                rejects.append("%s:%s" % (winner, e))
                candidates = [c for c in candidates if c[0] != winner]

    def _mount(self, winner, rejects):
        offset, size, body, status, t, consume = self._pending[winner]
        if consume:
            # BURN THE ATTEMPT BEFORE MOUNTING. If the trial image hangs, nothing after this
            # point runs -- so an attempt recorded afterwards would never be recorded at all and
            # the same slot would be retried forever. Consuming it first is what makes a hang
            # count against the trial and eventually give up.
            off = attempt_offset(status)
            if off is None:
                raise OtaReject("trial-attempts-full")
            try:
                self.write_marker(offset + size - 2 * self.block + off,
                                  ATTEMPT + b"\xff" * (_ATTEMPT_UNIT - len(ATTEMPT)))
            except OSError:
                # Cannot record the attempt, so cannot bound the trial. Running it anyway would
                # be an untracked trial: if it hung, the next boot could not tell to move on.
                raise OtaReject("trial-arm")
        if self.reread is not None:
            # Where a slot's body is deciphered into RAM there is one buffer for both slots:
            # reading the second overwrote the first, and `body` is that buffer. If it no
            # longer holds the winner it is read again, and hashed again -- what gets mounted
            # is what was verified, never the other slot's bytes under this slot's trailer.
            again = self.reread(offset, size - 2 * self.block)
            if again is not None:
                body = again
                if _sha256(memoryview(body)[:t.body_size]) != t.body_sha256:
                    raise OtaReject("body-sha")
        self.mount(memoryview(body)[:t.body_size])
        return winner, t, (",".join(rejects) or None)


last_slot = None              # 'A' or 'B'
last_payload_version = 0      # the mounted image's payload_version
last_publish_seq = 0          # ...and its publish_seq; confirm() raises the floor to
                              # whichever of the two this camera orders by
last_epoch = 0                # the mounted image's certificate epoch; confirm() raises the
                              # epoch floor to it
last_failure_reason = None    # why the OTHER slot was rejected, if this one is a fallback


# --- The camera's keys, on a factory image's boot ---------------------------
# A factory image is written only by `openmv-ota flash factory`, at a desk, and is signed with a
# factory key (one whose certificate says so). Booting one, before the app runs, is where the camera's
# keys are made if it has none (``openmv_se.provision``, which never replaces keys it has) --
# never by the app, so a camera in the field can't make or change keys, and never by a host
# breaking into a running app, which on an app that arms a watchdog resets the board. For a
# short window the flashing tool may ask, with an ``OMVKEYS <challenge>`` line on the console;
# the camera answers with its keys and its id, signed with the challenge (keys_report_digest).
# Without a request the keys are still made, silently.
#
# The window must not delay a boot nobody is flashing. Where the port can tell (stm32: the host
# has the console open, DTR), it closes after a short grace unless a host has the console open --
# a tool opens it within ~0.4 s of the camera mounting its image. Holding every factory boot for
# the full window moved the app's start into the second or two after reset when a USB host probes
# the /flash drive: on the Giga that collides with the Wi-Fi firmware load (both are on the same
# QSPI flash) and the radio fails, or hangs. The tool, if it misses the window, soft-resets the
# camera with the console held open, and the next boot waits for it.

_KEYS_WINDOW_MS = 2000           # how long a factory boot waits for the flashing tool's request
_KEYS_REQUEST = "OMVKEYS "       # ...followed by 64 hex digits: the 32-byte challenge
_KEYS_GRACE_MS = 750             # how long it waits for a host to open the console at all
_KEYS_STEP_MS = 50               # how often it looks, while it waits for one


_KEYS_CONTEXT = b"omv-keys-v1\n"  # what a key report's signature covers begins with


def keys_report_digest(challenge, identity, exchange, device_id):
    """The 32-byte SHA-256 a camera's answer to a desk is signed over: a fixed context, then the
    desk's challenge and all the answer says -- both public keys and the camera's id (``-`` for
    none) -- each after its length. So nothing between the camera and the desk can swap a key or
    the id and keep the signature, and the identity key never signs 32 bytes a desk chose (a
    challenge signed as it came could be a check-in's digest). The tool computes the same
    (``flash._keys_report_digest``)."""
    h = hashlib.sha256(_KEYS_CONTEXT)
    for part in (challenge, identity, exchange, device_id.encode()):
        h.update(struct.pack("<H", len(part)))
        h.update(part)
    return h.digest()


def keys_challenge(stream, poll, elapsed, window_ms=_KEYS_WINDOW_MS, attended=None):
    """The 32-byte challenge of an ``OMVKEYS <hex>`` line read off ``stream`` within ``window_ms``,
    or None. ``poll(ms)`` says whether a byte is waiting; ``elapsed()`` is the milliseconds since
    the window opened (``ticks_diff`` on the device: the tick counter wraps). ``attended()``, where
    the port has one, says whether a host has the console open: without one past
    ``_KEYS_GRACE_MS`` the window closes early. Other lines (the IDE, noise) are skipped; a bad
    request is no request. Pure I/O shuffling."""
    line = ""
    while True:
        now = elapsed()
        left = window_ms - now
        if attended is not None:
            if now >= _KEYS_GRACE_MS and not attended():
                return None
            left = min(left, _KEYS_STEP_MS)
        if left <= 0:
            return None
        if not poll(left):
            continue
        c = stream.read(1)
        if c == "\n":
            if line.startswith(_KEYS_REQUEST):
                try:
                    challenge = binascii.unhexlify(line[len(_KEYS_REQUEST):].strip())
                except ValueError:
                    challenge = b""
                if len(challenge) == 32:
                    return challenge
            line = ""
        elif len(line) < 80:                       # bounded: a request is 72 characters
            line += c


def factory_keys(kind, se, challenge, device_id=""):
    """Make the camera's keys if it has none, when booting a factory image (``kind``, the
    image's certificate kind, is ``_KIND_FACTORY``); the answer line for the flashing tool -- printed
    by the caller only if it asked (``challenge``) -- or None when there is nothing to do: an OTA
    image, or a firmware without ``openmv_se`` (``se`` None). The answer ends with the camera's
    ``device_id``, which the desk registers the keys under."""
    if kind != _KIND_FACTORY or se is None:
        return None
    try:
        r = se.provision()
        if r is None:
            return "SE-NONE"                       # a board with no keys at all
        keys, made = r
        if challenge is None:
            return "SE-OK"
        pub, kx, name = keys.public_key(), keys.ecdh_public_key(), device_id or "-"
        sig = keys.sign(keys_report_digest(challenge, pub, kx, name))
        return "SE-ID %s %s %s %d %s" % (binascii.hexlify(pub).decode(),
                                         binascii.hexlify(kx).decode(),
                                         binascii.hexlify(sig).decode(), made, name)
    except Exception as e:                         # damaged keys: say so, never stop the boot
        return "SE-ERROR %s" % e


# --- Device entry -----------------------------------------------------------
# Wires vfs + the ECDSA C module + the build-generated _ota_config into OtaBoot
# and runs. Device-only: on the host these imports are absent, so the module is
# inert and the logic above stays importable for tests.

def _main(cfg):  # pragma: no cover  (hardware / QEMU only)
    # FIRST: the boot stub's watchdog, when the release asked for one. Importing openmv_wdt picks
    # it up and reloads it; the steps below reload it again as they go (openmv_wdt.STUB_TIMEOUT_MS).
    try:
        import openmv_wdt
    except ImportError:  # hil-residual: every OTA firmware freezes openmv_wdt; a build without it has no stub watchdog to feed
        openmv_wdt = None  # hil-residual: same branch as the line above
    feed = openmv_wdt.feed if openmv_wdt is not None else (lambda: None)
    stub_wdt = openmv_wdt is not None and openmv_wdt.stub_running()
    if stub_wdt:
        log.info("boot: watchdog running, armed by the stub")

    import os

    import uctypes
    import vfs

    try:
        from ecdsa_verify import verify   # the C module dropped into openmv/modules/
    except ImportError:  # hil-residual: coprocessor core (AE3 M55_HE) has no mbedtls; not HIL-runnable
        # A core that doesn't build mbedtls can't verify signatures, so it never runs
        # OTA: e.g. the Alif AE3 M55_HE helper core, which is slaved to the main core
        # and has its romfs written by it. Leave mp_init's stock /rom mount in place.
        return  # hil-residual: coprocessor-core-only path (slaved core, no HIL rig)

    # Read the XIP'd partition at each slot's *absolute* address via uctypes rather
    # than slicing one whole-partition memoryview: a memoryview's offset field is
    # 24-bit on 32-bit MicroPython, so mem[off:] overflows ("memoryview offset too
    # large") for any off >= 16 MiB -- which is the BACK slot on the 24 MiB N6/AE3
    # partitions. bytearray_at aliases the address with an internal offset of 0, so
    # the body's own [:body_size] slices below stay small regardless of the slot.
    part = vfs.rom_ioctl(2, 0)
    base = uctypes.addressof(part)                   # the partition's XIP base address
    # A block-device port (mimxrt) has no rom_ioctl WRITE (rom_ioctl(4) returns -EINVAL);
    # it exposes the partition as a Flash block device instead. Reads stay XIP (the whole
    # partition is memory-mapped, so bytearray_at works on every port), but the marker
    # WRITE must go through the block device. None on the XIP/ioctl ports (stm32/alif/samd).
    bdev = part if hasattr(part, "ioctl") else None

    # The AE3's cipher engine, which this firmware keys and switches on (start_slot_engine
    # below); None everywhere else, where the stub's engine covers the booted slot alone.
    crypt = None
    if getattr(cfg, "SLOT_CRYPT", False):
        try:  # hil-residual: an import guard; boot.engine_on (the AE3) and stub.crypt (the N6, the RT1062) witness the two outcomes
            import flash_crypt as crypt  # hil-residual: same
        except ImportError:  # hil-residual: an encrypting board's firmware always carries the module
            crypt = None  # hil-residual: same branch as the line above
        if not hasattr(crypt, "enable") and not hasattr(crypt, "load"):  # hil-residual: witnessed by boot.engine_on on the AE3 and the H7 Plus and its absence elsewhere
            crypt = None  # hil-residual: the N6's and the RT1062's module: nothing for boot.py to switch on
    # A board with no engine (the H7 Plus): its module deciphers a slot's body into RAM, and
    # `copy` (openmv_slot_engine.copier, set below) is how a body is read. None elsewhere.
    raw = getattr(crypt, "raw", None)
    copy = []

    _read_seen = []
    _held = [None]                                       # the slot offset the engine's buffer holds

    def reread(off, size):
        if _held[0] == off:  # hil-residual: the H7 Plus's buffer check; both arms host-tested through OtaBoot._mount
            return None  # hil-residual: bare return (the buffer still holds this slot: nothing to do)
        return read(off, size)  # hil-residual: needs both slots read on the H7 Plus (a record that names neither); host-tested in OtaBoot._mount

    def read(off, size):
        if raw is not None and size <= cfg.CONTROL_BLOCK:
            # Control data (a status sector, a trailer, a mark) is not stored under the
            # engine's key: a copy, with the engine undone. A slot body is read as mapped.
            stored = bytearray(size)  # hil-residual: witnessed by boot.mount on the AE3: the trailer it verified came through this copy
            raw(base + off, stored)  # hil-residual: same
            return stored  # hil-residual: same
        body = uctypes.bytearray_at(base + off, size)    # the XIP alias -- witnessed below
        if copy and size > cfg.CONTROL_BLOCK:
            body = copy[0](off, size, body)  # hil-residual: witnessed by boot.engine_on on the H7 Plus: what it mounts came through this copy
            _held[0] = off  # hil-residual: bare assign (which slot the engine's one buffer holds now)
        if not _read_seen:                               # witness the read once (no per-call spam)
            _read_seen.append(1)
            log.debug("boot: slot read")
        return body                                      # hil-residual: bare return of the read var

    def mount(body):
        vfs.mount(vfs.VfsRom(body), "/rom")
        log.debug("boot: slot mounting")             # AFTER the mount, so it witnesses vfs.mount

    def write_marker(off, marker):
        # Write, then read back and verify. A rejected (negative rc) or silently failed
        # write raises OSError, which _try_slot turns into a fall-back to BACK -- we
        # never run a trial we couldn't record. The status sector is pre-erased, so the
        # block-device path writes the marker byte-granularly (3-arg writeblocks, no erase).
        if bdev is not None:
            _bs = bdev.ioctl(5, 0)
            bdev.writeblocks(off // _bs, marker, off % _bs)
            log.debug("boot: marked slot block-device")
        else:
            if vfs.rom_ioctl(4, 0, off, marker) < 0:
                raise OSError("rom_ioctl write failed")  # hil-residual: write-fault (inject-only); the OSError->golden fallback is proven by rollback/corrupt
            log.debug("boot: marked slot XIP")
        if read(off, len(marker)) != marker:
            raise OSError("marker write verify failed")  # hil-residual: verify-fault (inject-only); fallback proven by rollback/corrupt
        log.debug("boot: slot marker verified")

    try:
        vfs.umount("/rom")           # drop mp_init's whole-partition auto-mount
    except OSError:
        log.debug("boot: no prior mount")   # mp_init didn't auto-mount /rom (blank/invalid romfs)

    # A secure element a reset left wedged (one interrupted mid-exchange keeps refusing until its
    # power is cut) gets that HERE, before the slot pick below spends a trial attempt: on a board
    # whose deep sleep cuts the chip's power, openmv_se.recover sleeps 2 s and the camera boots
    # again, at no cost to the trial. Everywhere else it just returns.
    try:
        import openmv_se                      # frozen: the keys don't depend on the romfs
        openmv_se.recover(log)
        log.debug("boot: se checked")
    except ImportError:  # hil-residual: a firmware without openmv_se (a board with no keys, e.g. the Nano RP2040 Connect)
        pass  # hil-residual: nothing to recover on a board with no keys
    except Exception as e:  # hil-residual: recover() failing outright (an I2C bus fault); boot carries on
        log.warning("boot: se recovery failed: %r" % (e,))  # hil-residual: inject-only, as the line above
    feed()

    _set_stride(getattr(cfg, "CONTROL_STRIDE", 16))
    record_addr = getattr(cfg, "STUB_RECORD_ADDR", None)
    record = uctypes.bytearray_at(record_addr, _RECORD_BLOCK) if record_addr else None  # hil-residual: boards with a boot stub only
    try:
        ob = OtaBoot(
            read, verify, mount, write_marker, cfg.PARTITION_SIZE, cfg.FRONT_SIZE,
            cfg.CONTROL_BLOCK, cfg.PRODUCT_ID, cfg.ROOT_KEYS,
            getattr(cfg, "MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS), record,
            getattr(cfg, "SLOT_CRYPT", False))
        if crypt is not None:
            import key_store  # hil-residual: imports; the call below logs what it did
            import machine  # hil-residual: same
            import openmv_slot_engine  # hil-residual: same
            if raw is not None:  # hil-residual: the AE3 one way, the H7 Plus the other; boot.engine_on witnesses both
                openmv_slot_engine.start(crypt, ob, key_store, os.urandom, machine.reset, log, parse_trailer)  # hil-residual: witnessed by boot.engine_on (the AE3)
            else:
                c = openmv_slot_engine.copier(crypt, key_store, os.urandom, machine.reset, log, parse_trailer, read, base, cfg.CONTROL_BLOCK)  # hil-residual: witnessed by boot.engine_on (the H7 Plus)
                if c is not None:  # hil-residual: None only on a camera that could not make its key (boot.engine_failed)
                    copy.append(c)  # hil-residual: same line of thought as the call above
                    ob.reread = reread  # hil-residual: bare assign, same branch
        slot, trailer, reject_reason = ob.run()
        feed()
    except OtaReject as e:
        log.error("boot: no bootable slot: %s" % e)
        # NOT the end of the road under v2. There is no factory image to retreat to, so hand
        # off to the firmware-resident recovery flow, which brings up the network and installs
        # until a working image exists. It does not return. If it is somehow absent (a firmware
        # built without it), re-raise -- halting is at least visible, where continuing into an
        # unmounted /rom would not be.
        try:  # hil-residual: the no-slot path itself is the `no_slot` scenario; this import guard sits inside it
            import openmv_recovery  # hil-residual: frozen module, present in every OTA firmware; the ImportError arm below is for a build without it
        except ImportError:  # hil-residual: firmware built without the recovery modules
            raise e from None  # hil-residual: bare re-raise; boot.no_slot above is the witness
        # Recovery follows no slot, but the stub's version still bounds the releases it may
        # take (`min_stub`): without it, none that sets one.
        cfg.last_stub = ob.record and (ob.record[0], ob.record[2])  # hil-residual: the no_slot scenario's path, as the import above
        openmv_recovery.run(cfg)  # hil-residual: recovery never returns (installs + reboots, or retries forever)
        raise  # hil-residual: unreachable unless recovery declined (no SERVER_URL stamped)
    if ob.stub is not None:  # hil-residual: boards with a boot stub only
        log.info("boot: stub %d installed %s, reason %d" % (ob.stub[0], slot, ob.stub[1]))  # hil-residual: same
    # The watchdog against the release that asked for it. Asked for and not running: a stub that
    # predates it, or an id the board doesn't have. Running unasked: it was armed at an earlier
    # boot and a reset did not stop it -- openmv_wdt reloads it all the same.
    if trailer.wdt_en and not stub_wdt:
        log.warning("boot: watchdog asked for, not running")
    elif stub_wdt and not trailer.wdt_en:
        log.warning("boot: watchdog running, armed before this boot")
    if reject_reason is None:
        log.info("boot: mounted %s (payload %d)" % (slot, trailer.payload_version))
    else:
        # NOT "FRONT rejected": under A/B the rejected slot may be either one, and which it was
        # is the useful half of this line. It also means a REJECTION HAPPENED, which is what the
        # negative HIL paths key on -- a happy boot never emits it.
        log.warning("boot: rejected %s -> mounted %s (payload %d)"
                    % (reject_reason, slot, trailer.payload_version))

    global last_slot, last_payload_version, last_publish_seq, last_failure_reason, last_epoch
    last_slot, last_payload_version, last_publish_seq, last_failure_reason = (
        slot, trailer.payload_version, trailer.publish_seq, reject_reason)
    last_epoch = trailer.epoch
    # Mirror onto _ota_config, the module the app's openmv_ota lib reads (both import it,
    # and modules are cached, so this persists in-VM without re-running boot.py).
    cfg.last_slot = slot
    cfg.last_payload_version = trailer.payload_version
    cfg.last_publish_seq = trailer.publish_seq
    cfg.last_epoch = trailer.epoch
    cfg.last_failure_reason = reject_reason
    cfg.last_stub = ob.stub                        # (stub_version, reason), or None
    try:  # hil-residual: an import guard around a pure call (openmv_rtc.floor is host-tested)
        # The image is signed, and says when it was built: it is at least that late. The
        # clock's own floor is the FIRMWARE's build, which an app update never moves.
        import openmv_rtc  # hil-residual: frozen beside boot.py on every OTA firmware
        openmv_rtc.floor(trailer.built)  # hil-residual: pure; host-tested in test_device_rtc
    except Exception:  # hil-residual: no clock module (a firmware without it): nothing to tell
        pass  # hil-residual: bare pass

    os.chdir("/rom")
    sys.path[:] = ["/rom", "/rom/lib", ".frozen"]
    if trailer.kind == _KIND_FACTORY:              # a factory image: the camera's keys
        try:
            import openmv_se as se                 # the firmware's, unless the image carries its own
        except ImportError:  # hil-residual: a firmware without openmv_se (a board with no keys, e.g. the Nano RP2040 Connect); boot.keys after it reads "None"
            se = None  # hil-residual: same branch as the line above
        import select
        import time
        p = select.poll()
        p.register(sys.stdin, select.POLLIN)
        try:
            import pyb
            attended = pyb.USB_VCP().isconnected   # hil-residual: stm32 DTR query; no marker tells the branches apart (boot.keys after it fires either way), host-tested via keys_challenge(attended=)
        except (ImportError, AttributeError):  # hil-residual: ports without pyb.USB_VCP (mimxrt, alif) have no DTR query; their window runs in full
            attended = None  # hil-residual: same branch as the line above
        start = time.ticks_ms()
        feed()                                     # the window below is 2 s of waiting
        challenge = keys_challenge(sys.stdin, lambda ms: p.poll(ms),
                                   lambda: time.ticks_diff(time.ticks_ms(), start),
                                   attended=attended)
        device_id = ""
        if challenge is not None:                  # a desk is asking: it registers this id
            try:  # hil-residual: runs only during `flash factory`, before a HIL run's capture starts
                import openmv_ota  # hil-residual: same; the id the check-in sends, so the registry matches
                device_id = openmv_ota.identity().get("device_id", "")  # hil-residual: same
            except Exception:  # hil-residual: a factory romfs without openmv_ota can't name the camera; the desk then refuses to register it
                pass  # hil-residual: same branch as the line above
        answer = factory_keys(trailer.kind, se, challenge, device_id)
        if challenge is not None:
            # ONE write, newline included, then a beat for USB to send it: print() writes the
            # newline separately, and on the N6 that last write could still be queued when the app
            # started and stopped servicing the port -- the desk got the whole line but its end.
            # "\n", not "\r\n": stdout turns it into "\r\n" itself (and "\r\n" into "\r\r\n")
            sys.stdout.write(answer + "\n")  # hil-residual: answered during `flash factory`, before a HIL run's capture starts; the flash's own "keys made/present" report proves it
            time.sleep_ms(100)  # hil-residual: same branch as the line above
        log.info("boot: keys %s" % answer)
    feed()                                         # the network write below may erase flash
    # THE NETWORK run() KEPT WHILE A WATCHDOG WAS ARMED (openmv_ota._save_network): written here,
    # before the app, because a reset disarms the watchdog and only the app arms it again.
    # The module goes again after: what it read stays out of the app's heap until the app asks.
    try:
        import openmv_netcfg               # frozen on a board with a network: none, nothing loaded
        import openmv_backup               # the image's (romfs)
        try:
            if openmv_netcfg.save_kept(openmv_backup):
                log.info("boot: saved the network for recovery")
        finally:
            sys.modules.pop("openmv_backup", None)  # hil-residual: every network boot; a forgotten module logs nothing (boot.ready after it proves the boot went on)
    except ImportError:  # hil-residual: a board with no network (the M4), or an image without openmv_backup
        pass  # hil-residual: same branch as the line above
    except Exception as e:  # hil-residual: a /flash that will not take the write; kept for the next boot
        log.warning("boot: could not save the network for recovery (%r)" % (e,))  # hil-residual: same branch as the line above
    feed()                                         # the app's first STUB_TIMEOUT_MS starts here
    log.info("boot: ready, running app")


try:                                   # the build generates _ota_config beside boot.py
    import _ota_config as _cfg
except ImportError:                    # host / tests: stay inert and importable
    _cfg = None
if _cfg is not None:
    _main(_cfg)  # pragma: no cover
