"""OpenMV OTA runtime helpers for the *main* core (packed into ``/rom/lib``).

``openmv-ota project new --ota`` scaffolds this package into a project's
``app/lib/openmv_ota/``; it runs under MicroPython on the camera. The public calls
are what an app uses around an OTA update:

    status()   -> a dict describing the running FRONT image's trial state (read-only)
    confirm()  -> keep the running image: write CONFIRMED iff it's an un-confirmed
                  one-shot trial, else no-op (idempotent). Call once your app has
                  validated itself healthy -- NOT blindly at boot, or you defeat the
                  rollback safety.
    sync()     -> apply any bundled resources (``data/resources.json``) whose target
                  partition differs from the bundled copy -- e.g. write the AE3
                  coprocessor romfs into the helper core's partition. A flash erase +
                  chunked write of a whole partition, so NOT quick -- it feeds the
                  watchdog (openmv_wdt) like install() does. Idempotent; call early
                  (before the helper core is used). No-op when nothing is bundled.
    wifi()     -> start joining a Wi-Fi network on whichever interface the board has
                  (WLAN, or the WINC1500 shield's WINC) and return it.
    builtin_ca() -> the TLS trust anchors frozen into the firmware (or None on a
                  non-OTA build) -- the store install() trusts by default, public
                  so an app's own TLS connections can reuse it.
    tls_configure(ctx, ssl, ca) -> sets a client SSLContext to the camera's one TLS rule:
                  verify against ``ca``; with none, unverified only on a firmware
                  built ``TLS_VERIFY = False`` (the M4/M7/H7), else refuse.
    cloud_level() -> what this camera does on the hosted OpenMV Cloud, as its firmware
                  was built: "full", "no-live" (no Live video) or "ota-only" (no Live,
                  console or telemetry either). The cloud SDK never starts what it leaves out.
    install()  -> download a gzipped FRONT-slot image over HTTPS and install it:
                  write the FRONT slot, arm the one-shot trial, reboot. Does NOT
                  return on success. Call with the network already up, after any app
                  teardown (the install erases /rom, so the app can't continue).

Like the frozen ``boot.py`` this module is self-contained -- it can't import the
host ``openmv_ota.ota.*`` packages under MicroPython, so the status-marker constants
are duplicated here and pinned against the originals by ``test_openmv_ota_runtime``.
The pure logic takes injected I/O so it is host-testable; the device entry points
wire the real ``vfs``/``uctypes``/``_ota_config``.

RAM BUDGET: this module runs inside your application, so its memory is your
memory. Every buffer here has a ceiling. Nothing is sized by a file's length, a
response body, a length field off the wire, or a queue that grows while the
network is down: reads use bounded windows of a few KB, anything larger is
streamed, and large data is aliased with memoryview/bytearray_at rather than
copied.
"""

import hashlib
import struct

# Re-export the frozen OTA logger so the app can ``openmv_ota.log.info("...")`` (it's the
# standard ``logging.getLogger("openmv_ota")``) and the lib's own device paths can log.
# Absent on the host (and on a firmware built without the frozen openmv_log) -> a null
# logger, so callers never need to guard.
try:
    from openmv_log import log
except ImportError:
    class _NullLog:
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

# The watchdog helper (frozen as openmv_wdt) -- sync() does a flash erase + chunked write
# of a whole partition, which can be slow enough to trip an enabled watchdog, so it feeds
# it the same minimal way install() does. Absent on the host / a build without a watchdog.
try:
    import openmv_wdt as _wdt
except ImportError:
    _wdt = None

class _NoWdt:  # pragma: no cover  (fallback relax() context when no watchdog is frozen)
    def __enter__(self):
        return self  # hil-residual: bare return of self (CM enter)

    def __exit__(self, *a):
        return False  # hil-residual: bare const return (CM exit)


def _wdt_relax():  # pragma: no cover  (device)  # hil-residual-fn: thin wrapper over openmv_wdt.relax; callers (run() check-in, _partition_apply) are device-network/coproc paths, exercised only under an ENABLED watchdog
    return _wdt.relax() if _wdt is not None else _NoWdt()


def _wdt_feed():  # pragma: no cover  (device)
    if _wdt is not None:
        _wdt.feed()
        log.debug("wdt: feed")                        # HIL path witness (fed each poll in run())

# --- Status markers (mirror of openmv_ota.ota.status / boot.py) --------------

MARKER_SIZE = 16
_PENDING_OFF = 0
_TRIED_OFF = 16
_CONFIRMED_OFF = 32
_REPR_OFF = 48
_STATUS_READ = 4 * MARKER_SIZE                   # pending/tried/confirmed + repr


def _set_stride(stride):
    """Space the control records ``stride`` apart (default 16; 32 on ECC-word flash
    like the H7-classic's internal romfs, where each record owns one one-shot flash
    word). Mirrors boot._set_stride; record contents never change."""
    global _TRIED_OFF, _CONFIRMED_OFF, _REPR_OFF, _STATUS_READ, _COUNTER_OFF
    global _SLOT_READ, _ROLLBACK_STRIDE, _FLOOR_OFF, _EPOCH_OFF
    _TRIED_OFF = stride
    _CONFIRMED_OFF = 2 * stride
    _REPR_OFF = 3 * stride
    _STATUS_READ = 3 * stride + MARKER_SIZE
    _COUNTER_OFF = 4 * stride
    _SLOT_READ = _COUNTER_OFF + _COUNTER_LEN
    _ROLLBACK_STRIDE = max(_ROLLBACK_ENTRY, stride)
    _FLOOR_OFF = 5 * stride + 64 * max(16, stride)   # the floor region: past the attempt region
    entries = min(64, (4096 - _FLOOR_OFF) // (2 * _ROLLBACK_STRIDE))  # two regions must fit
    _EPOCH_OFF = _FLOOR_OFF + entries * _ROLLBACK_STRIDE  # the epoch floor's: right after it


def _use_cfg_stride(cfg):
    """Apply the board's stride once (idempotent; every public entry calls it)."""
    _set_stride(getattr(cfg, "CONTROL_STRIDE", 16))


def _marker(label):
    return hashlib.sha256(b"openmv-ota.status." + label).digest()[:MARKER_SIZE]


PENDING = _marker(b"pending")
TRIED = _marker(b"tried")
CONFIRMED = _marker(b"confirmed")
REPR_FULL = _marker(b"repr.full")
REPR_DELTA = _marker(b"repr.ocdl")


def _markers(status):
    """``(pending, tried, confirmed)`` booleans for a status sector."""
    return (status[_PENDING_OFF:_PENDING_OFF + MARKER_SIZE] == PENDING,
            status[_TRIED_OFF:_TRIED_OFF + MARKER_SIZE] == TRIED,
            status[_CONFIRMED_OFF:_CONFIRMED_OFF + MARKER_SIZE] == CONFIRMED)


_COUNTER_OFF = 64                                # install counter: u32 || ~u32
_COUNTER_LEN = 8
_SLOT_READ = _COUNTER_OFF + _COUNTER_LEN         # markers + repr + counter

# Just enough of a slot trailer to read its payload_version and body_sha256 -- the only
# fields wanted here. Parsing no further is deliberate: this runs inside the app on every
# check-in, and the authoritative parse (with the signature check that makes the fields
# trustworthy) already happened in boot.py. What is read here is a REPORT, never a
# decision -- the sha lets the fleet see which exact BYTES each slot holds (the operator's
# answer to "which delta bases must this release cover?").
_TRAILER_MAGIC = b"OMVR"
# Header version 4: framing (magic, version, body_size, comp_count, meta_size), then the
# versions (min_stub, payload_version), the stub's resources, the three 64-bit identity
# fields at 40/48/56, and body_sha256 at 64 (openmv_ota.ota.trailer; pinned by a test).
_TRAILER_VERSION_OFF = 24                        # payload_version
_TRAILER_SHA_OFF = 64                            # body_sha256, 32 raw bytes
_TRAILER_READ = _TRAILER_SHA_OFF + 32


def _trailer_version(trailer):
    """A slot trailer's ``payload_version``; 0 if it does not parse (blank or torn)."""
    if len(trailer) < _TRAILER_READ or bytes(trailer[:4]) != _TRAILER_MAGIC:
        return 0
    return struct.unpack_from("<I", trailer, _TRAILER_VERSION_OFF)[0]


def _trailer_body_sha(trailer):
    """A slot trailer's ``body_sha256`` as hex; "" if it does not parse (blank or torn)."""
    if len(trailer) < _TRAILER_READ or bytes(trailer[:4]) != _TRAILER_MAGIC:
        return ""
    import binascii
    return binascii.hexlify(trailer[_TRAILER_SHA_OFF:_TRAILER_SHA_OFF + 32]).decode()


def _install_counter(status):
    """A slot's install counter, or ``None`` if blank/torn (mirror of ``boot.install_counter``)."""
    if len(status) < _COUNTER_OFF + _COUNTER_LEN:
        return None
    value, check = struct.unpack_from("<II", status, _COUNTER_OFF)
    return value if (value ^ 0xFFFFFFFF) == check else None


def _representation_of(status):
    """How this slot's image was installed: ``"full"`` / ``"delta"`` / ``None`` (unwritten)."""
    m = status[_REPR_OFF:_REPR_OFF + MARKER_SIZE]
    if m == REPR_FULL:
        return "full"
    if m == REPR_DELTA:
        return "delta"
    return None


# --- Anti-rollback floor (mirror of openmv_ota.ota.rollback) -----------------

_ROLLBACK_ENTRY = 16                              # u64 key || u64 ~key
_ROLLBACK_STRIDE = 16
_MASK64 = 0xFFFFFFFFFFFFFFFF
_FLOOR_OFF = 80 + 64 * 16                         # floor entries: the status sector's tail
_EPOCH_OFF = _FLOOR_OFF + 64 * 16                 # certificate-epoch floor entries, after them


def _rollback_entry(key):
    return struct.pack("<QQ", key & _MASK64, (key & _MASK64) ^ _MASK64)


def _rollback_floor_of(sector):
    """The highest valid key recorded in a rollback sector (0 if none)."""
    floor = i = 0
    n = len(sector)
    while i + _ROLLBACK_ENTRY <= n:
        key, check = struct.unpack_from("<QQ", sector, i)
        if (key ^ _MASK64) == check and key > floor:
            floor = key
        i += _ROLLBACK_STRIDE
    return floor


def _rollback_append_offset(sector):
    """Offset of the first blank entry slot, or None if the sector is full."""
    blank = b"\xff" * _ROLLBACK_ENTRY
    i = 0
    n = len(sector)
    while i + _ROLLBACK_ENTRY <= n:
        if bytes(sector[i:i + _ROLLBACK_ENTRY]) == blank:
            return i
        i += _ROLLBACK_STRIDE
    return None


# --- pure logic (host-testable; all flash I/O injected) ---------------------

def _status_of(status_sector):
    """Decode a slot's status sector into the app-facing trial state.

    ``trial`` means an installed image that has not been committed yet -- the state
    ``confirm()`` acts on. Under v2 that is ``pending and not confirmed``: boot.py no longer
    writes TRIED, because a trial now gets several attempts and each is recorded by consuming
    one byte of the attempt region. TRIED is still decoded (a v1-era slot may carry it) but it
    is no longer part of the decision, and requiring it here would mean NO trial was ever
    confirmable -- every update would roll back."""
    pending, tried, confirmed = _markers(status_sector)
    return {
        "pending": pending,
        "tried": tried,
        "confirmed": confirmed,
        "trial": pending and not confirmed,
    }


def _needs_confirm(status_sector):
    """True iff this slot holds an un-confirmed trial."""
    return _status_of(status_sector)["trial"]


def _should_confirm(slot, status_sector):
    """True iff confirm() should write CONFIRMED: we booted a slot *and* that slot holds an
    un-confirmed trial.

    In v1 this also checked ``slot == 'FRONT'``, because the status sector was always FRONT's:
    if we had fallen back to BACK, FRONT still looked like an un-confirmed trial and confirming
    it would resurrect the bad image. Under A/B the caller reads the RUNNING slot's own sector,
    so the guard is structural rather than a name comparison -- there is no way to confirm a
    slot we did not boot. What remains is the case where boot.py did not run at all
    (``slot`` is None), where there is nothing to confirm."""
    return slot is not None and _needs_confirm(status_sector)


# Streaming unit for partition compare/write. A multiple of every flash write
# alignment, so chunked writes never need per-port re-alignment, and only one chunk
# is ever held in RAM -- never a whole (up to ~1 MiB) image.
_CHUNK = 4096
_RESP_HEADERS_MAX = 64     # most a sane server sends is a handful; this only has to be far enough
#                              above normal that it never trips on a real reply while still ending a
#                              header stream that never does.
_RESP_LINE_KEEP = 128        # of a status or header line: all this reader looks at is its
#                              start (the status, Content-Length, Date). The rest is read and
#                              dropped, so a line of any length costs this much RAM and no more.
_RESP_DEADLINE_MS = 30000    # for the whole answer, status line to last body byte. The socket
#                              timeout bounds one recv, and an answer dripped a byte per timeout
#                              passed every recv while it kept the poll loop, and the app's
#                              scheduler with it, for as long as the server cared to.
_RESP_MAX = 8 * 1024         # a check-in reply is grants + version info;
                             # kept roomy on purpose -- rejecting a real
                             # reply breaks OTA, the costlier failure
_ANSWER_COST = 12 * 1024     # heap the check-in answer may take parsed (_json_cost). The most
#                              the server sends (eight streams named at the limit, a lockbox,
#                              a long manifest URL) is under 10 KB; 455 strings of 16
#                              characters (8 KB sent) are 24 KB, more than an M4 has to give.
_ASSET_MAX = 256 * 1024      # our own shipped installer.py / ca.pem
_CHECKIN_TIMEOUT = 15        # socket timeout (s) for the check-in: bounds the TLS handshake and each
                             # recv so a stalled server can't hang the poll loop forever. settimeout
                             # (not poll) is also what makes the check-in work over the WINC1500 (the
                             # H7 wifi shield), which implements no select/poll -- see _checkin.
_RECV_POLL_MS = 20           # the AE3 reads the answer NON-BLOCKING (see _recv): while no byte has come
#                              the camera feeds the watchdog and waits this long, a few times a
#                              ~100 ms window. A byte that is there is read at once.
_EAGAIN = (11, -11)          # "would block": what a non-blocking read with nothing yet may raise


def _streams_equal(file_chunks, read_target, feed=None):
    """True iff a file (yielded as ``file_chunks``) matches a target byte-for-byte.
    ``read_target(off, n)`` returns the ``n`` target bytes at offset ``off``. Streamed:
    one chunk at a time, so neither whole image is materialised in RAM. ``feed`` (if given)
    is called per chunk -- the already-applied case re-reads the whole partition every
    boot, long enough to need watchdog feeding."""
    off = 0
    for chunk in file_chunks:
        if read_target(off, len(chunk)) != chunk:
            return False
        off += len(chunk)
        if feed is not None:
            feed()
    return True


def _check_readback(actual, expected):
    """Raise OSError if a write/erase read-back differs from what it should be -- the
    extra check that the flash actually took the operation, beyond a success return."""
    if actual != expected:
        raise OSError("flash verify failed")


class _Progress:
    """Throttled progress reporter for ``sync()``'s chunked write: logs at every new 10%
    step -- so a multi-second sync shows movement without a log line per 4 KiB chunk.
    ``label`` is the resource name. (``install()`` can't use this: it erases the partition
    this lib lives in, so it logs from its own RAM-resident reporter in installer.py.)"""

    def __init__(self, label):
        self._label = label
        self._step = -1

    def __call__(self, done, total):
        pct = done * 100 // total if total else 100
        step = pct // 10
        if step > self._step:
            self._step = step
            log.info("%s: %d%% (%d/%d bytes)" % (self._label, pct, done, total))


# --- device entry points ----------------------------------------------------
# Thin wrappers that wire the real vfs/uctypes/_ota_config to the pure logic
# above. Device-only (need MicroPython + a frozen _ota_config), so they're
# excluded from host coverage and exercised under QEMU, exactly like boot.py's
# _main. Flash reads use uctypes.addressof + bytearray_at (not a whole-partition
# memoryview slice), so they're safe past the 16 MiB mark on N6/AE3.

def _slot_bounds(cfg, slot):
    """``(offset, size)`` of ``slot`` in the partition -- the mirror of ``boot.OtaBoot._slots``
    (pinned by a test). ``None``/unknown slot answers for A, which is where a device that never
    ran boot.py would be looking anyway."""
    front = cfg.FRONT_SIZE
    if front <= 0 or front >= cfg.PARTITION_SIZE:
        return 0, cfg.PARTITION_SIZE                  # SINGLE: one slot, whole partition
    if slot == "B":
        return front, front
    return 0, front


def _status_offset(cfg, slot):
    """Absolute offset of ``slot``'s status sector: the block before its trailer block.

    v1 had this hardcoded to FRONT because FRONT was the only slot anything ever wrote. Under
    A/B, confirm() and status() must read the slot the device is actually RUNNING -- reading
    A's sector while running B would report the wrong trial state and, worse, confirm the
    wrong image."""
    off, size = _slot_bounds(cfg, slot)
    return off + size - 2 * cfg.CONTROL_BLOCK


def _stored_view(addr, size):  # pragma: no cover
    """``size`` bytes at flash address ``addr`` as the part holds them: an alias over the
    memory map -- except on a board whose cipher engine deciphers every read of the map (the
    AE3, ``flash_crypt.raw``), where a slot's control data is not stored under the engine's
    key and comes back as a copy with the engine undone. Control data only: a few KB."""
    import uctypes  # hil-residual: an import; the callers' markers (read.slot_alias, status.slot_read) witness the function
    try:  # hil-residual: an import guard, witnessed by the same markers on boards with and without the module
        import flash_crypt  # hil-residual: same
        raw = getattr(flash_crypt, "raw", None)  # hil-residual: same
    except ImportError:  # hil-residual: same
        raw = None  # hil-residual: same
    if raw is None:  # hil-residual: same
        return uctypes.bytearray_at(addr, size)  # hil-residual: bare return of the alias (every board but the AE3)
    buf = bytearray(size)  # hil-residual: the AE3's copy; witnessed by the marks and floors every confirm reads back through it
    raw(addr, buf)  # hil-residual: same
    return buf  # hil-residual: same


def _read_at(part_index, off, size):  # pragma: no cover
    import uctypes
    import vfs
    base = uctypes.addressof(vfs.rom_ioctl(2, part_index))
    view = _stored_view(base + off, size)             # the XIP alias -- witnessed below
    log.debug("read: slot alias")                     # HIL path witness (status/verify read each boot)
    return view  # hil-residual: bare return of the aliased view


def _rom_write(*args):  # pragma: no cover
    """A romfs write ioctl (WRITE_PREPARE / WRITE) that raises on failure: the port
    returns a negative MicroPython errno on error (0 or a positive value on success)."""
    import vfs
    rc = vfs.rom_ioctl(*args)
    if rc < 0:
        raise OSError(-rc)  # hil-residual: bare raise on a negative errno (write-fault, inject-only)
    log.debug("write: rom ioctl")                     # HIL path witness (XIP confirm/rollback write)
    return rc  # hil-residual: bare return of the ioctl rc


def _file_chunks(path):  # pragma: no cover
    f = open(path, "rb")
    streamed = False
    try:
        while True:
            chunk = f.read(_CHUNK)
            if not chunk:
                return  # hil-residual: bare generator end at EOF
            yield chunk
            if not streamed:                          # witness once per stream, not per chunk
                streamed = True
                log.debug("partition: file streamed")  # HIL path witness (a consumer took a chunk)
    finally:
        f.close()  # hil-residual: generator cleanup; runs at EOF or when the consumer stops


def _write_verified(part_index, off, data):  # pragma: no cover
    """WRITE then read back and verify -- raises OSError on a bad rc or a read-back
    mismatch, so a failed/partial flash write never passes silently.

    Handles BOTH romfs write models, the same split boot.py and the installer make:
      * XIP/ioctl ports (stm32/alif/samd): the ranged ``rom_ioctl(4)`` WRITE, read back
        through the XIP mapping.
      * block-device ports (mimxrt): ``rom_ioctl(4)`` is -EINVAL, so program byte-granularly
        through the block device (3-arg ``writeblocks``, no erase -- markers/rollback entries
        are 1->0 programs into an already-erased region) and read back through the SAME
        device's ``readblocks`` (an immediate write-then-read is coherent -- what the
        installer's per-chunk verify relies on; the XIP mapping can lag a fresh write).
    Without the block-device branch, confirm() crashed with OSError(EINVAL) on mimxrt -- the
    trial installed + booted but could never confirm, so it always rolled back to golden."""
    import vfs
    part = vfs.rom_ioctl(2, part_index)
    if hasattr(part, "ioctl"):                        # block-device (mimxrt)
        bs = part.ioctl(5, 0)                         # MP_BLOCKDEV_IOCTL_BLOCK_SIZE
        part.writeblocks(off // bs, data, off % bs)   # 3-arg: byte-granular, no erase
        back = bytearray(len(data))                   # len(data) is a marker/entry: bounded
        part.readblocks(off // bs, back, off % bs)
        _check_readback(back, data)
        log.debug("verify: write block-device")        # the confirm/rollback write path witness
    else:                                             # XIP/ioctl ports (stm32/alif/samd)
        _rom_write(4, part_index, off, data)
        _check_readback(_read_at(part_index, off, len(data)), data)
        log.debug("verify: write XIP")                 # the confirm/rollback write path witness


def _boot_result():  # pragma: no cover
    """What boot.py recorded this boot (it mirrors its result onto _ota_config):
    ``(slot, payload_version, fallback_reason)``. Defaults if boot.py didn't run."""
    import _ota_config
    result = (getattr(_ota_config, "last_slot", None),
              getattr(_ota_config, "last_payload_version", 0),
              getattr(_ota_config, "last_failure_reason", None))
    log.debug("status: boot result")                  # HIL path witness (boot-result tuple built)
    return result  # hil-residual: bare return of the boot-result tuple


def status():  # pragma: no cover
    """What boot.py did this boot, for the app/updater to inspect or report:

        slot             'A' | 'B' | None            which slot booted
        fallback_reason  str | None                  why the other slot was rejected, if it was
        payload_version  int                         the booted image's version
        representation   'full' | 'delta' | None     how this image was installed
        pending/tried/confirmed/trial                the RUNNING slot's trial-marker state

    A ``fallback_reason`` means the newest slot was rejected and the device is running the
    previous image -- the last update that worked; worth reporting upstream."""
    import _ota_config
    _use_cfg_stride(_ota_config)
    slot, version, reason = _boot_result()
    sector = _read_at(0, _status_offset(_ota_config, slot), _STATUS_READ)
    s = _status_of(sector)
    s["slot"] = slot
    s["fallback_reason"] = reason
    s["payload_version"] = version
    # The running image's publish counter, and whether THIS camera orders by it. Only a
    # PRODUCT_ID 0 camera does -- it can be moved between product lines, so a per-product
    # version cannot order its images. Reported because the server cannot work it out:
    # `product_id` in the check-in comes from the running image, not from the firmware.
    s["publish_seq"] = int(getattr(_ota_config, "last_publish_seq", 0) or 0)
    s["orders_by_seq"] = _ota_config.PRODUCT_ID == 0
    s["representation"] = _representation_of(sector)
    s["stub"] = _stub_state(_ota_config)
    log.debug("status: read")                         # HIL path witness (runs every boot/checkin)
    return s  # hil-residual: bare return of the status dict


def _stub_state(cfg):
    """The boot stub that chose this boot, from the install record boot.py read
    (``cfg.last_stub = (stub_version, reason)``): ``{"version", "reason"}``, or None on a board
    without a stub or when no record was followed. The fleet carries mixed stub versions
    forever, so the server needs this to know which releases (``min_stub``) a camera can take."""
    last = getattr(cfg, "last_stub", None)
    state = {"version": int(last[0]), "reason": int(last[1])} if last else None
    journal = _journal(cfg)
    if journal:
        # What the stub decided on the boots that were not ordinary ones: the newest
        # entries, each [seq, slot, reason, cause_a, cause_b, events]. The server keeps the
        # last seq it saw, so sending them again costs it nothing.
        state = state or {}
        state["journal"] = journal
    return state


_JOURNAL_OFFSET = 2048         # of the journal in the install record's block
_JOURNAL_SIZE = 2048
_JOURNAL_KEEP = 8              # entries a check-in carries
_journal_cache = None


def _journal_parse(data):
    """The newest ``_JOURNAL_KEEP`` entries of the stub's boot journal (mirror of
    ``openmv_ota.ota.boot_journal.parse``), oldest first. Steps by 16 bytes and ends at the
    second erased step in a row, which reads a journal written a 16-byte or a 32-byte word
    at a time. RAM: one 16-byte window at a time, at most ``_JOURNAL_KEEP`` short lists
    kept. Pure."""
    import binascii
    out = []
    blanks = 0
    for at in range(0, len(data) - 15, 16):
        raw = bytes(data[at:at + 16])
        if raw == b"\xff" * 16:
            blanks += 1
            if blanks == 2:
                break
            continue
        blanks = 0
        tag, slot, reason, cause_a, cause_b, _r, seq, events, crc = struct.unpack("<BBBBBBHII", raw)
        if tag != 1 or (binascii.crc32(raw[:12]) & 0xFFFFFFFF) != crc:
            continue
        out.append([seq, slot, reason, cause_a, cause_b, events])
        if len(out) > _JOURNAL_KEEP:
            out.pop(0)
    return out


def _journal(cfg):
    """The boot journal's newest entries, read once: only the stub writes it, before the
    firmware starts. Empty on a board without a stub."""
    global _journal_cache
    if _journal_cache is None:
        addr = getattr(cfg, "STUB_RECORD_ADDR", None)
        _journal_cache = _journal_parse(_journal_flash(addr)) if addr else []
    return _journal_cache


def _journal_flash(addr):  # pragma: no cover  (device: XIP flash)  # hil-residual-fn: boards with a boot stub only; the parse it feeds is host-tested
    """The journal half of the record's block, aliased, not copied."""
    import uctypes
    return uctypes.bytearray_at(addr + _JOURNAL_OFFSET, _JOURNAL_SIZE)


def _slot_names(cfg):
    """``['A']`` in single-image mode, ``['A', 'B']`` under A/B -- the mirror of the slot
    table boot.py and the installer build (pinned by a test)."""
    front = cfg.FRONT_SIZE
    if front <= 0 or front >= cfg.PARTITION_SIZE:
        return ["A"]
    return ["A", "B"]


def _slot_report(name, running, sector, version, body_sha=""):
    """One slot's line in the check-in payload -- pure, so it is host-testable."""
    pending, _tried, confirmed = _markers(sector)
    return {
        "slot": name,
        "running": name == running,
        "payload_version": int(version),
        # the slot's exact bytes, named: with --allow-republish a version is not an
        # identity, and delta bases match by sha -- so the fleet view needs the sha too
        "body_sha256": body_sha,
        "counter": _install_counter(sector),
        "confirmed": bool(confirmed),
        "pending": bool(pending),
    }


def slots():  # pragma: no cover
    """Every slot's state, newest-first by install counter -- what the device is running AND
    what it would fall back to.

    This is the one thing an operator cannot infer from the running image alone, and under A/B
    it is the thing worth knowing: a device running an unconfirmed trial with a confirmed
    previous release behind it is in a different position from one whose only other slot is
    blank. Bounded by construction -- at most two slots, six small fields each -- and the flash
    reads are ``uctypes`` aliases over the XIP mapping, so nothing here copies a sector."""
    import _ota_config
    _use_cfg_stride(_ota_config)
    import uctypes
    import vfs
    base = uctypes.addressof(vfs.rom_ioctl(2, 0))
    running, _v, _r = _boot_result()
    out = []
    for name in _slot_names(_ota_config):
        off, size = _slot_bounds(_ota_config, name)
        sector = _stored_view(base + off + size - 2 * _ota_config.CONTROL_BLOCK, _SLOT_READ)
        trailer = _stored_view(base + off + size - _ota_config.CONTROL_BLOCK, _TRAILER_READ)
        out.append(_slot_report(name, running, sector, _trailer_version(trailer),
                                _trailer_body_sha(trailer)))
        log.debug("status: slot read")                 # bounded: once per slot (at most twice)
    out.sort(key=_counter_key, reverse=True)
    log.debug("status: slots ready")                   # ...and once for the sorted result
    return out  # hil-residual: bare return of the slot list


def _counter_key(entry):
    """Sort key for :func:`slots`: an unreadable counter sorts LAST, exactly as it does in
    ``boot.select_slot`` -- a slot we cannot order is never claimed to be the newest."""
    counter = entry.get("counter")
    return -1 if counter is None else counter


def _board_id_fallback():  # pragma: no cover  (device: per-port UID)  # hil-residual-fn: only runs where omv.board_id() is empty, which is a firmware bug this works around; its arithmetic is host-tested in tests/build/test_identity_fallback.py
    """This camera's canonical id where ``omv.board_id()`` cannot give it.

    py_omv.c guards on ``#ifdef OMV_BOARD_UID_ADDR``, which is not a macro on the Alif,
    so ``board_id()`` there returns "". This reconstructs the same string from
    ``machine.unique_id()`` for that one port, derived from the port's own source rather
    than guessed:

    * ``se_services_get_unique_id()`` fills 8 bytes into a 12-byte array whose tail stays
      zero, and ``alif_hal.c`` then reverses all 12 in place to match the USB serial.
    * ``board_id()`` prints the words back at offsets 8, 4, 0 as ``%08X``, which reverses
      it a second time.

    The two reversals cancel, so the id is the raw bytes, uppercase, zero-padded to 12 --
    and that is the shape every registered AE3 carries. Deliberately ONE port: the same
    arithmetic is wrong on rp2, where the words are swapped and not padded, and unneeded
    everywhere else. Returns "" when it has nothing trustworthy to offer, and it stops
    running at all the moment the firmware returns a real id."""
    try:
        import sys
        if sys.platform != "alif":
            return ""        # hil-residual: every other port either has a working board_id or is not ours to guess
        import machine
        uid = machine.unique_id()
    except (ImportError, AttributeError):  # hil-residual: no sys.platform/machine.unique_id on this port
        return ""  # hil-residual: nothing to reconstruct from
    if not uid or len(uid) > 12:
        return ""            # hil-residual: not the 8-byte id this port is documented to give
    return (bytes(uid) + b"\x00" * (12 - len(uid))).hex().upper()


def identity():  # pragma: no cover
    """The running image's identity/provenance from ``/rom/system.json`` (board, product,
    product_id, app_version, vendor, toolchain, ...) plus ``device_id`` -- this unit's unique
    hardware id -- so an update server can address the specific device, not just the model.
    ``{}`` (minus device_id) if there's no system.json.

    ``device_id`` is ``omv.board_id()``, NOT ``machine.unique_id()``. The two differ, and
    only the first is this camera's identity as the rest of OpenMV knows it: the IDE reads
    it over the debug protocol, the flashing station registers it, and the update server's
    registration check looks it up verbatim in that registry. They differ in two ways that
    no amount of reformatting on the server could bridge:

    * On STM32 the UID words are read HIGH word first (``omv_protocol.c``, and
      ``py_omv.c`` beside it), which is the reverse of the byte order
      ``machine.unique_id()`` returns.
    * On the RT1062 they are not even the same registers: ``OMV_BOARD_UID_OFFSET`` is 12
      there, so ``omv.board_id()`` reads three fuse words at a 12-byte stride while
      ``machine.unique_id()`` returns 8 bytes from elsewhere. No transform of one yields
      the other.

    Reporting ``machine.unique_id()`` meant every registered camera verified as
    UNREGISTERED -- and an unregistered device is served nothing and leaves no trace, so
    the whole fleet was invisible with nothing logged anywhere."""
    import json
    try:
        info = json.load(open("/rom/system.json"))
    except OSError:  # hil-residual: no /rom/system.json (always present on a provisioned board)
        info = {}  # hil-residual: bare fallback assign (system.json missing)
    try:
        import omv
        board_id = omv.board_id()
        if not board_id:
            board_id = _board_id_fallback()  # hil-residual: only runs where omv.board_id() is empty (the Alif's broken #ifdef); on every board that reaches a marker, board_id was already non-empty
        if not board_id:
            # EMPTY, not missing. py_omv.c guards its whole body on `#ifdef
            # OMV_BOARD_UID_ADDR`, and on the Alif (and the RP2040 boards) that name is an
            # `extern unsigned char[12]`, not a macro -- so the #ifdef never fires and the
            # function returns "". The debug protocol beside it reads the same UID through
            # `#if (OMV_BOARD_UID_SIZE > 2)` and works, so the two have drifted. Reporting
            # "" would register the camera under the empty id, which is worse than not
            # registering at all: every such board would collide on one row.
            raise ValueError("omv.board_id() is empty on this port")  # hil-residual: reached only on a port whose py_omv.c #ifdef does not fire (Alif, RP2040); the boards that reach it cannot then report an id, so no marker can follow it
        info["device_id"] = board_id
        log.debug("identity: device id")              # HIL path witness (board_id read)
    except (ImportError, AttributeError, ValueError):  # hil-residual: no usable omv.board_id
        # No omv module: a MicroPython build that is not OpenMV firmware. Report NOTHING
        # rather than machine.unique_id(), which was the old behaviour and is a different
        # id -- one the registrar has never seen, so the check-in would be refused as
        # unregistered and served nothing, silently, forever. device_id is required by
        # the check-in schema, so leaving it out makes the server answer 422 and say so.
        # Loud and wrong beats quiet and wrong.
        log.error("identity: no usable omv.board_id() -- device_id omitted")  # hil-residual: only reachable on a non-OpenMV MicroPython build (no omv module); every OTA image is built from the openmv tree and has it
    log.debug("identity: ready")                      # HIL path witness (runs every check-in)
    return info  # hil-residual: bare return of the identity dict


def wifi(ssid, password):  # pragma: no cover  (device: the radio)  # hil-residual-fn: binds the device's network module; which interface it builds and how it connects is host-tested in _wifi
    """Start joining a Wi-Fi network and return the interface; wait on its ``isconnected()``.

    ``network.WLAN`` on most boards, ``network.WINC`` on the OpenMV Cams that reach Wi-Fi
    through the WINC1500 shield (the H7 Plus): one app runs on both. The interface is built
    fresh on every call, which is what resets a wedged chip when the app's ``run(recover=)``
    hook calls this again.

    The network is also REMEMBERED for firmware-resident recovery: the first check-in that gets
    through saves it to ``/flash/openmv-recovery.txt`` (see :func:`_remember_network`), so a
    device whose image is later lost can still reach its server without anyone editing a file."""
    global _net
    import network

    import openmv_netcfg
    _net = (ssid, password)
    return _wifi(network, ssid, password, openmv_netcfg)


def _wifi(network, ssid, password, netcfg):
    """:func:`wifi` with the ``network`` and ``openmv_netcfg`` modules injected.

    The WINC's connect() blocks until it has joined (up to ~20 s) and raises when it cannot,
    with the key in the message. That is logged WITHOUT the exception -- the log can reach the
    cloud console -- and the interface returned unjoined, like a WLAN that is still joining, so
    the caller's wait and run()'s recover escalation treat both boards the same."""
    if hasattr(network, "WLAN"):
        return netcfg.join_wlan(network, ssid, password, log.warning)
    nic = network.WINC()
    try:
        nic.connect(ssid, key=password or None)    # None: an open network
    except OSError:
        log.warning("wifi: could not join %s" % ssid)
    return nic


# --- the recovery network memory ----------------------------------------------
# wifi() stashes its credentials; the first check-in that gets through saves them for recovery
# (openmv_recovery reads /flash/openmv-recovery.txt when no image is bootable). Saving there and
# not in wifi() itself: wifi() returns before a WLAN has joined, and only a check-in that reached
# the server proves these are the credentials that work -- a mistyped password is never saved
# over a good one. And it keeps the generated main.py unchanged. The save itself
# (_remembered, _remember_network) sits in the NETWORK RUNTIME region below, beside its caller.

_net = None                 # (ssid, password) from the last wifi(), until it is saved


# --- the check-in loop + the openmv_cloud extension seam --------------------
# run() polls the update server. openmv_cloud (csi/logs) needs to (a) add fields
# to the check-in -- e.g. its live stream names -- and (b) receive the response
# (the live + ingest grants). It registers here on import; the updater NEVER
# imports openmv_cloud, so a pure-OTA device (no cloud SDK) just does OTA.

_checkin_contributors = {}
_checkin_observers = {}


def register_checkin(contribute=None, on_response=None, key=None):
    """The openmv_cloud extension seam. ``contribute() -> dict`` is merged into
    the check-in body each poll; ``on_response(resp)`` is called with each
    check-in response. Both optional; both isolated (a raising extension can't
    break the OTA loop).

    ``key`` makes registration IDEMPOTENT: re-registering with the same key
    REPLACES the prior handlers, so a module re-imported or reloaded never
    double-registers. Omit ``key`` for an independent (always-added)
    registration."""
    ident = key if key is not None else object()
    if contribute is not None:
        _checkin_contributors[ident] = contribute
    if on_response is not None:
        _checkin_observers[ident] = on_response


# THE CHECK-IN COMES FIRST. A check-in's TLS handshake needs ~20 KiB of mbedTLS record buffers in
# one go, and the optional features hold the same kind of buffers resident: each OpenMV Live relay
# keeps its own TLS session open, and the datalake flushers hold one during a flush. Measured on a
# Nicla with live[0] + live[console] up and the heap 70-88% used: six periodic check-ins in a row
# died with OSError(12) right after the socket was created, and the update waited 11 minutes. So
# openmv_cloud registers a RELEASE hook here, and a check-in that runs out of memory asks those
# features to let go -- idle ones first, everything optional second -- and retries at once. They
# reconnect on their own afterwards.
_pressure_hooks = {}


def register_pressure(release, key=None):
    """The memory-pressure seam. ``release(level) -> int`` closes connections to free heap for a
    check-in and returns how many it closed: ``level`` 0 = only what nobody is using right now
    (a relay with no viewer, a datalake flush), 1 = everything optional (a watched relay too).
    ``key`` makes registration idempotent, as for :func:`register_checkin`."""
    _pressure_hooks[key if key is not None else object()] = release


_quiet_hooks = {}


def register_quiet(quiet, key=None):
    """The before-reset HARDWARE seam. ``quiet()`` puts a peripheral that a reset would cut off
    mid-activity into a safe state first: a camera still streaming when the MCU resets latches
    some sensor modules' I2C level shifter (the PAG7936), and the camera then stays dark until
    its power is cycled. Called synchronously right before every reset the runtime or the
    installer takes. ``key`` as for :func:`register_checkin`."""
    _quiet_hooks[key if key is not None else object()] = quiet


def quiet_all():
    """Run every quiet hook before a reset; the number that ran clean. A raising hook is
    skipped -- quieting is a courtesy to the hardware, it must never hold a reset back."""
    n = 0
    for quiet in list(_quiet_hooks.values()):
        try:
            quiet()
        except Exception:
            continue
        n += 1
    return n


_flush_hooks = {}


def register_flush(flush, key=None):
    """The before-reset seam. ``async flush(timeout_ms)`` pushes a log sink's queued records out
    and returns within ``timeout_ms``; the runtime awaits it before a reset it chooses to take
    (the fresh-heap reboot), so the line saying WHY reaches the cloud. ``key`` as above."""
    _flush_hooks[key if key is not None else object()] = flush


def _relieve(level):
    """Run every release hook at ``level``; the total they closed. A raising hook is skipped --
    it must never cost the check-in it is meant to help."""
    n = 0
    for release in list(_pressure_hooks.values()):
        try:
            n += release(level) or 0
        except Exception:
            continue
    return n


# --- NETWORK RUNTIME: begin --------------------------------------------------
# Everything to the matching end marker is the server-polling stack: run(),
# _poll_forever(), _checkin() and their helpers. It needs `ssl`, so on a board whose
# firmware carries no TLS it can NEVER execute -- there the bytecode is pure cost, and
# the cost is not theoretical: the OPENMV2 (F427) installs a ~31 KB image with ~650
# bytes of heap to spare, so a few hundred bytes of code it cannot run is the
# difference between updating and coming back with a blank romfs and no app.
# build/romfs.py cuts this region for a board flagged `ota_runtime_drops_network`.
# Keep the region SELF-CONTAINED: nothing outside it may reference a name defined in
# it (tests/build/test_runtime_drop.py proves that, and that the remainder compiles).

_CLOUD_CUTS = ("no-live", "ota-only")


def cloud_level():
    """``_ota_config.CLOUD``, the level the build stamped from boards.json: ``"full"`` (OTA,
    console, telemetry and Live video), ``"no-live"`` (all but Live) or ``"ota-only"`` (OTA
    alone). A board with no level, firmware built before the stamp, or no ``_ota_config`` at
    all reads ``"full"``: the SDK then does everything, as it always has. Inside this region:
    the cloud features it gates all need the network, and a board without one (the M4)
    spends no heap on it."""
    try:
        import _ota_config
        level = getattr(_ota_config, "CLOUD", None)
    except ImportError:
        level = None
    return level if level in _CLOUD_CUTS else "full"


def _remembered(cfg, ssid, psk, uid, netcfg):
    """The settings to write for ``ssid``/``psk`` over the parsed file ``cfg``, or ``None`` when
    the file already says so (a typed plaintext PSK counts: recovery obfuscates it itself) --
    so a device writes its flash once per network, not once per boot.

    The user's other keys stay only for the SAME network (a changed password keeps its static
    address); a different network starts from DHCP, because an address written for another
    network, or for the wired interface, would strand the device on this one."""
    same = cfg.get("interface", "wifi").lower() == "wifi" and cfg.get("wifi.ssid") == ssid
    if same and netcfg.deobfuscate(cfg.get("wifi.psk", ""), uid) == psk:
        return None
    out = dict(cfg) if same else {"ipv4": "dhcp"}
    out["interface"] = "wifi"
    out["wifi.ssid"] = ssid
    out["wifi.psk"] = netcfg.obfuscate(psk, uid)
    return out


def _save_network(cfg, armed, write, keep):
    """Save the recovery settings ``cfg``: ``write`` them to /flash, or, with a watchdog ``armed``,
    ``keep`` them in backup memory for the next boot to write (``keep`` None: the board has no
    store). Returns ``"saved"``, ``"kept"`` or None (not saved).

    NO FAT WRITE WITH A WATCHDOG ARMED: it erases flash sectors inside one call, and relax()
    cannot feed through an erase. On the N6 the 100 ms watchdog bit inside this write after
    every first check-in, so it was tried again on every boot, and a bite left /flash's root
    directory erased. Every reset disarms the watchdog, and boot.py writes what was kept before
    the app can arm it again."""
    if not armed:
        write(cfg)
        return "saved"
    if keep is None:
        return None
    keep(cfg)
    return "kept"


def _remember_network():  # pragma: no cover  (device: /flash)  # hil-residual-fn: the decisions are host-tested (_remembered, _save_network); this is the file I/O around them
    """Save the stashed Wi-Fi network for recovery, once; never raises, never logs the PSK.
    The BACKUP is written first, as recovery's own rewrite does, so a reset mid-write costs one
    copy, not both; each write is closed and synced, because an unclosed write followed by a
    reset was lost on the bench. With a watchdog armed it is kept for the next boot instead
    (see _save_network)."""
    global _net
    net, _net = _net, None
    if net is None:
        return
    try:
        import os

        import machine
        import openmv_netcfg as netcfg
        try:
            uid = machine.unique_id()
        except AttributeError:
            uid = b"openmv"                       # recovery's _uid() fallback: must match
        try:
            with open(netcfg.PATH) as f:
                cfg = netcfg.parse(f.read(netcfg.MAX_BYTES))  # ram-ok: bounded by MAX_BYTES
        except OSError:
            cfg = {}
        cfg = _remembered(cfg, net[0], net[1], uid, netcfg)
        if cfg is None:
            return

        def write(cfg):  # hil-residual-fn: the unarmed save, witnessed by its caller's `wifi: saved the network for recovery` (the audit is intraprocedural)
            text = netcfg.render(cfg)
            with _wdt_relax():                    # a FAT write can erase a flash sector
                for path in (netcfg.BACKUP, netcfg.PATH):
                    with open(path, "w") as f:
                        f.write(text)
                    os.sync()

        keep = None
        armed = getattr(_wdt, "_wdt", None) is not None
        if armed:
            try:
                import openmv_backup
                if openmv_backup.capacity():

                    def keep(cfg):  # hil-residual-fn: the armed save, witnessed by the next boot's `boot: saved the network for recovery` (boot.net_saved), which writes only what this kept
                        with _wdt_relax():        # the JSON encode allocates; a collect is fed
                            openmv_backup.set_network(cfg)
            except ImportError:
                pass
        how = _save_network(cfg, armed, write, keep)
        if how == "saved":
            log.info("wifi: saved the network for recovery")
        elif how == "kept":
            log.info("wifi: kept the network for recovery; the next boot saves it")
        else:
            log.warning("wifi: the network is not saved for recovery while a watchdog is armed")
    except Exception as e:
        log.warning("wifi: could not save the network for recovery (%s)" % type(e).__name__)


# THE CHECK-IN CADENCE. Pure, so the host suite pins every number below.
_POLL_DEFAULT_S = 3600       # the wait when neither the app nor the server names one
_POLL_MAX_S = 86400          # the longest wait a server's answer can ask for
_POLL_MIN_S = 5              # ...and the shortest
_JITTER = 0.15               # +/- spread on every wait the DEVICE picks (the server jitters its own)
_BACKOFF_FIRST_S = 10        # first retry after a failed check-in; doubles per consecutive miss
_BACKOFF_MAX_SHIFT = 16      # bounds the doubling's int long before the cap is ever the limit


def _jittered(s, r):
    """``s`` spread by +/- ``_JITTER``; ``r`` is a uniform draw in [0, 1). A fleet that
    booted together (a site powering on, an outage clearing) must not check in in step."""
    return s * (1.0 - _JITTER + 2.0 * _JITTER * r)


def _backoff(misses, cap, r):
    """The wait after the ``misses``-th CONSECUTIVE failed check-in: 10, 20, 40 ... s,
    capped at the poll interval ``cap``, jittered.

    A transport failure used to wait a whole poll (an hour), so one bad check-in left a
    device dark for that hour -- and it happened on EVERY boot of the RT1062 over LAN: the
    mimxrt driver seeds a static address, ``isconnected()`` goes True at once, DHCP swaps
    the address ~2 s later, and the first check-in dies with EHOSTUNREACH. Ten seconds
    later it works. Doubling keeps a long outage from becoming a retry storm, and the cap
    means a device that has been down a while is back to its ordinary cadence."""
    base = _BACKOFF_FIRST_S << min(misses - 1, _BACKOFF_MAX_SHIFT)
    return _jittered(min(base, cap), r)


def _rand():
    """A uniform draw in [0, 1) for the jitter -- one byte of ``os.urandom``, so no
    ``random`` module (absent on some ports) and no seeding at boot to get wrong."""
    import os
    return os.urandom(1)[0] / 256


def _next_poll(resp, interval, r):
    """How long to wait after a check-in that GOT THROUGH.

    ``interval`` is the app's own cadence (``run(poll_after_s=...)``). Set, it wins: the
    device checks in every ``interval`` (jittered) whatever the server's ordinary answer
    says -- that answer always carries ``poll_after_s`` (the server's DEFAULT pacing, 3600 s
    on the hosted cloud), so honouring it would silently undo the app's choice. The one
    exception is LOAD-SHEDDING: a throttled (429) answer's ``poll_after_s`` is honoured when
    it is LONGER than the device's own wait, so an overloaded server can always slow a
    device down but never speed it up past what the app asked for.

    ``interval`` None leaves the device SERVER-PACED: it waits whatever the server said (the
    server has already jittered it), or ``_POLL_DEFAULT_S`` if it said nothing."""
    told = resp.get("poll_after_s")
    # The reply is unsigned: a number in it must not be able to silence the camera, or spin
    # it. No wait it names outlasts a day or is under a few seconds, and anything that is not
    # a positive number is no answer.
    if not isinstance(told, (int, float)) or isinstance(told, bool) or told <= 0:
        told = None
    elif told > _POLL_MAX_S:
        told = _POLL_MAX_S
    elif told < _POLL_MIN_S:
        told = _POLL_MIN_S
    if interval is None:
        return told or _POLL_DEFAULT_S
    own = _jittered(interval, r)
    if resp.get("throttled") and told and told > own:
        return told
    return own


def _checkin_body(info, st, slot_states=None):
    """The base check-in payload from identity() + status() (+ slots()) -- pure, so it's
    host-testable; extension fields (e.g. streams) are merged by contributors."""
    return {
        "device_id": info.get("device_id", ""),
        "product_id": int(info.get("product_id", 0) or 0),
        "account_id": info.get("account_id", ""),
        "board": info.get("board"),
        "product": info.get("product"),
        "app_version": info.get("app_version"),
        "payload_version": int(st.get("payload_version", 0) or 0),
        # WHICH NUMBER THIS CAMERA ORDERS BY, and the number itself. The server cannot
        # infer it: `product_id` above comes from the RUNNING IMAGE's system.json, so a
        # stock-lineage camera running some customer's image reports that customer's
        # product and looks like any other. Only the firmware knows, so it says.
        "publish_seq": int(st.get("publish_seq", 0) or 0),
        "orders_by_seq": bool(st.get("orders_by_seq", False)),
        "slot": st.get("slot"),
        "representation": st.get("representation"),
        "fallback_reason": st.get("fallback_reason"),
        "confirmed": bool(st.get("confirmed", False)),
        # BOTH slots, newest first. The fields above describe the image that is RUNNING; these
        # describe what the device would fall back to, which is the thing a fleet operator
        # cannot infer from the running image and the thing A/B made worth knowing. An older
        # server ignores the key; a single-image device sends one entry.
        "slots": list(slot_states or []),
        # What the SDK on this camera will do (its firmware's level). The server knows the
        # board's level from its name; this says what the firmware was actually built with.
        "cloud_level": cloud_level(),
        # The boot stub that installed and chose the running firmware (stub boards): its version
        # bounds the releases this camera can take (`min_stub`), and `reason` says why it
        # installed. None where no stub chose (no stub, or no record followed).
        "stub": st.get("stub"),
    }


def _defer_install(st, slot_states):
    """Why an offered update must WAIT, or ``None`` to go ahead.

    ONE rule, and it only exists under A/B: **do not install while the running image is an
    unconfirmed trial.** The installer writes the slot we are not running -- which, during a
    trial, is the slot holding the last release known to work. Taking a new update then trades
    a proven fallback for an unproven one, and it does it at the exact moment the device has
    already told us it is unsure of itself.

    Costs are lopsided again. Waiting costs one poll interval, and the wait ends the moment the
    app calls ``confirm()``. Not waiting costs the fallback, and only matters when the update
    also turns out to be bad -- i.e. precisely when you needed it.

    In SINGLE mode there is no fallback to protect and nothing to wait for, so the rule does
    not apply: gating there would strand a one-slot device on a trial it cannot leave."""
    if len(slot_states) < 2:
        return None
    if st.get("trial"):
        return "running an unconfirmed trial"
    return None


_HOLD_FILE = "/flash/openmv-ota-hold.txt"   # the installer's _HOLD


def _install_hold(path=_HOLD_FILE):
    """The image that last failed to install here, as the check-in reports it --
    ``{"image": <sha256 prefix>, "fails": <in a row>}`` -- or None. An install that fails before
    its commit reboots into the image it came from and says nothing else: without this, the
    server saw that camera as one that had not updated yet, and no rollout counted the failure.
    Read from backup memory (openmv_backup) where the board has it, else the file on /flash."""
    rec = None
    try:
        import openmv_backup
        rec = openmv_backup.hold()
    except ImportError:
        pass
    if rec is None:
        try:
            with open(path, "rb") as f:
                rec = f.read(128)
        except OSError:
            return None
    try:
        s, n, _m, _b = rec.split()
        n = int(n)
    except ValueError:
        return None
    return {"image": s.decode()[:6], "fails": n} if n > 0 else None


def _collect_body(info, st, slot_states=None):
    body = _checkin_body(info, st, slot_states)
    hold = _install_hold()
    if hold:
        body["install_hold"] = hold
    for contribute in list(_checkin_contributors.values()):
        try:
            extra = contribute()
        except Exception:
            continue                                 # a broken extension is skipped
        if extra:
            body.update(extra)
    return body


def _notify(resp):
    for on_response in list(_checkin_observers.values()):
        try:
            on_response(resp)
        except Exception:
            pass                                     # never break the loop


_ENOMEM = (12, -12)          # errno ENOMEM, positive and as some ports report it


def _is_enomem(e):
    """Out of memory: a MemoryError, or the OSError(ENOMEM) that ``wrap_socket`` raises when it
    cannot allocate its record buffers."""
    if isinstance(e, MemoryError):
        return True
    return isinstance(e, OSError) and bool(e.args) and e.args[0] in _ENOMEM


_EXHAUSTED_REBUILDS = 3     # transport rebuilds for an exhausted stack before the next one reboots


def _exhausted_step(streak, can_recover, ever_ok, rebuilds=0):
    """What a check-in still out of memory after every optional connection was closed calls for
    -- the network stack itself is exhausted, not the heap the app shares (measured: an H7 Plus
    whose WINC ran out of buffers after a relay send stalled failed every check-in with
    OSError(12) at 7% heap use, for as long as it ran). ``streak`` such cycles in a row: the
    first rebuilds the transport at once rather than after ``recover_after`` failures; a second
    reboots, but only a device that has checked in since it booted -- one that never could is
    starved by its own app, and rebooting it would only loop. A rebuild that doesn't HOLD counts
    too: the H7 Plus's stalls came back every few minutes, each rebuild clearing them for a
    while, so after ``_EXHAUSTED_REBUILDS`` this boot (``rebuilds``) the next one reboots instead.
    Returns "recover", "reboot" or None (retry after the usual backoff)."""
    if streak == 1 and can_recover and (rebuilds < _EXHAUSTED_REBUILDS or not ever_ok):
        return "recover"
    if streak >= 1 and ever_ok and (streak >= 2 or rebuilds >= _EXHAUSTED_REBUILDS):
        return "reboot"
    return None


def _checkin_relieved(attempt, relieve, collect):
    """Run ``attempt()`` (the check-in); on out-of-memory, ``relieve(level)`` the optional
    features -- level 0 (idle connections), then 1 (all of them) -- ``collect()`` and retry AT
    ONCE, so a regular check-in is never starved by Live or the datalake. A level that released
    nothing is not retried (nothing changed). Any other error, or the last ENOMEM, raises."""
    try:
        return attempt()
    except Exception as e:
        if not _is_enomem(e):
            raise
        err = e
    for level in (0, 1):
        if not relieve(level):
            continue
        collect()
        log.warning("checkin: out of memory; closed optional connections (level %d), retrying"
                    % level)
        try:
            return attempt()
        except Exception as e:
            if not _is_enomem(e):
                raise
            err = e
    raise err


def _offer(resp):
    """The manifest URL to install, or None -- pure. An offer names an https URL and nothing
    else: the reply is unsigned, and a path in it would send the installer to a file on the
    camera, with no TLS in the way."""
    url = resp.get("manifest_url") if resp.get("update") else None
    return url if isinstance(url, str) and url.startswith("https://") else None


# INSTALL FROM A FRESH HEAP. An update is installed in place only on the BOOT check-in, before
# the app has built up its heap; one offered later reboots the device first so the boot
# check-in installs it. Measured on a Nicla: with the camera, two live-relay TLS sessions and
# the datalake batchers resident, an in-place install died of MemoryError -- before the erase
# (`manifest fetch failed: MemoryError allocating 4097 bytes`, retried every poll, forever) or
# after it (`MemoryError 32768` x3, then a reboot to the other slot) -- while the same release
# installed every time from the boot check-in. The reboot costs one extra boot; the install
# reboots anyway.
_REBOOT_GAP_S = 3600   # a device whose BOOT install of a release failed reboots for it again only
#                        after this much uptime -- at most one such reboot per hour, so a release
#                        that cannot install from any heap never turns into a reboot loop
_INPLACE_TRIES = 3     # ...and only after this many in-place attempts in a row have failed too


class _InstallGate:
    """Decides, for each offered release, whether to install it in place or reboot first. Pure:
    the caller passes the release key and the uptime, and reports what happened.

    The state lives in RAM, deliberately. Nothing here may live on /flash (it corrupts, and
    nothing load-bearing goes there), and no port OpenMV ships exposes RTC backup memory to
    MicroPython. RAM is enough: a reboot for a release happens only when THIS boot's first
    check-in did not already try that release, so every reboot is followed by a boot install of
    it -- and if that fails, this boot does not reboot for it again until ``_REBOOT_GAP_S`` of
    uptime and ``_INPLACE_TRIES`` failed in-place attempts have passed. The server's offers are
    deterministic per device (rollout percentage by device id), so the boot check-in after the
    reboot is offered the same release.

    What the reset after a failed install does forget is kept by the installer itself, in a small
    file on /flash: an image that failed after the erase is held back for a while, however many
    boots come between (installer.py, "THE HOLD"). Not load-bearing: a lost record only means the
    next install is tried sooner."""

    def __init__(self):
        self._answered = False   # a check-in has been answered (un-throttled) this boot
        self._boot_key = None    # the release the boot check-in tried in place, if any
        self._key = None         # the release the failure count below is about
        self._fails = 0          # consecutive failed in-place installs of _key
        self._held = False       # the installer held a release back this boot

    def answered(self):
        """A check-in was answered with no offer: the boot check-in has passed."""
        self._answered = True

    def plan(self, key, uptime_s):
        """``"install"`` (in place, now), ``"vet"`` (check the offer's manifest here, and restart
        only if it passes; the boot check-in installs) or ``"reboot"`` (restart as it stands).

        A release offered after the boot check-in is vetted before it costs a reboot. Whoever
        answers the check-in names the release, and a new ``release_id`` in every answer once
        rebooted the camera once a poll. Only a signed, newer release the camera would install
        does now. A vet that keeps failing for one release (a heap too broken up to fetch its
        manifest, say) still reboots, on the same terms as a failed boot install: at most once
        an hour, and only for the same release, so a new id each poll never adds up to one."""
        if not self._answered:               # the boot check-in: the freshest heap this boot has
            self._answered = True
            self._boot_key = key
            return "install"
        if self._held:                       # a hold is in force: each boot counts toward its end,
            return "install"                 # so whoever answers must not be able to add boots
        if (self._key == key and self._fails >= _INPLACE_TRIES
                and uptime_s >= _REBOOT_GAP_S):
            return "reboot"                  # every try at it this boot failed: a fresh heap is left
        if key != self._boot_key:            # offered since boot: a reboot takes it, once its
            return "vet"                     # manifest checks out here
        return "install"

    def failed(self, key, err=None):
        """An in-place install of ``key`` raised ``err`` (before the erase -- after it, it
        reboots). A release the installer held back is not a failure: it is waiting. A hold ends
        after enough boots as well as uptime, so from then on this boot never reboots for an
        offer (see plan): a new release id in every answer would otherwise wear the hold down."""
        if "install held back" in str(err):
            log.info("run: install held back")     # HIL path witness (the hold, kept and read)
            self._held = True
            return
        if key != self._key:
            self._key, self._fails = key, 0
        self._fails += 1


_gate = _InstallGate()   # module-level: survives run()'s restart of a dead loop, not a reboot


async def run(server_url, self_test=None, wdt=None, poll_after_s=None,
              ca=None, ntp_host=None, recover=None,
              recover_after=5):  # pragma: no cover  (device: the network loop)
    """The OTA lifecycle loop (async, so it coexists with the app's asyncio work
    and openmv_cloud's background tasks). Forever: resolve the clock, poll the
    update server, hand the response to registered extensions (the live + ingest
    grants flow to openmv_cloud here), install any offered update, and back off.
    Never returns.

    Confirming a freshly-installed update (promoting it off trial so it can't roll
    back) is the APP's call, not run()'s: run() does NOT auto-confirm, because "it
    booted far enough to start run()" is a weak health signal. Your app calls
    ``openmv_ota.confirm()`` once it is actually operational (the generated main.py
    does this in its loop). ``self_test`` is an OPTIONAL boot-time shortcut: pass a
    function and run() confirms at boot iff it returns True -- for apps whose health
    is knowable immediately and that would rather not confirm in their own loop.
    Leave it None (the default) to confirm explicitly.

    ``ca`` are TLS anchors (PEM/path); ``None`` uses the romfs override ``data/ca.pem``
    if the image ships one, else the firmware's built-in store (``builtin_ca()``).
    ``ntp_host`` overrides the NTP server (``None`` = pool.ntp.org). Each check-in's ``Date``
    header keeps the clock right, so NTP is only used while the server is unreachable.

    ``poll_after_s`` is how often to check in, in seconds (the generated main.py passes its
    ``CHECK_IN_S``). Set, the device keeps that cadence itself, jittered +/-15%; the server's
    ordinary answer cannot shorten or lengthen it, but a THROTTLED answer that asks for longer
    is honoured -- an overloaded server can always slow a device down. ``None`` (the default)
    leaves the device server-paced: it waits whatever ``poll_after_s`` the server answers
    with (3600 s if none). See ``_next_poll``.

    ``recover`` is how a device gets ITSELF out of a WEDGED NETWORK STACK. Retrying
    a check-in forever is not a recovery strategy: a stack can enter a state where
    every socket call fails identically no matter how long you wait (measured on the
    ATWINC1500 -- 39 consecutive ``OSError(22)`` EINVAL check-ins after a reset
    landed mid-transfer; it never came back on its own). Nothing in the poll loop
    re-initialises the interface, because run() does not own it -- the app brings the
    network up. So after ``recover_after`` CONSECUTIVE failed cycles run() calls this
    hook and the app re-initialises its own transport; a coroutine is awaited, so the
    generated ``main.py`` can pass its ``bring_up_network`` directly. Re-creating the
    NIC object is what actually clears a wedge -- on the WINC that path hard-resets
    the chip (``winc_init`` -> ``nm_bsp_reset``, EN/RST low) -- but this is deliberately
    transport-AGNOSTIC: the same escalation serves a stuck cyw43, a dead LAN link, or a
    router that came back on a different subnet. ``None`` keeps the old behaviour
    (retry forever, never re-initialise).

    The counter tracks CONSECUTIVE failures and resets on any completed cycle, so a
    flaky link that still gets through now and then never triggers it.

    A failed check-in is retried on a short backoff -- 10, 20, 40 ... s (jittered), capped
    at ``poll_after_s`` -- not a whole poll later, so ``recover_after`` failures now arrive
    in minutes rather than hours. Hence the default of 5: the fifth consecutive failure
    lands ~150 s (10+20+40+80) after the first. That rides out what heals by itself (a
    DHCP renumbering at boot, an access point rebooting) without tearing the NIC down,
    while a real wedge -- which never clears on its own -- is rebuilt within a few
    minutes instead of the ~3 h three hourly polls used to take. The backoff keeps growing
    across a recover, so a server that is simply down settles at one check-in (and one
    escalation every ``recover_after`` polls) per interval, not a rebuild every minute."""
    import asyncio  # hil-residual: the restart backoff awaits; imported here for the same reason _poll_forever imports its own
    while True:  # hil-residual: the RESTART loop emits nothing on the happy path -- every marker comes from _poll_forever inside it
        try:  # hil-residual: guard only; a healthy loop never leaves it
            await _poll_forever(server_url, self_test, poll_after_s, ca, ntp_host,  # hil-residual: delegates to the loop; witnessed by run.* markers throughout
                                recover, recover_after)
        except Exception as e:  # hil-residual: reached only when the OTA loop is dying, which is precisely the case that otherwise leaves no trace
            # NEVER DIE PERMANENTLY. run() is an asyncio TASK, and MicroPython reports a dead task
            # to the REPL, not to our logger -- so an OTA loop killed by anything the body does not
            # catch simply STOPS: the app keeps running, the board looks healthy, and the device
            # never updates again with nothing in the log to say why. Measured on an N6: one
            # `run: OTA LOOP DIED OSError(2,)` on a post-bite boot and the OTA path was gone for
            # good. The loop's own setup (CA resolve, status read) sits OUTSIDE its while, so a
            # single transient error there was fatal rather than something to retry.
            # So: log it, wait a poll, and start over. Nothing an OTA device does is worth giving
            # up the ability to be updated.
            log.error("run: OTA LOOP DIED %r -- restarting" % (e,))  # hil-residual: THE witness for a dead OTA loop; no bench scenario kills it on purpose, so it is unexercised -- which is exactly why it must exist before one does
            await asyncio.sleep(poll_after_s or _POLL_DEFAULT_S)  # hil-residual: back off one poll before re-entering
        except BaseException as e:  # hil-residual: cancellation/shutdown -- record, then let it through
            # NOT restarted: CancelledError and KeyboardInterrupt mean somebody is deliberately
            # stopping us (asyncio shutdown, or a probe taking the REPL). Restarting through those
            # would fight the caller. Still logged, because on the bench this is what a harness
            # Ctrl-C looks like and it was previously indistinguishable from a hang.
            log.error("run: OTA LOOP STOPPED %r" % (e,))  # hil-residual: witnessed only when something cancels the task
            raise  # hil-residual: re-raise so cancellation/shutdown still behave


async def _poll_forever(server_url, self_test, poll_after_s, ca, ntp_host, recover,
                        recover_after):  # pragma: no cover  (device: the network loop)
    """run()'s whole body, split out ONLY so run() can wrap it in one handler -- see there."""
    import asyncio
    import gc
    # EVERYTHING SYNCHRONOUS HERE IS UNFED unless it runs under relax(): the app's feed loop only
    # gets the CPU back when this task yields, and nothing below yields until the poll wait. The
    # reads are short, but each one logs, and on the bench every DEBUG line is a blocking write
    # to a 115200 UART -- measured 5.1 ms per line on the N6, whose 100 ms WWDG survives an 87 ms
    # unyielded stretch and bites at 102 ms. The ~15 lines (plus the CA load) between the app's
    # last feed and the check-in's relax() put the first check-in past the window on every LAN
    # boot. So this prelude, and each cycle's status()/slots(), run under relax() too.
    with _wdt_relax():
        boot = status()
    if boot.get("trial") and self_test is not None and self_test():
        confirm()  # hil-residual: opt-in boot-time self_test confirm; bench apps confirm in their loop (confirm.promoted), not via self_test, so this call-site is unexercised
    here = __file__.rsplit("/", 1)[0]
    with _wdt_relax():
        ca = _resolve_ca(ca, here)
        _tls_verify(ca)                   # refuse NOW, out of run(), on a board that must verify
    fails = 0                             # CONSECUTIVE failed cycles; drives the recover escalation
    starved = 0                           # CONSECUTIVE cycles out of memory after relief (_exhausted_step)
    rebuilds = 0                          # transport rebuilds for an exhausted stack, this boot
    ever_ok = False                       # a check-in got through since boot
    misses = 0                            # the same streak, NOT reset by a recover: drives the backoff
    cap = poll_after_s or _POLL_DEFAULT_S  # the longest a failed check-in waits to retry
    while True:
        wait = cap
        # SPLIT ON PURPOSE: a failed CHECK-IN is a transport fault, everything after it is a
        # verdict on the release. Only the first kind may drive the recover escalation.
        try:
            # The check-in is a BLOCKING socket op (handshake + tiny response) -- a blocking mbedtls
            # C call that does not yield to asyncio, so it freezes the event loop (and any app feed
            # loop) longer than a short watchdog window -> relax() ISR-feeds across it. A no-op
            # unless the app armed a watchdog. Blocking (settimeout, no poll) is also required for
            # the WINC1500 (see _checkin): asyncio's poller raises EIO on WINC sockets.
            # NOTE: a park HERE is not recoverable in software -- see openmv_wdt; only an armed
            # hardware watchdog gets the board back, which is what relax()'s budget now allows.
            with _wdt_relax():  # hil-residual: watchdog-off CM is a no-op on the bench's default runs; the ENABLED watchdog scenario exercises the ISR-feed
                st = status()                     # inside, not before: see the prelude above
                slot_states = slots()
                body = _collect_body(identity(), st, slot_states)
                resp = _checkin_relieved(lambda b=body: _checkin(server_url, b, ca),  # hil-residual: host-tested wrapper (_checkin_relieved); the check-in itself is witnessed by its own markers
                                         _relieve, gc.collect)
        except Exception as e:  # hil-residual: check-in transport failure (the wedge path)
            # THE TRANSPORT IS SUSPECT. This is the failure a wedged stack produces every poll,
            # forever (measured: 39 consecutive EINVAL check-ins on an ATWINC1500), so it is the
            # only one allowed to escalate to recover().
            log.warning("run: cycle failed %r" % e)  # hil-residual: transient-failure witness
            fails += 1  # hil-residual: counter arithmetic; the COUNT is witnessed downstream -- N `run: cycle failed` lines followed by exactly one `run: recovering transport` is what proves the streak logic on HW
            misses += 1  # hil-residual: counter arithmetic, as above; witnessed by the spacing of the `run: cycle failed` lines
            # RETRY SOON, not in a poll: a transient fault (the RT1062's boot-time DHCP swap) must
            # cost seconds, not the hour it used to. The backoff keeps on growing across a recover
            # -- a recover is not proof the link is back -- and only a check-in that gets through
            # resets it, so a long outage settles at one try per poll, as before.
            wait = _backoff(misses, cap, _rand())  # hil-residual: pure arithmetic, host-tested (_backoff); its effect is the spacing between `run: cycle failed` lines
            starved = starved + 1 if _is_enomem(e) else 0  # hil-residual: an exhausted network stack has no bench scenario (it needs a peer that vanishes mid-send); the decision it feeds is host-tested (_exhausted_step)
            step = _exhausted_step(starved, recover is not None, ever_ok, rebuilds)  # hil-residual: host-tested decision; reached on every failed cycle, its taken arms only on an exhausted stack (see above)
            rebuilds += step == "recover"  # hil-residual: bookkeeping for _exhausted_step (host-tested); counts only exhausted-stack rebuilds
            if step == "reboot":  # hil-residual: fault-injection only (an exhausted stack after a rebuild); the witness is the CALLEE's first line
                await _reboot_exhausted()  # hil-residual: terminal reset, witnessed by its own `run: network stack out of memory` line
            elif step == "recover" or (recover is not None and fails >= recover_after):  # hil-residual: the taken branch is witnessed by `run: recovering transport`; the not-taken branch by its ABSENCE after fewer than recover_after failures
                fails = 0                 # one escalation per streak, not one per cycle after it  # hil-residual: witnessed by there being ONE `run: recovering transport` per streak of failures, not one per poll after the threshold
                await _recover(recover)  # hil-residual: the witness for this call is emitted by the CALLEE's first line (`run: recovering transport`); the audit cannot see across the call boundary, and a marker here would duplicate it
        else:
            # The check-in got through, so the transport WORKS -- whatever happens next is about
            # the release, not the link. Forget the streak, and never let a rejected update look
            # like a wedged network: a bad signature, an unknown key or a failed anti-rollback
            # repeats every poll for as long as that release is offered, and counting those would
            # have the device tearing down and rebuilding its network forever over an image that
            # is never going to validate. On the WINC that rebuild is a full chip reset. (Measured
            # on the bench: bad_sig / bad_key / bad_version each drove a spurious recover.)
            _remember_network()  # hil-residual: a no-op after the first check-in; the save is witnessed by its own `wifi: saved` line
            fails = 0  # hil-residual: the streak RESET is witnessed by absence -- a healthy board polls for a whole run and never emits `run: recovering transport`; a marker here would fire every poll and drown the log
            starved = 0  # hil-residual: the exhaustion streak reset, witnessed the same way (a healthy board never logs `run: network stack out of memory`)
            ever_ok = True  # hil-residual: bookkeeping for _exhausted_step (host-tested); a check-in got through, so later exhaustion is a wedge, not a starved app
            misses = 0  # hil-residual: the backoff reset, witnessed the same way -- a healthy board's check-ins are a poll apart, never 10 s
            try:
                log.debug("checkin: response received")
                _notify(resp)
                wait = _next_poll(resp, poll_after_s, _rand())
                manifest_url = _offer(resp)
                if not manifest_url and not resp.get("throttled"):
                    _gate.answered()  # hil-residual: gate bookkeeping (host-tested _InstallGate). A THROTTLED answer is not the boot check-in: under a
                    #                           crowd, counting it would turn the next offer into a
                    #                           reboot -- and more crowd
                if manifest_url:
                    log.debug("checkin: update offered")
                    defer = _defer_install(st, slot_states)  # hil-residual: the DEFER path needs a device to be mid-trial at the moment an update is offered, which no current scenario produces (the bench apps confirm as soon as they boot) -- the scenario for it lands with the step-6 catalog rework
                    if defer:  # hil-residual: see above; the not-taken branch is witnessed by install.start on every install scenario
                        # Not a failure and not a rejection -- the offer stands, we are simply
                        # not in a position to take it yet. Says WHY, because a device that
                        # polls, is offered an update, and does nothing is otherwise
                        # indistinguishable in the log from one that is broken.
                        log.info("checkin: deferring the update (%s)" % defer)  # hil-residual: emitted only on the deferred path above (no scenario reaches it yet); it is a field diagnostic until the step-6 defer scenario exists
                        _gate.answered()  # hil-residual: gate bookkeeping on the (unexercised) defer path -- once confirmed, the offer reboots for a fresh heap
                    else:
                        key = resp.get("release_id") or manifest_url  # hil-residual: the release key (host-tested gate input); dominated by install.start downstream only across a call
                        step = _gate.plan(key, _uptime_s())  # hil-residual: host-tested decision (_InstallGate.plan); the vet arm is witnessed by install.vetted, the install arm by install.start
                        if step == "reboot":  # hil-residual: the escalation arm needs a vet or a boot install to fail three times over an hour of uptime; host-tested in _InstallGate
                            await _reboot_for_install()  # hil-residual: the witness is the CALLEE's first line (`run: fresh-heap reboot`)
                        try:  # hil-residual: failure-count guard around install(); witnessed by install.start (callee)
                            install(manifest_url, ca, resp.get("lockbox"), step == "vet")  # hil-residual: install() reboots on success (no post-return witness); a vet returns, witnessed by install.vetted (callee) and run.fresh_heap below
                        except Exception as e:  # hil-residual: a pre-erase install failure; witnessed by the caller's `run: cycle failed`
                            _gate.failed(key, e)  # hil-residual: counter bookkeeping (host-tested _InstallGate)
                            raise  # hil-residual: bare re-raise to the cycle handler below
                        await _reboot_for_install()  # hil-residual: only a vet returns here (an install reboots); the witness is the CALLEE's first line (`run: fresh-heap reboot`, run.fresh_heap on late_offer)
            except Exception as e:  # hil-residual: post-check-in failure (a verdict on the release, or an install fault); exercised by corrupt/bad_sig
                # Retry next poll -- but SAY SO. Swallowed silently, a board that can never install
                # (e.g. the installer read blowing the heap) is indistinguishable on the wire and in
                # the log from a board with nothing on offer: the same check-in, the same poll wait,
                # forever. Bounded: one repr of the exception, no traceback buffer.
                log.warning("run: cycle failed %r" % e)  # hil-residual: transient-failure witness
        # AFTER the check-in, not before: its Date header has normally just refreshed the clock
        # (see _server_date), so this is a comparison and NTP stays off the wire. Only a device
        # that cannot reach its server falls through to an NTP attempt (rate-limited).
        _resolve_clock(ntp_host)
        _wdt_feed()
        log.debug("run: poll wait")                  # HIL path witness (loop tail; _wdt_feed fed)
        await asyncio.sleep(wait)  # hil-residual: bare loop-tail await (sleep only; nothing follows)


async def _recover(recover):
    """Ask the app to re-initialise its transport, and NEVER let that fail the loop.

    A recover hook runs when the network is already broken, so it is the single most
    likely thing in the loop to raise -- and if it did, it would escape run()'s own
    ``except`` (which has already been left) and kill the OTA task outright, turning a
    recoverable wedge into a permanently un-updatable device. So it is wrapped here.

    The WHOLE hook runs under ``relax()`` -- the call AND, for an async hook, the await.
    A NIC re-init is a long blocking C op (the WINC's chip reset alone sleeps 300 ms), far
    past a 100 ms watchdog window, and an async hook does that work INSIDE its await:
    the scaffolded ``bring_up_network()`` constructs the NIC before its first ``await``.
    The app's feed loop cannot run during a blocking C call, so leaving the await unfed
    (as this once did, on the theory that an await yields) reset-looped an armed H7 Plus
    on every recovery -- ``run: recovering transport`` was the last line before each
    ``reset_cause=3``, for as long as its server was unreachable. relax() is BOUNDED
    (openmv_wdt.RELAX_MAX_MS), so a hook that never finishes still ends in a watchdog
    reset rather than an unfed hang."""
    log.warning("run: recovering transport")      # HIL witness + field diagnostic
    try:
        with _wdt_relax():
            res = recover()
            if hasattr(res, "send"):              # a coroutine/generator -> an async hook
                await res
        log.info("run: transport recovered")      # HIL witness: the hook returned cleanly
    except Exception as e:
        log.warning("run: recover failed %r" % e)  # bounded: one repr, no traceback buffer


def _uptime_s():  # pragma: no cover  (device clock)
    """Seconds since boot, from ticks_ms. Its ~12-day wrap only ever reads LOW, which can only
    postpone a fresh-heap reboot (see _InstallGate), never bring one forward."""
    import time  # hil-residual: device clock import for the gate's uptime (no marker can witness a clock read)
    return time.ticks_ms() // 1000  # hil-residual: bare return of the device uptime


_REBOOT_FLUSH_MS = 12000   # bound on pushing the log out before the fresh-heap reboot. Measured on a
#                            Nicla: the console upload lags 14-20 s behind a line (a 5 s flush tick,
#                            then a TLS handshake + POST); kicking the flush skips the tick.


async def _flush_all(budget_ms):  # pragma: no cover  (device: asyncio)
    """Await every registered flush hook, each bounded by ``budget_ms`` (and guarded by it too,
    so a hook that ignores its timeout still cannot hold the reset back). Never raises."""
    import asyncio  # hil-residual: asyncio import for the bounded wait below (no fleet marker)
    for flush in list(_flush_hooks.values()):  # hil-residual: hook loop; the hooks are openmv_cloud's (host-tested), and the cloud console receiving the reboot line is the witness
        try:  # hil-residual: isolation guard around an optional hook
            await asyncio.wait_for_ms(flush(budget_ms), budget_ms + 1000)  # hil-residual: bounded await of the hook (see above)
        except Exception:  # hil-residual: a slow or broken hook must never block the reset
            pass  # hil-residual: bare pass


_EXHAUSTED_FLUSH_MS = 3000  # the log can't get out over an exhausted stack anyway: try briefly


def _reset_asked(machine):
    """Reset, as a reset asked for: through ``openmv_wdt.reset()``, which first clears its
    watchdog mark so the next boot does not read this as a bite (``openmv_wdt.reset_cause``),
    or ``machine.reset()`` on firmware whose frozen helper predates it."""
    reset = getattr(_wdt, "reset", None) or machine.reset
    reset()


def _reset_after_log():  # pragma: no cover  (device: reset)
    """A reset asked for (``_reset_asked``), once the last log line has left the UART. A reset
    cuts a transmit in flight and the FIFO holds tens of bytes, so the line before it was lost:
    the RT1060 printed no `run: fresh-heap reboot` line at all, only its first byte before the
    stub's banner. The installer's own reboot settles the same way (``installer._reset``)."""
    import time  # hil-residual: device module, imported where it is used
    import machine  # hil-residual: same
    time.sleep_ms(50)  # hil-residual: bare settle (drains the logger's UART FIFO before reset)
    _reset_asked(machine)  # hil-residual: terminal reset (no post-reset witness)


async def _reboot_exhausted():  # pragma: no cover  (device: reset)
    """The network stack stayed out of memory after a rebuild: reboot, the one thing that frees
    a wedged module's buffers along with the heap. Says why first (see _exhausted_step)."""
    log.warning("run: network stack out of memory after a rebuild; rebooting")  # hil-residual: field diagnostic -- an exhausted stack has no bench scenario
    await _flush_all(_EXHAUSTED_FLUSH_MS)  # hil-residual: bounded flush, as for the fresh-heap reboot
    quiet_all()  # hil-residual: host-tested (quiet_all); the camera surviving the reset is the witness
    _reset_after_log()  # hil-residual: terminal reset (no post-reset witness)


async def _reboot_for_install():  # pragma: no cover  (device: reset)
    """Restart so the BOOT check-in installs the offered update from a fresh heap (see
    _InstallGate). Pushes the log out first (bounded) so the line below reaches the cloud
    console: a device that reboots for an update and then does not take it must say so."""
    log.warning("run: fresh-heap reboot; the boot check-in installs the update")  # HIL witness (run.fresh_heap, late_offer) + the cloud console's record of why the device rebooted
    await _flush_all(_REBOOT_FLUSH_MS)  # hil-residual: bounded log flush (the app keeps running meanwhile)
    quiet_all()  # hil-residual: host-tested (quiet_all); the camera surviving the reset is the witness
    _reset_after_log()  # hil-residual: terminal reset (no post-reset witness)


def _resolve_clock(ntp_host):  # pragma: no cover  (device: RTC + network)
    """Keep the wall clock right so records carry real timestamps. A comparison while the
    last check-in's Date (or an NTP sync) is fresh; otherwise one rate-limited NTP attempt,
    falling back to the RTC as it stands (see openmv_rtc.resolve). Defensive: a missing clock
    module or a failed sync just leaves timestamps absent -- ``seq`` still orders every record."""
    try:
        import openmv_rtc
        # An NTP sync is a BLOCKING network op the main loop cannot feed through, so it must relax()
        # the watchdog exactly like the check-in does. Without this it was the ONLY unfed blocking
        # call left in the poll loop, and it reset-looped the board: with the watchdog armed at
        # 100 ms, `clock: syncing` was the last line before every reboot, with reset_cause=3 (WDT).
        # It is worst on a network that BLACKHOLES NTP -- each unreachable server burns its full
        # socket timeout, and sync() walks a fallback list -- which is precisely when a device most
        # needs to stay alive. A no-op while the clock is fresh (the common case: no relax at all).
        with _wdt_relax():
            openmv_rtc.resolve(ntp_host)
        log.debug("clock: resolved")                  # HIL path witness (NTP/RTC each poll)
    except Exception:  # hil-residual: clock-unresolved wrapper (missing module / failed NTP)
        pass  # hil-residual: bare pass; clock left unresolved


_MONTHS = (b"jan", b"feb", b"mar", b"apr", b"may", b"jun",
           b"jul", b"aug", b"sep", b"oct", b"nov", b"dec")


def _days_from_civil(y, m, d):
    """Days from 1970-01-01 to the proleptic-Gregorian date ``y-m-d`` (H. Hinnant's
    algorithm). Pure integer arithmetic: ``time.mktime`` uses the PORT's epoch and,
    on some ports, local time, so it cannot be trusted to produce Unix seconds."""
    y -= m <= 2
    era = y // 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _parse_http_date(value):
    """Unix seconds from an HTTP ``Date`` value (IMF-fixdate, the only form RFC 9110
    lets a server send: ``Sun, 06 Nov 1994 08:49:37 GMT``), or None when it does
    not parse. Takes bytes or str -- the raw header value off the socket."""
    if isinstance(value, str):
        value = value.encode()
    parts = value.strip().split()
    if len(parts) != 6 or parts[5].upper() != b"GMT":
        return None
    try:
        day, year = int(parts[1]), int(parts[3])
        month = _MONTHS.index(parts[2].lower()) + 1
        hh, mm, ss = (int(x) for x in parts[4].split(b":"))
    except ValueError:
        return None
    if not (1 <= day <= 31 and 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 60):
        return None
    return _days_from_civil(year, month, day) * 86400 + hh * 3600 + mm * 60 + ss


_DRIFT_S = 2              # re-set the RTC only past this (Date has 1 s resolution)
_legacy_rtc_warned = False


def _apply_server_time(rtc, unix, verified=True):
    """Hand the server's time to the clock module ``rtc`` (the FROZEN openmv_rtc). Pure.

    NOT ``verified`` (a board that does not verify TLS): the time is anyone's on the path. It
    may only move the clock FORWARD, and not to before the build: rewound, a retired
    certificate is valid again and yesterday's signed check-in is fresh. It does not count as
    a network check either, so NTP still runs. Through the calls every frozen version has.

    THE CLOCK POLICY IS SPLIT ON PURPOSE: openmv_rtc is frozen into the firmware (boot.py and
    recovery need it before any romfs is mounted), so an OTA update never replaces it -- while
    this runtime ships in the romfs and does. A device updated over the air onto this runtime
    may therefore be running an older openmv_rtc with no ``server_time``. Then the correction is
    done here, through the calls every version has (``trusted``/``now``/``set_time``), and a
    one-time warning says the firmware is behind. Returns True when the time was used."""
    global _legacy_rtc_warned
    if unix is None:
        return False
    if not verified:
        if unix < getattr(rtc, "BUILD_TIME", 0) or (rtc.trusted() and unix <= rtc.now() + _DRIFT_S):
            return False
        rtc.set_time(unix)
        return True
    server_time = getattr(rtc, "server_time", None)
    if server_time is not None:
        return server_time(unix)
    if not _legacy_rtc_warned:
        _legacy_rtc_warned = True
        log.warning("clock: the firmware's openmv_rtc predates server time -- correcting the "
                    "RTC from here; rebuild the firmware for the full clock policy")
    if unix < getattr(rtc, "BUILD_TIME", 0):
        return False
    if not rtc.trusted() or abs(rtc.now() - unix) > _DRIFT_S:
        rtc.set_time(unix)
    return True


def _json_cost(b):
    """The heap ``json.loads`` may take, in bytes, to parse ``b``, never less than it takes
    (measured on MicroPython: test_installer). Each value is a slot in its container, each
    string and number an object and its bytes, each container an object, and the parser's
    buffer grows to the longest string or number. A cap on bytes and not on values: 455
    strings of 16 characters, 8 KB sent, are few values and take 24 KB parsed.
    The installer's ``_json_cost``, for the check-in answer."""
    n = 128                                          # the parser's own state
    top = 0                                          # the longest string or number
    run = 0                                          # the number being read, so far
    i = 0
    end = len(b)
    while i < end:
        c = b[i]
        i += 1
        if 48 <= c <= 57 or c == 45 or c == 46 or (run and (c == 43 or c == 69 or c == 101)):
            run += 1                                 # a digit, '-', '.', or '+' 'e' 'E' in one
            continue
        if run:                                      # a number ended: its object and its slot
            n += 32 + (run + 15) // 16 * 16
            top = run if run > top else top
            run = 0
        if c == 34:                                  # '"': one string, skipped to its close
            k = i
            while i < end:                           # unterminated: the parser refuses it
                c = b[i]
                i += 1
                if c == 34:                          # an unescaped quote ends it
                    break
                if c == 92 and i < end:
                    # the parser takes the byte after a `\` as the escape, and four more after
                    # `\u`, whatever they are: a quote among them does not end the string
                    i += 1 + 4 * (b[i] == 117)
            k = i - k                                # its bytes and its close, never fewer
            n += 32 + (k + 15) // 16 * 16
            top = k if k > top else top
        elif c == 91 or c == 123:                    # '[' '{': a container and its slot
            n += 48
        elif c == 116 or c == 102 or c == 110:       # 't' 'f' 'n': a slot
            n += 16
    if run:
        n += 32 + (run + 15) // 16 * 16
        top = run if run > top else top
    return n + (top + 15) // 16 * 32                 # the parser's buffer, grown to the longest


def _server_date(value, verified=True):  # pragma: no cover  (device: RTC)
    """Hand a check-in's ``Date`` header value to the clock. This is the device's main time
    source: free (the check-in happens anyway) and authenticated where the TLS session
    ``verified`` the server (see _apply_server_time for where it did not). Defensive like
    _resolve_clock: a missing clock module or an RTC fault must never fail the check-in it
    rides on."""
    try:
        import openmv_rtc
        if _apply_server_time(openmv_rtc, _parse_http_date(value), verified):
            log.debug("clock: server date")           # HIL path witness (check-in Date set/confirmed the clock)
    except Exception:  # hil-residual: missing clock module / RTC fault -> the check-in goes on
        pass  # hil-residual: bare pass; timestamps stay as they were


def _checkin_nonblocking(platform=None):
    """True where the check-in reads its answer NON-BLOCKING: the AE3 (``sys.platform``
    ``"alif"``), where relax()'s timer interrupt is not serviced while a blocking mbedtls read
    waits for the next record. Every other board's blocking read keeps that timer running, and
    reads as it always has. ``platform`` is injectable for tests."""
    if platform is None:
        import sys
        platform = sys.platform
    return platform == "alif"


def _recv(sock, n, deadline):  # pragma: no cover  (device network)
    """``sock.read(n)`` on a check-in socket that may be NON-BLOCKING: the bytes, or ``b""`` at
    the end of the answer. While nothing has come yet, the camera feeds the watchdog from here
    and sleeps ``_RECV_POLL_MS``, up to ``deadline``.

    Why not a blocking read under the caller's relax(): on the AE3, relax()'s timer interrupt
    is not serviced while a blocking mbedtls read waits for the next TLS record. The update
    offer's body comes a moment after its headers, and the armed watchdog bit there about once
    in 500 check-ins (caught on the fleet's AE3 2026-12-02, its UART line cut mid-character).
    A non-blocking read returns at once and the feed runs on the main thread, as the
    installer's download does. On a blocking socket (every board but the AE3) this is a plain
    read."""
    import time  # hil-residual: device clock import (no marker can witness a clock read)
    while True:  # hil-residual: witnessed by the CALLERS' markers (`checkin: header line`, `checkin: body chunk`): the audit is intraprocedural
        try:  # hil-residual: as above -- every check-in reads through here
            d = sock.read(n)  # hil-residual: as above -- every check-in reads through here
        except OSError as e:  # hil-residual: a port whose non-blocking read raises would-block rather than answering None
            if not (e.args and e.args[0] in _EAGAIN):  # hil-residual: a real socket error (reset, ...) -> the check-in fails as before
                raise  # hil-residual: bare re-raise; surfaces as run's `run: cycle failed` witness
            d = None  # hil-residual: bare assign (would-block = nothing yet)
        if d is not None:  # hil-residual: witnessed by the callers' markers, as above
            return d  # hil-residual: bare return of the bytes read; the callers' markers witness the read
        if deadline is not None and time.ticks_diff(deadline, time.ticks_ms()) < 0:  # hil-residual: a server that answers nothing past the deadline; inject-only
            raise OSError("check-in answer took too long")  # hil-residual: bare raise (inject-only)
        if _wdt is not None:  # hil-residual: watchdog-off guard; the ENABLED watchdog scenario takes it
            _wdt.feed()  # hil-residual: the main-thread feed while waiting (opt-in watchdog; marker-less, a line per wait would flood the log)
        time.sleep_ms(_RECV_POLL_MS)  # hil-residual: the wait for the next record; its effect is the check-in's markers arriving


def _resp_line(sock, deadline):  # pragma: no cover  (device network)
    """One status or header line of the check-in answer: its first ``_RESP_LINE_KEEP`` bytes,
    the rest read and dropped. ``readline()`` grows its buffer until a newline comes, so the
    server chose how much RAM a check-in took; and each byte it sent restarted the socket
    timeout, so it chose how long. A byte at a time off the TLS record already in RAM."""
    import time  # hil-residual: device clock import (no marker can witness a clock read)
    line = bytearray()
    while True:
        if time.ticks_diff(deadline, time.ticks_ms()) < 0:
            raise OSError("check-in answer took too long")  # hil-residual: bare raise (a server dripping its answer; inject-only)
        b = _recv(sock, 1, deadline)
        line += b[:_RESP_LINE_KEEP - len(line)]      # nothing once the line is full
        if not b or b == b"\n":                      # the newline, or the end of the answer
            break
    log.debug("checkin: header line")                 # HIL path witness (a line read, bounded)
    return bytes(line)  # hil-residual: bare return of the kept bytes


def _read_capped(sock, limit, clen=None, deadline=None):  # pragma: no cover  (device network)
    """Read a response body, capped at ``limit``. When the Content-Length ``clen`` is known, read
    EXACTLY that many bytes and stop -- never wait for EOF: the WINC1500 reports a peer close only
    after the socket timeout elapses, so an EOF-terminated read stalls a whole _CHECKIN_TIMEOUT every
    poll. Without a length (chunked / connection-close), fall back to read-to-EOF. Never ``read(-1)``:
    a captive portal or broken proxy must not size our allocation.

    A BYTE AT A TIME, like the lines before it (_resp_line): ``read(n)`` stays in C until it has
    all ``n`` bytes, and each byte that arrives restarts the socket timeout -- so a server that
    answered at once and then dripped a 4 KB body held the camera for hours inside one call,
    with the deadline checked only on either side of it. One byte per call is one timeout per
    deadline check."""
    import time  # hil-residual: device clock import (no marker can witness a clock read)
    if clen is not None and clen > limit:
        raise OSError("check-in response over %d bytes" % limit)  # hil-residual: bare raise (declared over cap)
    body = bytearray()
    while True:
        if deadline is not None and time.ticks_diff(deadline, time.ticks_ms()) < 0:
            raise OSError("check-in answer took too long")  # hil-residual: bare raise (a server dripping its body; inject-only)
        d = _recv(sock, 0 if clen == 0 else 1, deadline)   # a declared-empty body: nothing to wait for
        if d and len(body) >= limit:
            raise OSError("check-in response over %d bytes" % limit)  # hil-residual: bare raise (over-cap guard, inject-only)
        body += d
        # The declared length (stop there, never wait for EOF), or EOF: the peer closed -- the
        # no-length case, or a body cut short of the length it declared.
        if not d or len(body) == clen:
            break
    log.debug("checkin: body chunk")                  # HIL path witness (the read loop ran to its end)
    log.debug("checkin: body read")                   # HIL path witness (response body complete)
    return bytes(body)  # hil-residual: bare return of the body


_tls_warned = False


def _tls_verify(ca):
    """THE ONE TLS RULE for every connection this camera opens (the installer, exec'd standalone,
    carries its own copy: ``installer._tls_anchors``). Anchors -> True: verify against them. None
    -> False, unverified, ONLY where the build stamped ``_ota_config.TLS_VERIFY = False`` (the
    discontinued M4/M7/H7 on the hosted cloud), with a one-time warning. A stamp of True, or no
    stamp at all, refuses: a board that can verify never falls back to unverified silently."""
    global _tls_warned
    if ca:
        return True
    try:
        import _ota_config
        on = getattr(_ota_config, "TLS_VERIFY", True)
    except ImportError:
        on = True
    if on:
        raise OSError("no TLS trust anchors: no data/ca.pem and none frozen; pass ca=")
    if not _tls_warned:
        _tls_warned = True
        log.warning("tls: server not verified (this camera has no trust anchors)")
    return False


def tls_configure(ctx, ssl, ca):
    """Set the caller's client ``ssl.SSLContext`` to :func:`_tls_verify`'s rule: CERT_REQUIRED
    against ``ca`` (PEM ``str``/``bytes``), or CERT_NONE where the rule allows it; raises where it
    refuses. Returns ``ctx``. Public so the cloud SDK opens its connections exactly the way the
    check-in does."""
    if hasattr(ctx, "minimum_version"):   # CPython; MicroPython's mbedtls is TLS 1.2+ already
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if _tls_verify(ca):
        # VERIFY the server. MicroPython's PROTOCOL_TLS_CLIENT defaults to CERT_NONE (unlike
        # CPython), so loading the CA alone checked nothing: anyone on the path could answer
        # the check-in and hand out Live/ingest grants.
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cadata=ca.decode() if isinstance(ca, bytes) else ca)
    else:
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _signature_header(payload, rtc=None, se=None):
    """The ``X-OMV-Signature`` header line for a check-in body, or ``""`` when there is none to give.

    The camera signs its check-in with its identity key (``openmv_se.trust.checkin_signature``) over the
    body and the time, so a server can tell the camera itself from anything that merely knows its
    id. The time is what keeps a recorded check-in from being replayed later, so a camera signs only
    once its clock is TRUSTED (set from the server's Date or NTP): a cold boot's first check-in goes
    unsigned, and the server answers it with offers only. No keys, an untrusted clock or a failed
    sign all give no header -- never a failed check-in. ``rtc``/``se`` are injectable for tests."""
    try:
        if rtc is None:
            import openmv_rtc as rtc
        if not rtc.trusted():
            return ""
        if se is None:
            from openmv_se import trust as se
        value = se.checkin_signature(payload, int(rtc.now()))
    except Exception:
        return ""
    if not value:
        return ""
    log.debug("checkin: signed")                     # HIL path witness (a registered camera, clock set)
    return "X-OMV-Signature: %s\r\n" % value


def _checkin(server_url, body, ca):  # pragma: no cover  (device network)
    """POST the check-in body to ``/api/v1/check`` and return the parsed JSON.

    Transport is a BLOCKING, ``settimeout()``'d socket + ``ssl.wrap_socket`` -- NOT asyncio streams.
    The WINC1500 (the H7's wifi shield) implements no ``poll``/``select``, so asyncio's poller raises
    ``OSError(EIO)`` on its sockets; a settimeout socket needs no poll and is the transport OpenMV
    recommends for the WINC. It behaves identically over WLAN/LAN, so the N6/RT/AE3 are unaffected.
    The connect + handshake + small response run under the caller's ``_wdt_relax()`` (ISR feed) --
    unchanged, since the handshake was always a blocking mbedtls call that never yielded to asyncio
    anyway; only the tiny response read is newly blocking, and it is bounded by ``_CHECKIN_TIMEOUT``.
    Mirrors the installer's ``_connect`` (getaddrinfo -> settimeout -> connect -> wrap_socket)."""
    import json
    import socket
    import ssl
    import time  # hil-residual: device clock import (no marker can witness a clock read)
    scheme, _, rest = server_url.rstrip("/").partition("://")
    hostport, _, _ = rest.partition("/")
    host, _, port = hostport.partition(":")
    port = int(port) if port else (443 if scheme == "https" else 80)
    ai = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)[0]
    sock = socket.socket(ai[0], ai[1], ai[2])
    ss = None
    try:
        sock.settimeout(_CHECKIN_TIMEOUT)            # bounds handshake + each recv; WINC-safe (no poll)
        sock.connect(ai[-1])
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls_configure(ctx, ssl, ca)                   # verify, or refuse (see _tls_verify)
        ss = ctx.wrap_socket(sock, server_hostname=host)   # blocking TLS handshake (ISR-fed by caller)
        payload = json.dumps(body).encode()
        # HTTP/1.0, not 1.1: a 1.1 reply may be CHUNKED (Cloudflare in front of the hosted
        # server does exactly that), and this reader takes the body as-is -- the chunk-size
        # lines then broke the JSON parse on every check-in. No server or proxy may chunk a
        # reply to a 1.0 request; it sends Content-Length or closes at the end of the body.
        ss.write((
            "POST /api/v1/check HTTP/1.0\r\nHost: %s\r\nUser-Agent: openmv-cam/1.0\r\n"
            "Content-Type: application/json\r\nContent-Length: %d\r\n%s"
            "Connection: close\r\n\r\n" % (host, len(payload), _signature_header(payload))
        ).encode() + payload)
        # On the AE3 the answer is read NON-BLOCKING, the watchdog fed from this thread while it
        # comes (see _recv and _checkin_nonblocking). Elsewhere a blocking read services
        # relax()'s timer, and stays.
        if _checkin_nonblocking():
            ss.setblocking(False)
            log.debug("checkin: reading non-blocking")   # HIL path witness (every AE3 check-in)
        deadline = time.ticks_add(time.ticks_ms(), _RESP_DEADLINE_MS)
        status_line = _resp_line(ss, deadline)
        # A 429 is the server pacing a crowd (the per-IP / per-/64 check-in limit), not a broken
        # link: its body is an ordinary {"update": false, "poll_after_s": n} with a short, jittered
        # n. Read it like a 200 -- the loop waits n (or its own interval, if that is longer: see
        # _next_poll) AND resets its failure streak -- counted as a transport fault, a throttled board would tear down its network
        # (a WINC chip reset) after a few polls, over nothing but a busy server.
        throttled = b" 429 " in status_line or status_line.rstrip().endswith(b" 429")
        if not throttled and b" 200 " not in status_line and not status_line.rstrip().endswith(b" 200"):
            raise OSError("check-in HTTP %s" % status_line)  # hil-residual: bare raise (non-200; happy path is 200)
        if throttled:
            log.info("checkin: throttled by the server")  # hil-residual: needs a server over its check-in limit; no bench scenario throttles (the bench server runs one board per node, far under 60/min)
        log.debug("checkin: server ok")              # milestone + HIL path witness
        clen = None
        left = _RESP_HEADERS_MAX                     # CEILING THE HEADER COUNT. Each readline is
        #                                              bounded by the socket timeout, but the LOOP was
        #                                              not: a server (or a captive portal) that drips
        #                                              one header line per timeout keeps the check-in
        #                                              alive indefinitely. Nothing accumulates in RAM
        #                                              here -- the lines are discarded -- so this
        #                                              bounds TIME, the same thing relax()'s budget
        #                                              bounds one level up.
        while True:                                  # skip headers, noting Content-Length
            line = _resp_line(ss, deadline)
            if line in (b"\r\n", b"\n", b""):
                break
            left -= 1
            if left <= 0:
                raise OSError("check-in sent over %d headers" % _RESP_HEADERS_MAX)  # hil-residual: over-cap guard, inject-only -- no real server sends 64 headers, so reaching it needs a fault-injected reply; the raise surfaces as run's `run: cycle failed` witness
            if line[:15].lower() == b"content-length:":   # read exactly this -> no EOF-wait on the WINC
                try:
                    clen = int(line.split(b":", 1)[1].strip())
                    log.debug("checkin: content length")  # HIL path witness (the server declared a length,
                    #                                       so the body read is exact -- every board, every poll)
                except Exception:  # hil-residual: malformed length -> fall back to read-to-EOF
                    clen = None  # hil-residual: bare assign
            elif line[:5].lower() == b"date:":  # hil-residual: header dispatch; the taken branch is witnessed by the callee's `clock: server date` (every check-in: uvicorn and Cloudflare both send Date)
                _server_date(line[5:], bool(ca))  # hil-residual: the witness is emitted by the CALLEE (`clock: server date`); the audit cannot see across the call boundary
        resp = _read_capped(ss, _RESP_MAX, clen, deadline)
        if resp.count(b"[") + resp.count(b"{") > 64 or _json_cost(resp) > _ANSWER_COST:
            # running out of heap here reads as the network stack's own exhaustion (a reboot)
            raise OSError("check-in answer nests too deep or takes too much heap")  # hil-residual: bare raise (a hostile answer; inject-only)
        resp = json.loads(resp)
        if not isinstance(resp, dict):
            raise OSError("check-in answer is not an object")  # hil-residual: bare raise (a server that answers JSON that is not an object; inject-only)
        resp["throttled"] = throttled  # the STATUS LINE's word, never the body's: tells _next_poll this poll_after_s is load-shedding, not the server's default pacing
        log.debug("checkin: parsed")                  # HIL path witness (headers skipped + JSON)
        return resp  # hil-residual: bare return of the parsed response
    finally:
        try:
            (ss or sock).close()                      # closing the TLS wrapper closes the raw socket
        except Exception:  # hil-residual: best-effort close of the check-in socket
            pass  # hil-residual: bare pass; nothing else holds the fd
        log.debug("checkin: closed")                  # HIL path witness (connection closed)
# --- NETWORK RUNTIME: end ----------------------------------------------------


def _advance_rollback(cfg, slot, key, start=None, end=None):  # pragma: no cover (device)
    """Raise a floor to ``key`` by appending it to the RUNNING slot's floor region (a 1->0
    program, no erase): the anti-rollback floor's region by default, or ``start..end`` within
    the status sector (the epoch floor's). A no-op if the floor already covers ``key`` or the
    region is full (the floor then stays frozen at its max -- still protective).

    Under A/B every slot is erased in turn, so the floor is written into the slot being
    confirmed and boot.py reads the max across slots; the installer carries the floor forward
    into each new slot, so it survives the slot that recorded it being rewritten. Entries
    live in the tail of the STATUS sector, past the attempt region."""
    import uctypes
    import vfs
    base = uctypes.addressof(vfs.rom_ioctl(2, 0))
    soff, size = _slot_bounds(cfg, slot)
    off = soff + size - 2 * cfg.CONTROL_BLOCK            # this slot's status sector (absolute)
    sector = _stored_view(base + off, cfg.CONTROL_BLOCK)
    start = _FLOOR_OFF if start is None else start
    region = sector[start:_EPOCH_OFF if end is None else end]
    if _rollback_floor_of(region) >= key:
        return  # hil-residual: bare early return (nothing to advance)
    pos = _rollback_append_offset(region)
    if pos is None:
        return  # hil-residual: bare early return (floor already current)
    pad = _ROLLBACK_STRIDE - _ROLLBACK_ENTRY
    _write_verified(0, off + start + pos, _rollback_entry(key) + b"\xff" * pad)
    log.debug("confirm: floor advanced")             # HIL path witness (the confirm write path)


def confirm():  # pragma: no cover
    """Keep the image we are RUNNING: raise the anti-rollback floor to this version, then
    write CONFIRMED into this slot -- iff it is an un-confirmed trial (a no-op otherwise).
    Advancing the floor *before* CONFIRMED means a crash in between leaves the floor raised
    but the image un-confirmed, so the next boot safely falls back to the previous slot
    (which the floor never locks out, because that image is at or above it). Everything here
    is addressed by the RUNNING slot, so there is no way to confirm a trial we fell back from.
    Returns True iff it just confirmed; raises OSError if a write fails. Idempotent -- safe to
    call every boot once healthy.

    Runs under ``relax()``: apps call it from their feed loop, and two verified flash writes
    plus their log lines are unfed time on a short watchdog (measured: the N6's first trial
    check-in after a confirm bit its 100 ms WWDG)."""
    import _ota_config
    with _wdt_relax():
        _use_cfg_stride(_ota_config)
        slot, version, _r = _boot_result()
        off = _status_offset(_ota_config, slot)
        if not _should_confirm(slot, _read_at(0, off, 3 * MARKER_SIZE)):
            return False  # hil-residual: bare const return (not confirmable this boot)
        # Raise the floor by whatever this camera ORDERS by -- the mirror of
        # boot.rollback_key. A PRODUCT_ID 0 camera can change product, so its floor is the
        # account's publish counter; every other camera's is its own product's version.
        _advance_rollback(_ota_config, slot,
                          getattr(_ota_config, "last_publish_seq", 0)
                          if _ota_config.PRODUCT_ID == 0 else version)
        # ...and the certificate-epoch floor to the running image's signing key epoch, so a
        # key retired by this release stays refused once the release is kept.
        _advance_rollback(_ota_config, slot, getattr(_ota_config, "last_epoch", 0),
                          _EPOCH_OFF, _ota_config.CONTROL_BLOCK)
        _write_verified(0, off + _CONFIRMED_OFF,
                        CONFIRMED + b"\xff" * (_TRIED_OFF - MARKER_SIZE))  # pad to the stride
        log.info("confirm: kept the running image (slot %s)" % slot)
        return True  # hil-residual: bare const return (confirmed)


# A resource handler is a ``(matches, apply)`` pair, both taking ``(entry, path)`` --
# ``entry`` is the resources.json record (so each handler reads its own args) and
# ``path`` is the bundled data file. ``matches`` is the idempotence check ("already
# applied?"); ``apply`` does the write. sync() is handler-agnostic, so a future
# resource kind (keys, fuses, ...) is just another entry in _HANDLERS -- no partition
# assumptions baked into the loop.

_MRAM_SLICE = 256   # bytes programmed per interrupts-off window in _write_masked (~0.75 ms)
_masked_witnessed = False


def _write_masked(part_index, off, data):  # pragma: no cover
    """``rom_ioctl(4)`` in _MRAM_SLICE pieces, each with interrupts DISABLED.

    An interrupt taken while the Alif MRAM is programming wedges the MRAM controller: the
    core hangs silently, and nothing short of a power cycle brings the chip back -- not
    nRST, not the bootloader's DFU window, because the Secure Enclave boots from MRAM too.
    Alif's own driver requires interrupts off around every MRAM write (Driver_MRAM.c); the
    port's rom_ioctl does not do it, so we do. Bench-proven on the AE3: a 1 kHz hard-timer
    load wedged the unmasked write within 30 chunks, and never the masked one. Any IRQ
    source does it -- a UART, a watchdog's timer, USB -- so the rate only sets how soon.

    The slice keeps each window short enough (~0.75 ms at 256 B) that USB and the UART
    FIFOs ride through it; interrupts are deferred, not lost. The slice view is built
    BEFORE disabling, so no allocation (and no collect) ever runs with interrupts off."""
    global _masked_witnessed
    import machine
    import vfs
    mv = memoryview(data)
    for i in range(0, len(mv), _MRAM_SLICE):
        piece = mv[i:i + _MRAM_SLICE]
        state = machine.disable_irq()
        try:
            rc = vfs.rom_ioctl(4, part_index, off + i, piece)
        finally:
            machine.enable_irq(state)
        if rc < 0:
            raise OSError(-rc)  # hil-residual: write-fault (inject-only); the readback check after it is proven
        if not _masked_witnessed:                     # witness once per boot, not per slice
            _masked_witnessed = True
            log.debug("partition: slice masked")      # HIL path witness (an IRQ-masked MRAM slice landed)


def _partition_matches(entry, path):  # pragma: no cover
    """matches() for the ``partition`` handler: stream-compare the file to the start of
    partition ``entry["partition"]`` (the partition via a uctypes view, the file one
    chunk at a time -- neither whole image in RAM)."""
    import uctypes
    import vfs
    base = uctypes.addressof(vfs.rom_ioctl(2, entry["partition"]))
    same = _streams_equal(_file_chunks(path),
                          lambda off, n: uctypes.bytearray_at(base + off, n), _wdt_feed)
    log.debug("partition: compare")                   # idempotence check ran (every sync)
    return same  # hil-residual: bare return of the compare result


def _partition_apply(entry, path, progress=None):  # pragma: no cover
    """apply() for the ``partition`` handler: erase + program partition
    ``entry["partition"]`` with the file, streamed in _CHUNK blocks (never the whole
    image in RAM). The final block is 0xFF-padded to a full chunk -- matching the erased
    flash, and ignored since the romfs is self-sized. ``progress(done, total)`` (if given)
    reports the write's advance per chunk."""
    import os
    part_index = entry["partition"]
    size = os.stat(path)[6]
    total = (size + _CHUNK - 1) // _CHUNK * _CHUNK
    with _wdt_relax():                                 # WRITE_PREPARE: erases a NOR partition;
        _rom_write(3, part_index, total)              # a NO-OP on byte-writable MRAM (the AE3
                                                       # coprocessor partition), which never reads
                                                       # back 0xFF -- so DON'T verify-erased here
    log.debug("partition: prepared")                  # (the per-chunk write read-back below is the
                                                       # real integrity check, as the installer does)
    off = 0
    _first = True
    report = progress if progress is not None else (lambda done, total: None)
    for chunk in _file_chunks(path):
        if len(chunk) < _CHUNK:
            chunk = chunk + b"\xff" * (_CHUNK - len(chunk))
            log.debug("partition: padded tail")       # HIL path witness (image not a _CHUNK multiple)
        # FEED IMMEDIATELY BEFORE THE FLASH OP, not after it. A program/verify runs with
        # interrupts disabled on some ports (mimxrt flash.c), so nothing -- not this feed, not
        # relax()'s ISR -- can run once it starts; the only thing that helps is entering it on a
        # FULL window. Feeding afterwards instead handed each write whatever was left after the
        # previous write, the 0xFF padding above (an allocation, and an allocation can trigger a
        # collect -- 243 ms measured on an RT1060 with a full heap), the file read, and the
        # caller's `progress` callback, whose duration we do not control at all.
        _wdt_feed()
        # The coprocessor partition is MRAM (the AE3 is the only coprocessor board), so the
        # write goes through _write_masked -- an interrupt mid-program wedges the chip.
        _write_masked(part_index, off, chunk)         # WRITE one block, interrupts off per slice
        _check_readback(_read_at(part_index, off, len(chunk)), chunk)
        off += _CHUNK
        report(off if off < total else total, total)
        if _first:                                    # witness the write-loop body once (no spam)
            _first = False
            log.debug("partition: writing")
    _wdt_feed()                                        # ...and before the flush, which is another
    #                                                    unfeedable flash op and follows the
    #                                                    caller's progress callback
    import vfs
    rc = vfs.rom_ioctl(5, part_index)                  # WRITE_COMPLETE: flush cached sub-page
    if rc < 0 and rc != -22:                           # writes so they survive reset (NOR/XIP
        raise OSError(-rc)  # hil-residual: flush fault (inject-only; alif answers -EINVAL, handled)
    log.debug("partition: completed")                  # command answers -EINVAL -- alif always
    #                                                    does, MRAM has nothing to flush -- and
    #                                                    that is success; raising on it failed
    #                                                    every sync() after its last write.


# resource kind -> (matches, apply); add new kinds here without touching sync().
_HANDLERS = {"partition": (_partition_matches, _partition_apply)}


def _data_path(name):  # pragma: no cover
    # __file__ is the package's __init__.py (a full path on MicroPython); the data
    # files sit beside it under data/. (MicroPython's __path__ is a str, not a list,
    # so derive the dir from __file__ instead.)
    path = __file__.rsplit("/", 1)[0] + "/data/" + name
    log.debug("data: path")                           # HIL path witness (sync() locates data/*)
    return path  # hil-residual: bare return of the data path


def sync():  # pragma: no cover
    """Apply bundled resources (``data/resources.json``) whose target differs from the
    bundled copy -- today the coprocessor romfs into the helper core's partition, but the
    loop is handler-agnostic (a resource's ``handler`` selects a (matches, apply) pair,
    so future kinds like keys/fuses just add a handler). Streamed (compare then write) so
    a multi-MB image is never fully in RAM; idempotent (applies only on a difference); a
    no-op when nothing is bundled. A flash erase + chunked write of a whole partition, so
    NOT quick -- it feeds the watchdog (openmv_wdt) the same minimal way install() does
    (relax() around the erase, feed() per chunk, including the already-applied re-read).
    Each resource's write is logged at every 10% step. Returns the names applied; raises
    OSError if a write fails. Call early, before the helper core runs."""
    import json
    try:
        manifest = json.load(open(_data_path("resources.json")))
    except OSError:
        log.debug("sync: nothing bundled")            # HIL path witness (every non-coprocessor board)
        return []  # hil-residual: bare return (no resources bundled)
    applied = []
    for entry in manifest:
        path = _data_path(entry["file"])
        name = entry.get("name", entry["file"])
        matches, apply = _HANDLERS[entry["handler"]]
        if matches(entry, path):
            log.debug("sync: already applied")        # idempotent skip (partition matches bundle)
        else:
            log.info("sync: applying " + name)
            apply(entry, path, _Progress("sync " + name))
            applied.append(name)
            log.debug("sync: resource written")       # HIL path witness (apply returned cleanly)
    if applied:
        log.info("sync: applied resource(s): " + ", ".join(applied))
    return applied  # hil-residual: bare return of the applied names


def install(url, ca=None, lockbox=None, vet=False):  # pragma: no cover
    """Fetch the signed update **manifest** at ``url`` and install the image it points to:
    verify the manifest's signature (same trusted keys as the image trailer), check the
    device-relative fields (board / platform / anti-rollback) and pick a representation,
    then stream that image into the slot the device is not running, arm the trial, and
    reboot.

    ``url`` is the **manifest** (produced by ``build ota-romfs``), not a raw image -- the
    device resolves the actual image location from the signed manifest internally. It is
    either an ``https://`` URL, or a **file path** (``"/sd/fw/OPENMV_N6-manifest.bin"``)
    with the published artifacts beside it on a mounted filesystem. The
    verification is identical either way -- signature, vetting, anti-rollback -- because
    the medium is untrusted in both cases and the signature is the boundary. Does
    **not** return on success -- it reboots. A failure *after* the write commits reboots
    into the previous working image instead (boot.py rejects the half-written slot); a
    pre-flight failure (bad URL or path, DNS, TLS, a bad/forbidden/rolled-back manifest, or a
    file image that cannot be opened and staged in RAM) raises before anything is erased, so
    the app can catch it and retry without a reboot.
    Call after any app teardown -- the install erases ``/rom``, so the running app cannot
    continue past this call -- and, for a URL, once the network is up (WiFi/Ethernet/
    HaLow); a file install needs no network at all.

    The heavy lifting lives in ``data/installer.py``, shipped as source and ``exec``'d
    into RAM here: in single-image mode the slot being erased is the one the app runs from, so the
    installer must run from RAM, not XIP from that slot. For that same reason install
    progress is *logged* by the installer (RAM + the frozen logger), not delivered to a
    caller callback -- any callback here (this lib, the app) lives in the slot being
    erased, so calling it post-erase would XIP from erased flash. (``sync()`` *does* take
    an ``on_progress`` -- it erases a different partition, leaving this one intact.) ``ca``
    are the TLS trust anchors (PEM): ``None`` uses the romfs override ``data/ca.pem`` if the
    image ships one, else the firmware's built-in store (``builtin_ca()``); ``bytes`` are
    used as-is, and a ``str`` is a path to read. Ignored for a file install -- there is no
    connection to authenticate. ``lockbox`` is what the server sends with an offer of an update
    encrypted for each camera: its key, wrapped for this camera alone.

    ``vet=True`` stops short of the erase and returns: the manifest verified, vetted, the
    lockbox opened and no hold in force -- everything that would refuse the install before it
    touches flash. :func:`run` vets a release offered after boot before it reboots for it."""
    import _ota_config as cfg
    _use_cfg_stride(cfg)
    here = __file__.rsplit("/", 1)[0]
    ca = _resolve_ca(ca, here) if "://" in url else None  # a file install has no TLS peer
    ns = {}
    # exec()'ing the ~1000-line installer source is one unsplittable compile+exec that can exceed a
    # short watchdog window; relax() ISR-feeds across it (no-op unless the app armed a watchdog). This
    # runs synchronously in run()'s task, so the app's async feed loop can't cover it.
    with _wdt_relax():
        try:
            exec(_read_file(here + "/data/installer.py", "r"), ns)  # noqa: S102 - signed ROMFS
            run = ns["run"]
            log.debug("install: staged installer")   # milestone + HIL path witness
        except MemoryError:  # hil-residual: small-heap fallback; measured on the bench (F427 = 39,120B free TOTAL), unreachable on the A/B fleet's boards
            # The failed exec leaves the read source (and half-built module dict) as
            # garbage -- on a 47 KB heap that IS the heap. Reclaim it before the
            # frozen installer needs room for its inflate window.
            ns = {}  # hil-residual: drops the failed exec's garbage; classic-only path, no fleet marker
            import gc  # hil-residual: classic-only fallback arm (same witness as the frozen import below)
            gc.collect()  # hil-residual: the collect that makes the frozen installer's window fit on a ~40 KB heap
            # A small-heap board (an F427 has ~39 KB of heap, TOTAL) can never exec
            # the installer source into RAM, however small it is packed. The firmware
            # already freezes the SAME source as `openmv_installer` for recovery, and
            # frozen bytecode runs from flash with ~zero heap -- use that copy. The
            # exec path stays first because the romfs copy is OTA-patchable; this
            # fallback self-selects on exactly the boards that need it.
            import openmv_installer  # hil-residual: frozen module (firmware-resident); no bench marker until a classic joins the fleet
            run = openmv_installer.run  # hil-residual: same-source binding (the freeze copies data/installer.py verbatim)
            log.info("install: staged frozen installer (exec would not fit)")  # hil-residual: witnessed on classic boards only
    if vet:  # hil-residual: the branch; the vet arm is witnessed by install.vetted (callee, late_offer), the other by install.start
        run(url, ca, cfg, lockbox, True)  # hil-residual: returns once the offer is vetted, witnessed by the installer's install.vetted
        return  # hil-residual: bare return to run(), which reboots (run.fresh_heap)
    run(url, ca, cfg, lockbox)  # hil-residual: terminal call into the installer (reboots on success, no post-return witness); that it ran is proven by install.download / install.writing / install.armed


def builtin_ca():  # pragma: no cover  (device: frozen-module imports)
    """The TLS trust anchors frozen into the FIRMWARE, or ``None`` if this firmware carries
    none (a non-OTA build). Read straight out of flash -- no RAM copy. One frozen home,
    ``_ota_config.CA_PEM``, which recovery uses too: the project's ``[ota].ca`` (the hosted
    OpenMV Cloud's roots by default on boards that cannot fit more, or your own server's root),
    else the full public bundle on boards whose firmware fits it. Public so an app that opens
    its own TLS connections can reuse the store the updater trusts."""
    try:  # hil-residual: import guard for the frozen boot config
        import _ota_config  # hil-residual: dominated by the return below
        return getattr(_ota_config, "CA_PEM", None) or None  # hil-residual: frozen-store arm; the bench passes an explicit CA on every leg
    except ImportError:  # hil-residual: non-OTA firmware (no _ota_config frozen) -- install() then needs an explicit ca
        return None  # hil-residual: no frozen anchors to offer


def _resolve_ca(ca, base):  # pragma: no cover
    """Normalise the TLS trust anchors run()/install() accept -- ``None`` -> the romfs
    override ``data/ca.pem`` if the image ships one, else the firmware's built-in store
    (``builtin_ca()``); a ``str`` -> a path to read, ``bytes`` -> used as-is. Shared so both
    entry points normalise identically (and so the read is witnessed in one place)."""
    if ca is None:
        # THE DEFAULT TRUST STORE LIVES IN THE FIRMWARE (builtin_ca): frozen, it is read
        # straight out of flash -- no RAM copy of a ~186 KB bundle -- and it costs the romfs
        # slot nothing, which is paid TWICE under A/B and did not fit a classic's single-image
        # slot at all. The romfs is the OVERRIDE, not the default: an image that ships
        # data/ca.pem swaps the trust store with a romfs update, no firmware reflash -- absent
        # by default, so shipping one is always a deliberate act.
        try:  # hil-residual: the override probe; both arms are witnessed (ca: romfs / ca: builtin), the `try` cannot carry its own marker
            ca = _read_file(base + "/data/ca.pem", "rb")  # hil-residual: romfs-override branch; the bench passes an EXPLICIT ca (self-signed server) and ships no override, so no leg reaches it
            log.debug("ca: romfs")  # hil-residual: override witness; see the read above
        except OSError:  # hil-residual: no override shipped -- the default default
            ca = builtin_ca()  # hil-residual: frozen-store branch; the bench passes an explicit CA on every leg
            log.debug("ca: builtin")  # hil-residual: builtin witness; see the line above
            # None here (no override, nothing frozen) is NOT refused here: the TLS rule decides,
            # at run() (_tls_verify) and in the installer (_tls_anchors) -- unverified only on a
            # firmware built TLS_VERIFY = False, a refusal by name everywhere else.
    elif isinstance(ca, str):
        ca = _read_file(ca, "rb")
        log.debug("ca: from path")                    # HIL path witness (run() passes a CA path)
    else:
        log.debug("ca: bytes")                        # HIL path witness (install() gets bytes from run())
    return ca  # hil-residual: bare return of the resolved anchors


def _read_file(path, mode, limit=_ASSET_MAX):  # pragma: no cover
    """Read one of our OWN shipped assets (installer.py, ca.pem) whole -- they
    have to be whole to exec()/parse. Still bounded: these are fixed build
    artifacts, so exceeding the ceiling means a corrupt romfs, not a big input.

    Sized by the file's ACTUAL length, never by the ceiling. MicroPython's
    ``f.read(n)`` pre-allocates n bytes up front, so asking for the 256 KiB limit
    demanded a 256 KiB contiguous block to read a 68 KiB installer -- a
    MemoryError on every board with no external SDRAM. Measured on a Nicla
    Vision sitting idle at 350 KiB free: ``f.read(_ASSET_MAX + 1)`` ->
    ``memory allocation failed, allocating 262145 bytes``, while the exact-size
    read returned all 69591 bytes. That raise landed inside ``install()``, so
    such a board could take the offer and then never install anything, forever.
    The ceiling is now a stat-time gate rather than an allocation size."""
    import os
    try:
        size = os.stat(path)[6]
    except OSError as e:  # hil-residual: missing-asset path; a passing run never takes it (every asset is present), so no marker can witness it -- the raise below is the witness when it does happen
        # NAME THE FILE. A bare `OSError(2,)` is what this used to surface, and on an N6 that
        # produced 161 identical lines with no way to tell WHICH asset was missing -- the OTA
        # loop died, restarted, and died again on the same file for the whole run. errno is
        # preserved so callers that classify on it still work; the path is what makes the log
        # actionable.
        raise OSError(e.args[0] if e.args else 0, "cannot read %s" % path)  # hil-residual: missing/unreadable asset; reaching it needs a genuinely absent file (measured on the bench when /flash lost the CA), not something a passing run hits
    if size > limit:
        raise OSError("%s exceeds the %d-byte asset ceiling" % (path, limit))  # hil-residual: bare raise (corrupt-romfs guard, inject-only)
    f = open(path, mode)
    try:
        data = f.read(size + 1)                       # +1: notice a file longer than stat claimed
        if len(data) > size:
            raise OSError("%s grew while being read" % path)  # hil-residual: bare raise (stat/read disagreement, inject-only)
        log.debug("asset: read")                      # HIL path witness (installer/ca asset read)
        return data  # hil-residual: bare return of the read asset
    finally:
        f.close()
        log.debug("asset: closed")                    # HIL path witness (asset file closed)
