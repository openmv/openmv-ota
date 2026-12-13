"""``openmv_cloud.csi`` -- the async camera module, with OpenMV Live built in.

``openmv-ota project new --ota`` scaffolds this into ``app/lib/openmv_cloud/``;
it runs under MicroPython on the camera. To the app it IS the camera module: a
drop-in for the builtin ``csi`` (same constructor, same constants, every method
delegated), except ``snapshot()`` is async and OpenMV Live rides along invisibly.
The design rule is *async by default, machinery invisible* -- the app writes
normal camera code and never sees the relay:

    import asyncio
    from openmv_cloud import csi          # instead of: import csi

    csi0 = csi.CSI()
    csi0.reset()
    csi0.pixformat(csi.RGB565)            # constants pass through to the builtin
    csi0.framesize(csi.VGA)

    async def main():
        while True:
            img = await csi0.snapshot()   # the AsyncCSI pattern
            ...                           # the app's CV code, untouched
    asyncio.run(main())

Frame economics -- ZERO-COPY by design (heap fragmentation is the enemy on
MicroPython, so this module never allocates a frame-sized buffer):

* JPEG encoding uses ``img.to_jpeg()`` which converts IN PLACE, at *disposal*
  time -- on entry to the next ``snapshot()``, when the previous frame is being
  recycled anyway (exactly the builtin's lifecycle), or on an explicit
  :meth:`CSI.flush` (call it before deep sleep so the last frame isn't lost).
  The app's ``img`` is never touched while the app still owns it.
* Each stream owns ONE upload buffer, sized DYNAMICALLY to reality: the first
  flush allocates to that frame's size plus headroom (rounded to 4 KiB), and
  because the framesize is constant every following frame reuses it. It
  reallocates only when a frame doesn't fit (busier scene, bigger framesize)
  or the buffer has become 2x oversized (smaller framesize/quality) -- with
  headroom + hysteresis it converges fast, and then steady-state streaming
  allocates nothing frame-sized, ever. No JPEG math, no waste.
  (Pass a fixed ``bufsize=`` instead to cap it: oversize frames then drop with
  a one-time warning -- raise ``bufsize=`` or lower ``quality=``.)
* ``flush`` memcpys the in-place JPEG into that buffer -- sub-millisecond on
  these boards -- so the frame buffer is released IMMEDIATELY; the upload never
  gates the camera pipeline. While an upload is in flight flushes drop (the
  camera's fps is high, a fresh frame follows right after the send drains),
  and the WebSocket send is copy-free (a zero mask key is RFC-legal masking,
  so the buffer goes out unmodified).
* ``flush(img)`` therefore always CONSUMES the image. An app that wants to keep
  using an image after streaming it does its own out-of-place compress + copy
  *before* flushing -- the app controls its allocations, not this module.

Multi-camera and virtual streams: every :class:`CSI` owns one named
:class:`Stream` (name from ``cid``/``stream=``), and a board with several sensors
just creates several ``CSI`` objects. A :class:`Stream` can also be constructed
bare -- a *virtual* stream -- and fed any image via ``flush(img)``; create as
many as you like, each named by its ``stream`` argument:

    overlay = csi.Stream("overlay")       # annotated copies of the main view
    roi = csi.Stream("roi")               # a cropped detail stream
    ...
    overlay.flush(annotated); roi.flush(crop)   # each consumes its image

The module tracks every stream name; the OTA client reports :func:`streams` at
check-in and the response's per-stream grant
(``live.streams.<name>.camera_url/poll_url``) is stored via :func:`set_grant` --
each stream picks up its own URLs. One device credential covers every stream.

Board level: Live runs only where the firmware's cloud level is ``"full"``
(``openmv_ota.cloud_level()``). Elsewhere a :class:`CSI` is the plain camera --
``await snapshot()`` still works, but no stream is registered, no relay socket is
ever opened and the check-in reports no stream names -- and a bare
:class:`Stream` accepts ``flush()`` and drops it. On a "full" board whose
firmware caps Live (``_ota_config.LIVE_FRAMESIZE``, e.g. QQVGA on a small-RAM
camera), a bigger frame is downscaled inside ``to_jpeg`` before it is encoded.

Deep-sleep contract: a stream only uploads while the relay says someone is
watching (``start``/``stop``). ``csi0.live_active`` is the one-line sleep gate; a
waking camera asks "anyone watching?" for one HTTPS GET via :func:`poll_watch`
before deciding to stay up.

Like the OTA runtime, the pure logic here (WebSocket codec, handshake, URL
parsing, throttling, the control-message state machine, the stream registry) is
host-testable and the network/device entry points are exercised on hardware. The
WebSocket client is self-contained (MicroPython has none): RFC 6455, client
frames masked, text frames are relay control JSON, binary is never received
(viewers can't publish).

RAM BUDGET: this module runs inside your application, so its memory is your
memory. The JPEG path is zero-copy -- a ``memoryview`` over the encoder's buffer
and a single reused bytearray -- and every length declared by the far end is
checked against a ceiling before it can size an allocation. The ceilings are
yours to set; see ``openmv_cloud.configure()``.
"""

import binascii
import json
import os
import struct

from ._lib import _UA, _collect, _json_cost, _level, _open, _read_capped, _read_head, _split_url, limits

# The relay's own messages are a handful of values ({"type": "start"}, {"watch": true,
# "viewers": 3}, a few hundred bytes of heap parsed: _json_cost); a frame or /poll body that
# would take more is not one, and is refused before the parser builds anything of it.
_RELAY_COST = 2048

try:
    from openmv_log import log
except ImportError:               # host, or a build without the frozen logger
    class _NullLog:
        def debug(self, msg, *a):
            pass

        def info(self, msg, *a):
            pass

        def warning(self, msg, *a):
            pass

        def error(self, msg, *a):
            pass

    log = _NullLog()

# The relay rejects default library user-agents at the edge (Cloudflare bot
# protection) -- every request this module makes MUST carry a real UA.

_DEFAULT_FPS = 5                  # upload cap while watched; ~1-2 Mbit/s at VGA
_DEFAULT_STREAM = "0"
_RECONNECT_BACKOFF_S = 5
_EXHAUSTED_BACKOFF_S = 60  # after an out-of-memory failure: let the network stack free its buffers
_CLOSE_REPLACED = 1012            # relay: a newer camera socket took the room


def __getattr__(name):
    """Constant pass-through (PEP 562): ``csi.RGB565``, ``csi.VGA``, ... come
    straight from the builtin ``csi`` module, so this module is a drop-in import.
    Requires a MicroPython build with module-level ``__getattr__`` (PEP 562); on
    a port without it, re-export the constants explicitly instead."""
    import csi as _builtin
    return getattr(_builtin, name)


# --- the grant (module state; the OTA client refreshes it every check-in) ----

_grant = None


def set_grant(grant):
    """Store the ``live`` object from a check-in response (or None): a per-stream
    map of ready-made URLs sharing one device token. Called by the OTA client on
    every check-in, so the token renews long before its 24 h TTL; an app without
    the OTA loop can call it directly. Streams pick the new grant up on their
    next connect -- an in-flight connection keeps its (still valid) token."""
    global _grant
    # (an object, with an object of streams: the answer is the server's, or on a board that
    # does not verify TLS anyone's, and a list here ended the relay task for good)
    _grant = grant if isinstance(grant, dict) and isinstance(grant.get("streams"), dict) else None


def clear_grant():
    set_grant(None)


def _stream_grant(name):
    """This stream's ``{"camera_url", "poll_url"}`` from the current grant, or
    None (no grant yet / the server didn't grant this stream name)."""
    if not _grant:
        return None
    got = _grant["streams"].get(name)
    return got if isinstance(got, dict) else None


# --- the stream registry (what the OTA client reports at check-in) -------------

_streams = {}


def streams():
    """Every live stream name created so far -- the list the OTA client reports
    in the check-in so the server grants each stream its URLs."""
    return list(_streams)


def _live():
    """Whether this camera streams Live at all (its firmware's cloud level is "full")."""
    return _level() == "full"


def _on_checkin(resp):
    """Pull the ``live`` grant out of an OTA check-in response (pure). A camera without Live
    keeps none: the server may grant one, and holding it would only cost heap."""
    set_grant(resp.get("live") if _live() else None)


def _contribute():
    """The check-in fields this module adds: its live stream names (pure)."""
    return {"streams": streams()}


def _wire():  # pragma: no cover  (device: the openmv_ota runtime package)
    # Auto-wire into openmv_ota.run() so grants flow with zero app code. The
    # updater never imports us; we register into it (openmv_cloud -> openmv_ota).
    # On the host `import openmv_ota` is the CLI package (no seam) -> skipped.
    try:
        import openmv_ota
        openmv_ota.register_checkin(contribute=_contribute, on_response=_on_checkin,
                                    key="openmv_cloud.csi")
        openmv_ota.register_pressure(_relieve, key="openmv_cloud.csi")
        openmv_ota.register_quiet(_quiet, key="openmv_cloud.csi")
    except (ImportError, AttributeError):
        pass


_cams = []                 # every camera a CSI wraps, for _quiet before a reset
_CAMS_MAX = 4              # more sensors than any board has: the list never grows past this
_QUIET_SETTLE_MS = 50      # a sleep takes effect at the frame boundary: one slow frame, with margin


def _quiet(sleep_ms=None):
    """Before a reset (openmv_ota.quiet_all): put every camera to sleep so none is still
    streaming when the MCU resets -- a PAG7936 streaming through a reset latches its module's
    I2C level shifter and the camera stays dark until a power cycle. A sleep lands at the frame
    boundary, so wait one frame after. Returns how many cameras went to sleep."""
    n = 0
    for cam in _cams:
        try:
            cam.sleep(True)
        except Exception:
            continue
        n += 1
    if n:
        if sleep_ms is None:  # pragma: no cover  (device: time.sleep_ms)
            import time
            sleep_ms = time.sleep_ms
        sleep_ms(_QUIET_SETTLE_MS)
    return n



def _relieve(level):
    """The OTA check-in ran out of memory: close relay connections so their TLS buffers (~20 KiB
    each) are freed for it. ``level`` 0 closes only streams nobody is watching; 1 closes every
    one. Closed from synchronous code (the check-in is blocking), so the SOCKET is closed
    directly -- that frees the mbedTLS buffers at once; the relay task notices on its next
    read and reconnects after its backoff. Returns how many were closed."""
    from ._lib import _hard_close
    n = 0
    for stream in list(_streams.values()):
        w = stream._writer
        if w is None or (level < 1 and stream.live_active):
            continue
        _hard_close(w)
        stream._writer = None
        stream._session.streaming = False
        n += 1
    return n


def _register(stream):
    if stream.name in _streams:
        raise ValueError("stream name already in use: " + stream.name)
    _streams[stream.name] = stream


# --- WebSocket codec (pure; RFC 6455) ----------------------------------------

_OP_TEXT = 0x1
_OP_BINARY = 0x2
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA

# APPLICATION KEEPALIVE. A relay socket can die without a FIN ever reaching the camera (the relay
# redeploys, a NAT forgets the flow): the camera then reads a half-open connection forever and
# the room shows the camera offline until someone power-cycles it -- measured on all six bench
# boards after a relay redeploy. So every _KEEPALIVE_MS the camera sends a TEXT frame `ping`
# (the relay answers TEXT `pong` from setWebSocketAutoResponse, which neither wakes nor bills
# its Durable Object), and ANY inbound frame -- pong, a control message, a protocol ping --
# counts as the peer being alive. Only _SILENCE_MS of total silence (two keepalives missed)
# closes the socket and reconnects, so a relay that does not answer ping still works; it just
# gets reconnected after each silent stretch.
_KEEPALIVE_MS = 30000
_SILENCE_MS = 70000
# A write the relay hasn't taken in this long ends the session. Without a bound, one stalled
# drain (a big frame into a send buffer the network stopped emptying) held the frame "in
# flight" forever: every later frame dropped, the keepalive and pong writes queued behind it
# so nothing noticed, and the camera stayed "online" sending nothing until a restart.
_SEND_STALL_MS = 10000
_KEEPALIVE_TICK_MS = 5000          # how often the keepalive task checks the clock
# The whole keepalive frame, built once: FIN+TEXT, masked, length 4, zero mask key (see
# _frame_header), payload "ping". 10 bytes; sending it allocates nothing.
_KEEPALIVE_FRAME = b"\x81\x84\x00\x00\x00\x00ping"
_PONG = b"pong"
_TICKS_MASK = 0x3FFFFFFF           # MicroPython ticks wrap at 2**30


class _Liveness:
    """When to send the keepalive and when the relay has gone silent -- pure, fed an injected
    millisecond clock (wrap-safe masked differences, like _Throttle)."""

    def __init__(self, now, interval=_KEEPALIVE_MS, silence=_SILENCE_MS):
        self._interval, self._silence = interval, silence
        self._heard = self._sent = now

    def heard(self, now):
        """Any inbound frame: the peer is alive."""
        self._heard = now

    def due(self, now):
        """Time to send a keepalive? Marks it sent when it is."""
        if ((now - self._sent) & _TICKS_MASK) < self._interval:
            return False
        self._sent = now
        return True

    def dead(self, now):
        """Nothing at all inbound for the silence window."""
        return ((now - self._heard) & _TICKS_MASK) >= self._silence


def _handshake_key(rand16):
    """Sec-WebSocket-Key from 16 random bytes (b2a_base64 appends a newline)."""
    return binascii.b2a_base64(rand16)[:-1].decode()


def _split_token(path):
    """``(path_without_token, token)``.

    The relay's URLs carry `?token=` because a browser cannot put a header on a
    WebSocket. A device is not a browser: it can send Authorization, and should --
    a URL is the one place a credential is guaranteed to be written down, in proxy
    logs and in anything that records where a request went. The token is moved out
    of the URL here rather than in the URL the server mints, so an OLD device and a
    NEW one can be served by the same relay."""
    head, sep, query = path.partition("?")
    if not sep:
        return path, ""
    keep, token = [], ""
    for field in query.split("&"):
        if field.startswith("token="):
            token = field[6:]
        elif field:
            keep.append(field)
    return (head + "?" + "&".join(keep) if keep else head), token


def _handshake_request(host, path, key):
    path, token = _split_token(path)
    auth = "Authorization: Bearer %s\r\n" % token if token else ""
    return ("GET %s HTTP/1.1\r\n"
            "Host: %s\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "User-Agent: %s\r\n"
            "%s"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n" % (path, host, _UA, auth, key)).encode()


def _handshake_ok(status_line):
    """True iff the relay accepted the upgrade. We deliberately do NOT verify the
    Sec-WebSocket-Accept digest: it needs SHA-1 (absent from some MicroPython
    builds), and we already authenticate the *server* via TLS -- the digest only
    protects against cache confusion, which TLS rules out."""
    parts = status_line.split(None, 2)
    return len(parts) >= 2 and parts[0].startswith(b"HTTP/1.") and parts[1] == b"101"


def _encode_frame(opcode, payload, mask_key):
    """One client->server frame (FIN set) with REAL masking -- only used for tiny
    control replies (pong, <=125 bytes), where the per-byte Python XOR is fine.
    Frames go zero-copy via _frame_header instead. If a non-zero mask on large
    payloads is ever needed, vectorize the XOR with ulab (numpy-style math on
    bytearrays is available on the target boards) -- never this loop."""
    length = len(payload)
    if length < 126:
        head = struct.pack("!BB", 0x80 | opcode, 0x80 | length)
    elif length < 65536:
        head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, length)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, length)
    masked = bytearray(payload)
    for i in range(length):
        masked[i] ^= mask_key[i & 3]
    return head + mask_key + masked


def _decode_header(b0, b1):
    """``(fin, opcode, masked, len7)`` from the first two header bytes; ``len7`` of
    126/127 means an extended length follows (16/64-bit big-endian)."""
    return bool(b0 & 0x80), b0 & 0x0F, bool(b1 & 0x80), b1 & 0x7F


_ZERO_MASK = b"\x00\x00\x00\x00"


def _frame_header(opcode, length):
    """Header + zero mask key for a ZERO-COPY frame send: write this, then the
    payload unmodified. A zero mask key is valid RFC 6455 masking (the mask bit
    is set; XOR with zeros is the identity), and masking's purpose -- proxy
    cache poisoning -- is moot inside TLS. This is what lets a multi-KB JPEG
    memoryview go out with no frame-sized allocation (heap fragmentation).
    VERIFIED against the production relay (workerd, 2026-07-21): a 38 KB
    zero-mask frame delivered byte-identical. Re-verify if the relay is ever
    replaced by a non-workerd implementation."""
    if length < 126:
        head = struct.pack("!BB", 0x80 | opcode, 0x80 | length)
    elif length < 65536:
        head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, length)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, length)
    return head + _ZERO_MASK


# Room for the largest frame header (2 + 8 length bytes + the 4-byte mask key) in front of every
# frame in a stream's buffer, so header and payload go out as ONE contiguous write and the
# header is written in place -- no per-frame header object, no join.
_HDR = 14


def _put_frame_header(buf, end, opcode, length):
    """Write the :func:`_frame_header` for a ``length``-byte frame into ``buf`` so that it ENDS at
    ``end`` (where the payload starts); returns where it starts. Pure; allocates nothing."""
    if length < 126:
        start = end - 6
        buf[start + 1] = 0x80 | length
    elif length < 65536:
        start = end - 8
        buf[start + 1] = 0x80 | 126
        buf[start + 2] = length >> 8
        buf[start + 3] = length & 0xFF
    else:
        start = end - 14
        buf[start + 1] = 0x80 | 127
        for i in range(8):
            buf[start + 2 + i] = (length >> (56 - 8 * i)) & 0xFF
    buf[start] = 0x80 | opcode
    buf[end - 4:end] = _ZERO_MASK
    return start


# --- upload throttle (pure) ---------------------------------------------------

class _Throttle:
    """At most ``fps`` sends per second, measured with an injected millisecond
    clock (``time.ticks_ms`` on device). Uses a masked diff so tick wraparound
    (MicroPython ticks wrap at 2^30!) measures modular elapsed time."""

    def __init__(self, fps, ticks_ms):
        self._interval = 1000 // fps if fps > 0 else 0
        self._ticks = ticks_ms
        self._last = None

    def ready(self):
        if self._interval == 0:
            return True
        now = self._ticks()
        if self._last is not None and ((now - self._last) & 0x3FFFFFFF) < self._interval:
            return False
        self._last = now
        return True


# --- relay session state machine (pure) ---------------------------------------

class _Session:
    """Tracks what the relay told us. Fed decoded text frames; owns the single
    source of truth for "is anyone watching" so the stream, the sender task, and
    the app's sleep logic can't disagree."""

    def __init__(self):
        self.streaming = False

    def on_text(self, payload):
        """Apply one relay control message; returns its type (or None if the
        message is unparseable -- tolerated, the relay may grow new ones)."""
        if _json_cost(payload) > _RELAY_COST:
            return None
        try:
            kind = json.loads(payload)["type"]
        except (ValueError, KeyError, TypeError):
            return None
        if kind == "start":
            self.streaming = True
        elif kind == "stop":
            self.streaming = False
        return kind


def _fit_size(n):
    """Dynamic upload-buffer sizing: the frame size plus 1/8th headroom (scene
    jitter shouldn't trigger a realloc), rounded up to a 4 KiB boundary."""
    n += n >> 3
    return (n + 4095) & ~4095


# --- Stream: one live image stream ----------------------------------------------

class Stream:
    """One named live stream: the relay room ``{device}/{name}``.

    A :class:`CSI` owns one and feeds it automatically. Constructed bare it is a
    *virtual* stream -- the app pushes whatever images it likes (an annotated
    frame buffer, a cropped ROI, ...) with :meth:`flush`:

        overlay = csi.Stream("overlay")
        ...
        overlay.flush(annotated_img)   # consumes the image (in-place JPEG)

    ``encoder`` overrides frame encoding: a callable ``(img, quality) ->
    buffer``. The default JPEGs IN PLACE and returns a zero-copy memoryview of
    the image's own buffer; flush() then memcpys that view into the stream's
    preallocated ``bufsize`` buffer and the image is done with -- the fb
    recycles immediately, the upload runs from the stream's own memory.

    This relies on ``to_jpeg(quality=)`` encoding in place and ``.bytearray()``
    aliasing the image buffer rather than copying it. A port where either copies
    still works -- it just costs one extra frame-sized allocation per frame.
    """

    def __init__(self, name, quality=50, fps=_DEFAULT_FPS, encoder=None,
                 bufsize=None):
        self.name = name
        self._quality = quality
        self._fps = fps
        self._encoder = encoder or _default_encoder
        self._session = _Session()
        self._throttle = None         # created with the task (needs device clock)
        # bufsize=None (default): dynamic -- sized to the first frame + headroom,
        # regrown only on a bigger frame, so allocations converge to zero.
        # bufsize=int: a fixed cap, allocated once here; oversize frames drop.
        self._bufsize = bufsize
        self._buf = self._buf_mv = None
        if bufsize is not None:                  # the payload, after _HDR bytes of header room
            self._buf = bytearray(bufsize + _HDR)
            self._buf_mv = memoryview(self._buf)
        self._sending = False         # upload in flight: the buffer is untouchable
        self._frame = None            # latest-only mailbox: a view into _buf
        self._frame_event = None      # asyncio.Event, created with the task
        self._task = None
        self._dropped = 0             # fixed-cap mode: oversize frames (warned once)
        self._writer = None           # the relay connection while one is up (see _relieve)
        # No Live on this board: an inert stream. Never registered (the check-in reports no
        # names), no buffer, no task and no relay socket; flush() drops at once.
        self._off = not _live()
        if self._off:
            self._buf = None
            return
        _register(self)

    @property
    def live_active(self):
        """True while the relay says someone is watching (``start``..``stop``).
        The app's deep-sleep gate: don't sleep while True."""
        return self._session.streaming

    def flush(self, img):
        """Encode + queue ``img`` for upload NOW -- and CONSUME it: the default
        encoder JPEGs in place, then the result is memcpy'd into one of the
        stream's preallocated buffers, so the image (and its frame buffer) is
        free the moment this returns -- the upload NEVER gates the camera.
        An app that wants to keep using the image does its own out-of-place
        compress + copy before flushing. Only encodes while watched and under
        the fps cap, so an unwatched flush costs nothing and leaves ``img``
        untouched. Returns True iff the frame was queued (False also when the
        frame exceeds ``bufsize`` -- dropped with a one-time warning). Must be
        called with the asyncio loop running."""
        if self._off:
            return False
        self._ensure_started()
        if not self._session.streaming:
            return False
        if self._sending:             # upload in flight: drop -- the camera's fps
            return False              # is high, a fresher frame follows shortly
        if self._throttle is not None and not self._throttle.ready():
            return False
        view = self._encoder(img, self._quality)
        n = len(view)
        if self._bufsize is not None:            # fixed cap: never realloc
            if n > len(self._buf) - _HDR:
                self._dropped += 1
                if self._dropped == 1:
                    log.warning("live[%s]: frame dropped (%d bytes; raise bufsize= "
                                "or lower quality=)" % (self.name, n))
                return False
        elif self._buf is None or n + _HDR > len(self._buf) \
                or _fit_size(n + _HDR) < (len(self._buf) >> 1):
            # Dynamic: reallocate when the frame doesn't fit OR the buffer has
            # become 2x oversized for what the stream now produces (framesize or
            # quality dropped). Headroom + 4 KiB rounding + the 2x shrink
            # hysteresis mean this converges and then never runs again.
            self._buf = bytearray(_fit_size(n + _HDR))
            self._buf_mv = memoryview(self._buf)
        self._buf[_HDR:_HDR + n] = view   # memcpy: the image is free after this line
        self._frame = self._buf_mv[_HDR:_HDR + n]
        if self._frame_event is not None:
            self._frame_event.set()
        return True

    # -- internals ---------------------------------------------------------

    def _ensure_started(self):
        if self._task is None and not self._off:
            self._start()

    def _start(self):  # pragma: no cover  (device: spawns the network task)
        import asyncio
        from ._lib import _start_collector
        _start_collector()
        self._frame_event = asyncio.Event()
        self._throttle = _Throttle(self._fps, _ticks_ms)
        self._task = asyncio.create_task(_relay_task(self))

    def _take_frame(self):
        """The sender takes the mailbox view and the buffer becomes in-flight
        (flushes drop) until _release_inflight() -- torn-frame protection.
        asyncio is single-threaded and flush never awaits, so no races."""
        frame, self._frame = self._frame, None
        if frame is not None:
            self._sending = True
        if self._frame_event is not None:
            self._frame_event.clear()
        return frame

    def _release_inflight(self):
        self._sending = False


# --- CSI: the async camera, Live built in ---------------------------------------

class CSI:
    """The app's camera object -- a drop-in for the builtin ``csi.CSI`` that is
    async by default and feeds a :class:`Stream`, hands-free.

    Multi-camera boards create one per sensor; each gets its own stream. The
    stream name is ``stream=`` if given, else the ``cid`` (the builtin's sensor
    selector) as a string, else ``"0"``. The builtin's default cid is -1 ("the
    default sensor"); both a missing cid and -1 map to stream ``"0"``, so a
    single-camera app always gets the same stream name.

    Construction is cheap and network-silent; the machinery starts on the first
    ``await snapshot()``. Frames are encoded at DISPOSAL time: entering
    ``snapshot()`` recycles the previous frame (builtin semantics), which is the
    one safe moment for the in-place ``to_jpeg`` -- the app is done with it.
    Call :meth:`flush` before deep sleep so the final frame isn't lost.
    """

    def __init__(self, *args, cam=None, stream=None, quality=50, fps=_DEFAULT_FPS,
                 encoder=None, **kwargs):
        if cam is None:  # pragma: no cover  (device: needs real csi hardware)
            import csi as _builtin
            cam = _builtin.CSI(*args, **kwargs)
        self._cam = cam
        if cam not in _cams:           # quieted before any reset the runtime takes (_quiet);
            _cams.append(cam)          # bounded: a recreated camera never grows the list
            del _cams[:-_CAMS_MAX]
        if stream is None:
            cid = kwargs.get("cid", args[0] if args else -1)
            stream = _DEFAULT_STREAM if cid in (None, -1) else str(cid)
        self._stream = Stream(stream, quality=quality, fps=fps, encoder=encoder)
        self._pending = None          # the frame the app currently owns

    def __getattr__(self, name):
        # Everything we don't implement IS the wrapped camera -- reset(),
        # pixformat(), framesize(), ioctl(), ... the app treats us as the builtin.
        return getattr(self._cam, name)

    @property
    def stream(self):
        return self._stream

    @property
    def live_active(self):
        return self._stream.live_active

    async def snapshot(self, time=-1, frames=-1, image=None):
        """The AsyncCSI pattern: non-blocking capture, yielding to the scheduler
        until a frame is ready. On entry, the PREVIOUS frame is disposed into the
        live stream (encoded in place -- the app is done with it, exactly like
        the builtin recycling its frame buffer). Takes the builtin's keyword
        arguments by name rather than ``**kwargs``: a ``**kwargs`` parameter is a
        new dict on every call, and this runs once per frame."""
        import asyncio
        live = not self._stream._off      # no Live: the plain camera, nothing held back
        if live:
            self._stream._ensure_started()
            pending, self._pending = self._pending, None
            if pending is not None:
                self._stream.flush(pending)
        while True:
            img = self._cam.snapshot(time=time, frames=frames, image=image, blocking=False)
            if img is not None:
                if live:
                    self._pending = img
                return img
            await asyncio.sleep_ms(0)  # type: ignore[attr-defined]

    def flush(self):
        """Dispose the last snapshot into the live stream immediately (consumes
        it -- don't use the image afterwards). Call before deep sleep, or when
        the app stops calling snapshot() for a while. Returns True iff a frame
        was queued."""
        pending, self._pending = self._pending, None
        if pending is None:
            return False
        return self._stream.flush(pending)


# Live frame sizes a firmware may cap at (_ota_config.LIVE_FRAMESIZE) -- the host's
# boards.LIVE_FRAMESIZES, pinned equal by the tests.
_FRAMESIZES = {"QQVGA": (160, 120), "QVGA": (320, 240), "VGA": (640, 480)}
_cap = 0                          # (w, h) cap, None for none; 0 = not read yet


def _live_cap():
    """The firmware's Live frame-size cap as ``(w, h)``, or None (no stamp, an unknown
    name, or no ``_ota_config``: no cap). Read once and cached."""
    global _cap
    if _cap == 0:
        try:
            import _ota_config
            _cap = _FRAMESIZES.get(getattr(_ota_config, "LIVE_FRAMESIZE", None))
        except ImportError:
            _cap = None
    return _cap


def _scale_for(w, h, cap):
    """The one factor, for both axes (aspect kept), that fits a ``w`` x ``h`` frame inside
    ``cap``; None when it already fits (no cap, or a frame no bigger). Pure."""
    if not cap or w <= 0 or h <= 0:
        return None
    s = min(cap[0] / w, cap[1] / h)
    return s if s < 1 else None


def _default_encoder(img, quality):
    # In-place JPEG, then a zero-copy view of the image's own buffer: the ONLY
    # allocation is the memoryview object itself, never a frame-sized buffer.
    # Bigger than the firmware's Live cap: to_jpeg scales while it encodes. Its
    # scaled intermediate lives in the firmware's frame-buffer allocator, not the
    # GC heap, and the result still lands in place. If scaling fails (that
    # allocator is full) the frame goes out unscaled and scaling stays off for
    # this boot -- Live must never raise into the app's snapshot(), nor retry a
    # failing allocation every frame.
    global _cap
    s = _scale_for(img.width(), img.height(), _live_cap())
    if s is not None:
        try:
            return memoryview(img.to_jpeg(quality=quality, x_scale=s, y_scale=s).bytearray())
        except (MemoryError, OSError, ValueError) as e:
            _cap = None
            log.warning("live: frame not scaled (%s); sending full size" % repr(e))
    return memoryview(img.to_jpeg(quality=quality).bytearray())


def _ticks_ms():  # pragma: no cover  (device)
    import time
    return time.ticks_ms()


# --- the wake-cycle check (deep sleep) -----------------------------------------

def parse_poll_response(body):
    """``(watch, viewers)`` from a relay /poll body -- pure, for host tests.

    Raises ``OSError`` on a body that is not the relay's answer, which is the one failure
    :func:`poll_watch` documents: a wake cycle that catches OSError ("sleep, retry next wake")
    must not be killed by a captive portal's HTML, a truncated body, ``[]``, or a body the heap
    could not hold parsed."""
    if _json_cost(body) > _RELAY_COST:
        raise OSError("poll: malformed reply")
    try:
        obj = json.loads(body)
        return bool(obj["watch"]), int(obj.get("viewers", 0))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError,
            MemoryError):
        raise OSError("poll: malformed reply")


async def poll_watch(stream=_DEFAULT_STREAM, grant=None):  # pragma: no cover  (device)
    """One HTTPS GET to the relay: is anyone waiting to watch ``stream``? For the
    deep-sleep wake cycle -- far cheaper than a TLS+WebSocket upgrade when the
    answer is almost always "no, sleep". Returns ``(watch, viewers)``; raises
    OSError on network failure (wake logic should treat that as "sleep, retry
    next wake")."""
    try:
        # a grant handed in is the caller's, unchecked: any shape that is not one is the
        # documented OSError, not a KeyError that ends a wake loop catching OSError
        entry = (grant.get("streams") or {}).get(stream) if grant else _stream_grant(stream)
        if not entry:
            return False, 0
        tls, host, port, path = _split_url(entry["poll_url"])
    except (AttributeError, KeyError, TypeError, ValueError, IndexError):
        raise OSError("poll: malformed grant")
    reader, writer = await _open(host, port, tls)
    try:
        # HTTP/1.0 so no proxy can chunk the reply (see openmv_ota's check-in)
        writer.write(("GET %s HTTP/1.0\r\nHost: %s\r\nUser-Agent: %s\r\n"
                      "Connection: close\r\n\r\n" % (path, host, _UA)).encode())
        await _drain(writer)
        status = await _read_head(reader)       # the headers read and skipped, bounded
        if b" 200 " not in status and not status.rstrip().endswith(b" 200"):
            raise OSError("poll: HTTP %s" % status)
        try:
            body = await _read_capped(reader, limits.resp_max)
        except MemoryError:                      # a reply inside the cap, on a heap that is not:
            raise OSError("poll: reply too large for the heap")   # the wake loop catches OSError
        return parse_poll_response(body)
    finally:
        writer.close()
        await writer.wait_closed()


# --- device network plumbing (exercised on hardware, not host) -----------------

async def _ws_connect(url):  # pragma: no cover
    """Open + upgrade a relay WebSocket; returns ``(reader, writer)``. The upgrade is bounded
    like every relay write (_SEND_STALL_MS): a relay that never answers fails the attempt
    rather than parking the stream's task, and a failed attempt closes its socket outright."""
    import asyncio
    from ._lib import _hard_close
    tls, host, port, path = _split_url(url)
    reader, writer = await _open(host, port, tls)

    async def upgrade():
        writer.write(_handshake_request(host, path, _handshake_key(os.urandom(16))))
        await writer.drain()
        status = await _read_head(reader)       # the headers drained, bounded, frames left
        if not _handshake_ok(status):
            raise OSError("relay refused upgrade: %s" % status)
    try:
        await asyncio.wait_for_ms(upgrade(), _SEND_STALL_MS)
    except asyncio.TimeoutError:
        _hard_close(writer)
        raise OSError("relay upgrade stalled for %d s" % (_SEND_STALL_MS // 1000))
    except BaseException:
        _hard_close(writer)
        raise
    return reader, writer


async def _ws_recv(reader):  # pragma: no cover
    """One relay->camera frame: ``(opcode, payload)``. Server frames are never
    masked (RFC 6455); extended lengths per _decode_header."""
    head = await reader.readexactly(2)
    _fin, opcode, _masked, len7 = _decode_header(head[0], head[1])
    if len7 == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif len7 == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    else:
        length = len7
    if length > limits.frame_max:
        # Refuse rather than allocate: `length` is a 64-bit field straight off
        # the wire. The relay task turns this into a reconnect.
        raise OSError("relay frame of %d bytes exceeds %d"
                      % (length, limits.frame_max))
    return opcode, await reader.readexactly(length) if length else b""


async def _drain(writer):  # pragma: no cover  (device: asyncio streams)
    """``writer.drain()``, bounded by _SEND_STALL_MS: a stall raises, which ends the session
    (logged, then a reconnect) instead of hanging it."""
    import asyncio
    try:
        await asyncio.wait_for_ms(writer.drain(), _SEND_STALL_MS)
    except asyncio.TimeoutError:
        raise OSError("relay send stalled for %d s" % (_SEND_STALL_MS // 1000))


def _relay_backoff(e):
    """How long to wait before the next relay connect after failing with ``e``. Out of memory
    (``OSError(ENOMEM)`` or a MemoryError) waits longer: on the WINC1500 it means the module is
    out of buffers, and a fresh TLS handshake every few seconds keeps it that way -- while the
    check-in, which needs the same buffers, is what gets the device out (see openmv_ota's
    _exhausted_step)."""
    if isinstance(e, MemoryError) or (isinstance(e, OSError) and bool(e.args)
                                       and e.args[0] in (12, -12)):
        return _EXHAUSTED_BACKOFF_S
    return _RECONNECT_BACKOFF_S


def _loud_reconnect(streak):
    """Whether the ``streak``-th consecutive relay failure is worth a WARNING (the first of a
    streak) or only DEBUG (the rest). The OTA logger's warnings now reach the cloud console
    (``logs.enable``), and a relay that cannot connect retries every few seconds per stream --
    a WARNING each time would fill the console's ring and the datalake outbox with the same
    line during exactly the outage whose other lines matter."""
    return streak == 1


async def _relay_task(stream):  # pragma: no cover
    """The background machinery: one task per Stream. Waits for this stream's
    grant, holds the relay socket, forwards control messages into the session,
    and pushes the freshest flushed frame while watched. Reconnects forever with
    backoff -- the app never sees a network error, just live_active staying
    False."""
    import asyncio
    streak = 0                                   # consecutive failures since the last connect
    reader = writer = None
    while True:
        pause = _RECONNECT_BACKOFF_S
        entry = _stream_grant(stream.name)
        if not entry:
            await asyncio.sleep(_RECONNECT_BACKOFF_S)
            continue
        try:
            reader, writer = await _ws_connect(entry["camera_url"])
            stream._writer = writer               # reachable by _relieve (check-in priority)
            streak = 0
            log.info("live[%s]: connected to relay" % stream.name)
            await _pump(stream, reader, writer)
        except Exception as e:
            streak += 1
            say = log.warning if _loud_reconnect(streak) else log.debug
            say("live[%s]: %s; reconnecting" % (stream.name, repr(e)))
            pause = _relay_backoff(e)
        stream._writer = None
        reader = writer = None                   # drop the dead connection's objects...
        stream._session.streaming = False        # a dead socket streams to no one
        _collect()                               # ...and reclaim them before the next handshake
        await asyncio.sleep(pause)


async def _pump(stream, reader, writer):  # pragma: no cover
    """Run the receive, send and keepalive halves until the socket dies. Sub-tasks: recv
    (control messages, ping/pong, close), send (frames as the mailbox fills) and keep (the
    application keepalive -- see _KEEPALIVE_MS -- and the send-stall check).

    A frame goes out with NO copy and no per-frame timer: its header is written in place in
    front of the payload (``_put_frame_header``) and the two leave as one slice straight to
    the socket (``_lib._write_all``). ``writer.write`` copies whatever TLS did not take at once
    -- everything past the first ~4 KiB record of a larger JPEG, every frame -- and
    ``wait_for`` costs ~0.5 KiB a call. A send that stops moving for _SEND_STALL_MS is caught
    by keep instead. ``writing`` keeps the halves from interleaving
    their writes: one frame (or keepalive, or pong) on the socket at a time."""
    import asyncio
    import time
    from ._lib import _hard_close, _write_all
    live = _Liveness(_ticks_ms())
    silent = [False]
    failed = [None]                              # what killed the send or keepalive half
    writing = [False]                            # a write is on the socket: the others wait
    stall = [0]                                  # ticks_ms by when the frame in flight must be out

    def ends_session(half):
        # A half that raises must end the session, not die as an unretrieved task while recv
        # holds the socket open: the camera then looks connected and never streams, and the
        # error reaches no one. Record it and stop recv; the reconnect loop logs it.
        async def run():
            try:
                await half()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                failed[0] = e
                recv_t.cancel()
        return run

    async def turn():
        while writing[0]:
            await asyncio.sleep_ms(5)
        writing[0] = True

    async def recv():
        while True:
            opcode, payload = await _ws_recv(reader)
            live.heard(_ticks_ms())              # ANY frame is liveness
            if opcode == _OP_TEXT:
                if payload != _PONG:             # the keepalive answer carries nothing else
                    stream._session.on_text(payload)
            elif opcode == _OP_PING:
                await turn()
                try:
                    writer.write(_encode_frame(_OP_PONG, payload, os.urandom(4)))
                    await _drain(writer)
                finally:
                    writing[0] = False
            elif opcode == _OP_CLOSE:
                return

    async def send():
        while True:
            await stream._frame_event.wait()
            frame = stream._take_frame()
            if frame is not None and stream._session.streaming:
                try:
                    n = len(frame)
                    start = _put_frame_header(stream._buf, _HDR, _OP_BINARY, n)
                    await turn()
                    stall[0] = time.ticks_add(time.ticks_ms(), _SEND_STALL_MS)
                    await _write_all(writer, stream._buf_mv[start:_HDR + n])
                finally:
                    stall[0] = 0
                    writing[0] = False
                    stream._release_inflight()
            elif frame is not None:
                stream._release_inflight()

    async def keep():
        while True:
            await asyncio.sleep_ms(_KEEPALIVE_TICK_MS)
            now = _ticks_ms()
            if live.dead(now):
                silent[0] = True
                _hard_close(writer)              # frees the TLS buffers NOW, not at the next GC
                recv_t.cancel()                  # recv is parked on a half-open read
                return
            if stall[0] and time.ticks_diff(now, stall[0]) > 0:
                # the frame in flight stopped moving: end the session (a reconnect follows)
                raise OSError("relay send stalled for %d s" % (_SEND_STALL_MS // 1000))
            if not writing[0] and live.due(now):
                writing[0] = True
                try:
                    writer.write(_KEEPALIVE_FRAME)
                    await _drain(writer)
                finally:
                    writing[0] = False

    recv_t = asyncio.create_task(recv())
    send_t = asyncio.create_task(ends_session(send)())
    keep_t = asyncio.create_task(ends_session(keep)())
    try:
        await recv_t                             # the relay closing ends the session
    except asyncio.CancelledError:
        if failed[0] is not None:
            raise failed[0]                      # the half that died, for the reconnect log
        if not silent[0]:
            raise                                # somebody cancelled US: let it through
        raise OSError("relay silent for %d s" % (_SILENCE_MS // 1000))
    finally:
        send_t.cancel()
        keep_t.cancel()
        # A stalled socket may never finish a graceful close either: close it outright, which
        # frees its TLS buffers at once (as keep() does for a silent relay).
        _hard_close(writer)


# Wire into openmv_ota last: _wire() names functions defined further down.
_wire()
