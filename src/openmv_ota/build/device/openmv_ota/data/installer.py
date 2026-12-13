"""The OTA installer -- fetches a signed manifest over HTTPS, picks the image it points
to, writes that into the slot the device is NOT running, then arms the trial and reboots.

Which slot that is, is decided in ``run()`` before anything is erased (see
``_install_target``): under A/B it is always the other one, so the image currently running is
still there if this install dies halfway. In SINGLE mode there is only one slot and the erase
destroys the running image -- which is why that mode's failure path is firmware-resident
recovery rather than a reboot.

This file ships in the romfs as **source** (it is exempt from the .py->.mpy build
step) so ``openmv_ota.install()`` can ``exec()`` it into RAM before the target slot
is erased: the running app's code lives in a slot, so once an erase starts
nothing on it can be executed -- but this module, compiled into RAM by ``exec``,
runs from RAM throughout. (Under A/B the erase is of the *other* slot, so the app's code
survives; the exec is still what makes SINGLE mode possible at all, and it costs nothing to
keep one path.) ``run()`` first fetches + verifies the manifest and vets it
(signature, board, anti-rollback) with ``/rom`` intact, then never returns: on success
it sets PENDING and ``machine.reset()``s into the trial; on any post-erase failure it
resets, and boot.py picks the newest slot that still verifies. Pre-erase
failures (bad URL, DNS, TLS, a bad/forbidden manifest) raise normally -- ``/rom`` is
still intact, so the app catches them and can retry without a reboot.

WHY THIS IS SYNCHRONOUS (and must stay so), and how it feeds an enabled watchdog: an app may
turn on ``openmv_wdt``, which this install has to keep fed the whole way through. It runs
SYNCHRONOUSLY -- and MUST, from the erase onward -- because the app's own coroutines (its main
loop, ``run()``, every task on the asyncio event loop) live in a slot that may be erased. So
if any post-erase op ``await``\\ed and YIELDED to the event loop, the loop would resume that
now-erased bytecode straight from flash and HardFault. Post-erase work therefore must not yield.
That rules OUT async sockets for the download; instead the recv is **non-blocking + progress-
fed without yielding**: the reader loops a non-blocking ``recv`` and, whenever no data has yet
arrived, ``feed``\\s the watchdog and ``sleep_ms``\\s one short slice before retrying -- a fixed
feed cadence driven from the main thread, with no reliance on ``select.poll`` or a timer (the
AE3's SSL poll() blocks through its own timeout, and relax()'s ISR is not serviced inside an
mbedtls read, so only a main-thread feed is reliable there). A slow/paced link stays fed while a
dead link (no data at all) stops producing and trips the watchdog after ``_SOCK_TIMEOUT``, and one
that delivers the image under 1 KB/s is dropped the same way, by the clock (``_SLOW_MS``) ->
a reboot into the surviving slot. The erase/write loops feed per block/piece the same way. ``relax()`` (an ISR feed that also does not yield) is a LAST
RESORT, used ONLY for the two genuinely unsplittable single C calls with no seam to feed
through: the TLS handshake (``_connect``) and this file's own ``exec`` compile (in
``openmv_ota.install``). All of it is a no-op unless the app armed a watchdog. (Pre-erase --
check-in, manifest fetch -- could yield safely, and the check-in in ``run()`` does; but the
installer is one synchronous unit for simplicity and the hard post-erase guarantee.)

Like ``boot.py`` this is split into pure logic (URL/HTTP/chunked parsing, the
flash write loop -- all I/O injected, host-tested) and a device entry (``run`` /
``_open`` / ``_connect``) that wires the real ``socket``/``ssl``/``deflate``/
``vfs``/``machine`` and is excluded from host coverage. ``hashlib`` is the only
import that runs on the host (to derive the PENDING marker, pinned against
``openmv_ota.ota.status`` by a test); the device imports are lazy.

RAM BUDGET: this module runs inside your application, so its memory is your
memory. Every buffer here has a ceiling. Nothing is sized by a file's length, a
response body, a length field off the wire, or a queue that grows while the
network is down: reads use bounded windows of a few KB, anything larger is
streamed, and large data is aliased with memoryview/bytearray_at rather than
copied.
"""

import binascii
import gc
import hashlib
import io
import json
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

try:                                   # ...and openmv_wdt (the watchdog helper)
    import openmv_wdt
except ImportError:
    openmv_wdt = None

try:                                   # device: a real millisecond sleep to yield between recv polls;
    from time import sleep_ms          # host (CPython time has no sleep_ms): a no-op -- the download
except ImportError:                    # reader's wait loop just spins its bounded counter under test.
    def sleep_ms(_ms):
        pass

try:                                   # device: monotonic ms, used to report the WORST single flash
    from time import ticks_ms, ticks_diff   # op in an erase -- the number that says whether a
except ImportError:                    # watchdog bite could have landed inside one call.
    def ticks_ms():
        return 0

    def ticks_diff(a, b):
        return a - b



class _NoWdt:  # pragma: no cover  (fallback relax() context when no watchdog is frozen)
    def __enter__(self):
        return self  # hil-residual: bare return (no-watchdog CM; bench freezes openmv_wdt so the real relax() runs)

    def __exit__(self, *args):
        return False  # hil-residual: bare const return (no-watchdog CM exit)


def _noop():  # pragma: no cover  (fallback feed() when no watchdog is frozen)
    pass  # hil-residual: bare pass (no-watchdog feed; bench freezes openmv_wdt so the real feed() runs)


def _collect_fed():
    """A garbage collection at a point of OUR choosing, fed on both sides, so that no AUTOMATIC
    one lands in the unfed code that follows. A no-op without a watchdog (nothing to feed, and an
    automatic collect then costs only time).

    Why right after the TLS handshake (:func:`_open`): mbedtls churns the heap -- the handshake's
    temporaries are garbage the moment ``wrap_socket`` returns -- and the very next things this
    module does are allocations: the reader's 4 KiB buffer, the status line, the header dict. The
    first one that does not fit triggers a collect, 65-100 ms on an H7 or N6, inside a 100 ms WWDG
    window, with nothing feeding. Measured on the OPENMV4P `watchdog` leg three runs in a row:
    `install: TLS up`, then a boot with `reset_cause=3` (the watchdog) before `install: fetched
    body` ever printed. The slot survey guards against the same thing with its proactive collect.
    relax() cannot cover a collect by itself: its timer is a SOFT timer on these ports, dispatched
    by the very runtime the collector pauses. The feed BEFORE gives the collect a whole window;
    the feed AFTER gives the caller one too."""
    if openmv_wdt is None:
        return
    openmv_wdt.feed()
    with openmv_wdt.relax():
        gc.collect()
    openmv_wdt.feed()

# --- Status markers (mirror of openmv_ota.ota.status; pinned by a test) ------

MARKER_SIZE = 16
_REPR_OFF = 48                                    # status-sector offset of the repr marker
_STRIDE = 16                                      # control-record spacing (see _set_stride)


def _set_stride(stride):
    """Space control records ``stride`` apart and pad each write to it -- on ECC-word
    flash (H7-classic internal: 32) every record owns one one-shot flash word.
    Mirrors boot._set_stride; contents never change, only spacing + write width."""
    global _STRIDE, _REPR_OFF, _COUNTER_OFF, _ROLLBACK_STRIDE, _FLOOR_OFF, _EPOCH_OFF
    _STRIDE = stride
    _REPR_OFF = 3 * stride
    _COUNTER_OFF = 4 * stride
    _ROLLBACK_STRIDE = max(_ROLLBACK_ENTRY, stride)
    _FLOOR_OFF = 5 * stride + 64 * max(16, stride)   # the floor region: past the attempt region
    entries = min(64, (4096 - _FLOOR_OFF) // (2 * _ROLLBACK_STRIDE))  # two regions must fit
    _EPOCH_OFF = _FLOOR_OFF + entries * _ROLLBACK_STRIDE  # the epoch floor's region, after it


def _pad(record):
    """``record`` padded with 0xFF to the stride (a no-op at the default)."""
    return record + b"\xff" * (_STRIDE - len(record) % _STRIDE if len(record) % _STRIDE else 0)


def _marker(label):
    return hashlib.sha256(b"openmv-ota.status." + label).digest()[:MARKER_SIZE]


PENDING = _marker(b"pending")
REPR_FULL = _marker(b"repr.full")
REPR_DELTA = _marker(b"repr.ocdl")

# Stream/flash unit. A slot size is always a multiple of this (it is block-aligned
# and the block is >= 4096), so every flash write is a full, aligned chunk.
_CHUNK = 4096
# Preallocated, immutable compare buffers (memoryview-sliced, never copied). The streamed delta
# apply runs millions of "is this chunk all-zero / all-0xFF?" tests; comparing against a fresh
# bytes(n) each time was a big slice of the delta's heap churn -> GC pressure -> (under a watchdog)
# an unfeedable collection pause. The whole write path reuses fixed buffers so no per-chunk
# allocation happens and automatic GC never fires mid-install.
#
# SMALL BY DEFAULT. These live as long as the module does, and the module is frozen, so they are
# paid at `import openmv_installer`. On the OpenMV Cam M4 (STM32F427, a 43 KB heap) a _CHUNK-sized
# pair was 8 KiB of the 12 KB that import cost, and what it left was too broken up to hand
# DeflateIO its 4 KiB inflate window after the erase: 9 KB free, largest run 2.6 KB (heap map,
# bench). In single-image mode a MemoryError there is terminal -- the only image is already gone.
# Measured: `attempt 1/3 failed (MemoryError allocating 4096 bytes)` three times, then a reboot
# into a blank /rom. So a chunk is compared _CMP bytes at a time (_is_all): 16 C-level compares
# per 4 KiB chunk, tens of microseconds against a multi-millisecond program. run() widens the
# window to a whole chunk on a board with heap to spare (_set_compare), which keeps the
# one-compare, no-slice path an armed watchdog needs on a 12 MiB slot.
_CMP = 256
_ZERO_MV = memoryview(bytes(_CMP))
_FF_MV = memoryview(b"\xff" * _CMP)
_COMPARE_HEAP_MIN = 64 * 1024   # free heap below which the window stays small: the wide pair
#                                 costs 2 * _CHUNK, so ask for eight times that to spare

# THE LAST BYTES OF AN XIP-MAPPED PARTITION MUST NEVER BE BULK-READ.
#
# On the STM32H7 QUADSPI, a memory-mapped BURST that reaches the final address of the mapped
# device leaves the peripheral wedged: every later memory-mapped read then hangs the AHB
# forever. There is no fault, no exception, no log and no reset -- the board simply stops, in
# the middle of an install, with the target slot half-written. Measured on the H7 Plus, whose
# romfs partition ends exactly at the end of its 32 MiB QSPI (0x91800000 + 8 MiB = 0x92000000):
# ONE 4 KiB compare of the final block is enough to wedge it, and the next read of ANY address
# never returns. Scalar byte reads of the same addresses are fine -- it is the burst that does
# it -- which is why boot.py, which only parses a trailer header, is unaffected.
#
# Measured guard: stopping 16 bytes short of the end still wedges; stopping 512 bytes short
# does not. 512 is what we keep away from, which is deep inside the trailer block's 0xFF
# padding (a trailer parses from offset 0, so nothing readable lives there).
#
# v1 never hit this: its update target was the FRONT slot, so no loop walked to the end of the
# partition. Under v2 slot B IS the end of the partition, so the erase-verify walks straight
# into it -- and `full` survived only by luck, because its next flash touch after the verify is
# a driver-mediated write, which resets the peripheral before anything reads XIP again. `delta`
# reads its patch base straight off XIP and dies there instead.
_XIP_TAIL_GUARD = 512

# Bytes of image written between PROACTIVE, relax()-fed garbage collections during the write.
# Preallocation removed the megabyte-scale delta churn, but small residual churn (memoryview
# slices, the compressed-download reader) still trips an automatic GC every few MB -- and on the
# N6's multi-MB heap ANY collection is ~65-100 ms (the pause is heap-size-bound, not garbage-bound),
# which under a watchdog can outrun the window. So when a watchdog is armed we collect PROACTIVELY
# on this cadence, keeping free heap high enough that automatic GC never fires mid-write; each
# proactive collect runs under relax() (ISR-fed), so its pause can't bite. GC is never disabled.
_GC_EVERY = 512 * _CHUNK      # ~2 MB: well under the ~5 MB automatic-GC interval measured on HW

# Socket timeout (s) for the download: bounds the TLS handshake and every recv so a
# stalled connection fails the install cleanly (-> reboot, other slot) instead of hanging.
_SOCK_TIMEOUT = 30
# Poll slice (ms) for the non-blocking download recv: the reader waits for data in slices this long,
# feeding the watchdog each slice, so it must stay WELL under the watchdog window (~100 ms) -> a few
# feeds per window. Only matters when a watchdog is armed; a fast recv returns the moment data arrives.
_RECV_POLL_MS = 20
# The image's first bytes, held back until the rest is on flash and hashed (_install_stream).
# More than the ROMFS magic, and a whole flash word where words are programmed once: the
# STM32H7's internal flash keeps an ECC per 32 bytes, so the head is never part of an
# earlier program -- the first chunk is written from this offset on.
_HEAD = 32
# The slowest install a download is waited on: 1 KB/s. From the moment its download opens an
# install may take this long, plus a millisecond per byte OF THE IMAGE IT HAS WRITTEN (the write
# loop adds them); past that the download is dropped like a dead link. By the clock, and for the
# image alone: counted in waits and for every byte received, a server kept it open with what is
# not image -- chunk framing, headers, a reconnect per byte, a stream that inflates to nothing --
# for as long as it liked. And for the image as written, not as sent: a delta is a few KB that
# become megabytes of flash writes, and those take the camera's time, not the link's.
_SLOW_MS = 60000
# [the tick the count began, the ms allowed since]. Shared by every connection of one install
# (a reconnect does not start a fresh minute), and never more than two minutes ahead of the
# clock, so a fast start does not buy an hour of dripping afterwards.
# The third is what is left of the time connecting may take without being charged (see
# _slack_connect).
_SLACK = [0, _SLOW_MS, 0]


def _slack_start(s=_SLACK, install=False):
    s[0] = ticks_ms()
    s[1] = _SLOW_MS
    if install:                 # once an install, not once a download of it
        s[2] = 5 * _SLOW_MS


def _slack_connect(ms, s=_SLACK):
    """A connect and its TLS handshake took ``ms``: not the download's time, up to five
    minutes of it an install. Past that it is, or a server that hands out a few bytes a
    connection and takes its time over each handshake holds the install for as long as it
    likes."""
    if ms > s[2]:
        ms = s[2]
    s[2] -= ms
    s[1] += ms


def _slack_add(n, s=_SLACK):
    s[1] += n
    cap = ticks_diff(ticks_ms(), s[0]) + 2 * _SLOW_MS
    if s[1] > cap:
        s[1] = cap
# "Operation would block" errnos a non-blocking recv may raise (EAGAIN/EWOULDBLOCK) even right after
# poll reports readable -- a TLS socket can be TCP-readable with no whole record decrypted yet. Both
# the positive (11) and MicroPython's negated (-11) form; treated as "no data yet", keep polling.
_EAGAIN = (11, -11)
_ETIMEDOUT = 110       # errno for a dead-link recv timeout. A NUMERIC errno is what marks a pre-erase
#                        failure as TRANSPORT (transient -> retry) vs an update REJECTION (raised with
#                        a descriptive string) -- see _is_transport_error + the run() manifest-fetch except.


class _TransportError(OSError):
    """A failure while ESTABLISHING or READING the connection -- as opposed to a verdict on the
    update itself. Raised (wrapping the cause) around the pre-erase manifest fetch, so run() can
    tell the two apart WITHOUT type/errno sniffing: WHERE it failed is the honest discriminator,
    not what the failing layer happened to raise. Both a socket error and a TLS error surface as
    ``OSError`` with a numeric code, and both a corrupt manifest and a cert-validity failure
    surface as ``ValueError`` -- so no amount of inspecting the exception can separate them."""



class _FlashError(_TransportError):
    """The camera's own flash would not erase, or did not read back what was written to it: a
    fault of the flash, not a verdict on the image, and nothing whoever answers the check-in
    sends can cause one. So it is retried as a dropped link is (_stops), and a delta it hit is
    kept. On the OpenMV Cam M7 the first erase of the slot reads back unerased at offset 0 now
    and then, and the attempt after it installs: with only the link's failures retried, that
    one hiccup reset a single-slot camera into an erased slot."""

def _is_transport_error(e):
    """True if ``e`` came from the connection phase (DNS, TCP, the TLS handshake including cert
    validation, or reading the body) rather than from vetting the fetched manifest. run() uses this
    to DEFER+retry instead of logging install.reject, so neither a flaky link nor a not-yet-synced
    clock reads as "this release was refused" -- while a bad signature/key, failed anti-rollback
    vetting, or a corrupt manifest still does."""
    return isinstance(e, _TransportError)


# --- pure: URL + HTTP (host-testable) ---------------------------------------

def _resolve_url(manifest_url, rep_url):
    """Resolve a manifest representation reference. An ``https://`` URL is used as-is (an
    off-host CDN); otherwise it's relative to the manifest's own location (the common case --
    artifacts published beside the manifest), so a signed manifest stays valid wherever it
    lives: an ``https://`` base resolves to a sibling URL, an on-disk base (an SD card) to
    a sibling file path."""
    if rep_url.startswith("https://"):
        return rep_url
    if rep_url.startswith("./"):
        rep_url = rep_url[2:]
    if "/" not in manifest_url:
        return rep_url                                # bare relative base: siblings live in cwd
    return manifest_url.rsplit("/", 1)[0] + "/" + rep_url


def _is_path(target):
    """True when ``target`` names a file on a mounted filesystem (``/sd/...``,
    ``/flash/...``) rather than a URL. Anything carrying a scheme is not a path, so
    ``http://`` still reaches ``_parse_url`` and keeps its explicit plaintext refusal."""
    return "://" not in target


def _parse_url(url):
    """Split an ``https://host[:port]/path`` URL into ``(host, port, path)``. Raises
    ValueError for anything but https -- the installer never speaks plaintext HTTP."""
    if not url.startswith("https://"):
        raise ValueError("install URL must be https:// (got %r)" % url)
    rest = url[8:]
    slash = rest.find("/")
    if slash < 0:
        hostport, path = rest, "/"
    else:
        hostport, path = rest[:slash], rest[slash:]
    if ":" in hostport:
        host, _, port_s = hostport.partition(":")
        try:
            port = int(port_s)
        except ValueError:
            raise ValueError("bad port in URL: %r" % url)
    else:
        host, port = hostport, 443
    if not host:
        raise ValueError("no host in URL: %r" % url)
    return host, port, path


def _request_bytes(host, port, path, start=0):
    """The HTTP/1.1 GET request line + headers. ``Connection: close`` so the server
    ends the body by closing -- and the gzip stream is self-terminating regardless.

    ``start`` > 0 adds ``Range: bytes=START-`` to RESUME an interrupted download at the
    compressed byte offset already consumed (see _ResumingBody)."""
    hosthdr = host if port == 443 else "%s:%d" % (host, port)
    rng = "Range: bytes=%d-\r\n" % start if start else ""
    return ("GET %s HTTP/1.1\r\nHost: %s\r\n"
            "User-Agent: openmv-ota\r\nAccept: */*\r\n%sConnection: close\r\n\r\n"
            % (path, hosthdr, rng)).encode()


def _parse_status(line):
    """The numeric status from a ``b'HTTP/1.1 200 OK'`` line; ValueError if malformed."""
    parts = line.split(None, 2)
    if len(parts) < 2 or not parts[0].startswith(b"HTTP/"):
        raise ValueError("bad status line: %r" % line)
    try:
        return int(parts[1])
    except ValueError:
        raise ValueError("bad status code: %r" % line)


def _is_redirect(code):
    return code in (301, 302, 303, 307, 308)


# The most header (or chunked-trailer) lines a response may carry -- the same ceiling the
# check-in reader applies (openmv_ota._RESP_HEADERS_MAX). Headers are KEPT in a dict here, so an
# uncapped run of distinct names is heap sized by the server; a sane one sends a handful.
_HEADERS_MAX = 64
# The headers anything here reads -- the body's framing (_make_body), a redirect, a resume,
# recovery's clock -- and the only ones kept. A line is up to the reader's whole buffer, so 64
# kept were up to 256 KiB of heap the server chose; these are five.
_KEEP_HEADERS = (b"transfer-encoding", b"content-length", b"location", b"content-range",
                 b"date")


def _digits(s, hex_ok):
    """True if ``s`` (bytes) is non-empty and only ASCII digits (plus a-f/A-F when ``hex_ok``).

    ``int()`` alone is far too forgiving for a length off the wire: it takes a sign, ``0x``,
    underscores and surrounding whitespace, so ``-5`` framed a chunk of minus five bytes."""
    if not s:
        return False
    for c in s:                                       # bytes iterate as ints on both VMs
        if not (48 <= c <= 57 or (hex_ok and (97 <= c <= 102 or 65 <= c <= 70))):
            return False
    return True


def _chunk_size(line):
    """The size from a chunked-encoding size line (hex, optional ``;ext``)."""
    semi = line.find(b";")
    if semi >= 0:
        line = line[:semi]
    line = line.strip()
    if not line:
        raise ValueError("empty chunk size")
    if not _digits(line, True):
        raise ValueError("bad chunk size: %r" % line)
    return int(line, 16)


class _Reader:
    """A small buffered reader over a ``readinto(mv) -> n`` callable (``0`` == EOF, ``None`` ==
    nothing yet): line reads for the status/headers/chunk-sizes, plus bounded raw reads for the
    body. Holds any bytes read past the headers so the body stream sees them.

    ONE BUFFER, ALLOCATED ONCE. Every recv lands in ``_mem`` via ``readinto``; nothing on the read
    path builds a new ``bytes``. The old reader called ``recv(_CHUNK)``, which allocates a fresh
    4097-byte object per read and then concatenated it onto the pending bytes (another copy) --
    thousands of 4 KiB allocations per image, on a heap the app is already using. On a Nicla with
    the camera, two live-relay TLS sessions and the datalake batchers resident, that churn is what
    failed: ``manifest fetch failed: MemoryError allocating 4097 bytes``. Only ``readline`` and
    ``read_exact`` (headers, chunk sizes, a CRLF -- a few hundred bytes per response) still return
    small ``bytes``; the body is copied straight into the caller's buffer (:meth:`readinto_some`).

    ``size`` bounds the longest line too: a header line that does not fit is refused."""

    def __init__(self, readinto, feed=_noop, size=_CHUNK, slack=None):
        self._readinto = readinto
        self._feed = feed          # progress-fed download: fed while WAITING for the next recv
        self._mem = bytearray(size)
        self._mv = memoryview(self._mem)
        self._lo = 0               # the unread bytes are _mem[_lo:_hi]
        self._hi = 0
        self._slack = [ticks_ms(), _SLOW_MS] if slack is None else slack   # see _SLACK

    def _fill(self):
        # MAIN-THREAD progress-fed recv. The socket is NON-BLOCKING (set by _open), so readinto
        # returns at once: data, or None/EAGAIN when nothing has arrived yet -- on which we feed() and
        # sleep one short slice before retrying. This keeps a fixed feed cadence with NO reliance on
        # select.poll() or a timer ISR, which is the crux for the AE3: its SSL-socket poll() blocks
        # THROUGH its own timeout (starving a poll-gated feed), and relax()'s timer ISR is not serviced
        # inside an mbedtls read -- only a feed driven from the main thread between recvs is reliable
        # there. Reading WHATEVER IS AVAILABLE (less than the buffer is fine; the caller re-fills) also
        # avoids a *blocking* read that waits for a whole chunk -- which mid-stream spans several TLS
        # records on a paced Wi-Fi link and starves the watchdog between reads (that bit the WWDG on
        # the N6 image download). A dead link produces nothing until _SOCK_TIMEOUT -> clean install
        # error -> reboot. Feed is a no-op unless a watchdog is armed.
        if self._lo == self._hi:                     # drained: reuse the whole buffer
            self._lo = self._hi = 0
        elif self._hi == len(self._mem):             # data straddles the end: move it to the front
            if self._lo == 0:
                raise ValueError("HTTP line too long")   # a full buffer with no line end in it
            keep = bytes(self._mv[self._lo:self._hi])   # rare (a line split across the end) + small
            self._mem[:len(keep)] = keep
            self._lo, self._hi = 0, len(keep)
        waited = 0
        while True:
            self._feed()
            try:
                n = self._readinto(self._mv[self._hi:])  # non-blocking: count / None / 0 (EOF)
            except OSError as e:                      # would-block -> treat as "no data yet"
                if not (e.args and e.args[0] in _EAGAIN):
                    raise                             # a real error (ECONNRESET, ...) -> install fails
                n = None
            s = self._slack
            if waited >= _SOCK_TIMEOUT * 1000 or ticks_diff(ticks_ms(), s[0]) > s[1]:
                raise OSError(_ETIMEDOUT, "recv timed out")  # dead, or under 1 KB/s: NUMERIC errno -> transport (retry)
            if n:
                self._hi += n
                return True
            if n is not None:                        # n == 0 -> EOF
                return False
            sleep_ms(_RECV_POLL_MS)                  # n is None -> no data yet; feed + wait a slice
            waited += _RECV_POLL_MS

    def _newline(self):
        """Index of the first ``\\n`` in the unread bytes, or -1. A byte loop rather than
        ``find``: MicroPython's bytearray has no ``find``, and copying the buffer into a ``bytes``
        to search it is the very allocation this class exists to avoid. Headers only."""
        mem = self._mem
        for i in range(self._lo, self._hi):
            if mem[i] == 10:
                return i
        return -1

    def readline(self, limit=8192):
        while True:
            nl = self._newline()
            if nl >= 0:
                break
            if self._hi - self._lo >= limit:
                raise ValueError("HTTP line too long")
            if not self._fill():
                line = bytes(self._mv[self._lo:self._hi])    # EOF: whatever is left, maybe b""
                self._lo = self._hi
                return line
        line = bytes(self._mv[self._lo:nl + 1])
        self._lo = nl + 1
        return line

    def read_exact(self, n):
        """Exactly ``n`` bytes as ``bytes`` -- for the small framing reads (a chunk's CRLF)."""
        while self._hi - self._lo < n:
            if not self._fill():
                raise ValueError("unexpected EOF")
        out = bytes(self._mv[self._lo:self._lo + n])
        self._lo += n
        return out

    def readinto_some(self, dst, n):
        """Copy up to ``n`` bytes (at most one buffer's worth) into ``dst``; ``0`` at EOF.
        The body path: straight from the receive buffer into the caller's, no ``bytes``."""
        if self._lo == self._hi and not self._fill():
            return 0
        k = self._hi - self._lo
        if n < k:
            k = n
        dst[:k] = self._mv[self._lo:self._lo + k]
        self._lo += k
        return k

    def read_some(self, n):
        """Up to ``n`` bytes (one buffer's worth) as ``bytes``; ``b''`` at EOF. Small reads only --
        the body uses :meth:`readinto_some`."""
        buf = bytearray(n if n < len(self._mem) else len(self._mem))
        k = self.readinto_some(memoryview(buf), len(buf))
        return bytes(buf[:k])


def _read_response(reader):
    """Read the status line + headers from ``reader``; return ``(code, headers)`` with
    header names lowercased, keeping only those in ``_KEEP_HEADERS``. Leaves ``reader``
    positioned at the body."""
    code = _parse_status(reader.readline())
    log.debug("install: status line")
    headers = {}
    left = _HEADERS_MAX
    while True:
        line = reader.readline()
        if line in (b"\r\n", b"\n", b""):
            break
        left -= 1
        if left < 0:
            raise ValueError("response sent over %d headers" % _HEADERS_MAX)
        i = line.find(b":")
        if i >= 0:
            name = line[:i].strip().lower()
            if name in _KEEP_HEADERS:
                headers[name] = line[i + 1:].strip()
    return code, headers


class _Body(io.IOBase):
    """The response body as a readable stream, de-framing ``Transfer-Encoding:
    chunked`` or honouring ``Content-Length`` (or reading to EOF when neither is
    given -- a ``Connection: close`` body). Subclasses ``io.IOBase`` so MicroPython's
    ``deflate.DeflateIO`` can consume it; ``readinto`` is the only stream method
    needed for a read-only download."""

    def __init__(self, reader, length, chunked):
        self._r = reader
        self._left = length       # Content-Length remaining, or None for read-to-EOF
        self._chunked = chunked
        self._chunk_left = 0
        self._eof = False

    def readinto(self, buf):
        mv = memoryview(buf)
        n = len(mv)
        if self._eof or not n:
            return 0
        if self._chunked:
            if self._chunk_left == 0:
                size = _chunk_size(self._r.readline())
                if size == 0:                       # last chunk: skip trailers (capped)
                    left = _HEADERS_MAX
                    while self._r.readline() not in (b"\r\n", b"\n", b""):
                        left -= 1
                        if left < 0:
                            raise ValueError("chunked body sent over %d trailers"
                                             % _HEADERS_MAX)
                    self._eof = True
                    return 0
                self._chunk_left = size
            k = self._r.readinto_some(mv, n if n < self._chunk_left else self._chunk_left)
            if not k:
                raise ValueError("unexpected EOF in chunk")
            self._chunk_left -= k
            if self._chunk_left == 0:
                self._r.read_exact(2)               # the CRLF after the chunk data
            return k
        if self._left is None:                      # read to EOF
            k = self._r.readinto_some(mv, n)
            if not k:
                self._eof = True
            return k
        if self._left <= 0:
            self._eof = True
            return 0
        k = self._r.readinto_some(mv, n if n < self._left else self._left)
        if not k:
            raise ValueError("unexpected EOF in body")
        self._left -= k
        return k


def _make_body(reader, headers):
    """Build the body stream from the response headers (chunked / Content-Length /
    close-delimited)."""
    te = headers.get(b"transfer-encoding", b"")
    if b"chunked" in te.lower():
        return _Body(reader, None, True)
    cl = headers.get(b"content-length")
    if cl is not None:
        if not _digits(cl, False):
            raise ValueError("bad Content-Length: %r" % cl)
        length = int(cl)
        return _Body(reader, length, False)
    return _Body(reader, None, False)


def _read_all(body, limit):
    """Read a whole (small) response body into bytes, capped at ``limit`` -- for the
    manifest, which is fetched into RAM rather than streamed to flash. Raises if it
    exceeds ``limit`` (a runaway/oversized manifest)."""
    parts, total, k = [], 0, 0
    buf = bytearray(512)
    mv = memoryview(buf)
    while True:
        n = body.readinto(mv[k:])
        if not n:
            parts.append(bytes(mv[:k]))
            return b"".join(parts)
        total += n
        if total > limit:
            raise ValueError("manifest larger than %d bytes" % limit)
        k += n
        if k == 512:                                 # whole buffers only: a body sent a byte
            parts.append(bytes(buf))                 # a read was an object a byte
            k = 0


def _read_manifest_file(path):
    """Read a manifest file into RAM, capped at ``_MANIFEST_MAX`` exactly like the HTTPS
    fetch -- the cap is what keeps the read RAM-safe (never sized by the file)."""
    f = open(path, "rb")
    try:
        return _read_all(f, _MANIFEST_MAX)
    finally:
        f.close()


# --- pure: signed manifest (kept in sync with openmv_ota.ota.manifest) ------------
# The installer parses + selects from the manifest here (pre-erase, /rom intact); run()
# verifies the manifest's CERTIFICATE against cfg.ROOT_KEYS and then its signature with the
# frozen ecdsa_verify C module, exactly as boot.py verifies an image trailer -- the camera
# embeds only the roots, and every signing key reaches it as a root-signed certificate.

_MANIFEST_MAGIC = b"OMVM"
_MANIFEST_HEADER_VERSION = 2
_MANIFEST_SCHEMA = 1
_MANIFEST_HEADER_STRUCT = "<4sIIIIi"          # magic, hver, body_size, sig_size, cert_size, alg
_MANIFEST_HEADER_SIZE = struct.calcsize(_MANIFEST_HEADER_STRUCT)   # 24
# The certificate between header and body (mirror of openmv_ota.ota.certificate / boot.py):
# magic, version, kind, root_id, epoch, alg, pubkey(65) + pad(7, "7s": MicroPython's struct
# has no pad code), root signature(64). The root signs the first 96 bytes.
_MANIFEST_CERT_STRUCT = "<4sIIIIi65s7s64s"
_MANIFEST_CERT_SIZE = struct.calcsize(_MANIFEST_CERT_STRUCT)       # 160
_MANIFEST_CERT_SIGNED = 96
_MANIFEST_BODY_OFFSET = _MANIFEST_HEADER_SIZE + _MANIFEST_CERT_SIZE  # 184
_CERT_MAGIC = b"OMVC"
_CERT_VERSION = 1
_ES256 = -7
_MANIFEST_MAX = 8192
# The heap its body may take parsed (_json_cost): ten deltas, each wrapped under three board
# keys, fill the 8 KB and take under 24 KB. openmv_ota.ota.manifest refuses at pack what this
# refuses here.
_MANIFEST_COST = 24 * 1024
# COSE alg id -> raw R||S signature length (mirror of openmv_ota.ota.algorithms / boot.py).
_ALG_SIG_SIZE = {-7: 64, -35: 96, -36: 132}
# Image trailer header (mirror of openmv_ota.ota.trailer v4) -- only payload_version and
# body_sha256 are read here.
_TRAILER_MAGIC = b"OMVR"
# framing | versions | stub resources | identity (two u64 at 40/48; at 56 the u32 `built` and a
# reserved u32, read here as one u64 and unused) | body_sha256 at 64
_TRAILER_HEADER_STRUCT = "<4sIIIIIIBBBBIIQQQ32s"
_TRAILER_PAYLOAD_VERSION = 6                      # field index of payload_version
_TRAILER_COMP_SIZE = 80                           # one component entry: dest, offset, size, ...
_CRYPT_GRAIN = 4096                               # the slot cipher's reach is rounded up to it
_TRAILER_BODY_SHA = 16                            # field index of body_sha256 (the last field)


def _json_cost(b):
    """The heap ``json.loads`` may take, in bytes, to parse ``b``, never less than it takes
    (measured on MicroPython: test_installer). Each value is a slot in its container, each
    string and number an object and its bytes, each container an object, and the parser's
    buffer grows to the longest string or number. A cap on bytes and not on values: 455
    strings of 16 characters, 8 KB sent, are few values and take 24 KB parsed.
    A mirror of openmv_ota.ota.manifest's, which refuses at pack what this refuses."""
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


def _manifest_parse(data):
    """Structurally parse + CRC-check a manifest, returning a dict with the signed
    ``body``, the ``sig_alg``, the ``signature``, the exact ``region`` the signature
    covers, and ``cert`` -- the signing key's certificate as boot.py reads a trailer's:
    ``root_id``, ``epoch``, ``kind``, ``pubkey``, the ``region`` the root signed and the
    root's ``signature``. Raises ValueError on any malformation. No crypto here: the
    caller checks the certificate against the roots and the signature against the
    certified key."""
    if len(data) < _MANIFEST_HEADER_SIZE:
        raise ValueError("manifest too small")
    magic, hver, body_size, sig_size, cert_size, sig_alg = struct.unpack_from(
        _MANIFEST_HEADER_STRUCT, data, 0)
    if magic != _MANIFEST_MAGIC:
        raise ValueError("bad manifest magic")
    if hver != _MANIFEST_HEADER_VERSION:
        raise ValueError("bad manifest header_version")
    expect_sig = _ALG_SIG_SIZE.get(sig_alg)
    if expect_sig is None or sig_size != expect_sig:
        raise ValueError("bad manifest alg/sig_size")
    if cert_size != _MANIFEST_CERT_SIZE:
        raise ValueError("bad manifest cert_size")
    body_end = _MANIFEST_BODY_OFFSET + body_size + sig_size
    if body_end + 4 > len(data):
        raise ValueError("manifest truncated")
    crc = struct.unpack_from("<I", data, body_end)[0]
    # The checksum, the body and the region the signature covers are read where they lie: a
    # copy of each was 8 KB more heap apiece, before the body was parsed, on boards with 40 KB.
    mv = memoryview(data)
    if (binascii.crc32(mv[:body_end]) & 0xFFFFFFFF) != crc:
        raise ValueError("manifest crc mismatch")
    (cmagic, cversion, kind, root_id, epoch, calg, pubkey, _pad,
     cert_sig) = struct.unpack_from(_MANIFEST_CERT_STRUCT, data, _MANIFEST_HEADER_SIZE)
    # P-256 only, like the trailer's: the 65-byte key and 64-byte root signature are sized for it.
    if cmagic != _CERT_MAGIC or cversion != _CERT_VERSION or calg != _ES256 \
            or kind not in (0, 1) or pubkey[0] != 0x04:
        raise ValueError("bad manifest certificate")
    a = _MANIFEST_BODY_OFFSET
    z = a + body_size
    if data.count(b"[", a, z) + data.count(b"{", a, z) > 64 \
            or _json_cost(mv[a:z]) > _MANIFEST_COST:
        # Nobody has signed for these bytes yet (the caller checks that next), and the parser
        # builds an object for each bracket and each value of them. Refused here and not
        # parsed after the signatures: on the smallest boards the body parsed that late left
        # the heap with no room for the install's first buffer (the M7's file install).
        raise ValueError("manifest body nests too deep or takes too much heap")
    body = _loads(mv[a:z])
    if not isinstance(body, dict):
        # Vetting reads it with body.get(...): a list or a number would surface as an
        # AttributeError out of install() instead of the documented rejection.
        raise ValueError("manifest body is not an object")
    signature = bytes(mv[z:body_end])
    cert = {"root_id": root_id, "epoch": epoch, "kind": kind, "pubkey": bytes(pubkey),
            "region": bytes(data[_MANIFEST_HEADER_SIZE:
                                 _MANIFEST_HEADER_SIZE + _MANIFEST_CERT_SIGNED]),
            "signature": bytes(cert_sig)}
    return {"body": body, "sig_alg": sig_alg, "signature": signature, "region": mv[:z],
            "cert": cert}


def _loads(buf):
    """``json.loads`` of a memoryview. The device's parser reads any buffer where it lies;
    CPython's, under the host tests, takes bytes only."""
    try:
        return json.loads(buf)
    except TypeError:
        return json.loads(bytes(buf))


def _update_reject(body, product_id, platform_version, rollback_floor, account_id="",
                   stub_version=None, running=0):
    """Device-relative pre-flight check on a verified manifest body -- the mirror of
    boot.evaluate_slot's image checks (and openmv_ota.ota.manifest.update_reject_reason).
    ``stub_version`` is the boot stub that chose this boot (None without one): an image
    whose min_stub it does not meet is refused here, before any download, rather than by
    the stub after a download and a failed trial. Returns a reason string to reject, or
    None to proceed."""
    if body.get("schema") != _MANIFEST_SCHEMA:
        return "schema"
    if product_id and body.get("product_id", 0) != product_id:
        return "board"
    if account_id and body.get("account_id", "") != account_id:
        return "account"
    mpv = body.get("min_platform_version", 0)
    if mpv and mpv > platform_version:
        return "compat"
    need = body.get("min_stub", 0)
    if need and (stub_version is None or stub_version < need):
        return "stub"
    # The key this camera orders by -- see openmv_ota.ota.manifest.update_reject_reason.
    key = body.get("publish_seq", 0) if product_id == 0 else body.get("payload_version", 0)
    if key < rollback_floor:
        return "rollback"
    # ...and it has to be NEWER than the image this camera runs (``running``: that image's
    # key, 0 in recovery where nothing runs). The floor admits the running release itself,
    # and installing it again is an erase of the other slot for nothing: whoever answers the
    # check-in could replay the current manifest with junk for an image and cost the camera
    # its fallback, over and over.
    if running and key <= running:
        return "not-newer"
    return None


def _select_rep(body, delta_capable, base_payload_version, base_body_sha):
    """Pick the cheapest usable representation (mirror of
    openmv_ota.ota.manifest.select_representation). Returns the rep dict, or None.

    ``base_payload_version`` is the version of the image a delta would be reconstructed
    AGAINST -- under A/B that is the slot the device is running (which stays intact while the
    other slot is written), not a fixed golden. In SINGLE mode there is no surviving base at
    all, so the caller passes ``delta_capable=False``."""
    best = None
    for rep in body.get("representations", []):
        fmt = rep.get("format")
        if fmt == _DELTA_FORMAT:
            # Base identity is version AND bytes: a version's bytes are only unique while
            # nobody republishes it (--allow-republish exists), so the rep names its base's
            # trailer body_sha256 and the device compares against its RUNNING slot's -- a
            # wrong or absent base sha means this delta was built against bytes we are not
            # running, and applying it could only fail the post-write sha check.
            if (not delta_capable
                    or rep.get("base_payload_version") != base_payload_version
                    or not base_body_sha
                    or rep.get("base_body_sha256") != base_body_sha):
                continue
        elif fmt != "full":
            continue
        # An artifact under a cipher this installer does not have is one it cannot use: skip
        # it, as an unknown format is skipped, so a release can carry a copy under a newer
        # cipher beside the one every camera in the field can open.
        if rep.get("enc") and rep["enc"].get("alg") != "aes-256-cbc":
            continue
        if best is None or rep.get("size", 1 << 62) < best.get("size", 1 << 62):
            best = rep
    return best


# --- The slot cipher (mirror of openmv_ota.ota.slot_crypt; pinned by a test) --------------
_SLOT_CRYPT_LABEL = b"omv-slot-crypt-1"            # the stub's slot_label


def _slot_tweak(index, trailer_sha256):
    """The tweak slot ``index`` (0 = A, 1 = B) is ciphered under for an image whose trailer's
    signed region hashes to ``trailer_sha256`` (32 bytes, from the manifest)."""
    h = hashlib.sha256(_SLOT_CRYPT_LABEL + struct.pack("<I", index) + trailer_sha256)
    return h.digest()[:10]


def _trailer_crypt_size(trailer, body_end):
    """How far the cipher reaches from the start of a slot holding this trailer: the body and
    every component, to the cipher's 4 KiB grain, never past ``body_end`` (the status sector).
    0 if the trailer doesn't parse. (Mirror of ``slot_crypt.crypt_size``.)"""
    head = struct.calcsize(_TRAILER_HEADER_STRUCT)
    if len(trailer) < head:
        return 0
    fields = struct.unpack_from(_TRAILER_HEADER_STRUCT, trailer, 0)
    if fields[0] != _TRAILER_MAGIC:
        return 0
    used, count = fields[2], fields[3]                # body_size, comp_count
    if head + count * _TRAILER_COMP_SIZE > len(trailer):
        return 0
    for i in range(count):
        _dest, offset, size = struct.unpack_from("<III", trailer, head + i * _TRAILER_COMP_SIZE)
        if offset + size > used:
            used = offset + size
    used = (used + _CRYPT_GRAIN - 1) // _CRYPT_GRAIN * _CRYPT_GRAIN
    return used if used < body_end else body_end


def _trailer_version(trailer):
    """A slot trailer's ``payload_version``; 0 if it doesn't parse (blank or torn)."""
    if len(trailer) < struct.calcsize(_TRAILER_HEADER_STRUCT):
        return 0
    fields = struct.unpack_from(_TRAILER_HEADER_STRUCT, trailer, 0)
    if fields[0] != _TRAILER_MAGIC:
        return 0
    return fields[_TRAILER_PAYLOAD_VERSION]


def _trailer_body_sha(trailer):
    """A slot trailer's ``body_sha256`` as hex; "" if it doesn't parse (blank or torn).
    The delta base-identity check compares this against a delta rep's
    ``base_body_sha256`` -- ONE header field from a block already read, so naming the
    running slot's exact bytes costs nothing."""
    if len(trailer) < struct.calcsize(_TRAILER_HEADER_STRUCT):
        return ""
    fields = struct.unpack_from(_TRAILER_HEADER_STRUCT, trailer, 0)
    if fields[0] != _TRAILER_MAGIC:
        return ""
    return binascii.hexlify(fields[_TRAILER_BODY_SHA]).decode()


# --- pure: A/B slot arithmetic (mirror of boot.py; pinned by a test) ---------

_ROLLBACK_ENTRY = 16                              # u64 key || u64 ~key
_FLOOR_OFF = 80 + 64 * 16                         # floor entries: the status sector's tail
_EPOCH_OFF = _FLOOR_OFF + 64 * 16                 # certificate-epoch floor entries, after them
_ROLLBACK_STRIDE = 16                             # entry spacing; stride-sized on ECC flash
_MASK64 = 0xFFFFFFFFFFFFFFFF
_COUNTER_OFF = 64                                 # within the status sector
_COUNTER_LEN = 8
_MASK32 = 0xFFFFFFFF


def _slot_table(partition_size, front_size):
    """``[(name, offset, size), ...]`` for this device -- the mirror of ``boot.OtaBoot._slots``.

    The two modes differ here and nowhere else: SINGLE is one slot spanning the partition, A/B
    splits it at ``front_size``. Keeping the split in one function is what lets the install path
    below be written once for both."""
    if front_size <= 0 or front_size >= partition_size:
        return [("A", 0, partition_size)]
    return [("A", 0, front_size), ("B", front_size, front_size)]   # equal slots -- one image size


def _install_counter(status):
    """The install counter in a status sector, or ``None`` if blank/torn (mirror of
    ``boot.install_counter``)."""
    if len(status) < _COUNTER_OFF + _COUNTER_LEN:
        return None
    value, check = struct.unpack_from("<II", status, _COUNTER_OFF)
    return value if (value ^ _MASK32) == check else None


def _rollback_floor_of(sector):
    """The highest valid key in a rollback sector (mirror of ``boot._rollback_floor_of``)."""
    floor = 0
    i = 0
    n = len(sector)
    while i + _ROLLBACK_ENTRY <= n:
        key, check = struct.unpack_from("<QQ", sector, i)
        if (key ^ _MASK64) == check and key > floor:
            floor = key
        i += _ROLLBACK_STRIDE
    return floor


def _rollback_entry(key):
    """One floor entry (mirror of ``openmv_ota.ota.rollback.encode_entry``)."""
    return struct.pack("<QQ", key & _MASK64, (key & _MASK64) ^ _MASK64)


def _encode_counter(value):
    """The install-counter field (mirror of ``openmv_ota.ota.status.encode_counter``)."""
    value &= _MASK32
    return struct.pack("<II", value, value ^ _MASK32)


def _install_target(slots, running, counters):
    """Which slot the new image goes into, and the counter to stamp on it:
    ``(name, offset, size, counter)``.

    Two rules, in this order:

    1. **Never the running slot.** It holds the code that must survive if this install fails,
       and in A/B there is always another. This is a hard exclusion, not a preference -- it does
       not depend on the counters being readable, which matters because the counters are exactly
       what a torn write can take away. (In SINGLE mode there is no other slot, which is the
       mode's whole price: the erase destroys the running image.)
    2. **Otherwise the oldest.** Lowest install counter, an unreadable counter counting as older
       than any real one -- a slot we cannot order is not one to preserve. Ties go to the last
       listed, so the choice is defined rather than incidental.

    The new counter is ``max(existing) + 1`` rather than ``other + 1`` so the written slot
    outranks *everything* present, including a slot whose counter we could not read and did not
    choose. Blank counters count as 0, so the first install on a freshly provisioned board still
    lands above its factory slots."""
    highest = 0
    for _name, _off, _size in slots:
        c = counters.get(_name)
        if c is not None and c > highest:
            highest = c
    candidates = [s for s in slots if s[0] != running] or list(slots)
    best = None
    for name, off, size in candidates:
        c = counters.get(name)
        if best is None:
            best = (name, off, size, c)
            continue
        bc = best[3]
        if c is None or (bc is not None and c <= bc):   # None is oldest; ties -> last listed
            best = (name, off, size, c)
    return best[0], best[1], best[2], (highest + 1) & _MASK32


# --- pure: delta apply (kept in sync with openmv_ota.ota.delta) --------------
# A selected delta is reconstructed against the RUNNING slot: for each op, emit the
# `extra` literals, seek the base cursor, then emit the diff region = base + diff (mod 256).
# The diff stream is image-sized (mostly zeros), so the patch is *streamed* through the
# decompressor (never held whole in RAM). The add is vectorised with ulab on-device (with a
# pure fallback); the result is still sha256- + trailer-verified, so the patch isn't trusted.

_DELTA_FORMAT = "ocdl"                            # manifest representation["format"]
_DELTA_MAGIC = b"OCDL"
# The longest varint a patch may carry (mirror of openmv_ota.ota.delta._VARINT_MAX): 10 bytes is
# 70 bits, past any length or seek a slot can need. The patch is UNVERIFIED while it is being
# applied -- only the reconstructed image is checked, at the end -- so without this a run of
# 0xFF bytes is one endless varint growing a bigint 7 bits per byte: heap sized by the wire.
_DELTA_VARINT_MAX = 10

try:                                              # ulab numpy: on every OTA-capable board
    from ulab import numpy as _np
except ImportError:                               # host / a board without ulab -> pure add
    _np = None


def _add(old_b, diff_b):
    """``(old_b + diff_b) mod 256`` for the diff region. All-zero diff (the unchanged bulk)
    is a straight copy; otherwise ulab vectorises the add, with a pure-Python fallback."""
    if _is_all(diff_b, _ZERO_MV):                     # unchanged bulk -> straight copy
        return bytes(old_b)
    if _np is not None:
        return (_np.frombuffer(old_b, dtype=_np.uint8)        # pragma: no cover (device/ulab)  # hil-residual: ulab vectorised add (device-only, no ulab on host); correctness proven end-to-end by the delta scenario's sha256 gate (install.armed -> confirm.promoted); the pure-Python twin below is host-tested
                + _np.frombuffer(diff_b, dtype=_np.uint8)).tobytes()
    return bytes((old_b[i] + diff_b[i]) & 0xFF for i in range(len(diff_b)))


class _PatchReader:
    """Zero-alloc buffered reader over a streamed patch source -- a ``DeflateIO`` (``readinto``,
    preferred) or a plain ``read(n)`` stub. Fills ONE reused buffer and serves exact reads (into a
    caller memoryview) + varints by index, so the image-sized decompressed diff stream is consumed
    in a single forward pass with no per-read allocation (no GC churn to bite an armed watchdog)."""

    def __init__(self, src):
        self._src = src
        self._readinto = getattr(src, "readinto", None)   # DeflateIO has it; the read()-only stub doesn't
        self._buf = bytearray(_CHUNK)
        self._mv = memoryview(self._buf)
        self._len = 0                                     # valid bytes currently in _buf
        self._off = 0                                     # consumed offset within _buf

    def _more(self):
        """Refill the (fully consumed) buffer from src; False at EOF."""
        if self._readinto is not None:
            self._len = self._readinto(self._buf)
        else:
            d = self._src.read(_CHUNK)                     # stub path: read() -> copy in
            self._len = len(d)
            self._buf[:self._len] = d
        self._off = 0
        return self._len > 0

    def read_into(self, dst):
        """Fill ``dst`` (a memoryview) with exactly ``len(dst)`` patch bytes; raise on a short patch."""
        m = len(dst)
        got = 0
        while got < m:
            if self._off >= self._len and not self._more():
                raise OSError("delta truncated")
            take = self._len - self._off
            if take > m - got:
                take = m - got
            dst[got:got + take] = self._mv[self._off:self._off + take]
            self._off += take
            got += take

    def read_exact(self, k):
        """``k`` bytes as ``bytes`` -- only the 4-byte magic + tests; the hot path uses read_into."""
        out = bytearray(k)
        self.read_into(memoryview(out))
        return bytes(out)

    def read_uvarint(self):
        result = shift = 0
        while True:
            if self._off >= self._len and not self._more():
                raise OSError("delta truncated")
            if shift >= 7 * _DELTA_VARINT_MAX:
                raise OSError("delta varint too long")
            b = self._buf[self._off]
            self._off += 1
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                return result
            shift += 7

    def read_svarint(self):
        zz = self.read_uvarint()
        return (zz >> 1) if not (zz & 1) else -((zz + 1) >> 1)


def _delta_stream(reader, old_read, chunk):
    """Yield the reconstructed image in <=``chunk`` pieces from a streamed OCDL patch (``reader``)
    + the base image (``old_read(off, n)`` -> a view over the XIP'd running slot). Mirror of
    openmv_ota.ota.delta.apply_delta, streamed both ways so neither is held whole. Each piece is a
    memoryview into ONE reused buffer -- the consumer MUST copy it before pulling the next (that is
    what ``_GenReader`` does). Zero per-piece allocation: the diff add is done in place (ulab on
    device; a pure-Python twin off it). Raises OSError on a bad/short patch (-> reboot)."""
    if reader.read_exact(4) != _DELTA_MAGIC:
        raise OSError("bad delta magic")
    target_size = reader.read_uvarint()
    out = bytearray(chunk)                                # reused output buffer for every yielded piece
    mv = memoryview(out)
    acc = _np.frombuffer(out, dtype=_np.uint8) if _np is not None else None   # writable view over out
    old = produced = 0
    while produced < target_size:
        extra_len = reader.read_uvarint()
        diff_len = reader.read_uvarint()
        old += reader.read_svarint()
        # Nothing here is verified yet, so check every op before acting on it (the host
        # reference, openmv_ota.ota.delta.apply_delta, refuses the same three):
        # - an op that emits nothing costs a few patch bytes and yields nothing, so a stream of
        #   them spins with no feed and no output -- a gzip of zeros is ~1000:1, i.e. hours;
        # - an op that emits past target_size is a patch for some other image;
        # - a negative base cursor reads BEFORE the running slot. base_read only guards the
        #   top of the base region, and on device the read is a raw XIP alias -- so this is
        #   the one check between a crafted seek and an arbitrary memory-mapped address.
        if not (extra_len or diff_len):
            raise OSError("delta op makes no progress")
        if produced + extra_len + diff_len > target_size:
            raise OSError("delta overruns its target")
        if old < 0:
            raise OSError("delta seeks before the base")
        left = extra_len
        while left:                                      # literal run: patch bytes verbatim
            m = left if left < chunk else chunk
            reader.read_into(mv[:m])
            yield mv[:m]
            produced += m
            left -= m
        o = old
        left = diff_len
        while left:                                      # diff run: (base + patch) mod 256
            m = left if left < chunk else chunk
            reader.read_into(mv[:m])                      # out[:m] = the diff bytes
            old_v = old_read(o, m)                        # base view (XIP alias, no copy)
            if _is_all(mv[:m], _ZERO_MV):                 # unchanged bulk -> result is just base
                mv[:m] = old_v
            elif acc is not None:                         # ulab in-place: out += base (uint8 wraps)
                acc[:m] += _np.frombuffer(old_v, dtype=_np.uint8)  # pragma: no cover (device/ulab)  # hil-residual: ulab in-place vectorised add (device-only, no ulab on host); the pure branch below is host-tested and the delta scenario's sha256 gate proves the ulab path end-to-end (install.armed -> confirm.promoted)
            else:                                         # pure fallback (host + no-ulab boards)
                for i in range(m):
                    out[i] = (out[i] + old_v[i]) & 0xFF
            yield mv[:m]
            o += m
            left -= m
        old += diff_len
        produced += diff_len


class _GenReader:
    """Adapt a generator of memoryview pieces to a ``readinto(dst)`` source for _install_stream:
    copy each piece into the caller's buffer (overflow into one reused hold buffer) so the write
    loop stays zero-alloc. ``feed`` fires per generator piece -- one _CHUNK fill can pull MANY delta
    pieces (each a patch read + base read + add) while the write loop only feeds once per _CHUNK, so
    feeding here keeps an armed watchdog alive between those coarser feeds. No-op feed by default."""

    def __init__(self, gen, feed=_noop):
        self._gen = gen
        self._feed = feed
        self._hold = bytearray(_CHUNK)                    # a partial piece carried across readinto()s
        self._hmv = memoryview(self._hold)
        self._hlen = 0                                    # valid bytes in _hold
        self._hoff = 0                                    # consumed offset in _hold

    def readinto(self, dst):
        """Fill ``dst`` (a memoryview) with up to ``len(dst)`` reconstructed bytes; 0 at EOF."""
        need = len(dst)
        filled = 0
        while filled < need:
            if self._hoff < self._hlen:                  # drain the carried-over remainder first
                take = self._hlen - self._hoff
                if take > need - filled:
                    take = need - filled
                dst[filled:filled + take] = self._hmv[self._hoff:self._hoff + take]
                self._hoff += take
                filled += take
                continue
            try:
                piece = next(self._gen)                   # a memoryview into the delta's reused buffer
                self._feed()
            except StopIteration:
                break
            plen = len(piece)
            take = plen if plen <= need - filled else need - filled
            dst[filled:filled + take] = piece[:take]
            filled += take
            if take < plen:                               # stash the leftover before the buffer is reused
                rem = plen - take
                self._hmv[:rem] = piece[take:]
                self._hlen = rem
                self._hoff = 0
        return filled


# --- pure: the flash write (host-testable; all I/O injected) -----------------

def _clamp_to(off, n, end):
    """``n``, shortened so that ``[off, off + n)`` never reaches past ``end``; 0 if it starts
    past it. Used to keep every XIP alias clear of the guarded tail of a memory-mapped
    partition -- see :data:`_XIP_TAIL_GUARD` for why touching it bricks the install.

    Pure arithmetic, deliberately lifted out of the closure that uses it so it is host-tested
    rather than only witnessed on hardware: an off-by-one here either re-opens a silent brick
    or silently stops verifying the tail of every slot."""
    if off + n <= end:
        return n
    return end - off if off < end else 0


def _set_compare(size):
    """Resize the compare views to ``size`` bytes -- a whole chunk on a board with heap to spare,
    so every blank/zero test is ONE C-level compare with no slice and no allocation. That is the
    zero-alloc discipline an armed watchdog needs: the erase-verify walks a 12 MiB slot in _CHUNK
    steps, and the ~3000 slices that used to make provoked an automatic collect of 65-100 ms on
    the N6 -- its entire window; measured, the board died in that loop. ``run()`` only ever
    widens; the small default is what a single-image classic keeps (see _CMP)."""
    global _CMP, _ZERO_MV, _FF_MV
    if size != _CMP:
        _CMP = size
        _ZERO_MV = memoryview(bytes(size))
        _FF_MV = memoryview(b"\xff" * size)


def _is_all(chunk, ref):
    """True if every byte of ``chunk`` matches ``ref``, a ``_CMP``-byte view of one repeated
    byte. Compares ``_CMP`` bytes at a time so the constant can stay small; a chunk no longer
    than the window is a single compare, and exactly the window's length slices nothing."""
    n = len(chunk)
    if n <= _CMP:
        return chunk == (ref if n == _CMP else ref[:n])
    mv = memoryview(chunk)
    i = 0
    while n - i >= _CMP:
        if mv[i:i + _CMP] != ref:
            return False
        i += _CMP
    return i == n or mv[i:] == ref[:n - i]


def _is_blank(chunk):
    """True if ``chunk`` is all 0xFF -- already-erased flash we needn't rewrite."""
    return _is_all(chunk, _FF_MV)


class _Progress:
    """Per-chunk install progress -> the (frozen) logger, throttled to one line per new
    10% step. Defined *here* so ``exec`` compiles it into RAM: it is called from the write
    loop *after* the target slot is erased, so its bytecode must not live in that slot. A
    reporter (or any app callback) from the romfs ``openmv_ota``/app -- which is in the
    slot being erased -- would XIP its bytecode from erased flash and fault. For the same
    reason install progress is log-only: there is no safe app callback to invoke here."""

    def __init__(self, log):
        self._log = log
        self._step = -1

    def reset(self):
        self._step = -1                            # restart the 10% steps for a retried download

    def __call__(self, done, total):
        pct = done * 100 // total if total else 100
        step = pct // 10
        if step > self._step:
            self._step = step
            self._log.info("install: %d%% (%d/%d bytes)" % (pct, done, total))


def _fill(source, mv, want, feed):
    """Fill ``mv[:want]`` from ``source.readinto`` and return the count -- short only at EOF. A
    decompressor answers in whatever pieces it has, so one aligned chunk takes several reads, and
    each one is fed: a single fill can span the inflate window's allocation plus several recvs.
    Measured on the N6 with the install armed, one feed per chunk left the board dead between the
    last `verify i=` line and the first written block."""
    n = 0
    while n < want:
        feed()
        # Take the FULL buffer when we can: mv[n:want] builds a new memoryview on every read, and
        # this is the hottest loop in the install.
        k = source.readinto(mv if n == 0 and want == len(mv) else mv[n:want])
        if k == 0:
            break                                    # EOF: a short tail is caught by the size check
        n += k
    return n


def _prepare_slot(write, readback, slot_size, block, feed, floor=0, epoch=0):
    """Confirm the caller's erase took, then carry the anti-rollback floor and the
    certificate-epoch floor into the blank slot. run() calls this straight after the erase,
    BEFORE it opens the download: the erase may have destroyed the only copy of both (a
    single-image board), and opening a download is a DNS lookup, a TCP connect and a TLS
    handshake that someone on the path can simply refuse. Three refusals reset the camera,
    and recovery then read a floor of zero -- any old signed release, and any retired key,
    was good again."""
    off = 0
    while off < slot_size:                          # confirm the caller's erase took
        feed()                                       # FEED FIRST: the end-of-body feed leaves the
        #                                              first iteration (and everything between the
        #                                              arm and it) running on whatever is left of
        #                                              the window -- which on the N6 is 100 ms.
        n = _CHUNK if slot_size - off >= _CHUNK else slot_size - off
        if not _is_blank(readback(off, n)):
            raise _FlashError("erase verify failed at %d" % off)
        off += n
        feed()

    if floor:
        # CARRY THE ANTI-ROLLBACK FLOOR INTO THE NEW SLOT, FIRST -- before a single image byte,
        # not in the arm sequence at the end. boot.py takes the floor as the max across slots,
        # which only stays monotonic if every install copies the current floor forward. In
        # SINGLE mode the erase above just destroyed the only copy, so until this write lands
        # the floor exists NOWHERE on flash -- a power cut in that window would hand recovery a
        # floor of zero and re-admit any old signed release. Writing it here keeps that
        # window to the blank-verify pass plus one verified program.
        # (It cannot go before the blank verify: the verify would read it as a failed erase.)
        entry = _rollback_entry(floor)
        floor_at = slot_size - 2 * block + _FLOOR_OFF
        write(floor_at, _pad(entry))
        if readback(floor_at, len(entry)) != entry:
            raise _FlashError("carried floor verify failed")
        log.debug("install: floor carried")           # HIL path witness (every install, pre-download)
    if epoch:
        # The certificate-epoch floor, carried for the same reason into its own region.
        entry = _rollback_entry(epoch)
        epoch_at = slot_size - 2 * block + _EPOCH_OFF
        write(epoch_at, _pad(entry))
        if readback(epoch_at, len(entry)) != entry:
            raise _FlashError("carried epoch verify failed")
        log.debug("install: epoch carried")           # HIL path witness (installs on a certified fleet)


def _install_stream(source, write, readback, slot_size, block, feed,
                    progress=None, expect_sha=None, repr_marker=None, gc_collect=None,
                    work=None, counter=None, floor=0, primed=0, epoch=0, crypt=None,
                    crypt_size=0, prepared=False):
    """Stream the decompressed image into the ALREADY-ERASED TARGET slot 1:1
    (verifying every write by read-back, skipping already-erased 0xFF runs), then
    arm the trial.

    ``write``/``readback`` are SLOT-RELATIVE: the caller's closures add the target slot's
    partition offset, so this function is identical for slot A, slot B and SINGLE mode.
    ``counter`` is the install counter to stamp (what makes this slot the newest) and ``floor``
    the anti-rollback floor to carry forward into it -- see the arm sequence at the bottom.
    ``epoch`` is the certificate-epoch floor, carried the same way into its own region.

    The caller MUST erase the target slot BEFORE calling this AND, for a download, before
    opening the stream ``source`` draws from -- so the download socket is never left idle
    during the multi-second erase (a slow flash on a power-saving link drops an idle
    connection, and the write loop would then read a truncated body). A file image is the
    other way round: run() opens it and reads its first chunk into ``work`` BEFORE the erase,
    so every allocation precedes the commit point, and passes that count as ``primed`` for
    the loop to take as its first fill. This function
    starts by read-back verifying the slot is fully erased.

    ``source.readinto(mv)`` fills up to ``len(mv)`` decompressed image bytes into the caller's
    buffer and returns the count (0 at EOF) -- a ``DeflateIO`` for a full image, or a ``_GenReader``
    over the delta stream; either way the write loop reuses ONE ``_CHUNK`` buffer, so no per-chunk
    allocation happens and automatic GC never fires to bite an armed watchdog. ``write(off, data)``
    programs flash; ``readback(off, n)`` returns the ``n`` bytes at ``off``; ``feed()`` is called
    once per chunk so the watchdog stays alive through the loops *without* masking a hang (if the
    loop stops iterating, feeding stops); ``progress(done, slot_size)`` (if given) is called once
    per written chunk; ``expect_sha`` (if given, the manifest's hex sha256 of the reconstructed
    image) is checked over the streamed bytes and must match; ``repr_marker`` (if given) records
    which representation was applied (REPR_FULL / REPR_DELTA) for status() to report. Raises on any
    size/hash mismatch or read-back miscompare; this runs after the erase, so the caller turns any
    exception into a reboot, after which boot.py picks the newest slot that still verifies."""
    if not prepared:
        _prepare_slot(write, readback, slot_size, block, feed, floor, epoch)

    # ENTER THE WRITE LOOP ON A FULL WINDOW. The two allocations below -- the sha256 state and the
    # 4 KiB write buffer -- can each trigger an AUTOMATIC collect, and on the N6's multi-MB heap any
    # collect is 65-100 ms, i.e. at or past that port's 100 ms window. The only feed behind them is
    # the verify loop's last one, so the board can be bitten here before a single block is written.
    # Measured with the install armed: the device died between `install: readback` and the first
    # progress line, having logged no feed gap -- the gap that kills you is the one you never get to
    # report. Collect PROACTIVELY (gc_collect feeds on both sides) so the automatic one cannot fire,
    # then feed again immediately before allocating.
    # FEED BEFORE THE ALLOCATIONS BELOW. The verify loop feeds at its TOP, so once it exits there
    # is no feed behind the sha256 state and the (fallback) buffer -- and an allocation can trigger
    # an automatic collect, 65-100 ms on the N6, its whole window. Measured: with the loop finally
    # completing all 3072 chunks, the board died right here, between the last `verify i=` line and
    # the first written block.
    feed()
    digest = hashlib.sha256() if expect_sha is not None else None
    if work is None:                                  # pragma: no cover  (device: run() hoists it)
        work = bytearray(_CHUNK)   # hil-residual: fallback for direct callers; run() preallocates before arming
    feed()                                            # ...and again, with the allocations behind us
    # COLLECT BEFORE THE FIRST READ. The first source.readinto() is where deflate.DeflateIO
    # allocates its ~32 KiB window, lazily, on first use -- the single biggest allocation in the
    # armed region, and an automatic collect behind it is 65-100 ms on the N6, its whole window.
    # gc_collect() feeds on BOTH sides, so doing it deliberately here cannot bite, while letting it
    # happen by itself can. Measured: with the post-verify feeds in place the board still died
    # between the last `verify i=` line and the first written block, which is exactly this read.
    if gc_collect is not None:
        gc_collect()  # hil-residual: watchdog-armed proactive collect before the decompressor's first allocation
    mv = memoryview(work)
    # THE IMAGE'S FIRST BYTES ARE WRITTEN LAST, AFTER THE SHA256 BELOW. The firmware mounts
    # whatever ROMFS starts the partition before any of this project's code runs (mp_init), with
    # /rom on the import path, and its own frozen _boot.py then imports modules a file can stand
    # in for (`os`). Slot A -- and the one slot of a single-image board -- starts the partition,
    # and its bytes are programmed as they arrive, before the hash can refuse them: a stream
    # that was not the signed image, cut off by a reset, left a mountable filesystem whose
    # `os.py` ran on the next boot, ahead of every check. Without its first bytes (the ROMFS
    # magic) a slot is not a filesystem to anyone; they go in once the whole image is on flash,
    # read back and hashed.
    head = bytearray(_HEAD)
    off = 0
    since_gc = 0
    status_at = slot_size - 2 * block
    n = primed                                       # a primed first chunk is already in `work`
    while off < slot_size:
        feed()                                       # before the (recv + delta reconstruct) fill
        want = _CHUNK if slot_size - off >= _CHUNK else slot_size - off
        if n == 0:
            n = _fill(source, mv, want, feed)
        if n < want:
            # The source ended short of the slot: the size check below rejects it. Its last
            # bytes are NOT written first -- an odd count is not a whole flash write unit.
            off += n
            break
        chunk = mv[:n]
        # THE STATUS SECTOR IS THE CAMERA'S, NEVER THE IMAGE'S. A published image leaves it
        # blank; the floors above and the arm sequence below are the only writers. These bytes
        # are programmed before the sha256 below can refuse them, so a stream that carried a
        # CONFIRMED marker beside an old signed image, or a floor entry, would leave it on
        # flash for the next boot to believe. Refused here, before the write.
        lo = off if off > status_at else status_at
        hi = off + n if off + n < status_at + block else status_at + block
        if lo < hi and not _is_blank(mv[lo - off:hi - off]):
            log.warning("install: reject status bytes")
            raise OSError("image carries status-sector bytes")
        if digest is not None:
            digest.update(chunk)                     # the image as signed: before the cipher
        if crypt is not None and off < crypt_size:
            # The slot's first crypt_size bytes are stored ciphered (the stub reads them through
            # the chip's engine): ciphered in place, so the write, its read-back and the blank
            # test below all see what the flash will hold. The pad after them stays blank.
            k = n if off + n <= crypt_size else crypt_size - off
            crypt(off, mv[:k])
        w = 0
        if off == 0:  # hil-residual: every install's first chunk; no print of its own (the installer's budget on the M4), witnessed by `boot: mounted` after an install -- a slot whose head never landed is not one
            w = n if n < _HEAD else _HEAD  # hil-residual: as the line above
            head[:w] = chunk[:w]  # hil-residual: as above (after the cipher: what the flash will hold)
            chunk = mv[w:n]  # hil-residual: as above -- the head's flash word is not touched until the end
        if not _is_blank(chunk):                     # erased regions are already 0xFF
            feed()                                   # the feed at the top of this iteration was
            #                                          spent by the recv + delta reconstruct above,
            #                                          and a page program also runs with interrupts
            #                                          disabled -- so feed again right before it
            write(off + w, chunk)
            rb = readback(off + w, n - w)            # SHORT only at the very end of an XIP
            k = len(rb)                              # partition (see _XIP_TAIL_GUARD); every
            #                                          other port always returns the full n, so
            #                                          the slice below never runs on them and the
            #                                          common path stays allocation-free.
            if rb != (chunk if k == n - w else chunk[:k]):
                raise _FlashError("write verify failed at %d" % off)
        off += n
        _slack_add(n)                                # the image's bytes buy the download its time
        feed()
        since_gc += n
        n = 0                                        # the next chunk is read, not primed
        if gc_collect is not None and since_gc >= _GC_EVERY:
            gc_collect()                             # proactive relax()-fed collect -> auto-GC never fires
            since_gc = 0
        if progress is not None:
            progress(off, slot_size)
    if off == slot_size and source.readinto(mv[:1]):    # any bytes beyond the slot -> wrong image
        raise ValueError("image larger than the %d-byte slot" % slot_size)
    if off != slot_size:
        raise ValueError("image is %d bytes, expected a full %d-byte slot"
                         % (off, slot_size))
    # MicroPython's hashlib has no .hexdigest() (CPython-only) -- hexlify the raw
    # digest instead, so the check runs identically on-device and on the host.
    if digest is not None and binascii.hexlify(digest.digest()).decode() != expect_sha:
        log.warning("install: reject sha")           # the integrity trust boundary rejected the image
        raise OSError("image sha256 does not match the manifest")
    feed()
    write(0, head)                                   # the held-back first bytes: now it is an image
    if readback(0, _HEAD) != head:
        raise _FlashError("image head verify failed")

    # ARM, IN THIS ORDER: provenance, then the counter, then PENDING. (The carried floor was
    # already programmed into the status sector's tail right after the blank verify above, so
    # the floor is never absent from flash for longer than that pass.)
    # Every one of these is a 1->0 program into a region the image left blank, and a power cut
    # between any two of them has to leave a slot that is either not bootable or fully described.
    # PENDING is what makes the slot bootable at all, so it goes LAST -- a slot that dies before
    # it simply is not a candidate, and one that dies after it carries everything boot.py reads.
    status_off = slot_size - 2 * block               # the status sector
    if repr_marker is not None:                      # record which rep was applied (1->0 only)
        write(status_off + _REPR_OFF, _pad(repr_marker))
        if readback(status_off + _REPR_OFF, len(repr_marker)) != repr_marker:
            raise _FlashError("repr marker verify failed")
    if counter is not None:
        # The ORDER against the image bytes is what matters here: a half-written image can never
        # carry a valid counter, because the counter is written only once the whole slot has been
        # streamed, read-back verified and sha256-checked.
        field = _encode_counter(counter)
        write(status_off + _COUNTER_OFF, _pad(field))
        if readback(status_off + _COUNTER_OFF, len(field)) != field:
            raise _FlashError("install counter verify failed")
    write(status_off, _pad(PENDING))                  # arm the trial, LAST
    if readback(status_off, len(PENDING)) != PENDING:
        raise _FlashError("arm verify failed")


# --- device entry (wires real socket/ssl/deflate/vfs/machine) ---------------
# Excluded from host coverage like boot.py's _main; exercised under QEMU only for the
# exec-into-RAM + clean-failure path (qemu has no network and a read-only rom_ioctl).

_tls_warned = False


def _tls_anchors(ca_pem, cfg):
    """The camera's one TLS rule (``openmv_ota._tls_verify``), standalone: this file runs exec'd
    into RAM or frozen, so it takes the decision from the ``cfg`` it is handed rather than an
    import. Anchors -> returned, and verified. None -> ``None`` (unverified) only when the build
    stamped ``TLS_VERIFY = False`` (the M4/M7/H7), warning once; else refused, pre-erase."""
    global _tls_warned
    if not ca_pem and getattr(cfg, "TLS_VERIFY", True):
        raise OSError("no TLS trust anchors: no data/ca.pem and none frozen; pass ca=")
    if not ca_pem and not _tls_warned:
        _tls_warned = True                           # once per boot: recovery retries this
        log.warning("tls: server not verified (this camera has no trust anchors)")
    return ca_pem or None


def _connect(host, port, ca_pem, socket, ssl):  # pragma: no cover
    """A TLS socket to ``host:port`` verified against ``ca_pem`` (CERT_REQUIRED + SNI), or
    unverified when ``ca_pem`` is None -- which ``_tls_anchors`` allows only on a TLS_VERIFY
    False build. mbedtls copies the cert at load, and the handshake completes here -- both
    before any erase -- so ``ca_pem`` (read from the about-to-be-erased romfs) is safe."""
    ai = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)[0]
    sock = socket.socket(ai[0], ai[1], ai[2])
    try:
        sock.settimeout(_SOCK_TIMEOUT)               # so a stalled handshake/recv can't block forever
        # connect + TLS handshake are blocking, unsplittable mbedtls C ops that can exceed a short
        # watchdog window; relax() ISR-feeds across them (no-op unless the app armed a watchdog).
        with (openmv_wdt.relax() if openmv_wdt is not None else _NoWdt()):
            sock.connect(ai[-1])
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.verify_mode = ssl.CERT_REQUIRED if ca_pem else ssl.CERT_NONE
            if ca_pem:
                ctx.load_verify_locations(cadata=ca_pem)  # hil-residual: the verifying arm; every bench leg passes a CA and is witnessed by `install: TLS up` just below
            tls = ctx.wrap_socket(sock, server_hostname=host)
        log.debug("install: TLS up")
        return tls  # hil-residual: bare return of the wrapped TLS socket
    except Exception:  # hil-residual: connect-failure cleanup wrapper
        sock.close()  # hil-residual: bare cleanup close on a failed connect (error path)
        raise  # hil-residual: bare re-raise to the caller (pre-erase, /rom intact)


def _recv_blocks(network=None):
    """True on a transport whose ``recv`` BLOCKS even after ``setblocking(False)``: the WINC
    (the H7 Plus's ATWINC1500 shield, ``network.WINC``). It takes non-blocking as a 0 timeout,
    which the WINC API reads as "wait forever", so each recv waits for data and the progress
    feed between recvs never runs meanwhile -- usually a few ms, but a server slow to send its
    first byte bites the 100 ms WWDG between `install: request sent` and `install: status line`.
    Its waits DO service relax()'s timer (the check-in runs under relax() and never bites), so
    there each recv runs under relax(). ``network`` is injectable for tests.

    Keyed on ``WINC`` ALONE. The WINC boards also export ``network.WLAN`` -- the same type,
    aliased -- so "WINC and no WLAN" matched no board at all. No board has the WINC and a
    second Wi-Fi radio (the cyw43 boards have no ``WINC``), so ``WINC`` names the transport."""
    if network is None:
        try:
            import network
        except ImportError:
            return False
    return hasattr(network, "WINC")


def _relaxed(readinto, wdt):
    """``readinto`` with each call under ``wdt.relax()`` -- see :func:`_recv_blocks`. Bounded by
    the socket timeout, so a dead link still ends in a bite and a reboot, as everywhere else.
    The region is looked up ONCE, here: relax()'s first use of a budget allocates it, and an
    allocation inside the read loop can start a collect in the gap between a feed and a recv."""
    region = wdt.relax(_SOCK_TIMEOUT * 1000)

    def call(mv):
        with region:
            return readinto(mv)
    return call


def _open(url, ca_pem, socket, ssl, feed=_noop, max_redirects=5, start=0):  # pragma: no cover
    """Connect, GET, follow redirects, and return ``(sock, body)`` on a 2xx -- all
    before the erase, so a bad URL / DNS / TLS / non-2xx status raises to the app
    with /rom still intact. ``feed`` lets the body reader keep an armed watchdog fed
    between recvs (progress-fed, non-blocking) without a relax()."""
    for _ in range(max_redirects + 1):
        host, port, path = _parse_url(url)
        t0 = ticks_ms()
        sock = _connect(host, port, ca_pem, socket, ssl)
        # The connect and the handshake are not the download: a slow board behind a redirect
        # or two spent its first minute here.
        _slack_connect(ticks_diff(ticks_ms(), t0))
        # The handshake left the heap full of its own garbage; collect it NOW, fed, before the
        # allocations below (the GET, the reader's buffer, the header lines) make an automatic
        # collect land in the unfed gap between them (see _collect_fed).
        _collect_fed()
        log.debug("install: collected")
        try:
            # The small GET is one blocking send -- unsplittable, like the handshake: relax() it.
            with (openmv_wdt.relax() if openmv_wdt is not None else _NoWdt()):
                sock.write(_request_bytes(host, port, path, start))
            log.debug("install: request sent")
            # Go NON-BLOCKING for every read from here (headers AND body): the reader then feeds the
            # watchdog from the main thread between recvs (see _Reader._fill). This is what a slow FIRST
            # byte needs -- the server can be seconds slow to answer (a stored delta whose first fetch
            # misses the OS page cache), and on the AE3 neither poll() nor relax() feeds that wait
            # (its SSL poll() blocks through its timeout; relax()'s ISR isn't serviced inside an mbedtls
            # read). A main-thread non-blocking recv + sleep loop feeds it regardless. Bounded by
            # _SOCK_TIMEOUT (the reader's wait counter), so a dead server still fails cleanly.
            sock.setblocking(False)
            readinto = sock.readinto
            if openmv_wdt is not None and _recv_blocks():  # hil-residual: WINC-only (H7 Plus wifi)
                readinto = _relaxed(readinto, openmv_wdt)  # hil-residual: WINC-only (H7 Plus wifi)
            reader = _Reader(readinto, feed, slack=_SLACK)   # one preallocated buffer per connection
            code, headers = _read_response(reader)
        except Exception:
            sock.close()
            raise
        if _is_redirect(code):
            sock.close()
            loc = headers.get(b"location")
            if not loc:
                raise OSError("redirect (%d) with no Location" % code)
            url = loc.decode()
            continue
        if not (200 <= code < 300):
            sock.close()
            raise OSError("HTTP %d" % code)
        if start and code != 206:
            # We asked to RESUME but the server sent the whole entity from byte 0 (no Range
            # support, or a proxy that stripped it). We cannot use it: the decompressor is
            # mid-stream and its state cannot be rewound, so replaying from 0 would corrupt the
            # image. Fail cleanly -- the caller reboots and the next poll starts over.
            sock.close()
            raise OSError("resume unsupported: HTTP %d for a Range request" % code)
        if start and not headers.get(b"content-range", b"").startswith(
                ("bytes %d-" % start).encode()):
            # A 206 from somewhere else in the entity: spliced in, those bytes go to the
            # decompressor as the next ones and the image is only refused at its digest, after
            # the whole slot was written. Refused here, before a byte of it.
            sock.close()
            raise OSError("resume: Content-Range %r does not start at byte %d"
                          % (headers.get(b"content-range"), start))
        log.debug("install: fetched body")
        return sock, _make_body(reader, headers)
    raise OSError("too many redirects")


_RESUME_MAX_STALLS = 10   # consecutive re-opens that deliver ZERO new bytes -> genuinely stuck
_BODY_BUF = 256           # _ResumingBody's read buffer (see its readinto)


class _ResumingBody(io.IOBase):
    """A download body that survives the connection being dropped mid-transfer.

    Subclasses ``io.IOBase`` for the same reason ``_Body`` does: on MicroPython that is what makes
    a Python object usable as a C-LEVEL STREAM, which is what ``deflate.DeflateIO`` requires of its
    source. A plain class with a ``readinto`` method is NOT enough -- DeflateIO rejects it at the
    first read with ``OSError('stream operation not supported')``, which on the bench looked like a
    mid-install failure that rebooted into the other slot. Host tests cannot catch this (CPython happily
    reads any object with the right methods), so it is pinned by an explicit subclass assertion.

    A poor link cannot always finish a long download in one connection: the WINC1500 aborts
    EVERY transfer at ~50 s regardless of how many bytes have moved, so a 4 MiB image never
    completed and the installer burned its 3 attempts re-erasing and restarting from zero.

    Restarting is the wrong response, because nothing is actually lost: the gzip/delta decoder
    lives in RAM and keeps its state across a dead socket. Only the PIPE needs replacing. So we
    count the COMPRESSED bytes handed to the decoder and, on a drop, re-open the same URL with
    ``Range: bytes=<consumed>-`` and keep feeding the SAME decoder. The byte stream stays
    continuous; only the transport underneath is segmented. That needs no format change and costs
    O(1) RAM -- a counter -- so it stays inside the module's RAM budget.

    Re-opens are UNBOUNDED WHILE MAKING PROGRESS: a slow-but-working link should finish, and an
    attempt cap would abandon it for being slow rather than for being broken. "Stuck" is the
    honest failure, so only ``_RESUME_MAX_STALLS`` consecutive re-opens that deliver ZERO new
    bytes give up. This cannot run forever: the server's capability token expires (ttl 3600 s),
    after which a resume gets a 404 and fails cleanly.
    """

    def __init__(self, url, ca_pem, socket, ssl, feed, sock, body):
        self._url, self._ca = url, ca_pem
        self._socket, self._ssl, self._feed = socket, ssl, feed
        self._sock, self._body = sock, body
        self._pos = 0            # compressed bytes already received (into _buf or the caller's)
        self._stalls = 0
        self._buf = bytearray(_BODY_BUF)
        self._mv = memoryview(self._buf)
        self._lo = self._hi = 0  # the unread bytes are _buf[_lo:_hi]

    def readinto(self, buf):
        """BUFFERED, AND A ONE-BYTE READ ALLOCATES NOTHING. ``deflate.DeflateIO`` reads its
        source ONE BYTE per call, and every slice of a memoryview is a new object: through
        _Body and _Reader (or _Decrypt above them), measured on the unix port, that was
        51 KB of garbage per KB of image. Over a full image that is an automatic
        collect every couple of seconds, and a collect is one unfed pause -- past the
        100 ms watchdog window on the H7 Plus's 4 MB SDRAM heap, which bit every full
        install it ran armed, a few chunks into the write. A delta's patch is small enough
        to get through. So the byte read is an index store, and _Body is read 256 bytes at
        a time; _Decrypt does the same.

        EACH REFILL FEEDS THE WATCHDOG. One ``DeflateIO.readinto()`` is one C call that makes
        a Python read per compressed byte, and only this layer sees those reads go by. On
        the N6 one costs 25 us (measured, encrypted): a 4 KB chunk of incompressible image
        was a 102 ms unfed span, past its 100 ms window, so its armed full install was
        bitten in the first chunks. A feed per 256 bytes bounds the span by what was read."""
        lo = self._lo
        if lo == self._hi:
            if len(buf) >= _BODY_BUF:
                return self._recv(buf)                # a big read (_Decrypt's) skips the copy
            self._hi = self._recv(self._mv)
            self._lo = lo = 0
            if not self._hi:
                return 0
        if len(buf) == 1:
            buf[0] = self._buf[lo]
            self._lo = lo + 1
            return 1
        n = self._hi - lo
        if n > len(buf):
            n = len(buf)
        buf[:n] = self._mv[lo:lo + n]
        self._lo = lo + n
        return n

    def _recv(self, buf):
        while True:
            self._feed()
            try:
                n = self._body.readinto(buf)
            except Exception as e:                    # socket drop, or a short/truncated body
                self._reopen(e)                       # raises once genuinely stuck
                continue
            self._pos += n
            if n:
                self._stalls = 0                      # forward progress -> the budget resets
            return n

    def _reopen(self, err):
        """Replace the dead connection with a Range request at the current offset."""
        self._stalls += 1
        if self._stalls > _RESUME_MAX_STALLS or ticks_diff(ticks_ms(), _SLACK[0]) > _SLACK[1]:
            raise _TransportError("download failed: %r" % (err,))  # stuck (no new bytes across N re-opens), or out of time
        try:
            self._sock.close()
        except Exception:
            pass                                      # already dead; nothing else holds the fd
        self._feed()                                  # a re-connect is unsplittable -> feed across it
        log.info("install: resuming at %d (%r)" % (self._pos, err))   # HIL witness + field diagnostic
        self._sock, self._body = _open(self._url, self._ca, self._socket, self._ssl,
                                       self._feed, start=self._pos)

    def close(self):
        try:
            self._sock.close()
        except Exception:
            pass


# The ciphertext window. A multiple of the AES block, fixed, and small: this sits
# between the socket and DeflateIO's inflate window, on boards where that window is
# already most of the free heap. Two buffers of this size is the whole cost of
# decryption -- nothing here is sized by the image, the response, or a length field.
_HOLD_HEAP = 32 * 1024    # free heap under which the inflate window's place is held (open_chain)
_DEC_CHUNK = 256
_AES_BLOCK = 16
_AES_CBC = 2                 # cryptolib's MODE_CBC


class _Decrypt(io.IOBase):
    """The artifact arrives encrypted; this turns it back into the gzip stream.

    Sits between the download body and ``DeflateIO``, which means the resume machinery
    underneath is untouched: a dropped connection re-opens at a CIPHERTEXT offset and
    the chain here keeps its state, exactly as the decompressor above does. CBC chains
    block to block, so the only requirement is that the bytes arrive in order and whole
    -- which is what the resume guarantees.

    Subclasses ``io.IOBase`` for the same reason ``_Body`` does: on MicroPython that is
    what makes an object usable as a C-level stream, and DeflateIO refuses anything less.

    The plaintext length comes from the SIGNED manifest, so the artifact ends where the
    manifest says rather than where a padding byte we just decrypted claims. Reading
    stops at the block holding that byte."""

    def __init__(self, src, key, iv, size, aes, feed=_noop):
        self._src = src
        self._feed = feed                     # once per refill (see _ResumingBody.readinto)
        self._dec = aes(key, _AES_CBC, iv)
        self._ct_left = (size + _AES_BLOCK - 1) & ~(_AES_BLOCK - 1)   # whole blocks owed
        self._left = size                     # plaintext bytes still to hand upward
        self._cbuf = bytearray(_DEC_CHUNK)    # ciphertext window
        self._pbuf = bytearray(_DEC_CHUNK)    # its plaintext
        self._cmv = memoryview(self._cbuf)    # their views, made once (see _ResumingBody.readinto)
        self._pmv = memoryview(self._pbuf)
        self._have = 0
        self._off = 0
        self.hold = None                      # see open_chain: a placeholder, let go on the first read

    def readinto(self, buf):
        if self.hold is not None:
            # DeflateIO's first read allocates its state, THEN reads the gzip header (through
            # here), THEN allocates its window. Letting the placeholder go at this point is what
            # puts the window where the placeholder was and the state somewhere else.
            self.hold = None
            gc.collect()
        if self._have == 0:
            self._fill()
            if self._have == 0:
                return 0
        off = self._off
        if len(buf) == 1:                     # DeflateIO's read: see _ResumingBody.readinto
            buf[0] = self._pbuf[off]
            self._off = off + 1
            self._have -= 1
            return 1
        n = self._have
        if n > len(buf):
            n = len(buf)
        buf[:n] = self._pmv[off:off + n]
        self._off = off + n
        self._have -= n
        return n

    def _fill(self):
        if self._left <= 0:
            return
        want = _DEC_CHUNK if self._ct_left > _DEC_CHUNK else self._ct_left
        mv = self._cmv
        got = 0
        self._feed()
        while got < want:
            n = self._src.readinto(mv[got:want])
            if not n:
                # The manifest said how long this artifact is, and it is shorter. That is
                # a truncated download, not the end of anything.
                raise ValueError("encrypted image ended early")
            got += n
        self._dec.decrypt(mv[:want], self._pmv[:want])
        self._ct_left -= want
        self._off = 0
        self._have = want if want < self._left else self._left
        self._left -= self._have

    def close(self):
        self._src.close()


def _unwrap_key(enc, payload_keys, aes, content_key=None):
    """The content key for this artifact: for one encrypted for each camera (``sealed``), the
    one this camera's lockbox gave (``content_key``); otherwise out of the wrap made for a key
    we hold.

    Newest first: a camera that has been through a key rotation uses the key it was
    updated to, so the day the old wrap stops being published is a day nothing
    notices. A device that holds none of the offered keys says so as itself, rather
    than downloading an image it would decrypt into noise."""
    if enc.get("sealed") is not None:
        if content_key is None:
            raise ValueError("this update is encrypted for each camera, and came without this "
                             "camera's lockbox")
        return content_key
    wraps = enc.get("wraps") or {}
    for key_id in sorted(payload_keys, reverse=True):
        wrap = wraps.get(str(key_id))
        if wrap is None:
            continue
        wrap = binascii.unhexlify(wrap)
        if len(wrap) != _AES_BLOCK + 32:
            raise ValueError("payload key wrap is %d bytes" % len(wrap))
        return aes(payload_keys[key_id], _AES_CBC, wrap[:_AES_BLOCK]).decrypt(wrap[_AES_BLOCK:])
    raise ValueError("no payload key for this image (have %s)" % sorted(payload_keys))


def _decrypting(body, enc, payload_keys, aes, content_key=None, feed=_noop):
    """Wrap ``body`` so what comes out of it is the artifact. ``enc`` is the signed
    manifest's encryption block; ``payload_keys`` are the constants this firmware was
    built with; ``feed`` is called once per ciphertext refill."""
    if enc.get("alg") != "aes-256-cbc":
        raise ValueError("unsupported payload encryption %s" % enc.get("alg"))
    size = enc.get("size")
    if not isinstance(size, int) or size < 0:
        raise ValueError("bad encrypted payload size %s" % (size,))
    return _Decrypt(body, _unwrap_key(enc, payload_keys, aes, content_key),
                    binascii.unhexlify(enc["iv"]), size, aes, feed)


def _open_body(image_url, ca_pem, socket, ssl, feed):
    """The image byte stream ``DeflateIO`` will decompress: for an on-disk image a plain
    file object (already a C-level stream, and file reads don't drop -- no resume
    wrapper), else the HTTPS body wrapped so a dropped connection resumes at the
    compressed offset already consumed (see _ResumingBody)."""
    if _is_path(image_url):
        return open(image_url, "rb")
    try:  # pragma: no cover  # hil-residual: the open is the link's, so its failure is retried (_stops); witnessed by install.download on every bench install leg
        sock, raw_body = _open(image_url, ca_pem, socket, ssl, feed)  # pragma: no cover  # hil-residual: HTTPS body open, relocated verbatim from run(); witnessed by install.download on every bench install leg
    except Exception as e:  # pragma: no cover  # hil-residual: a connect or TLS failure right after the erase; no bench leg drops the link there
        raise _TransportError("download failed: %r" % (e,))  # pragma: no cover  # hil-residual: same arm
    return _ResumingBody(image_url, ca_pem, socket, ssl, feed, sock, raw_body)  # pragma: no cover  # hil-residual: the resume wrapper, relocated verbatim from run(); its resume path is exercised by the bench drop/resume scenario


def _lockbox_key(lockbox, enc, se=None):
    """The content key in the server's ``lockbox`` (hex) for an update encrypted for each camera,
    opened with this camera's exchange key; None for any other update. Pre-erase: a lockbox that
    is missing, or isn't this camera's, rejects the update with the slot untouched. ``se`` is
    injectable for tests (default: the frozen ``openmv_se.trust``)."""
    if not enc or enc.get("sealed") is None:
        return None
    if not lockbox:
        raise ValueError("this update is encrypted for each camera, and came without this "
                         "camera's lockbox")
    if se is None:
        from openmv_se import trust as se
    key = se.open_lockbox(binascii.unhexlify(lockbox))
    log.debug("install: lockbox opened")
    return key


def _fetch_manifest(manifest_url, ca_pem, cfg, verify, socket, ssl, feed=_noop,
                    floor=0, base_version=0, delta_capable=True,
                    base_body_sha="", epoch_floor=0):  # pragma: no cover
    """Pre-erase: fetch the signed manifest, verify its signature against the frozen
    trusted keys (exactly as boot.py verifies an image trailer), apply the device-relative
    checks (board / platform / anti-rollback), and pick a representation. Returns
    ``(image_url, fmt, expect_sha)``. Raises (to the app, /rom intact) on any failure --
    nothing is erased.

    ``floor`` (the anti-rollback floor) and ``base_version`` (what a delta may patch against)
    are passed in rather than read here, because under A/B they are no longer the same number:
    the floor is the highest version ANY slot has recorded, while the delta base is the version
    of the one slot that will still be there when the other is erased. v1 read a single value
    off the golden trailer and used it for both, which was only correct because BACK was
    permanent."""

    # CONNECTION PHASE -- open + read. Everything here (DNS, TCP, the TLS handshake and its cert
    # validation, each body read) is TRANSPORT: it says nothing about the release, so run() defers
    # and retries rather than reporting a rejection. Cert failures belong here too, and that matters:
    # a cold-booted board whose clock has not yet NTP-synced fails the handshake with "certificate
    # validity starts in the future" -- a state it RECOVERS from a poll later, never a bad update.
    # Wrapping by PHASE (not by exception type) is what makes that distinction reliable.
    try:  # hil-residual: transport wrapper; the happy arm is witnessed by `install: manifest accepted` (now emitted in _vet_manifest, one call downstream)
        sock, body = _open(manifest_url, ca_pem, socket, ssl, feed)  # hil-residual: witnessed by `install: manifest accepted` downstream (every bench install leg fetches over HTTPS)
        try:  # hil-residual: close guard around the bounded read (both arms dominated by the accepted/reject markers downstream)
            raw = _read_all(body, _MANIFEST_MAX)      # progress-fed reader (poll+feed)  # hil-residual: bounded manifest read; witnessed by `install: manifest accepted` downstream
        finally:
            sock.close()  # hil-residual: socket close on both arms; marker-less by nature (nothing observable), dominated by the accepted/reject markers downstream
    except Exception as e:  # hil-residual: connection-phase failure wrapper (needs a dropped link / bad cert to reach; the happy path fetches cleanly)
        raise _TransportError("manifest fetch failed: %r" % (e,))  # hil-residual: bare raise (cause kept in the message; run() logs it as deferred + retries)
    return _vet_manifest(manifest_url, raw, cfg, verify, floor, base_version,  # hil-residual: bare delegation into the host-tested vet (its markers witness the outcome)
                         delta_capable, base_body_sha, epoch_floor)  # hil-residual: continuation of the same delegation


def _fetch_manifest_file(manifest_path, cfg, verify, floor=0, base_version=0,
                         delta_capable=True, base_body_sha="", epoch_floor=0):
    """The on-disk twin of ``_fetch_manifest``: read the signed manifest from a mounted
    filesystem (an SD card holding the published artifacts) and hand it to the same
    verify + vetting. An unreadable path raises OSError straight to the app -- unlike a
    dropped link it is not transient, so it is a rejection, never a deferred retry."""
    return _vet_manifest(manifest_path, _read_manifest_file(manifest_path), cfg, verify,
                         floor, base_version, delta_capable, base_body_sha, epoch_floor)


def _vet_manifest(manifest_url, raw, cfg, verify, floor, base_version, delta_capable,
                  base_body_sha="", epoch_floor=0):
    """Verify + vet a signed manifest already in RAM and pick a representation -- the
    pure-CPU half of the manifest phase, shared by the HTTPS fetch and the on-disk
    path. Returns ``(image_url, fmt, expect_sha, wbits, alt, enc, crypt)``; raises OSError
    (to the app, nothing erased) on any rejection.

    Everything here -- CRC parse, the ECDSA signature verify, and the flash-vetting --
    is single unsplittable C/Python calls with no seam to feed through, and the P-256
    verify alone can outrun the ~100 ms watchdog window (this is the op that bit on the
    N6 watchdog HIL run). So if the app armed a watchdog, ONE relax() ISR-feeds across
    the whole bounded block (last resort, exactly like the TLS handshake and the exec
    compile). There is no I/O in here, so relax() cannot mask a stalled recv -- only
    the callers' leaf reads are progress-fed. No-op unless a watchdog is armed."""
    with (openmv_wdt.relax() if openmv_wdt is not None else _NoWdt()):
        m = _manifest_parse(raw)                          # structure + crc (raises on bad)
        # Two signatures, in boot.py's order: a root this firmware embeds over the manifest's
        # certificate, then the certified key over the signed region. A certificate older
        # than the epoch this camera has confirmed is a retired key. All three are one
        # outcome to the app and the fleet: the key is not one this camera trusts.
        c = m["cert"]
        root = cfg.ROOT_KEYS.get(c["root_id"])
        if root is None or not verify(_ES256, root, c["signature"], c["region"]):
            # (Either kind of key: the factory build's own image is published under the
            # factory key, as a fleet's first release and delta base.)
            log.warning("install: reject untrusted key")
            raise OSError("manifest signed by an untrusted key")
        # ...by the running image's epoch or the floor on flash, whichever is higher: in
        # recovery no image is mounted, and the floor is all there is.
        last_epoch = getattr(cfg, "last_epoch", 0)
        if c["epoch"] < (last_epoch if last_epoch > epoch_floor else epoch_floor):
            log.warning("install: reject untrusted key")
            raise OSError("manifest signed by a retired key")
        if not verify(m["sig_alg"], c["pubkey"], m["signature"], m["region"]):
            log.warning("install: reject bad signature")
            raise OSError("manifest signature does not verify")

        body_dict = m["body"]
        last_stub = getattr(cfg, "last_stub", None)       # (stub_version, reason) from boot.py
        reason = _update_reject(body_dict, cfg.PRODUCT_ID, cfg.PLATFORM_VERSION, floor,
                                getattr(cfg, "ACCOUNT_ID", ""),
                                last_stub[0] if last_stub else None,
                                getattr(cfg, "last_publish_seq" if cfg.PRODUCT_ID == 0
                                        else "last_payload_version", 0))
        if reason is not None:
            log.warning("install: reject vetting")   # rejected: witness the boundary
            raise OSError("manifest rejected (%s)" % reason)
        # The delta applier is pure Python (no ulab/C), so every board is delta-capable in the
        # A/B sense; ``delta_capable`` is False only in SINGLE mode, where the base is the very
        # slot about to be erased.
        rep = _select_rep(body_dict, delta_capable, base_version, base_body_sha)
    if rep is None:
        raise OSError("manifest has no usable representation")
    image_url = _resolve_url(manifest_url, rep["url"])
    fmt = rep.get("format")
    expect_sha = body_dict.get("sha256")
    if not isinstance(expect_sha, str) or len(expect_sha) != 64:
        # No hash, no integrity gate on the download: _install_stream checks only what it is given.
        log.warning("install: reject vetting")
        raise OSError("manifest names no image sha256")
    # The slot cipher's inputs, on a board whose stub keeps the slots encrypted: the trailer's
    # signed-region hash (the tweak's input) and how far the cipher reaches. Signed with the
    # rest; a manifest without them cannot be installed there, because the keystream must be
    # known before the first body byte is written.
    crypt = None
    if getattr(cfg, "SLOT_CRYPT", False):
        tsha = body_dict.get("trailer_sha256")
        csize = body_dict.get("crypt_size")
        if not isinstance(tsha, str) or len(tsha) != 64 or not isinstance(csize, int) or csize < 0:
            log.warning("install: reject no slot cipher inputs")
            raise OSError("manifest has no slot cipher inputs")
        crypt = (binascii.unhexlify(tsha), csize)
    log.debug("install: manifest accepted")
    # The demote fallback: when a DELTA was chosen, hand back the full rep too, so a delta
    # that fails its post-write sha check costs one attempt, not the whole install -- the
    # retry loop switches to the full image instead of failing the same way N times.
    alt = None
    if fmt == _DELTA_FORMAT:
        for r in body_dict.get("representations", []):
            if r.get("format") == "full" and (
                    not r.get("enc") or r["enc"].get("alg") == "aes-256-cbc"):   # one it can open
                alt = (_resolve_url(manifest_url, r["url"]), r.get("wbits") or 0, r.get("enc"))
                break
    # wbits: the deflate window the artifact was compressed with (small-heap boards
    # get small-window images; 0 = the format default). Signed like everything else.
    # enc: how to decrypt this artifact -- the wraps, the iv and the plaintext length.
    # Signed too, which is what stops a key id or a length being swapped under us.
    return image_url, fmt, expect_sha, rep.get("wbits") or 0, alt, rep.get("enc"), crypt


_SILENT = 51          # above logging.CRITICAL (50): the level openmv_log sets when logging is off
_GZIP_WBITS = 15      # deflate's default window for a gzip stream (wbits 0 in a manifest rep)


def _window_bytes(wbits):
    """The inflate window DeflateIO will allocate, in ONE piece, for a rep's ``wbits``."""
    return 1 << (wbits or _GZIP_WBITS)


def _heap_fits(n, alloc=bytearray):
    """Can the heap hand out ``n`` contiguous bytes right now? A probe, made BEFORE the erase:
    DeflateIO allocates its whole window on its first read, which for a download is after the
    erase -- so a heap too full or too fragmented for it used to fail three attempts post-erase
    (``MemoryError allocating 32768 bytes``) and reboot to the other slot. Asking first turns
    that into a pre-erase failure: nothing erased, and run()'s loop escalates to installing
    from a fresh heap (see openmv_ota._InstallGate). The probe's bytes are garbage at once."""
    try:
        alloc(n)
    except MemoryError:
        return False
    return True


def _quiet_past_commit(lg, keep=None):
    """Past the erase, log only through FROZEN handlers.

    The one frozen handler is openmv_log's plain ``logging.StreamHandler`` (the UART on a bench
    or a debug build); ``keep`` is that class (``None`` = import it). Any other handler -- the
    cloud log handler ``openmv_cloud.logs.enable()`` attaches to this logger, or the root ones
    MicroPython falls back to when the logger has none of its own -- is ROMFS code, and in
    single-image mode that is the slot being erased: calling it would execute erased flash.
    Nothing it queues could be sent anyway -- the install is synchronous and every exit from
    here reboots. So those are detached, and a logger left with no handler is muted."""
    handlers = getattr(lg, "handlers", None)
    if handlers:
        if keep is None:
            import logging
            keep = logging.StreamHandler
        handlers[:] = [h for h in handlers if type(h) is keep]
    if not getattr(lg, "handlers", None) and hasattr(lg, "setLevel"):
        lg.setLevel(_SILENT)


# THE HOLD: AN IMAGE WHOSE INSTALL FAILED AFTER THE ERASE WAITS BEFORE THE NEXT ONE. Every failed
# session past the erase costs a whole-slot erase and program, and whoever answers the check-in
# can make every one fail: a real signed release newer than the camera's, with junk where its
# image should be. The reset after it forgot the failure, the boot check-in was offered the same
# release, and on a board with one slot of internal flash that loop wore the flash out in days.
# So each install writes its failure down before its first erase, as one line on the camera's
# own filesystem (this installer and recovery both write /flash; the boot stub never reads a
# filesystem), and empties it once it works: a reset past the erase counts as a failure too. The
# line names the image by the sha256 its signed manifest gives, counts its failures in a row and
# the images that have failed in a row since one last installed, and the boots held since. That
# image waits 600 s after its first failure, twice as long after each one after
# it, up to a day, so a fault on the server's side heals by itself. Another image is not held
# back, however often that one failed, unless images keep changing: once three have failed in a
# row a new one waits 600 s, and twice as long for each image after it, so turning releases
# over buys no more erases than offering one again. The wait is counted in uptime, the one clock
# nobody on the path can move: the boards this protects most do not verify TLS, so NTP and the
# check-in's Date are anyone's there. It also ends after the boots it was in force: 1 after the
# first failure, twice as many after each one after it, up to 64. Each boot is counted once, the
# first time it finds the hold (one small write a boot, and none while nothing is held), so a
# camera that sleeps and wakes for a minute at a time gets there too, while one made to reboot
# erases its slot once in that many boots. Under an armed watchdog none of it is written (a record
# already there still holds): see _hold_write. On a board with backup memory the record is kept
# there instead (openmv_backup), which takes no flash write and so is kept under a watchdog too.
_HOLD = "/flash/openmv-ota-hold.txt"


def _backup():
    """openmv_backup, when this board's backup memory keeps the hold record; None: the record is
    the file on /flash (firmware without ``machine.mem_backup``, and recovery, which has no romfs
    to import it from)."""
    try:
        import openmv_backup
    except ImportError:
        return None
    return openmv_backup if openmv_backup.hold() is not None else None


def _hold(sha, up, cfg, relax, path=_HOLD):
    """``(wait, line, rec)`` for an install of the image ``sha`` (hex, bytes): the seconds it
    waits yet, ``up`` seconds into this boot; the record that says it failed, kept from its first
    erase until it works; and the record as it stands. A record that does not read as one holds nothing back. The first
    time a boot finds a hold in force it counts that boot in the record (one write, under
    ``relax``), and ``cfg`` (``_ota_config``, which lives as long as the boot) remembers it."""
    kb = _backup()
    rec = b""
    if kb is not None:
        sha = sha[:6]                # the backup record keeps a 24-bit prefix of the image's sha
        rec = kb.hold()
    else:
        try:
            with open(path, "rb") as f:
                rec = f.read(128)
        except OSError:
            pass
    try:
        s, n, m, b = rec.split()     # the image that failed last, its failures in a row, how
        n, m, b = int(n), int(m), int(b)   # many images in a row have failed, boots held since
        if min(n, m, b) < 0:         # a count below zero would turn the hold off, or hold forever
            raise ValueError
    except ValueError:
        s, n, m, b = b"", 0, 0, 0
    o = s != sha
    k = (m - 2 if o else n) - 1
    wait = 0
    seen = getattr(cfg, "hold_seen", 0)      # this boot is counted in b already
    if k >= 0:
        d = min(600 << min(k, 8), 86400)
        if up < d and b - seen < 1 << min(k, 6):
            wait = d - up
            if not seen:
                cfg.hold_seen = 1
                _hold_write(b"%s %d %d %d" % (s, n, m, b + 1), relax, path)
    return wait, b"%s %d %d 0" % (sha, 1 if o else n + 1, m + o), rec


def _hold_write(data, relax, path=_HOLD):
    """Replace the hold record with ``data`` (empty: nothing held). Never raises: the record only
    spaces installs out, and a filesystem that will not take it must not keep the install from
    its reset. A FAT write can erase a flash sector, so it runs under ``relax``.

    ``relax`` None: nothing is written, which run() passes while a watchdog is armed. A FAT write
    erases and programs sectors inside one call, and relax() cannot feed through a flash erase
    (see openmv_wdt): on the RT1060 and the N6 the 100 ms watchdog bit inside this write, before
    every install's erase, and a bite inside one can leave /flash, where the camera keeps its
    network settings, half written.

    With backup memory (openmv_backup) the record goes there instead: a memory write, no erase,
    so it is kept whether a watchdog is armed or not."""
    kb = _backup()
    if kb is not None:
        kb.set_hold(data)
        return
    if relax is None:
        return
    import os
    try:
        with relax():
            with open(path, "wb") as f:
                f.write(data)
            os.sync()
    except Exception:
        pass


def _stops(e, attempt, attempts, fmt, alt):
    """Whether a failed attempt past the erase ends the install (the camera resets, the failure
    kept) rather than trying again. The retries are for the link and the flash: a download that
    could not be opened or kept going (a _TransportError, see _open_body), and an erase or a
    write that did not read back (a _FlashError). Anything else -- bytes that failed to inflate,
    to decrypt or to hash -- fails the same way again, and each try is a whole-slot erase, so it
    stops at once; a delta is demoted to the full image instead (see run())."""
    return attempt + 1 >= attempts or not (_is_transport_error(e) or
                                            fmt == _DELTA_FORMAT and alt is not None)


def _reset():  # pragma: no cover
    """Reboot into the freshly-selected slot, but let the frozen logger's handler drain
    first. ``machine.reset()`` cuts an in-flight UART TX, so the final line -- e.g.
    'installed + armed' -- is truncated mid-string and lost on a side-channel UART (the FIFO
    is only tens of bytes; most of the line is still buffered at reset). A short settle drains
    it. Harmless in production: a reboot is never time-critical, and it makes the last log line
    reliably land wherever the logger points (UART/socket/REPL)."""
    import time
    import machine
    log.debug("install: rebooting")                   # witnessed before the drain settle below
    try:  # hil-residual: guard around the optional quiet seam below
        import openmv_ota  # hil-residual: the runtime the installer runs inside (already loaded)
        openmv_ota.quiet_all()  # hil-residual: host-tested (quiet_all); the camera still streaming after the reboot is the witness
    except Exception:  # hil-residual: an older runtime without the seam -- reset as before
        pass  # hil-residual: bare pass
    time.sleep_ms(50)  # hil-residual: bare settle (drains the logger's UART FIFO before reset)
    # A reset asked for: openmv_wdt.reset() clears its watchdog mark first, so the boot after an
    # install does not read as a bite on the boards that infer one (openmv_wdt.reset_cause).
    reset = getattr(openmv_wdt, "reset", None) or machine.reset  # hil-residual: picks the reset; the boot that follows is the witness
    reset()  # hil-residual: terminal reset (no post-reset witness)


def run(manifest_url, ca_pem, cfg, lockbox=None, vet=False):  # pragma: no cover
    """Fetch the signed manifest at ``manifest_url`` -- an ``https://`` URL, or a file
    path (a manifest on a mounted filesystem, e.g. an SD card) with the artifacts
    beside it -- verify + vet it, then stream in and install the chosen image. Never returns: reboots into the new image's trial on
    success, or into whatever slot still verifies if anything fails after the erase commits.
    A pre-flight failure (bad URL/DNS/TLS, bad/forbidden manifest) raises to the app with
    ``/rom`` intact. Progress is logged from here (RAM + the frozen logger) at every 10%
    step -- it can't be a caller callback, whose code is being erased. ``vet`` returns at the
    erase instead, once everything that refuses an install before it has passed."""
    import deflate
    import gc

    import uctypes
    import vfs
    from ecdsa_verify import verify                  # the frozen C module (as in boot.py)

    if _is_path(manifest_url):
        # A file install needs no network stack -- and must not demand one: a
        # small-heap classic's firmware may not build the `ssl` module at all,
        # yet installs fine from a mounted filesystem.
        socket = ssl = None  # hil-residual: file-transport arm; witnessed by the classic bench bring-up, no fleet marker yet
    else:
        import socket  # hil-residual: URL-transport arm; witnessed by install.download on every bench install leg
        import ssl  # hil-residual: URL-transport arm (same witness)
        ca_pem = _tls_anchors(ca_pem, cfg)  # hil-residual: URL-transport arm (same witness); the rule itself is host-tested

    # Watchdog (if the app enabled one): relax() feeds it from a timer ISR ONLY around the
    # single multi-second erase the main loop can't reach; feed() keeps it alive per chunk
    # through the loops -- so a hung loop (or a stalled recv) still trips it -> reboot.
    _set_stride(getattr(cfg, "CONTROL_STRIDE", 16))
    relax = openmv_wdt.relax if openmv_wdt is not None else _NoWdt
    feed = openmv_wdt.feed if openmv_wdt is not None else _noop
    # Proactive GC hook (only when a watchdog is armed): the write loop calls this on a byte
    # cadence to collect BEFORE the heap fills, so automatic GC never fires mid-write. gc.collect()
    # is a single unsplittable pause, so it runs under relax() (ISR-fed). GC is never disabled.
    gc_collect = None
    if openmv_wdt is not None:
        import gc as _gc  # hil-residual: watchdog-armed proactive collect (opt-in; covered by the watchdog HIL scenario)

        def gc_collect():  # hil-residual: watchdog-armed proactive collect (opt-in; covered by the watchdog HIL scenario)
            # FEED ON BOTH SIDES. A full-heap collect measured **221 ms** on the RT1060 (230942 tiny
            # pointer-rich objects, heap exhausted) -- ~44% of that port's 500 ms window in ONE
            # unsplittable pause. relax() cannot be relied on to cover it there: machine.Timer is a
            # SOFT timer on mimxrt (TIMER_ID -1, SysTick -> PendSV -> a *Python* callback), i.e. the
            # feed is dispatched by the very runtime the collector is pausing, and the same is true
            # of anything holding the scheduler. Feeding BEFORE means the collect starts on a full
            # window; feeding AFTER means the caller's next unfeedable op -- a flash erase, which
            # mimxrt runs under __disable_irq() with an unbounded WIP busy-poll -- gets one too.
            feed()  # hil-residual: watchdog-armed pre-collect feed (opt-in, marker-less)
            with relax():  # hil-residual: relax() feeds the WWDG across the unsplittable gc.collect()
                _gc.collect()  # hil-residual: proactive collection at a controlled point (device-only)
            feed()  # hil-residual: watchdog-armed post-collect feed (opt-in, marker-less)
    # Widen the compare views to a whole chunk where the heap can spare them (see _CMP): an A/B
    # board has megabytes, and its multi-MiB slots want the one-compare, no-slice path; a
    # single-image classic keeps the small default so DeflateIO's window still fits after the
    # erase. Decided on the free heap itself, which is exactly what is at stake.
    #
    # DO THIS UNDER THE WATCHDOG-SAFE PATTERN. On a board where the app armed a watchdog (the N6's
    # 100 ms WWDG) this runs INSIDE the armed window, and allocating the two _CHUNK buffers churns
    # the heap -- which, unfed, pushes an automatic gc.collect() into the slot survey just below,
    # where there is no feed, and a collect is 65-100 ms on the N6: measured, the board reset there
    # with reset_cause=3 (WDT) before `install: target slot`. relax() ISR-feeds across the alloc,
    # and the proactive collect clears the churn so no automatic GC lands in the unfed survey. All
    # no-op unless the app armed a watchdog.
    if gc.mem_free() >= _COMPARE_HEAP_MIN:
        feed()                                        # full window before the compare-buffer alloc  # hil-residual: watchdog-armed feed (opt-in; a feed leaves no marker, exercised by the N6 watchdog scenario reaching `install: target slot` without a reset_cause=3)
        with relax():                                 # ISR-feed across any auto-GC the alloc triggers  # hil-residual: watchdog-armed relax (opt-in; same witness -- the survey now completes under the armed WWDG)
            _set_compare(_CHUNK)  # hil-residual: every fleet board has >= 64 KiB free, so this is the fleet's arm; the small-window arm is the classic legs' (no marker either way -- a compare width leaves no line)
        if gc_collect is not None:  # hil-residual: watchdog-armed churn-clear guard (opt-in; gc_collect is None unless the app armed a watchdog, so only the N6 watchdog scenario takes the True arm)
            gc_collect()  # hil-residual: watchdog-armed churn-clear before the unfed survey (opt-in; the pause it prevents, so marker-less)
    # Log-only progress, built from RAM + the frozen logger so it survives the slot erase.
    progress = _Progress(log) if log is not None else None
    block = cfg.CONTROL_BLOCK

    # The romfs write path has two flavours across ports; detect which from the
    # partition object. An XIP-mapped port (stm32/alif/samd) returns a
    # buffer we address directly and erase/write via rom_ioctl(3/4/5). A
    # block-device port (mimxrt) returns a Flash object with the block protocol,
    # driven via ioctl(6)=erase-block + the extended (3-arg) writeblocks/readblocks
    # for byte-granular access. _install_stream is agnostic -- it only sees
    # erase/write/readback/base_read -- so all the divergence lives here.
    #
    # ONE partition object, addressed by absolute offset. A block-device port exposes ONE
    # segment covering the whole partition and rom_ioctl(2, <id>) ignores the id (mimxrt returns
    # the same object for 0 and 1), so slots are never separate devices in either flavour --
    # which is what lets `part_read` below serve every slot and lets the target's offset be
    # nothing more than an addend.
    part = vfs.rom_ioctl(2, 0)
    xip_base = None                                   # set by the XIP write path below
    base_stored = None                                # set there too, on the AE3 (see base_read)
    _seen = set()                                     # one-shot log guard: emit each per-chunk
    if hasattr(part, "ioctl"):                        # write marker once (bounded, RAM-safe)
        log.debug("install: write path block-device")
        _bs = part.ioctl(5, 0)                        # block size

        def erase(start, total):
            nb = (total + _bs - 1) // _bs
            b = start // _bs                          # the target slot's first block
            nb += b
            # FEED FIRST, THEN ERASE. A flash erase on this port runs with interrupts OFF
            # (mimxrt flash.c wraps flexspi_nor_flash_erase_* in __disable_irq), so for its whole
            # duration SysTick cannot fire, PendSV cannot run, and machine.Timer -- a SOFT timer
            # on mimxrt -- cannot dispatch. relax() therefore CANNOT feed across an erase here; it
            # is kept because it does feed on ports whose Timer is real hardware (stm32/WWDG), but
            # on mimxrt the only thing that keeps the watchdog alive is the feed on the line
            # BEFORE the call. Feeding after it, as this loop used to, hands each erase whatever
            # was left of the window -- and hands the FIRST erase whatever survived the manifest
            # parse and TLS, which is how the HIL `watchdog` scenario reset before even the first
            # block witness and rebooted.
            worst = skipped = erased = 0              # longest erase (ms); blocks skipped / erased.
            #                                           COUNT the erases rather than deriving them
            #                                           from `nb`: that is an absolute end-block
            #                                           INDEX (nb += b above), not a block count.
            feed()                                    # relax().__enter__ below imports machine and
            #                                           ALLOCATES a Timer (~7 ms measured, and any
            #                                           allocation can trigger a collect) -- all of
            #                                           it before the loop's own first feed. Start
            #                                           that stretch on a full window.
            if log:
                # Witness that the loop was ENTERED, before the first flash op. The b==1 progress
                # line only prints once an erase has RETURNED, so its absence cannot distinguish
                # "hung inside the first ioctl" from "never got to the loop at all" -- exactly the
                # ambiguity left by the RT1060 bite, which reboots ~500 ms into this call while the
                # identical call takes 63 ms on the retry.
                log.debug("install: erase loop entered t=%d" % ticks_ms())  # hil-residual: bounded one-shot entry witness; it precedes the first flash op, so no marker can be dominated by it
            with relax():
                if log:
                    # Splits the last unlit gap. relax().__enter__ imports machine and allocates a
                    # machine.Timer, and until it returns NOTHING is feeding -- the app's own loop
                    # is blocked by this synchronous install, and the ISR feed is what we are still
                    # setting up. If this line prints and the b=1 line does not, the missing time
                    # is in the first feed()+erase; if it does not print, it is in __enter__.
                    log.debug("install: erase relax armed t=%d" % ticks_ms())  # hil-residual: bounded one-shot; it sits between the relax entry and the first flash op, so no marker dominates it
                while b < nb:                         # one block per call -> returns to the
                    feed()                            # VM between blocks (no dead-time erase);
                    if blank_at(b * _bs, _bs):        # already 0xFF -- erasing it buys nothing
                        skipped += 1
                        b += 1
                        if log and "sk" not in _seen:
                            _seen.add("sk")           # one-shot; per-slot totals land in the
                            #                           `erased slot` line at the end
                            log.debug("install: skipping blank block-device")
                        continue  # hil-residual: bare continue (nothing to erase here)
                    _t0 = ticks_ms()                  # this port is already chunk-granular
                    part.ioctl(6, b)
                    _dt = ticks_diff(ticks_ms(), _t0)
                    if _dt > worst:
                        worst = _dt  # hil-residual: witnessed transitively -- a non-zero worst= in the erase progress marker is proof this ran (it is the only writer)
                    erased += 1
                    b += 1
                    if log and (b & 0x3F) == 1:       # the first block, then every 64th:
                        _seen.add("e")                # witness the in-loop erase op AND report
                        #                               progress. A 4 MiB erase is ~54 s of silence
                        #                               here, and a one-shot witness cannot say HOW
                        #                               FAR it got -- when the RT reset mid-erase
                        #                               there was no way to tell a first-call hang
                        #                               from a death 40 blocks in. Bounded: 4 lines
                        #                               per slot. Same marker text, so it still
                        #                               witnesses the same coverage point.
                        log.debug("install: erasing block block-device %d/%d worst=%dms skipped=%d"
                                  % (b, nb, worst, skipped))
            log.debug("install: erased slot block-device %d/%d blocks (skipped %d already blank)"
                      % (erased, erased + skipped, skipped))

        # Reused block-device scratch (n <= _CHUNK): a readback and a base-read buffer, so neither
        # closure allocates per chunk -- the same zero-alloc discipline as the XIP path, needed so
        # an armed watchdog isn't bitten by GC churn on this port. Each returned view is consumed
        # (compared / added) before the next call reuses its buffer.
        _rb = memoryview(bytearray(_CHUNK))
        _br = memoryview(bytearray(_CHUNK))

        def blank_at(off, n):
            """True only if ``[off, off+n)`` ALREADY reads as 0xFF -- an erased block `erase()`
            above can skip. (Defined here, below `erase`, because it borrows `_rb`; the call is
            resolved when `erase` RUNS, which is long after this line.)

            Same reasoning as the XIP path: a slot is mostly 0xFF, because the write loop programs
            only the non-blank chunks of the image and the padding past it was never written. So
            most of a whole-slot erase puts 0xFF where 0xFF already is, at ~24 ms a block. Reading
            to find that out is not a new cost either -- _install_stream's erase-verify already
            walks the entire slot this way, and it is the check that fails loudly if this is ever
            wrong."""
            while n:
                k = _CHUNK if n >= _CHUNK else n
                v = _rb if k == _CHUNK else _rb[:k]   # no slice on the common path (see _is_blank)
                part.readblocks(off // _bs, v, off % _bs)
                if not _is_blank(v):
                    return False  # hil-residual: bare return (dirty block -- must be erased)
                off += k
                n -= k
                if log and "bp" not in _seen:         # one-shot in-loop witness (cf. base_read_at)
                    _seen.add("bp")
                    log.debug("install: blank probe block-device")
            return True  # hil-residual: bare return (block already blank -- skip the erase)

        def write_at(off, data):                      # extended writeblocks: byte-granular,
            part.writeblocks(off // _bs, data, off % _bs)    # so sub-block markers work too
            if log and "w" not in _seen:
                _seen.add("w")
                log.debug("install: wrote block block-device")

        def read_at(off, n):                          # absolute partition offset
            part.readblocks(off // _bs, _rb[:n], off % _bs)
            if log and "r" not in _seen:
                _seen.add("r")
                log.debug("install: readback block-device")
            return _rb[:n]  # hil-residual: bare return of the reused readback view

        def base_read_at(off, n):                     # arbitrary absolute range, block-safe
            done = 0                                  # (the delta base slot lives in the SAME
            while done < n:                           # partition -- NOT a separate rom_ioctl(2,1)
                a = off + done                        # segment, which returns slot A on mimxrt)
                blk, o = a // _bs, a % _bs
                take = _bs - o
                if take > n - done:
                    take = n - done  # hil-residual: bare arithmetic clamp (final partial block)
                part.readblocks(blk, _br[done:done + take], o)
                done += take
                if log and "brl" not in _seen:        # witness the in-loop base read once
                    _seen.add("brl")
                    log.debug("install: back reading block-device")
            if log and "br" not in _seen:
                _seen.add("br")
                log.debug("install: back read block-device")
            return _br[:n]  # hil-residual: bare return of the reused base-read view

        def complete():
            log.debug("install: complete block-device")
        log.debug("install: write path ready block-device")

    else:                                             # XIP-mapped romfs (stm32/alif/samd)
        log.debug("install: write path XIP")
        base = uctypes.addressof(part)                # partition XIP base
        xip_base = base
        # Never hand out an alias that reaches the end of the mapped partition -- a bulk read of
        # it wedges the QUADSPI and silently kills the board mid-install (see _XIP_TAIL_GUARD).
        # Reads are SHORTENED, never moved, and only ever at the very end of the last slot, which
        # is trailer padding: a trailer parses from offset 0 and the erase/write verifies simply
        # cover that much less. Everything else is byte-for-byte the alias it was before.
        readable_end = len(part) - _XIP_TAIL_GUARD
        # On a board whose cipher engine deciphers every read of the map (the AE3:
        # flash_crypt.raw), what the flash HOLDS -- the slot being written, any slot's control
        # data, whether a block is blank -- is the map with the engine undone: a copy, into
        # one reused chunk. The running slot's body (the delta base) is the one thing read as
        # mapped: that is what the engine is keyed for.
        _raw = None
        if getattr(cfg, "SLOT_CRYPT", False):
            try:  # hil-residual: an import guard; install.slot_cipher witnesses the module on every encrypting board
                import flash_crypt as _fc  # hil-residual: the firmware's C module on an encrypting board
                _raw = getattr(_fc, "raw", None)  # hil-residual: same
            except ImportError:  # hil-residual: an encrypting board's firmware always carries the module; the install refuses below without it
                pass  # hil-residual: same branch as the line above
        _rs = memoryview(bytearray(_CHUNK)) if _raw is not None else None

        def stored_at(off, n):
            if _raw is None:  # hil-residual: witnessed by the read-back and blank-probe markers of every XIP install
                return uctypes.bytearray_at(base + off, n)  # hil-residual: bare return of the alias (every board but the AE3)
            v = _rs if n == _CHUNK else (_rs[:n] if n < _CHUNK else memoryview(bytearray(n)))  # hil-residual: the AE3's copy; witnessed by every write verify and blank probe of its installs
            _raw(base + off, v)  # hil-residual: same
            return v  # hil-residual: same

        if _raw is not None:
            _bs = memoryview(bytearray(_CHUNK))       # hil-residual: the AE3's scratch for base reads past the cipher's reach

            def base_stored(off, n):                  # hil-residual: a def line; base_read below says when it runs
                v = _bs[:n] if n <= _CHUNK else memoryview(bytearray(n))  # hil-residual: witnessed by install.delta on the AE3: a patch that copies from the base's pad reconstructs only through this
                _raw(base + off, v)  # hil-residual: same
                return v  # hil-residual: same

        def read_at(off, n):                          # absolute partition offset
            r = stored_at(off, _clamp_to(off, n, readable_end))
            if log and "r" not in _seen:
                _seen.add("r")
                log.debug("install: readback XIP")
            return r  # hil-residual: bare return of the XIP readback alias

        def base_read_at(off, n):
            r = uctypes.bytearray_at(base + off, _clamp_to(off, n, readable_end))
            if log and "br" not in _seen:
                _seen.add("br")
                log.debug("install: back read XIP")
            return r  # hil-residual: bare return of the XIP base-read alias

        def blank_at(off, n):
            """True only if ``[off, off+n)`` ALREADY reads as 0xFF -- i.e. an erased sector the
            erase loop can skip.

            A slot is mostly 0xFF: the write loop programs only the non-blank chunks of the image
            (see `_is_blank` at the write), so the padding beyond it was never written and is still
            erased from last time. Erasing it again is pure cost, and on flash that cost is the
            whole story -- an XSPI sector erase is ~24 ms, so a 12 MiB N6 slot is ~73 s spent
            putting 0xFF where 0xFF already is. (The `worst=` in the progress line reads ~2 ms and
            is an ARTIFACT: the erase runs with interrupts disabled, so SysTick does not advance
            and ticks_ms() cannot see its own duration. The wall clock can, and does.)

            Skipping reaches exactly the same post-condition -- a fully blank slot -- which is what
            makes it safe at all; and _install_stream's erase-verify then walks the whole slot and
            fails loudly if it ever is not.

            A SHORT read is not evidence: inside the tail guard we cannot look, so answer False and
            let the block be erased."""
            while n:
                k = _CHUNK if n >= _CHUNK else n
                if off + k > readable_end:            # tail guard -- unreadable, so never assume
                    return False  # hil-residual: bare return (tail-guard block is always erased)
                if not _is_blank(stored_at(off, k)):
                    return False  # hil-residual: bare return (dirty block -- must be erased)
                off += k
                n -= k
                if log and "bp" not in _seen:         # one-shot in-loop witness (cf. base_read_at).
                    _seen.add("bp")                   # LAST in the body on purpose: everything
                    #                                   above it then dominates it, so the probe
                    #                                   loop is witnessed rather than annotated.
                    log.debug("install: blank probe XIP")
            return True  # hil-residual: bare return (block already blank -- skip the erase)

        def erase(start, total):
            # Erase INCREMENTALLY where the port supports the ranged prepare
            # (rom_ioctl 6 = min-prepare size, and the 4-arg rom_ioctl 3 with an
            # offset -- micropython PR #19348). One whole-slot erase is seconds of
            # dead time in a single C call: nothing services USB or the scheduler,
            # and on the N6 (12 MiB slot on XSPI) the device faults partway through.
            # Older firmware without the ranged form falls back to the legacy
            # single-shot erase under relax().
            bs = vfs.rom_ioctl(6, 0)
            if isinstance(bs, int) and bs > 0:
                o = start
                # FEED FIRST, THEN ERASE -- see the block-device path above for why: a ranged
                # prepare is one unsplittable C call, and on a port that erases with interrupts
                # disabled nothing can feed until it returns. The feed has to precede it.
                feed()                            # full window before relax()'s allocating entry
                end = start + total
                nb = (total + bs - 1) // bs       # blocks in this slot, for the progress line
                i = worst = skipped = erased = 0
                with relax():
                    while o < end:
                        n = bs if end - o > bs else end - o
                        feed()
                        if blank_at(o, n):            # already 0xFF -- erasing it buys nothing
                            skipped += 1
                            o += n
                            i += 1
                            if log and "sk" not in _seen:
                                _seen.add("sk")       # one-shot; the per-slot totals land in the
                                #                       `erased slot` line at the end
                                log.debug("install: skipping blank XIP")
                            continue  # hil-residual: bare continue (nothing to erase here)
                        _t0 = ticks_ms()
                        rc = vfs.rom_ioctl(3, 0, o, n)
                        _dt = ticks_diff(ticks_ms(), _t0)
                        if _dt > worst:
                            worst = _dt  # hil-residual: witnessed transitively -- a non-zero worst= in the progress line proves this ran (it is the only writer)
                        if rc < 0:
                            raise _FlashError(-rc)  # hil-residual: bare raise on a negative errno (erase-fault, inject-only)
                        o += n
                        i += 1
                        erased += 1
                        if log and (i & 0x3F) == 1:   # the first block, then every 64th
                            _seen.add("e")            # witness the in-loop erase op AND report
                            #                           progress. The block-device path has done
                            #                           this since the RT reset mid-erase; this one
                            #                           never got it. A 12 MiB N6 slot is ~73 s of
                            #                           silence, so a one-shot witness cannot tell
                            #                           a first-call hang from a death 1900 blocks
                            #                           in -- exactly the question the N6's
                            #                           `reinstall` failure is stuck on. Bounded:
                            #                           48 lines for a 12 MiB slot. Same marker
                            #                           text, so the coverage point is unchanged.
                            log.debug("install: erasing block XIP %d/%d worst=%dms skipped=%d"
                                      % (i, nb, worst, skipped))
                log.debug("install: erased slot XIP %d/%d blocks (skipped %d already blank)"
                          % (erased, nb, skipped))
                return  # hil-residual: bare return (ranged erase done)
            # Legacy single-shot fallback for firmware WITHOUT #19348 (no ranged prepare). The
            # bench always applies #19348, so rom_ioctl(6) returns a size and the ranged branch
            # above is taken; the single-shot erase is also the exact op that faults partway on
            # the N6's 12 MiB XSPI slot (the bug #19348 fixes), so it can't be exercised on HW.
            if start:  # hil-residual: legacy-firmware guard, inside the pre-#19348 fallback below (the bench firmware has the ranged erase, so this branch is unreachable there)
                # ...and it cannot target a slot at an offset -- the legacy form always erases
                # from 0. Refusing is the only safe answer: erasing from 0 here would destroy the
                # slot the device is RUNNING while claiming to write the other one. So A/B needs
                # #19348; SINGLE (start == 0) still works on old firmware.
                raise OSError("firmware without a ranged erase cannot write slot B")  # hil-residual: legacy-firmware A/B guard (the bench firmware has #19348)
            with relax():                             # hil-residual: legacy pre-#19348 single-shot erase (unreachable on the patched bench; faults the N6)
                rc = vfs.rom_ioctl(3, 0, total)  # hil-residual: legacy single-shot erase call (pre-#19348)
                if rc < 0:  # hil-residual: legacy single-shot errno check (pre-#19348)
                    raise _FlashError(-rc)  # hil-residual: bare raise (legacy single-shot erase fault)

        def write_at(off, data):
            rc = vfs.rom_ioctl(4, 0, off, data)
            if rc < 0:
                raise _FlashError(-rc)  # hil-residual: bare raise on a negative errno (write-fault, inject-only)
            if log and "w" not in _seen:
                _seen.add("w")
                log.debug("install: wrote block XIP")

        def complete():
            vfs.rom_ioctl(5, 0)                       # flush cached sub-page writes
            log.debug("install: complete XIP")
        log.debug("install: write path ready XIP")

    # --- pick the slot to write, BEFORE anything is erased --------------------
    #
    # Everything read here comes off flash that is about to change, so it is read once, now, and
    # carried in RAM: the counters that order the slots, the anti-rollback floor to carry into
    # the new slot, and the running slot's version (what a delta may patch against).
    # The survey below is deliberately BRANCHLESS -- it reads the same three records from every
    # slot and decides afterwards. Branching per slot would save two 4 KiB reads on a two-slot
    # board and cost a device path that no HIL marker can witness, since which branch runs
    # depends on which slot happens to be running.
    slots = _slot_table(cfg.PARTITION_SIZE, cfg.FRONT_SIZE)
    running = getattr(cfg, "last_slot", None)         # set by boot.py when it mounted a slot
    counters, floors, epochs, versions, offsets, shas, reaches = {}, {}, {}, {}, {}, {}, {}
    for _name, _off, _size in slots:
        _st = read_at(_off + _size - 2 * block, block)   # the status sector: counter + floors
        counters[_name] = _install_counter(_st)
        floors[_name] = _rollback_floor_of(_st[_FLOOR_OFF:_EPOCH_OFF])
        epochs[_name] = _rollback_floor_of(_st[_EPOCH_OFF:])
        _tr = read_at(_off + _size - block, block)
        versions[_name] = _trailer_version(_tr)
        reaches[_name] = _trailer_crypt_size(_tr, _size - 2 * block)
        shas[_name] = _trailer_body_sha(_tr)          # names the slot's exact bytes (one field)
        offsets[_name] = _off
        log.debug("install: slot surveyed")            # bounded: once per slot (at most twice)
    floor = max(floors.values())                      # the floor is the MAX across slots...
    epoch = max(epochs.values())                      # (and so is the certificate-epoch floor)
    base_off = offsets.get(running, 0)                # ...and the delta base is the running slot
    base_version = versions.get(running, 0)
    base_reach = reaches.get(running, 0)              # how far the running slot is ciphered
    base_body_sha = shas.get(running, "")
    target, target_off, slot_size, counter = _install_target(slots, running, counters)
    # SINGLE mode erases the only slot there is, so there is no surviving image to patch against.
    delta_capable = len(slots) > 1 and base_version != 0
    log.info("install: target slot %s at %d (%d bytes), counter %d, floor %d"
             % (target, target_off, slot_size, counter, floor))

    # The slot cipher, on a board whose stub keeps the slots encrypted: the C module the
    # firmware carries, keyed by the chip, over the target slot's addresses under the tweak
    # the manifest's trailer hash gives this slot. Without the module there is no writing in
    # the clear: the stub would erase a plaintext slot, so the install is refused up front.
    crypt = None
    crypt_size = 0
    base_plain = None                                 # the running slot in RAM, in the clear (the H7 Plus)
    if getattr(cfg, "SLOT_CRYPT", False):
        import flash_crypt   # hil-residual: the firmware's C module (openmv-ota build firmware drops it on an encrypting board)
        if xip_base is None:  # hil-residual: a block-device partition on an encrypting board (the RT1062)
            # A block-device partition has no address of its own: the firmware build bakes in
            # where it sits in flash, which is what the keystream runs on.
            xip_base = getattr(cfg, "SLOT_CRYPT_BASE", None)  # hil-residual: witnessed by install.slot_cipher and the stub's `slot ok` on the RT1062's trial boot
        if xip_base is None:  # hil-residual: every encrypting board is mapped or has its base baked in; the guard is for a port with neither
            raise OSError("slot cipher needs the partition's flash address")  # hil-residual: unreachable on the fleet's encrypting boards

        # A counter-mode engine's module XORs its keystream (xor: the N6, the RT1062); the
        # AE3's ciphers whole blocks (encrypt). Either way: plaintext in, what the flash holds out.
        _cipher = getattr(flash_crypt, "encrypt", None) or flash_crypt.xor  # hil-residual: witnessed by the stub's `slot ok` on the trial boot
        # A board with no engine (the H7 Plus) runs from a copy of its slot that boot.py
        # deciphered into RAM: that copy, not the map, is the delta base as far as it reaches.
        _loaded = getattr(flash_crypt, "loaded", None)  # hil-residual: None on every board with an engine
        if _loaded is not None:  # hil-residual: the H7 Plus alone; witnessed by install.delta there
            base_plain = _loaded()  # hil-residual: same

        def crypt(off, buf, _slot=1 if target == "B" else 0):   # hil-residual: a def line; its body is witnessed by the stub's `slot ok` on the trial boot
            _cipher(xip_base + target_off + off, buf, _tweak[_slot])  # hil-residual: witnessed by the stub's `slot ok` on the trial boot
        _tweak = (None, None)                         # hil-residual: a placeholder the vetted manifest replaces (install.slot_cipher)

    def write(off, data):                             # SLOT-RELATIVE, so _install_stream and the
        write_at(target_off + off, data)  # hil-residual: bare delegation (write_at carries the write marker)

    def readback(off, n):
        return read_at(target_off + off, n)  # hil-residual: bare return of the slot-relative read

    # A delta may reference the base slot's BODY REGION ONLY -- never its control sectors.
    # Those hold per-device state (install counter, rollback entries, attempt bytes, the
    # CONFIRMED marker), so bytes copied out of them would differ on every device and the
    # reconstructed image would fail its sha256 on some and pass on others. The builder
    # computes the patch against this same region, so a read past it means the patch and the
    # device disagree about the contract -- fail loudly rather than silently mixing device
    # state into an image.
    base_limit = slot_size - 2 * block

    def base_read(off, n):                            # the delta base: the RUNNING slot
        if off + n > base_limit:  # hil-residual: contract guard -- the builder computes the patch against this same region, so a real bench delta never trips it; the taken branch is unit-tested
            raise ValueError("delta reads past the base body region")  # hil-residual: contract violation (a patch built against the whole slot); the bench's deltas are body-only so it is unreachable there
        if base_stored is not None and off + n > base_reach:  # hil-residual: the AE3 alone has base_stored; witnessed by install.delta there
            # The AE3's engine deciphers the whole part, and the base is ciphered only as far
            # as its image reaches: the pad after it is stored blank, and reads as noise
            # through the map. Past the reach the base is what the flash holds.
            if off >= base_reach:  # hil-residual: witnessed by install.delta on the AE3 (see base_stored)
                return base_stored(base_off + off, n)  # hil-residual: same
            k = base_reach - off  # hil-residual: a read across the edge: the two halves, joined
            both = bytearray(n)  # hil-residual: same
            both[:k] = base_read_at(base_off + off, k)  # hil-residual: same
            both[k:] = base_stored(base_off + base_reach, n - k)  # hil-residual: same
            return both  # hil-residual: same
        if base_plain is not None:  # hil-residual: the H7 Plus alone; witnessed by install.delta there
            # The copy holds the slot as far as its image is ciphered; the pad after it is
            # stored blank, and is read as stored.
            reach = len(base_plain)  # hil-residual: same
            if off + n <= reach:  # hil-residual: same
                return base_plain[off:off + n]  # hil-residual: same
            if off < reach:  # hil-residual: a read across the edge: the two halves, joined
                both = bytearray(n)  # hil-residual: same
                both[:reach - off] = base_plain[off:reach]  # hil-residual: same
                both[reach - off:] = base_read_at(base_off + reach, n - (reach - off))  # hil-residual: same
                return both  # hil-residual: same
        return base_read_at(base_off + off, n)  # hil-residual: bare return of the slot-relative base read

    _slack_start(install=True)   # this install's own minute (frozen, the module outlives an install)
    # Pre-erase: fetch + verify + vet the manifest, pick the image. Errors raise to the
    # app (the target slot is untouched). Log the reason first: run() swallows this exception
    # (transient failures retry next poll), so without a line here a REJECTED update -- bad
    # signature, untrusted key, failed board/version/platform vetting -- is invisible in the
    # field, exactly when an operator most needs to know why a release won't take.
    # install() runs SYNCHRONOUSLY inside run()'s asyncio task, so the app's async feed loop can't run
    # during it -- every blocking op must feed the watchdog itself. The unsplittable network ops (TLS
    # handshake in _connect, each recv in _Reader) relax() at their leaf; the erase/write loops stay
    # PROGRESS-fed per block/piece, so a hung flash/reconstruct loop is still caught. All no-op off.
    log.info("install: fetching manifest %s" % manifest_url)
    crypt_in = None
    try:
        if _is_path(manifest_url):                # a manifest file path (mounted FS, e.g. SD)
            image_url, fmt, expect_sha, wbits, alt, enc, crypt_in = _fetch_manifest_file(  # hil-residual: file-manifest dispatch; _fetch_manifest_file -> _vet_manifest is host-tested end-to-end with real files (no bench SD rig)
                manifest_url, cfg, verify,
                floor=floor, base_version=base_version, delta_capable=delta_capable,
                base_body_sha=base_body_sha, epoch_floor=epoch)
        else:
            image_url, fmt, expect_sha, wbits, alt, enc, crypt_in = _fetch_manifest(  # hil-residual: HTTPS dispatch; witnessed by `install: manifest accepted` on every bench install leg
                manifest_url, ca_pem, cfg, verify, socket, ssl, feed,
                floor=floor, base_version=base_version, delta_capable=delta_capable,
                base_body_sha=base_body_sha, epoch_floor=epoch)
    except Exception as e:
        # Two very different failures land here and only ONE is a rejected update. A REJECTION -- bad
        # signature/key, failed vetting, or a corrupt/unparseable manifest -- must read as install.reject
        # (the tamper scenarios witness it). A TRANSPORT failure -- the link dropped/reset/timed out mid-
        # fetch -- is transient: it retries next poll and must NOT trip the reject gate after a clean
        # retry succeeds (a flaky link: WiFi power-save, the WINC's first post-checkin TLS, cellular).
        # _is_transport_error splits them on the errno (unit-tested); /rom is untouched either way.
        if _is_transport_error(e):
            log.warning("install: deferred, transport error (%r)" % e)  # hil-residual: transient transport defer -- a flaky link is NON-DETERMINISTIC (no marker can witness it); the classifier is unit-tested and the reject branch below IS witnessed (install.reject). Retries next poll
        else:
            log.warning("install: rejected before erase (%r)" % e)       # /rom untouched (%r shows the class)
        raise  # hil-residual: bare re-raise to the app (reject -> install.reject; transport -> retry next poll, marker-less)
    if crypt is not None:
        # Both slots' tweaks for this image (the target is fixed above; both cost nothing).
        _tweak = (_slot_tweak(0, crypt_in[0]), _slot_tweak(1, crypt_in[0]))
        crypt_size = crypt_in[1]
        log.debug("install: slot cipher ready")
    # An update encrypted for each camera opens with the lockbox the server sent with the offer.
    # Opened here, before the erase, so a missing or foreign one rejects with /rom untouched.
    try:
        content_key = _lockbox_key(lockbox, enc)
    except Exception as e:  # hil-residual: a missing/foreign lockbox -- no bench scenario publishes a per-camera release yet; _lockbox_key's refusals are host-tested
        log.warning("install: rejected before erase (%r)" % e)  # hil-residual: same branch as the line above
        raise  # hil-residual: bare re-raise to the app (same branch)

    # Commit point: from the erase on we can't unwind into the (erased) app, so any
    # failure reboots -- into the OTHER slot under A/B (the previous working image, which was
    # never touched), or into firmware-resident recovery in SINGLE mode, where the erase took
    # the only image with it. For a DOWNLOAD, erase first,
    # then open it: the whole-slot erase takes seconds, and if the socket
    # were already open it would sit idle that whole time -- a slow flash (the AE3's
    # external OSPI) on a power-saving WiFi link drops an idle connection, and the
    # write loop then reads a truncated body. Opening the download only after the
    # erase means it is read continuously. (A download-open failure here is rare --
    # the manifest was just fetched from the same server -- and lands cleanly in
    # the surviving slot.) A FILE image is opened and primed BEFORE the erase instead -- see
    # the loop below.
    # A flaky link (WiFi power-save, a slow OSPI flash, cellular) drops the download
    # mid-stream -- a transient transport error, not a bad update. Since the installer
    # already runs from RAM (exec'd before the erase) and re-erase + re-download is
    # idempotent, retry the whole download a bounded number of times before giving up.
    # Only an EXHAUSTED retry reboots into the surviving slot -- so one hiccup no longer costs
    # a reboot + a full poll cycle. What is retried is the link's failures (short body,
    # TLS/ECONNRESET/ECONNABORTED/timeout) and the flash's (an erase or a write that does not
    # read back, _FlashError); an image that fails to inflate, decrypt or hash is not (_stops).
    attempts = getattr(cfg, "INSTALL_RETRIES", 3)
    body = None
    from_file = _is_path(image_url)
    # The hold (see _hold), before the erase. Only a download waits: a file on a card is the
    # camera's own, and a good copy put there after a bad one must not wait. A file install does
    # not even read the record here: the OpenMV Cam M7 installs from its card with no heap to
    # spare, and the open file and the record line left its inflate window no room (MemoryError
    # before the erase). Once it has installed, it empties a record that is there (below).
    hold_relax = None if getattr(openmv_wdt, "_wdt", None) is not None else relax  # (see _hold_write)
    left = 0
    if not from_file:
        left, on_fail, rec = _hold(expect_sha.encode(), ticks_ms() // 1000, cfg, hold_relax)  # hil-residual: the download arm, taken by every network install leg; the markers after it are reached by the file arm too, so none dominates it (_hold is host-tested)
    if left:
        # Raised to the app with /rom intact, which logs it and does not count it as a failed
        # install (_InstallGate.failed); recovery logs it and asks again after its backoff.
        raise OSError("install held back %ds" % left)  # hil-residual: needs a failed install before it, which only the corrupt legs make, and they score the failure, not the check-in after it; _hold is host-tested
    if vet:
        # Everything that refuses an install before the erase has passed: the manifest verifies
        # and is newer, the lockbox opens, nothing is held back. The caller reboots for it now.
        log.info("install: vetted, worth a fresh-heap reboot")
        return  # hil-residual: bare return to install(vet=True), right after its install.vetted witness
    erased = False
    # PREALLOCATE EVERYTHING THE ARMED REGION WILL NEED, BEFORE ARMING. An automatic gc.collect()
    # is one unsplittable pause -- 65-100 ms on the N6's multi-MB heap, i.e. at or past that port's
    # whole 100 ms window -- so any allocation inside the armed region is a chance to be bitten for
    # doing nothing wrong. Feeding either side of each allocation only narrows the window; not
    # allocating at all closes it. This is the reused write buffer; _rb/_br (the readback views) are
    # hoisted the same way further up.
    work = bytearray(_CHUNK)

    def open_chain():
        """Open the image and build what reads it: the body (a file, or the resumable HTTPS
        download), the decrypt layer when the artifact is wrapped, the inflate window, and for
        a delta the patch reconstructor. Returns ``(body, source, repr_marker)``; ``body`` is
        set the moment it is open, so the retry cleanup can close it whatever fails after."""
        nonlocal body
        # Each attempt's download starts with its minute HERE, when it opens: the clock that
        # measures it also runs through the erase and the blank verify before it.
        _slack_start()
        log.info("install: downloading %s (%s)" % (image_url, fmt))
        # The retry cleanup closes the BODY: for HTTPS the body owns whichever socket is live
        # after a resume (closing the original would leak the newer one -- see _ResumingBody);
        # for an on-disk image it is simply the open file.
        body = _open_body(image_url, ca_pem, socket, ssl, feed)
        if enc:
            # Decrypt UNDER the decompressor and OVER the resume: what arrives is
            # ciphertext, what DeflateIO sees is the gzip stream, and a dropped link
            # still re-opens at a byte offset neither layer has to know about.
            import cryptolib
            body = _decrypting(body, enc, getattr(cfg, "PAYLOAD_KEYS", {}), cryptolib.aes,
                               content_key, feed)
            log.info("install: decrypting")   # the marker a HIL run sees on this path
        # Collect BEFORE building the decompress chain, unconditionally: DeflateIO
        # allocates its whole inflate window in one piece (4 KiB on small-window
        # images, 32 KiB default), and on a ~40 KB-heap classic the previous
        # attempt's -- or the failed exec's -- garbage is the difference between
        # fitting and MemoryError x3. The armed-watchdog gc_collect hook exists for
        # pause control; this one is for the allocation itself.
        gc.collect()  # hil-residual: pre-DeflateIO collect; effect only visible on small-heap classics (no fleet marker)
        if enc and wbits and gc.mem_free() < _HOLD_HEAP:
            # A SMALL HEAP IS ALSO A FRAGMENTED ONE. Measured on the M7 (50 KB of heap) at this
            # line: 15.7 KB free, the largest hole 5328 bytes. DeflateIO's first read takes its
            # state (about 1.3 KB) and then its window (4096) -- first fit put the state at the
            # head of that one hole, and the window then missed it by a hundred bytes:
            # MemoryError with three windows' worth of heap free. Hold a window-sized block
            # there so the state goes to a smaller hole; the decrypt layer lets it go between
            # the two allocations.
            #
            # ``wbits`` GATES THE MEASUREMENT, not only the hold: gc.mem_free() walks the whole
            # heap, and on the N6's (megabytes) that walk straight after the collect above
            # outlasted a 100 ms watchdog window -- every install reset at this line. Only a
            # small-heap board's image carries a small window, so a large heap never walks.
            try:  # hil-residual: small-heap arm (under 32 KB free with an encrypted image): the classics' file legs take it, and no marker of theirs is in the map
                body.hold = bytearray(_window_bytes(wbits))  # hil-residual: same arm; its effect is the M7's encrypted install fitting at all
            except MemoryError:  # hil-residual: no hole takes a window at all; the read below says so itself
                pass  # hil-residual: bare pass (same arm)
        dio = deflate.DeflateIO(body, deflate.GZIP, wbits)  # wbits 0 = format default
        if fmt == _DELTA_FORMAT:
            # Delta: stream-decompress the patch and reconstruct the image against the
            # RUNNING slot (copy-with-diff, ulab add) -- both the patch and the output are
            # streamed into the target slot, neither is materialised.
            log.debug("install: representation delta")
            return body, _GenReader(_delta_stream(_PatchReader(dio), base_read, _CHUNK), feed), REPR_DELTA  # hil-residual: bare return behind the install.delta marker (a return cannot be dominated by the print before it)
        log.debug("install: representation full")
        return body, dio, REPR_FULL                  # DeflateIO is itself a readinto source  # hil-residual: bare return behind the install.full marker (same)

    for attempt in range(attempts):
        try:
            # COLLECT BEFORE THE ERASE, under relax(). Everything above -- the TLS session, the
            # ~68 KiB installer exec'd into RAM, the manifest parse and verify -- has churned the
            # heap, so the very next allocation can trigger an AUTOMATIC gc.collect(). That is one
            # unsplittable pause; feed() cannot be called during it and relax()'s ISR is the only
            # thing that can cover it. On a board with external SDRAM the heap is big enough for
            # that sweep to outrun a 500 ms watchdog window.
            #
            # Measured on the RT1060 lan leg: the board reset between `install: erasing <slot>` and
            # the loop-entry witness -- i.e. before a single flash op, where the only code is
            # `nb = (total + _bs - 1) // _bs`. Nothing there can take 500 ms except a collection.
            # Intermittent by nature (5 fails, 2 passes, 1 fail) because it depends on where the
            # automatic GC happens to land. The write loop already collects on a byte cadence for
            # exactly this reason; the erase needed the same treatment at its own entry.
            if gc_collect is not None:
                gc_collect()  # hil-residual: watchdog-armed pre-erase collect (opt-in; gc_collect is None unless the app armed a watchdog, so only the watchdog HIL scenario reaches it -- and it is marker-less by design, being the pause it exists to prevent)
            primed = 0
            if from_file:
                # A FILE IMAGE IS OPENED, BUILT AND PRIMED BEFORE THE ERASE. The erase is the commit
                # point: past it a failure can only reboot, and in single-image mode -- every board
                # that installs from a card -- that reboot lands on a blank /rom. So everything that
                # allocates goes ahead of it: the file, the decrypt buffers and, by reading the first
                # chunk into `work`, DeflateIO's inflate window, which it only allocates on first use.
                # A MemoryError here raises to the app with /rom intact. Measured on the M4 with the
                # chain built after the erase: that window failed to allocate three attempts running
                # (9 KB free, largest run 2.6 KB) and the board rebooted with no image at all. A file
                # cannot go stale during the erase, so the reason a download is opened after it
                # (below) does not apply.
                body, source, repr_marker = open_chain()  # hil-residual: classic (file) legs only, and those boards have no coverage UART, so no bench print can witness this arm; proven by the M4 bench soak (file_full) and the host tests of _fill/_install_stream(primed=)
                primed = _fill(source, memoryview(work),  # hil-residual: same arm (classic-only, no coverage UART); the primed first chunk is host-tested in test_install_stream_takes_a_primed_first_chunk
                               _CHUNK if slot_size >= _CHUNK else slot_size, feed)
                if primed < (_CHUNK if slot_size >= _CHUNK else slot_size):  # hil-residual: same arm
                    raise ValueError("image file is short")  # hil-residual: same arm; before the erase, where it costs nothing (after it, a single-image board was left with no image)
                log.debug("install: primed")          # first chunk in RAM, nothing erased yet  # hil-residual: same arm; a print, but not a fleet marker (no classic board can deliver one)
            if not erased and not from_file:
                if not _heap_fits(_window_bytes(wbits)):  # hil-residual: the download arm only (a file opens before the erase); the probe is host-tested (_heap_fits) and the arm past it is witnessed by install.start
                    # Pre-erase, so it raises to the app like any other pre-flight failure (/rom
                    # intact); run() counts it and escalates to a fresh-heap reboot.
                    raise MemoryError("no room for the inflate window")  # hil-residual: needs a heap too fragmented for the window (the Nicla with its relays up, before the fresh-heap reboot existed); host-tested via _heap_fits
                # The failure is kept BEFORE the first erase: a session that never reaches its
                # end (a watchdog bite in a handshake, a power cut) counts as failed, and the
                # install that works empties the record again.
                _hold_write(on_fail, hold_relax)  # hil-residual: a print-less write; its effect (the record) is host-tested
            _quiet_past_commit(log)                   # past here the romfs may be gone
            erased = True                             # from here on every failure reboots
            log.info("install: erasing %s (%d bytes) t=%d" % (target, slot_size, ticks_ms()))
            erase(target_off, slot_size)
            _prepare_slot(write, readback, slot_size, block, feed, floor, epoch)
            if not from_file:
                # ERASE FIRST, THEN OPEN THE DOWNLOAD -- see the commit-point comment above the loop:
                # a socket left open across a multi-second erase goes idle and drops.
                body, source, repr_marker = open_chain()  # hil-residual: witnessed transitively -- install.download / install.decrypt / install.full / install.delta are printed inside open_chain(), which every fleet (URL) leg reaches through this arm and the classic (file) legs through the one above; the audit is intraprocedural
            # ARM HERE -- as late as possible, and only once every allocating step is behind us:
            # the socket, the TLS session, the deflate window and the delta reader are all built,
            # and the write buffer was preallocated before the loop. What remains is flash writes
            # and streamed reads. Arming any earlier put an automatic collect inside the armed
            # window; measured, that bit the N6 between `install: readback` and the first block.
            #
            # Still the point of no return, which is what makes arming safe on stm32 where software
            # cannot disarm: every exit from here reboots (success -> the trial, retry-exhaustion ->
            # the other slot), and a reset clears the WWDG. Past this line WE own the device -- the app has
            # stopped and the target slot is erased -- so a park leaves a board mid-install that cannot
            # be reached remotely, and only a HARDWARE reset escapes a park (a soft timer does not
            # dispatch through one -- measured). Arms even when the app left openmv_wdt disabled;
            # never raises, because a board with no usable watchdog must still be able to update.
            if openmv_wdt is not None and openmv_wdt.arm_for_install():  # hil-residual: watchdog-arm for the write; witnessed by the log line below
                log.info("install: wdt armed for the install")  # hil-residual: only emitted when openmv_wdt.ARM_FOR_INSTALL is on, which is off by default -- no bench scenario reaches it, so it carries no marker
            log.info("install: writing %s" % target)
            _install_stream(source, write, readback, slot_size, block, feed,
                            progress, expect_sha, repr_marker, gc_collect, work,
                            counter=counter, floor=floor, primed=primed, epoch=epoch,
                            crypt=crypt, crypt_size=crypt_size, prepared=True)
            # Commit the write. On the XIP/ioctl ports this is rom_ioctl(5), the
            # WRITE_COMPLETE flush (mpremote's romfs deploy ends the same way): those
            # ports cache the final sub-page writes -- the trailer + arm markers -- and
            # lose them at reset without it. Block-device ports persist on writeblocks,
            # so complete() there is a no-op.
            complete()
            log.debug("install: committed slot")
            break  # hil-residual: bare break (success -> arm + reboot; witnessed by install.committed)
        except Exception as e:
            if body is not None:
                body.close()                          # closes whichever socket the body now owns
                body = None
                log.debug("install: retry cleanup")  # HIL path witness (socket closed before a retry)
            if not erased:
                # Nothing on flash has changed: a file image that would not open, decrypt, inflate
                # or stage its first chunk (on a small heap, a MemoryError) is a pre-flight failure
                # like a rejected manifest, and it raises to the app the same way -- /rom intact, the
                # app free to retry later -- rather than spending retries and rebooting for nothing.
                log.warning("install: failed before erase (%r)" % e)  # hil-residual: pre-erase file-chain failure; needs a heap too fragmented to stage the first chunk (measured on the M4 before this reorder, never on a passing run), so no marker can witness it
                raise  # hil-residual: bare re-raise to the app (pre-erase, /rom intact; the warning above is the only line on this arm)
            # A delta that fails the INTEGRITY check (not transport) can only fail the same
            # way again -- the patch does not describe the bytes we have. Demote the remaining
            # attempts to the full image instead of burning them on a repeat: one wasted slot
            # write instead of an install that can never succeed (and, across polls, a device
            # that re-picks the same delta forever). Transport failures keep the delta -- a
            # dropped link says nothing about the patch. A full image that fails it stops.
            if _stops(e, attempt, attempts, fmt, alt):
                log.error("install: FAILED after %d attempts (%r); rebooting to the other slot"
                          % (attempt + 1, e))             # %r: show the exception CLASS even when
                _reset()  # hil-residual: terminal reset to the surviving slot on retry exhaustion (witnessed by install.fallback + install.reboot)
            # The demote is its own line, not a retry's: a retry is the same image again, after
            # the link failed, and the fleet's corrupt leg (whose delta is tampered as well as
            # its full image) tells the two apart.
            if fmt == _DELTA_FORMAT and alt is not None and not _is_transport_error(e):  # hil-residual: demote gate (witnessed by install.demote on the corrupt leg, whose delta fails to inflate)
                image_url, wbits, enc = alt  # hil-residual: demote to the full rep (witnessed as above)
                fmt = "full"  # hil-residual: demote to full (witnessed as above)
                log.warning("install: delta failed integrity (%r); demoting to the full image" % (e,))
            else:
                log.error("install: attempt %d/%d failed (%r); retrying"   # its message is empty (a bare
                          % (attempt + 1, attempts, e))                    # deflate OSError) -> legible in the field
            if progress is not None:  # hil-residual: progress callback is unused on the bench (install() passes none), so this guard is False
                progress.reset()  # hil-residual: progress reset (callback unused on the bench)
    if from_file:
        import os  # hil-residual: the file arm past the commit; the classic (file) legs have no coverage UART
        kb = _backup()  # hil-residual: same arm
        try:  # hil-residual: same arm
            rec = kb.hold() if kb is not None else os.stat(_HOLD)   # the heap is free again  # hil-residual: same arm
        except OSError:  # hil-residual: same arm (no record, the usual case)
            rec = None  # hil-residual: same arm
    if rec or not from_file:
        _hold_write(b"", hold_relax)  # hil-residual: an image installed, so what failed before is forgotten; reached on the bench by the first install after a corrupt leg, which scores the install, not this (the removal is host-tested)
    log.info("install: installed + armed; rebooting into the trial")
    _reset()  # hil-residual: terminal reset into the trial on success (witnessed by install.armed + install.reboot)
