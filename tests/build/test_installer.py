"""Host tests for the device OTA installer's pure logic.

The installer ships in the romfs as source and is ``exec``'d into RAM on-device, so
here it's loaded the same way -- read + ``exec`` at its real path -- which both
exercises the pure helpers and lets coverage measure the file. The device entry
points (``run`` / ``_open`` / ``_connect``) need socket/ssl/vfs and are
``pragma: no cover`` (the QEMU suite drives the exec-into-RAM + clean-failure path).
"""

import importlib.util
from pathlib import Path

import pytest

# Load the installer the way coverage can measure it: a real file-based import (raw
# exec of the source isn't tracked because data/ is not a package). On-device the same
# file is read + exec'd into RAM by openmv_ota.install().
_SRC = (Path(__file__).resolve().parents[2]
        / "src/openmv_ota/build/device/openmv_ota/data/installer.py")
# The dotted name must live under "openmv_ota" so --cov=openmv_ota measures the file.
_spec = importlib.util.spec_from_file_location("openmv_ota._installer_under_test", str(_SRC))
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)


def inst(name):
    return getattr(_mod, name)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The host has no ticks_ms and no sleep_ms: a clock that a sleep advances, so a wait
    takes its time and the download's rate floor is measured as it is on a camera."""
    now = [0]
    assert _mod.sleep_ms(5) is None and _mod.ticks_ms() == 0     # the host's own: no-ops
    monkeypatch.setattr(_mod, "ticks_ms", lambda: now[0])
    monkeypatch.setattr(_mod, "sleep_ms", lambda ms: now.__setitem__(0, now[0] + ms))
    return now


# --- PENDING marker is pinned to the canonical one --------------------------

def test_pending_marker_matches_status_module():
    from openmv_ota.ota import status
    assert inst("PENDING") == status.PENDING
    assert len(inst("PENDING")) == inst("MARKER_SIZE") == 16
    assert (inst("REPR_FULL"), inst("REPR_DELTA")) == (status.REPR_FULL, status.REPR_DELTA)
    assert inst("_REPR_OFF") == status.REPR_OFFSET


def test_ab_constants_match_boot_and_host():
    """The installer WRITES what boot.py READS. These three copies of the layout (host
    builder, installer, boot.py) exist because the device modules cannot import the host
    package, so drift is only caught here."""
    from openmv_ota.ota import rollback, status

    import tests.build.test_device_boot as boot_test        # noqa: PLC0415  (the frozen boot.py)
    B = boot_test.B
    assert (inst("_COUNTER_OFF"), inst("_COUNTER_LEN")) == (
        status.COUNTER_OFFSET, status.COUNTER_SIZE) == (B._COUNTER_OFF, B._COUNTER_LEN)
    assert inst("_ROLLBACK_ENTRY") == rollback.ENTRY_SIZE == B._ROLLBACK_ENTRY
    assert inst("_encode_counter")(9) == status.encode_counter(9)
    assert inst("_install_counter")(status.encode_counter(9).rjust(
        status.COUNTER_OFFSET + status.COUNTER_SIZE, b"\xff")) == 9
    assert inst("_install_counter")(b"\xff" * 80) is None    # blank -> unknown
    assert inst("_install_counter")(b"\xff" * 4) is None     # too short -> unknown
    torn = bytearray(b"\xff" * 80)
    torn[status.COUNTER_OFFSET:status.COUNTER_OFFSET + 4] = b"\x05\x00\x00\x00"
    assert inst("_install_counter")(bytes(torn)) is None     # value written, check not


def test_rollback_floor_of_mirrors_boot_and_host():
    """The installer reads the floor off both slots to carry the max forward; boot.py reads it
    to reject a downgrade. Same sector, three decoders -- pin them together."""
    from openmv_ota.ota import rollback

    import tests.build.test_device_boot as boot_test        # noqa: PLC0415
    sector = bytearray(b"\xff" * 4096)
    sector[0:16] = rollback.encode_entry(0x01000000)
    sector[16:32] = rollback.encode_entry(0x01020000)
    sector[32:36] = b"\x05\x00\x00\x00"                     # a torn entry: ignored, not trusted
    assert (inst("_rollback_floor_of")(bytes(sector))
            == boot_test.B._rollback_floor_of(bytes(sector))
            == rollback.floor_of(sector) == 0x01020000)
    # 64-bit: an account's publish counter has no reason to fit in 32 bits
    wide = bytearray(b"\xff" * 4096)
    wide[0:16] = rollback.encode_entry(1 << 40)
    assert (inst("_rollback_floor_of")(bytes(wide))
            == boot_test.B._rollback_floor_of(bytes(wide))
            == rollback.floor_of(wide) == 1 << 40)
    assert inst("_rollback_floor_of")(b"\xff" * 4096) == 0        # blank -> no floor
    assert inst("_rollback_floor_of")(b"\xff" * 4) == 0           # shorter than one entry
    from openmv_ota.ota import status
    assert (inst("_FLOOR_OFF"), inst("_EPOCH_OFF")) == (status.FLOOR_OFFSET, status.EPOCH_OFFSET)
    assert (boot_test.B._FLOOR_OFF, boot_test.B._EPOCH_OFF) == (inst("_FLOOR_OFF"), inst("_EPOCH_OFF"))


def test_slot_table_mirrors_boot():
    import tests.build.test_device_boot as boot_test        # noqa: PLC0415
    B = boot_test.B

    for partition, front in ((8192, 0), (8192, 8192), (8192, 4096), (12288, 4096)):
        ob = B.OtaBoot(None, None, None, None, partition, front, 4096, 0, {}, 0)
        assert inst("_slot_table")(partition, front) == ob._slots()


@pytest.mark.parametrize("running,counters,expect", [
    # the normal case: never the running slot, whatever the counters say
    ("A", {"A": 5, "B": 4}, ("B", 6)),
    ("B", {"A": 4, "B": 5}, ("A", 6)),
    # ...INCLUDING when the running slot somehow looks older -- exclusion beats ordering,
    # because overwriting the image we are executing is the one unrecoverable move.
    ("A", {"A": 1, "B": 9}, ("B", 10)),
    # no running slot (recovery): fall back to the oldest, unreadable counting as oldest
    (None, {"A": 5, "B": 4}, ("B", 6)),
    (None, {"A": None, "B": 4}, ("A", 5)),
    (None, {"A": 4, "B": None}, ("B", 5)),
    (None, {"A": None, "B": None}, ("B", 1)),   # nothing to order by -> defined, not incidental
    (None, {"A": 4, "B": 4}, ("B", 5)),         # tie -> last listed
])
def test_install_target_never_picks_the_running_slot(running, counters, expect):
    slots = inst("_slot_table")(8192, 4096)
    name, off, size, counter = inst("_install_target")(slots, running, counters)
    assert (name, counter) == expect
    assert (off, size) == ((0, 4096) if name == "A" else (4096, 4096))


def test_install_target_in_single_mode_is_the_only_slot():
    """SINGLE mode's whole price: the target IS the running image. The counter still advances,
    so a device that later gains a second slot orders correctly."""
    slots = inst("_slot_table")(8192, 0)
    assert inst("_install_target")(slots, "A", {"A": 3}) == ("A", 0, 8192, 4)


def test_install_counter_outranks_an_unreadable_neighbour():
    """max(existing)+1, not other+1: the new image must sort above a slot whose counter we
    could not read, or a torn counter on the OTHER slot could outrank a good install."""
    slots = inst("_slot_table")(8192, 4096)
    assert inst("_install_target")(slots, "A", {"A": 7, "B": None})[3] == 8


def test_install_stream_writes_repr_marker():
    from openmv_ota.ota import status
    block, front = 4096, 3 * 4096
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    so = front - 2 * block                                # status sector base
    ro = so + status.REPR_OFFSET
    flash = _run_install(bytes(image), front, block, repr_marker=inst("REPR_DELTA"))
    assert flash.mem[so:so + 16] == inst("PENDING")       # armed
    assert flash.mem[ro:ro + 16] == status.REPR_DELTA     # rep recorded beside pending
    # no repr_marker -> the slot has none (a factory image looks like this)
    flash2 = _run_install(bytes(image), front, block)
    assert flash2.mem[ro:ro + 16] == b"\xff" * 16


# --- _parse_url -------------------------------------------------------------

@pytest.mark.parametrize(("url", "expect"), [
    ("https://example.com/a/b.gz", ("example.com", 443, "/a/b.gz")),
    ("https://example.com", ("example.com", 443, "/")),
    ("https://h:8443/x", ("h", 8443, "/x")),
    ("https://pub.r2.dev/o.img.gz?X-Amz-Sig=abc&y=1",
     ("pub.r2.dev", 443, "/o.img.gz?X-Amz-Sig=abc&y=1")),  # query preserved
])
def test_parse_url_ok(url, expect):
    assert inst("_parse_url")(url) == expect


@pytest.mark.parametrize("url", [
    "http://example.com/x",        # plaintext refused
    "ftp://example.com/x",
    "example.com/x",
    "https://:443/x",              # no host
    "https://h:notaport/x",       # bad port
])
def test_parse_url_rejects(url):
    with pytest.raises(ValueError):
        inst("_parse_url")(url)


@pytest.mark.parametrize(("manifest_url", "rep_url", "expect"), [
    # relative filename -> resolved against the manifest's own URL (the default)
    ("https://dl.x.io/fw/N6-manifest.bin", "N6-ota.img.gz",
     "https://dl.x.io/fw/N6-ota.img.gz"),
    ("https://dl.x.io/fw/N6-manifest.bin", "./N6-ota.delta.gz",
     "https://dl.x.io/fw/N6-ota.delta.gz"),
    # absolute https -> used as-is (an off-host CDN)
    ("https://dl.x.io/fw/N6-manifest.bin", "https://cdn.y.io/a.gz",
     "https://cdn.y.io/a.gz"),
])
def test_resolve_url(manifest_url, rep_url, expect):
    assert inst("_resolve_url")(manifest_url, rep_url) == expect


# --- request line + status + small parsers ----------------------------------

def test_request_bytes():
    req = inst("_request_bytes")("h.io", 443, "/o.gz")
    assert req.startswith(b"GET /o.gz HTTP/1.1\r\n")
    assert b"Host: h.io\r\n" in req
    assert b"Connection: close\r\n" in req and req.endswith(b"\r\n\r\n")


def test_request_bytes_nondefault_port_in_host():
    assert b"Host: h.io:8443\r\n" in inst("_request_bytes")("h.io", 8443, "/o")


@pytest.mark.parametrize(("line", "code"), [
    (b"HTTP/1.1 200 OK\r\n", 200), (b"HTTP/1.0 301 Moved\r\n", 301),
    (b"HTTP/1.1 404 Not Found", 404)])
def test_parse_status_ok(line, code):
    assert inst("_parse_status")(line) == code


@pytest.mark.parametrize("line", [b"\r\n", b"garbage\r\n", b"HTTP/1.1 nope OK\r\n"])
def test_parse_status_bad(line):
    with pytest.raises(ValueError):
        inst("_parse_status")(line)


@pytest.mark.parametrize(("code", "is_r"), [
    (301, True), (302, True), (303, True), (307, True), (308, True),
    (200, False), (304, False), (400, False)])
def test_is_redirect(code, is_r):
    assert inst("_is_redirect")(code) is is_r


@pytest.mark.parametrize(("line", "size"), [
    (b"1a\r\n", 0x1a), (b"1A3F\r\n", 0x1a3f), (b"ff;name=x\r\n", 0xff), (b"0\r\n", 0)])
def test_chunk_size_ok(line, size):
    assert inst("_chunk_size")(line) == size


def test_chunk_size_empty():
    with pytest.raises(ValueError):
        inst("_chunk_size")(b";ext\r\n")


def test_is_blank():
    assert inst("_is_blank")(b"\xff" * 8) is True
    assert inst("_is_blank")(b"\xff\x00\xff") is False
    assert inst("_is_blank")(b"") is True


# --- _clamp_to: the XIP tail guard ------------------------------------------
#
# This arithmetic is what keeps every memory-mapped alias clear of the last bytes of the
# partition. Getting it wrong in one direction re-opens a SILENT BRICK (a bulk read that
# reaches the end of an STM32H7 QUADSPI wedges the peripheral and the board just stops
# mid-install); in the other it stops verifying the tail of every slot. Hence unit tests
# rather than trusting a hardware run to notice.

@pytest.mark.parametrize("off,n,end,want", [
    (0, 4096, 8 << 20, 4096),                 # nowhere near the end: untouched
    ((8 << 20) - 4096 - 512, 4096, (8 << 20) - 512, 4096),   # ends exactly ON the guard: untouched
    ((8 << 20) - 4096, 4096, (8 << 20) - 512, 3584),         # the final block: shortened
    ((8 << 20) - 16, 16, (8 << 20) - 512, 0),                # wholly inside the guard: nothing
    ((8 << 20) - 512, 512, (8 << 20) - 512, 0),              # starts exactly at the guard
    (0, 0, 8 << 20, 0),
])
def test_clamp_to(off, n, end, want):
    assert inst("_clamp_to")(off, n, end) == want


def test_clamp_to_never_reaches_the_guarded_tail():
    """The property that actually matters: no (off, n) can produce a range crossing ``end``."""
    end = 4096 - 512
    for off in range(0, 4096, 7):
        n = inst("_clamp_to")(off, 4096 - off, end)
        assert n >= 0
        assert off + n <= end or n == 0


# --- _Reader ----------------------------------------------------------------

def _recv_of(*pieces):
    """A recv(n) callable that hands back successive pieces, then EOF."""
    it = iter(pieces)

    def recv(_n):
        return next(it, b"")
    return recv


def _into(recv):
    """Adapt a ``recv(n) -> bytes | None`` script (the shape these tests are written in) to the
    ``readinto(mv) -> n | None`` the reader takes from the socket: ``b''`` -> 0 (EOF), ``None`` ->
    None (nothing yet), and a piece larger than the space left is handed over across calls."""
    left = [b""]

    def readinto(mv):
        d = left[0] or recv(len(mv))
        if d is None:
            return None
        k = min(len(d), len(mv))
        mv[:k] = d[:k]
        left[0] = d[k:]
        return k
    return readinto


def _R(recv, **kw):
    return inst("_Reader")(_into(recv), **kw)


def test_reader_readline_across_recvs():
    r = _R(_recv_of(b"HTTP/1.1 ", b"200 OK\r\nX: 1\r\n\r\n"))
    assert r.readline() == b"HTTP/1.1 200 OK\r\n"
    assert r.readline() == b"X: 1\r\n"
    assert r.readline() == b"\r\n"


def test_reader_readline_eof_without_newline():
    r = _R(_recv_of(b"tail-no-newline"))
    assert r.readline() == b"tail-no-newline"
    assert r.readline() == b""


def test_reader_readline_too_long():
    r = _R(_recv_of(b"x" * 9000))
    with pytest.raises(ValueError):
        r.readline(limit=8192)


def test_reader_read_exact_and_some():
    r = _R(_recv_of(b"abcdef", b"ghij"))
    assert r.read_exact(4) == b"abcd"
    assert r.read_some(100) == b"ef"      # only the buffered remainder
    assert r.read_exact(4) == b"ghij"


def test_reader_read_exact_eof():
    r = _R(_recv_of(b"ab"))
    with pytest.raises(ValueError):
        r.read_exact(4)


def test_reader_read_some_eof_returns_empty():
    r = _R(_recv_of())
    assert r.read_some(10) == b""


def test_reader_feeds_while_waiting_then_reads():
    # main-thread progress-fed recv: a non-blocking recv returns None until data arrives, feeding each
    # slice -- no select.poll(), no relax(); the feed cadence is driven from the loop itself
    fed = []
    seq = iter([None, None, None, b"payload"])
    r = _R(lambda _n: next(seq), feed=lambda: fed.append(1))
    assert r.read_exact(7) == b"payload"       # 3 no-data slices then the recv that returns data
    assert len(fed) == 4                        # fed each slice incl. the one that read data


def test_reader_would_block_none_then_data():
    # a non-blocking recv returns None while no data has arrived; the reader must keep feeding, not EOF
    seq = iter([None, None, b"hi"])
    fed = []
    r = _R(lambda _n: next(seq), feed=lambda: fed.append(1))
    assert r.read_exact(2) == b"hi"
    assert len(fed) == 3                        # fed on each no-data slice before data arrived


def test_reader_eof_returns_false():
    # a non-blocking recv of b'' is a real EOF -> _fill returns False
    r = _R(_recv_of(), feed=lambda: None)
    assert r.read_some(5) == b""


def test_reader_recv_eagain_then_data():
    # some ports RAISE OSError(EAGAIN) instead of returning None; treat as would-block, keep going
    state = {"n": 0}

    def recv(_n):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError(11)                  # EAGAIN
        return b"ok"
    r = _R(recv, feed=lambda: None)
    assert r.read_exact(2) == b"ok"


def test_reader_recv_oserror_propagates():
    # a non-would-block OSError (e.g. ECONNRESET) is a real failure -> propagate (install -> golden)
    def recv(_n):
        raise OSError(104)                     # ECONNRESET
    r = _R(recv, feed=lambda: None)
    with pytest.raises(OSError):
        r.read_exact(1)


def test_reader_dead_link_trips_after_timeout():
    # a link that never produces data feeds until _SOCK_TIMEOUT, then raises (-> clean install -> golden)
    r = _R(lambda _n: None, feed=lambda: None)
    with pytest.raises(OSError, match="timed out"):
        r.read_exact(1)


def test_reader_drops_a_link_slower_than_1_kb_a_second(clock):
    """A server that drips a byte per poll slice (50 B/s) never trips the dead-link timeout; the
    rate floor ends it once the download's minute is spent."""
    seq, got = {"n": 0}, bytearray()

    def recv(_n):
        seq["n"] += 1
        return b"x" if seq["n"] % 2 == 0 else None     # one 20 ms wait, then one byte
    r = _R(recv, feed=lambda: None)
    with pytest.raises(OSError, match="timed out"):
        while True:
            got += r.read_exact(1)
    slice_ms, slow = inst("_RECV_POLL_MS"), inst("_SLOW_MS")
    assert abs(len(got) - slow // slice_ms) <= 1         # a minute of it, and no more
    assert clock[0] >= slow


def test_bytes_that_are_not_the_image_buy_a_download_no_time(clock):
    """The floor is by the clock, and only the image's bytes extend it. Counted in waits, and
    for every byte received, a server that never paused -- chunk framing, headers -- kept an
    install open for as long as it liked."""
    def recv(_n):
        clock[0] += 10                                     # a byte every 10 ms, never a wait
        return b"x"
    r, got = _R(recv, feed=lambda: None), 0
    with pytest.raises(OSError, match="timed out"):
        while True:
            r.read_exact(1)
            got += 1
    assert abs(got - inst("_SLOW_MS") // 10) <= 1


def test_a_reconnect_does_not_buy_another_minute_and_a_fast_start_not_an_hour(clock):
    """One budget for the whole download: handed to each connection's reader, and capped."""
    slow, slice_ms = inst("_SLOW_MS"), inst("_RECV_POLL_MS")
    slack, got = [0, slow], 0

    def drip():                                              # 99 empty slices, then a byte
        seq = {"n": 0}

        def recv(_n):
            seq["n"] += 1
            return b"x" if seq["n"] % 100 == 0 else None
        return _R(recv, feed=lambda: None, slack=slack)
    with pytest.raises(OSError, match="timed out"):
        while True:
            r = drip()                                       # a new connection every 4 bytes
            for _ in range(4):
                r.read_exact(1)
                got += 1
    assert abs(got - slow // (99 * slice_ms)) <= 1           # the one minute, however many sockets
    fast = [clock[0], slow]
    inst("_slack_add")(1 << 20, fast)                        # a megabyte at once...
    assert fast[1] == 2 * slow                               # ...is two minutes of patience, no more


def test_what_an_install_writes_buys_its_download_time_not_what_it_was_sent(clock):
    """A delta is a few KB that become megabytes of writes. Credited for the bytes received,
    an install that took the camera longer than a minute to write was dropped as a slow link,
    on every attempt. The allowance grows with the image written, a millisecond a byte."""
    block = 4096
    front = 64 * block
    flash = _FakeFlash(front)
    flash.erase(front)
    real = flash.write

    def write(off, data):
        clock[0] += 1500                                     # 2.7 KB/s of flash: 96 s in all
        real(off, data)
    image = bytes(range(256)) * (front // 256 - 2 * 16) + b"\xff" * (2 * block)
    inst("_slack_start")()
    inst("_install_stream")(_SourceOf(image), write, flash.readback, front, block, _noop,
                            None, None, None, None, bytearray(block), None, 0)
    s = inst("_SLACK")
    assert clock[0] - s[0] > inst("_SLOW_MS") and clock[0] - s[0] < s[1]


def test_a_download_that_is_out_of_time_is_not_reconnected(clock, monkeypatch):
    opened = []
    monkeypatch.setattr(_mod, "_open", lambda *a, **k: opened.append(1))
    rb = inst("_ResumingBody")("u", None, None, None, lambda: None, None, None)
    inst("_slack_start")()
    clock[0] += inst("_SLOW_MS") + 1
    with pytest.raises(OSError, match="recv timed out"):
        rb._reopen(OSError("recv timed out"))
    assert opened == []


# --- _ResumingBody: surviving a link that drops mid-download -------------------------------
# A poor link cannot finish a long download in one connection (the WINC1500 aborts EVERY transfer
# at ~50 s regardless of progress). Restarting is wrong -- the decoder's state lives in RAM and
# survives the dead socket -- so only the transport is replaced, via Range at the consumed offset.
# These pin that the byte stream handed to the decoder stays CONTINUOUS across a reconnect, which
# is the property that makes it safe: a duplicated or dropped byte would corrupt the image.

class _DropSock:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _DropBody:
    """Serves ``data`` from ``start``, raising OSError after ``fail_after`` bytes (None = never)."""

    def __init__(self, data, start=0, fail_after=None):
        self._data, self._pos = data, start
        self._left = fail_after

    def readinto(self, buf):
        if self._left is not None and self._left <= 0:
            raise OSError(103)                       # ECONNABORTED, mid-stream
        n = min(len(buf), len(self._data) - self._pos)
        if self._left is not None:
            n = min(n, self._left)
            self._left -= n
        buf[:n] = self._data[self._pos:self._pos + n]
        self._pos += n
        return n


def _drain(body, chunk=7):
    out, buf = bytearray(), bytearray(chunk)
    while True:
        n = body.readinto(buf)
        if not n:
            return bytes(out)
        out += buf[:n]


def _resuming(monkeypatch, data, drops):
    """A _ResumingBody over ``data`` whose connections fail after each of ``drops`` bytes.
    Records the Range offsets requested so the test can assert continuity."""
    calls = []
    seq = list(drops)

    def fake_open(url, ca, socket, ssl, feed=None, max_redirects=5, start=0):
        calls.append(start)
        fail = seq.pop(0) if seq else None
        return _DropSock(), _DropBody(data, start, fail)

    monkeypatch.setattr(_mod, "_open", fake_open)
    sock, body = fake_open("u", None, None, None)
    return inst("_ResumingBody")("u", None, None, None, lambda: None, sock, body), calls


def test_resuming_body_is_a_micropython_stream():
    # REGRESSION GUARD. deflate.DeflateIO reads its source through MicroPython's C-level stream
    # protocol, and a Python object only participates in that by subclassing io.IOBase -- having a
    # readinto() method is NOT enough. Shipping this as a plain class made every install die at the
    # first read with OSError('stream operation not supported'), which on hardware looked like a
    # mid-install failure falling back to golden. CPython reads any object with the right methods,
    # so no behavioural host test can reproduce it; asserting the base class is the only host-side
    # guard, and _Body (the stream this replaces) has always subclassed it for exactly this reason.
    import io
    assert issubclass(inst("_ResumingBody"), io.IOBase)
    assert issubclass(inst("_Body"), io.IOBase)


def test_resuming_body_passes_through_when_nothing_drops(monkeypatch):
    data = bytes(range(256)) * 4
    body, calls = _resuming(monkeypatch, data, [None])
    assert _drain(body) == data
    assert calls == [0]                              # never reconnected


def test_resuming_body_reconnects_at_the_consumed_offset(monkeypatch):
    # the whole point: the decoder must see EXACTLY the original bytes, once each, in order
    data = bytes(range(256)) * 8                     # 2048 bytes
    body, calls = _resuming(monkeypatch, data, [500, 700, None])
    assert _drain(body) == data                      # byte-identical -> no gap, no duplication
    assert calls == [0, 500, 1200]                   # resumed exactly where it left off


class _ByteBuf:
    """A one-byte read buffer that takes only an index store, as DeflateIO's is used. A slice
    store is refused: on MicroPython every slice is a new object, and DeflateIO reads its
    source once per compressed byte."""

    def __init__(self):
        self.b = None

    def __len__(self):
        return 1

    def __setitem__(self, i, v):
        assert isinstance(i, int), "a one-byte read must not slice"
        self.b = v


def _drain_bytes(stream):
    out, buf = bytearray(), _ByteBuf()
    while stream.readinto(buf):
        out.append(buf.b)
    return bytes(out)


def test_resuming_body_reads_a_byte_without_slicing_and_resumes_where_it_left_off(monkeypatch):
    # DeflateIO's own read pattern, across two reconnects: the bytes come out whole and in order,
    # and the Range offsets count what was RECEIVED (into the buffer), not what was handed up
    data = bytes(range(256)) * 8
    body, calls = _resuming(monkeypatch, data, [500, 700, None])
    assert _drain_bytes(body) == data
    assert calls == [0, 500, 1200]


def test_each_refill_of_the_body_feeds_the_watchdog():
    # One DeflateIO.readinto() is ONE C call that makes a Python read per compressed byte; only
    # this layer sees those reads go by, so it feeds once per refill. The N6 spent 102 ms unfed
    # in one 4 KB call without it, past its 100 ms window.
    data = bytes(range(256)) * 16
    fed = []
    body = inst("_ResumingBody")("u", None, None, None, lambda: fed.append(1), _DropSock(),
                                 _DropBody(data))
    assert _drain_bytes(body) == data
    assert len(fed) >= len(data) // inst("_BODY_BUF")


def test_a_read_as_big_as_the_buffer_skips_it(monkeypatch):
    data = bytes(range(256)) * 4
    body, _ = _resuming(monkeypatch, data, [None])
    n = inst("_BODY_BUF")
    buf = bytearray(n)
    assert body.readinto(buf) == n and bytes(buf) == data[:n]
    assert body._hi == 0                             # straight into the caller's buffer
    assert body.readinto(bytearray(3)) == 3          # a small one fills the buffer...
    assert body._hi == n
    assert _drain(body) == data[n + 3:]              # ...and the rest follows it in order


def test_resuming_body_is_unbounded_while_progressing(monkeypatch):
    # many drops, but each delivers bytes -> must keep going, NOT hit a retry cap. An attempt cap
    # would abandon a slow-but-working link for being slow rather than for being broken.
    data = bytes(range(256)) * 8
    drops = [64] * 40                                # 40 reconnects, far above _RESUME_MAX_STALLS
    body, _ = _resuming(monkeypatch, data, drops + [None])
    assert _drain(body) == data


def test_resuming_body_gives_up_when_truly_stuck(monkeypatch):
    # zero-byte reconnects are the honest "stuck" signal -> bounded, so it falls to golden
    data = bytes(range(256))
    body, calls = _resuming(monkeypatch, data, [0] * 50)
    with pytest.raises(OSError):
        _drain(body)
    assert len(calls) == inst("_RESUME_MAX_STALLS") + 1   # the initial open + the budgeted re-opens


def test_resuming_body_progress_resets_the_stall_budget(monkeypatch):
    # near-stuck then progress must NOT accumulate toward the cap, or a link that stutters and
    # then recovers would be abandoned partway through a perfectly good download
    data = bytes(range(256)) * 4
    drops = ([0] * 9 + [200]) * 3                    # 9 stalls, progress, repeat -- never 10 in a row
    body, _ = _resuming(monkeypatch, data, drops + [None])
    assert _drain(body) == data


def test_resuming_body_tolerates_a_socket_that_cannot_be_closed(monkeypatch):
    # The socket we are replacing is usually ALREADY dead -- that is why we are reconnecting -- so
    # close() can itself raise (EBADF / a torn-down TLS wrapper). That must not abort an otherwise
    # healthy resume, nor close(): there is nothing left to release either way. Without the guards
    # a poor link would turn every reconnect into a failed install.
    data = bytes(range(256)) * 4
    calls = []
    seq = [200, None]

    class _UncloseableSock:
        def close(self):
            raise OSError(9)                         # EBADF -- the peer is already gone

    def fake_open(url, ca, socket, ssl, feed=None, max_redirects=5, start=0):
        calls.append(start)
        return _UncloseableSock(), _DropBody(data, start, seq.pop(0) if seq else None)

    monkeypatch.setattr(_mod, "_open", fake_open)
    sock, body = fake_open("u", None, None, None)
    rb = inst("_ResumingBody")("u", None, None, None, lambda: None, sock, body)
    assert _drain(rb) == data                        # resumed despite close() raising
    assert calls == [0, 200]
    rb.close()                                       # and close() swallows it too


def test_resuming_body_close_closes_the_current_socket(monkeypatch):
    # after a resume the body owns a NEWER socket; closing the original would leak the live one
    data = bytes(range(256)) * 4
    body, _ = _resuming(monkeypatch, data, [100, None])
    body.readinto(bytearray(300))                    # forces one reconnect
    body.readinto(bytearray(300))
    body.close()
    assert body._sock.closed


def test_is_transport_error_keys_on_phase_not_exception_type():
    # run()'s pre-erase except uses this to tell a CONNECTION failure (defer + retry, marker-less)
    # from a REJECTED update (install.reject). The classifier keys on the PHASE -- _fetch_manifest
    # wraps its open+read in _TransportError -- because the exception type cannot separate them:
    # a socket drop and a TLS/cert failure are both OSError-with-a-number, and a corrupt manifest
    # and a clock-skew cert failure are both ValueError. Pin that so nobody "simplifies" it back
    # into type/errno sniffing.
    ite, terr = inst("_is_transport_error"), inst("_TransportError")
    assert ite(terr("manifest fetch failed: %r" % OSError(103)))     # ECONNABORTED (the WINC's flaky TLS)
    assert ite(terr("manifest fetch failed: %r" % OSError(-15202, "MBEDTLS_ERR_PK_INVALID_PUBKEY")))
    assert ite(terr("manifest fetch failed: %r"                      # cold clock, pre-NTP: recovers
                    % ValueError("certificate validity starts in the future")))  # a poll later
    # rejections -- raised AFTER the fetch, so never wrapped -- must stay on the reject side even
    # though two of them are OSError, exactly like the transport cases above
    assert not ite(OSError("manifest signature does not verify"))    # bad sig
    assert not ite(OSError("manifest signed by an untrusted key"))   # untrusted key
    assert not ite(OSError("manifest rejected (rollback)"))          # anti-rollback vetting
    assert not ite(ValueError("bad manifest magic"))                 # corrupt manifest
    assert not ite(OSError(103))                    # a RAW socket errno is not itself the wrapper
    assert issubclass(terr, OSError)                # so an app catching OSError still catches it


# --- _read_response ---------------------------------------------------------

def test_read_response():
    raw = (b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n"
           b"Transfer-Encoding: chunked\r\nLocation: /x\r\n\r\nBODY!")
    r = _R(_recv_of(raw))
    code, headers = inst("_read_response")(r)
    assert code == 200
    assert headers[b"content-length"] == b"5"
    assert headers[b"transfer-encoding"] == b"chunked"
    assert headers[b"location"] == b"/x"
    assert r.read_some(10) == b"BODY!"     # positioned at the body


def test_read_response_keeps_only_the_headers_it_reads():
    """Each kept line is up to the reader's buffer: 64 headers of a few KiB each were heap the
    server chose. The five anything reads are kept; the rest are counted and dropped."""
    raw = (b"HTTP/1.1 206 Partial Content\r\nServer: x\r\nX-Pad: " + b"p" * 3000 + b"\r\n"
           b"Content-Range: bytes 10-19/20\r\nDate: Sun, 29 Nov 2026 00:00:00 GMT\r\n"
           b"Content-Length: 10\r\n\r\n")
    code, headers = inst("_read_response")(_R(_recv_of(raw)))
    assert code == 206
    assert set(headers) == {b"content-range", b"date", b"content-length"}
    assert headers[b"content-range"] == b"bytes 10-19/20"


def test_read_response_ignores_non_header_line():
    raw = b"HTTP/1.1 204 No Content\r\nnocolonhere\r\n\r\n"
    code, headers = inst("_read_response")(_R(_recv_of(raw)))
    assert code == 204 and headers == {}


# --- _Body / _make_body -----------------------------------------------------

def _drain(body, n=3):
    """Read a _Body to EOF via readinto, n bytes at a time."""
    out = bytearray()
    while True:
        buf = bytearray(n)
        got = body.readinto(buf)
        if got == 0:
            return bytes(out)
        out += buf[:got]


def test_body_content_length():
    r = _R(_recv_of(b"HELLOworld-extra"))
    body = inst("_make_body")(r, {b"content-length": b"5"})
    assert _drain(body) == b"HELLO"


def test_body_readinto_idempotent_at_eof():
    r = _R(_recv_of(b"ab"))
    body = inst("_make_body")(r, {b"content-length": b"2"})
    assert _drain(body) == b"ab"
    assert body.readinto(bytearray(4)) == 0    # re-reading past EOF stays at 0


def test_body_chunked():
    raw = b"5\r\nHELLO\r\n6\r\n world\r\n0\r\n\r\n"
    r = _R(_recv_of(raw))
    body = inst("_make_body")(r, {b"transfer-encoding": b"chunked"})
    assert _drain(body) == b"HELLO world"


def test_body_chunked_with_trailers():
    raw = b"3\r\nabc\r\n0\r\nX-Trailer: v\r\n\r\n"
    r = _R(_recv_of(raw))
    body = inst("_make_body")(r, {b"transfer-encoding": b"Chunked"})
    assert _drain(body) == b"abc"


def test_body_close_delimited():
    r = _R(_recv_of(b"all", b"the", b"bytes"))
    body = inst("_make_body")(r, {})
    assert _drain(body) == b"allthebytes"


def test_body_content_length_truncated_raises():
    r = _R(_recv_of(b"abc"))           # promises 10, gives 3
    body = inst("_make_body")(r, {b"content-length": b"10"})
    with pytest.raises(ValueError):
        _drain(body)


def test_body_chunked_truncated_raises():
    r = _R(_recv_of(b"5\r\nab"))        # chunk claims 5, only 2 arrive
    body = inst("_make_body")(r, {b"transfer-encoding": b"chunked"})
    with pytest.raises(ValueError):
        _drain(body)


def test_make_body_bad_content_length():
    with pytest.raises(ValueError):
        inst("_make_body")(_R(_recv_of(b"")), {b"content-length": b"x"})


# --- hostile framing (found by tests/fuzz/test_fuzz_http.py) -----------------

def test_headers_max_is_pinned_to_the_checkin_reader():
    import openmv_ota.build.device.openmv_ota as rt
    assert inst("_HEADERS_MAX") == rt._RESP_HEADERS_MAX


def test_read_response_refuses_a_header_flood():
    """Headers are KEPT (a dict), so 5000 distinct names were 5000 entries of heap chosen by the
    server -- before the erase for the manifest, after it for the image. Capped like the
    check-in reader: 64 is fine, 65 is refused."""
    ok = b"HTTP/1.1 200 OK\r\n" + b"".join(b"X-%d: v\r\n" % i for i in range(64)) + b"\r\n"
    assert inst("_read_response")(_R(_recv_of(ok)))[0] == 200
    flood = b"HTTP/1.1 200 OK\r\n" + b"".join(b"X-%d: v\r\n" % i for i in range(5000))
    with pytest.raises(ValueError, match="over 64 headers"):
        inst("_read_response")(_R(_recv_of(flood + b"\r\n")))


def test_chunked_body_refuses_a_trailer_flood():
    raw = b"3\r\nabc\r\n0\r\n" + b"X-T: v\r\n" * 65 + b"\r\n"
    body = inst("_make_body")(_R(_recv_of(raw)), {b"transfer-encoding": b"chunked"})
    with pytest.raises(ValueError, match="over 64 trailers"):
        _drain(body)


@pytest.mark.parametrize("line", [b"-5\r\n", b"+5\r\n", b"0x5\r\n", b"0_5\r\n", b"5 5\r\n",
                                  b"g\r\n", b"\xff\r\n"])
def test_chunk_size_is_hex_digits_only(line):
    """int(x, 16) takes a sign, 0x and underscores: "-5" framed a chunk of MINUS five bytes,
    which handed the consumer the buffer's contents up to five bytes from the end -- the next
    chunk-size line included -- before the framing fell apart."""
    with pytest.raises(ValueError, match="bad chunk size"):
        inst("_chunk_size")(line)


def test_negative_chunk_hands_nothing_to_the_consumer():
    raw = b"-5\r\nhello world, then the next chunk line\r\n0\r\n\r\n"
    body = inst("_make_body")(_R(_recv_of(raw)), {b"transfer-encoding": b"chunked"})
    with pytest.raises(ValueError, match="bad chunk size"):
        body.readinto(bytearray(64))


@pytest.mark.parametrize("cl", [b"-5", b"+5", b"5_0", b" ", b"", b"0x5", b"\xff"])
def test_content_length_is_decimal_digits_only(cl):
    """ "-5" read as an EMPTY body (the length check saw <= 0) rather than a malformed one."""
    with pytest.raises(ValueError, match="bad Content-Length"):
        inst("_make_body")(_R(_recv_of(b"hello")), {b"content-length": cl})


# --- _install_stream --------------------------------------------------------

class _FakeFlash:
    """A FRONT slot as a bytearray, exposing the erase/write/readback closures the
    installer drives, so the whole write loop is testable without hardware."""

    def __init__(self, size):
        self.size = size
        self.mem = bytearray(b"\x00" * size)   # not yet erased
        self.writes = []

    def erase(self, total):
        self.mem[:total] = b"\xff" * total

    def write(self, off, data):
        self.mem[off:off + len(data)] = data
        self.writes.append((off, len(data)))

    def readback(self, off, n):
        return bytes(self.mem[off:off + n])


class _SourceOf:
    """A readinto(mv)->int source over fixed bytes, dribbling <=step per call to exercise the
    write loop's re-chunking fill. Stands in for dio / _GenReader in _install_stream tests."""

    def __init__(self, data, step=1500):
        self.data, self.pos, self.step = data, 0, step

    def readinto(self, mv):
        n = min(len(mv), self.step, len(self.data) - self.pos)
        mv[:n] = self.data[self.pos:self.pos + n]
        self.pos += n
        return n


def _noop():
    pass


def _run_install(image, front_size, block, feed=_noop, progress=None, expect_sha=None,
                 repr_marker=None, counter=None, floor=0, epoch=0):
    flash = _FakeFlash(front_size)
    flash.erase(front_size)                 # the caller erases before _install_stream now
    inst("_install_stream")(_SourceOf(image), flash.write,
                            flash.readback, front_size, block, feed, progress, expect_sha,
                            repr_marker, None, None, counter, floor, 0, epoch)
    return flash


def test_install_stream_writes_and_arms():
    block = 4096
    front = 4 * block
    body = b"APP." + b"\x00" * 100
    image = bytearray(b"\xff" * front)
    image[:len(body)] = body
    trailer = b"OMVR-trailer"
    image[front - block:front - block + len(trailer)] = trailer

    flash = _run_install(bytes(image), front, block)
    assert flash.mem[:len(body)] == body
    assert flash.mem[front - block:front - block + len(trailer)] == trailer
    # PENDING armed last, in the status sector
    assert flash.mem[front - 2 * block:front - 2 * block + 16] == inst("PENDING")
    # the all-0xFF gap was never written (skipped)
    assert all(off < len(body) or off >= front - block for off, _ in flash.writes
               if off < front - 2 * block)


def test_install_stream_accepts_a_readback_shortened_by_the_xip_tail_guard():
    """On an XIP port the last readback of the last slot comes back SHORT -- the guard keeps the
    alias off the final bytes of the partition. The write still has to verify: comparing the full
    chunk against a short read would fail every install on the H7 Plus, which is the board this
    guard exists for."""
    block, front, guard = 4096, 4 * 4096, 512
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    image[front - block:front - block + 8] = b"TRAILER."
    image[front - 100:] = b"\x5a" * 100          # real data inside the guarded tail

    flash = _FakeFlash(front)
    flash.erase(front)
    readable = front - guard
    reads = []

    def readback(off, n):
        k = inst("_clamp_to")(off, n, readable)
        reads.append((off, n, k))
        return bytes(flash.mem[off:off + k])

    inst("_install_stream")(_SourceOf(bytes(image)), flash.write, readback,
                            front, block, _noop, None, None, None, None, None, None, 0)

    # it did not raise -> the shortened verify was accepted...
    assert any(k < n for _, n, k in reads), "the guard never actually shortened a read"
    # ...and the guarded bytes were still WRITTEN, they are merely not read back
    assert bytes(flash.mem[front - 100:]) == b"\x5a" * 100


def test_install_stream_still_catches_a_bad_write_outside_the_guard():
    """The shortened compare must not become a blanket 'any readback passes'."""
    block, front, guard = 4096, 4 * 4096, 512
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"

    flash = _FakeFlash(front)
    flash.erase(front)
    readable = front - guard

    def readback(off, n):
        k = inst("_clamp_to")(off, n, readable)
        buf = bytearray(flash.mem[off:off + k])
        if off == 0 and buf:
            buf[0] ^= 0xFF                        # corrupt a byte well clear of the guard
        return bytes(buf)

    with pytest.raises(OSError):
        inst("_install_stream")(_SourceOf(bytes(image)), flash.write, readback,
                                front, block, _noop, None, None, None, None, None, None, 0)


def test_install_stream_stamps_the_counter_and_carries_the_floor():
    """The arm sequence, in order. Everything boot.py reads about this slot is written here,
    and PENDING -- the only thing that makes the slot bootable -- must be written last."""
    from openmv_ota.ota import rollback, status

    block, front = 4096, 5 * 4096
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    flash = _run_install(bytes(image), front, block, counter=12, floor=0x01020000,
                         repr_marker=inst("REPR_FULL"))
    so = front - 2 * block
    assert flash.mem[so + status.COUNTER_OFFSET:
                     so + status.COUNTER_OFFSET + status.COUNTER_SIZE] == \
        status.encode_counter(12)
    fo, eo = status.floor_offset(), status.epoch_offset()
    assert rollback.floor_of(flash.mem[so + fo:so + eo]) == 0x01020000
    assert flash.mem[so + eo:so + eo + 16] == b"\xff" * 16              # epoch 0: nothing to carry
    # ...and the floor is carried FIRST -- before a single image byte -- so it is never
    # absent from flash for longer than the blank-verify pass (the single-image blackout fix)
    assert flash.writes[0][0] == so + fo
    # PENDING is the LAST write of the whole install -- nothing is bootable before it.
    assert flash.writes[-1][0] == so


def test_install_stream_carries_the_epoch_floor_into_its_own_region():
    from openmv_ota.ota import rollback, status

    block, front = 4096, 5 * 4096
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    flash = _run_install(bytes(image), front, block, counter=3, floor=0x01000000, epoch=4)
    so, fo, eo = front - 2 * block, status.floor_offset(), status.epoch_offset()
    assert rollback.floor_of(flash.mem[so + fo:so + eo]) == 0x01000000
    assert rollback.floor_of(flash.mem[so + eo:so + block]) == 4
    assert [w[0] for w in flash.writes[:2]] == [so + fo, so + eo]   # both carried before the image


def test_install_stream_rejects_a_carried_epoch_that_does_not_read_back():
    """The carried epoch entry is verified like the floor's: a readback that disagrees
    aborts the install before any image byte is written."""
    import pytest
    from openmv_ota.ota import status

    block, front = 4096, 5 * 4096
    eo = front - 2 * block + status.epoch_offset()

    class _Lying(_FakeFlash):
        def readback(self, off, n):
            data = super().readback(off, n)
            return b"\x00" * n if off == eo else data

    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    flash = _Lying(front)
    flash.erase(front)
    with pytest.raises(OSError, match="carried epoch verify failed"):
        inst("_install_stream")(_SourceOf(bytes(image)), flash.write, flash.readback, front,
                                block, _noop, None, None, None, None, None, 3, 0x01000000, 0, 4)
    assert [w[0] for w in flash.writes][-1] == eo       # nothing after the failed epoch carry


def test_install_stream_without_a_floor_leaves_the_floor_region_blank():
    """floor 0 means nothing has ever been confirmed, so there is nothing to carry. Writing a
    zero entry would claim a floor of 0 rather than none -- harmless today, but it would burn
    an append slot per install for no information."""
    from openmv_ota.ota import status

    block, front = 4096, 5 * 4096
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    flash = _run_install(bytes(image), front, block, counter=1, floor=0)
    so, fo = front - 2 * block, status.floor_offset()
    assert flash.mem[so + fo:so + block] == b"\xff" * (block - fo)


def test_install_stream_counter_and_floor_verify_their_writes():
    """A flash that silently drops a write must fail the install, not produce a slot that
    boot.py cannot order (or one whose floor quietly regressed)."""
    block, front = 4096, 5 * 4096
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"

    from openmv_ota.ota import status as _status
    for drop in (front - 2 * block + _status.floor_offset(), front - 2 * block + 64):
        flash = _FakeFlash(front)
        flash.erase(front)
        real = flash.write

        def write(off, data, drop=drop, real=real):
            if off != drop:
                real(off, data)

        with pytest.raises(OSError):
            inst("_install_stream")(_SourceOf(bytes(image)), write, flash.readback,
                                    front, block, _noop, None, None, None, None, None,
                                    5, 0x01020000)


def test_install_stream_feeds_the_watchdog_per_chunk():
    block = 4096
    front = 3 * block
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    calls = []
    _run_install(bytes(image), front, block, lambda: calls.append(1))
    # fed once per chunk through the erase-verify + write loops (not masking a hang)
    assert len(calls) >= front // block


def test_install_stream_gc_collect_runs_on_cadence():
    # With a watchdog armed the caller passes a proactive-collect hook; _install_stream calls it
    # on the _GC_EVERY byte cadence so automatic GC never fires mid-write. Never disables GC.
    block = 4096
    every = inst("_GC_EVERY")
    front = 3 * every                                # a few cadence intervals
    image = bytearray(b"\xff" * front)
    for i in range(0, front - 2 * block, block):     # non-blank every body chunk so each is written
        image[i:i + 4] = b"DATA"
    calls = []
    flash = _FakeFlash(front)
    flash.erase(front)
    inst("_install_stream")(_SourceOf(bytes(image), step=block), flash.write, flash.readback,
                            front, block, _noop, None, None, None, lambda: calls.append(1))
    assert len(calls) >= 2                            # fired on the byte cadence, not just once


def test_install_stream_reports_progress_per_chunk():
    block = 4096
    front = 3 * block
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    seen = []
    _run_install(bytes(image), front, block, progress=lambda d, t: seen.append((d, t)))
    # one report per written chunk, advancing to a full slot, total always front_size
    assert seen[-1] == (front, front)
    assert all(t == front for _, t in seen)
    assert [d for d, _ in seen] == sorted(d for d, _ in seen)


class _RecordLog:
    def __init__(self):
        self.lines = []

    def info(self, msg, *a):
        self.lines.append(msg)


def test_progress_logs_to_the_injected_logger_at_ten_percent_steps():
    # The installer's _Progress is defined in installer.py so exec() puts it in RAM (safe
    # to call after the FRONT erase); it logs only, throttled to each new 10% step.
    rec = _RecordLog()
    p = inst("_Progress")(rec)
    for done in (4, 8, 40, 100):
        p(done, 100)
    assert rec.lines == [
        "install: 4% (4/100 bytes)",
        "install: 40% (40/100 bytes)",
        "install: 100% (100/100 bytes)",
    ]


def test_progress_zero_total_is_full():
    rec = _RecordLog()
    inst("_Progress")(rec)(0, 0)               # empty image -> 100%, no divide-by-zero
    assert rec.lines == ["install: 100% (0/0 bytes)"]


def test_progress_reset_restarts_the_ten_percent_steps():
    # A retried download re-streams from 0; reset() rewinds the step counter so the
    # fresh attempt logs its 10% marks again instead of staying silent past the old high.
    rec = _RecordLog()
    p = inst("_Progress")(rec)
    p(50, 100)
    p.reset()
    p(10, 100)                                 # would be suppressed (< 50%) without reset
    assert rec.lines == [
        "install: 50% (50/100 bytes)",
        "install: 10% (10/100 bytes)",
    ]


def test_install_stream_repr_marker_verify_fails():
    block, front = 4096, 3 * 4096
    so = front - 2 * block

    class DropRepr(_FakeFlash):
        def write(self, off, data):
            if off == so + 48:                            # pretend the repr write vanished
                return
            super().write(off, data)

    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    flash = DropRepr(front)
    flash.erase(front)
    with pytest.raises(OSError, match="repr marker verify failed"):
        inst("_install_stream")(_SourceOf(bytes(image)), flash.write,
                                flash.readback, front, block, _noop, None, None,
                                inst("REPR_FULL"))


def test_install_stream_sha_ok():
    import hashlib
    block, front = 4096, 3 * 4096
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    flash = _run_install(bytes(image), front, block,
                         expect_sha=hashlib.sha256(bytes(image)).hexdigest())
    assert flash.mem[:4] == b"DATA"                       # sha matched -> installed


def test_install_stream_sha_mismatch_raises():
    block, front = 4096, 3 * 4096
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    with pytest.raises(OSError, match="sha256 does not match"):
        _run_install(bytes(image), front, block, expect_sha="00" * 32)


def test_an_image_the_hash_refuses_never_gets_its_first_bytes():
    """The firmware mounts whatever ROMFS starts the partition before any check of ours runs,
    and imports from it. A stream that is not the signed image is on flash by the time its
    hash says so -- all of it but the first write unit, which is what makes it a filesystem."""
    import hashlib
    block, front = 4096, 3 * 4096
    image = bytearray(b"\xff" * front)
    image[:64] = bytes(range(1, 65))
    image[100:104] = b"BODY"
    flash = _FakeFlash(front)
    flash.erase(front)
    with pytest.raises(OSError, match="sha256 does not match"):
        inst("_install_stream")(_SourceOf(bytes(image)), flash.write, flash.readback, front,
                                block, _noop, None, "00" * 32)
    assert bytes(flash.mem[:32]) == b"\xff" * 32          # no magic: not a filesystem
    assert bytes(flash.mem[32:64]) == bytes(range(33, 65))  # the rest landed as it arrived
    assert bytes(flash.mem[100:104]) == b"BODY"
    # ...and one that is cut off mid-stream (a reset) has none either
    writes = []

    class Cut(_FakeFlash):
        def write(self, off, data):
            writes.append(off)
            if len(writes) == 2:
                raise OSError("reset")
            super().write(off, data)
    cut = Cut(front)
    cut.erase(front)
    with pytest.raises(OSError, match="reset"):
        inst("_install_stream")(_SourceOf(bytes(image)), cut.write, cut.readback, front,
                                block, _noop, None, hashlib.sha256(bytes(image)).hexdigest())
    assert bytes(cut.mem[:32]) == b"\xff" * 32 and bytes(cut.mem[32:36]) == bytes(range(33, 37))
    # the image that IS the signed one is whole
    good = _run_install(bytes(image), front, block,
                        expect_sha=hashlib.sha256(bytes(image)).hexdigest())
    assert bytes(good.mem[:64]) == bytes(range(1, 65))


def test_no_flash_word_is_programmed_twice_on_ecc_flash():
    """The H7's internal flash keeps an ECC per 32-byte word: a word is programmed once. The
    held-back head is a whole word, and the first chunk is written from past it."""
    import hashlib
    block, front = 4096, 4 * 4096
    seen = set()

    class OneShot(_FakeFlash):
        def write(self, off, data):
            assert off % 32 == 0 and len(data) % 32 == 0, (off, len(data))
            words = set(range(off // 32, (off + len(data)) // 32))
            assert not words & seen, sorted(words & seen)[:4]
            seen.update(words)
            super().write(off, data)
    image = bytearray(b"\xff" * front)
    image[:300] = bytes(range(1, 251)) + bytes(50)
    flash = OneShot(front)
    flash.erase(front)
    mod = inst("_install_stream").__globals__
    setter = mod["_set_stride"]
    setter(32)
    try:
        inst("_install_stream")(_SourceOf(bytes(image)), flash.write, flash.readback, front,
                                block, _noop, None, hashlib.sha256(bytes(image)).hexdigest(),
                                inst("REPR_FULL"), None, None, 7, 3, 0, 2)
    finally:
        setter(16)
    assert bytes(flash.mem[:300]) == bytes(image[:300])
    assert (0, 32) in flash.writes and flash.writes[-1][0] == front - 2 * block   # head, then PENDING last


def test_the_floors_are_on_flash_before_the_download_is_opened():
    """_prepare_slot is what run() calls between the erase and opening the download: on a
    single-image board the erase destroyed the only copy of both floors, and a download that
    never opens must not leave the camera with none."""
    block, front = 4096, 3 * 4096
    flash = _FakeFlash(front)
    flash.erase(front)
    inst("_prepare_slot")(flash.write, flash.readback, front, block, _noop, floor=5, epoch=2)
    so = front - 2 * block
    assert bytes(flash.mem[so + inst("_FLOOR_OFF"):so + inst("_FLOOR_OFF") + 16]) != b"\xff" * 16
    assert bytes(flash.mem[so + inst("_EPOCH_OFF"):so + inst("_EPOCH_OFF") + 16]) != b"\xff" * 16
    # ...and the stream then takes the slot as prepared: the entries are not a failed erase
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    inst("_install_stream")(_SourceOf(bytes(image)), flash.write, flash.readback, front, block,
                            _noop, floor=5, epoch=2, prepared=True)
    assert bytes(flash.mem[:4]) == b"DATA"
    dirty = _FakeFlash(front)                                # an erase that did not take
    with pytest.raises(OSError, match="erase verify failed"):
        inst("_prepare_slot")(dirty.write, dirty.readback, front, block, _noop)


def test_install_stream_checks_the_first_bytes_it_writes_last():
    block, front = 4096, 3 * 4096

    class DropHead(_FakeFlash):
        def write(self, off, data):
            if off == 0:
                return
            super().write(off, data)
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    flash = DropHead(front)
    flash.erase(front)
    with pytest.raises(OSError, match="image head verify failed"):
        inst("_install_stream")(_SourceOf(bytes(image)), flash.write, flash.readback, front,
                                block, _noop)


# --- signed manifest: parse/select/reject/floor mirror the host codec --------

def _host_manifest(body=None, alg=None, epoch=0, kind=0):
    """A manifest signed by a fresh key, its certificate from ``tests.trust``'s root."""
    from openmv_ota.ota import ES256, algorithm_for
    from openmv_ota.ota.keys import generate_private_key
    from openmv_ota.ota.manifest import Manifest, pack_manifest, signed_region
    from openmv_ota.ota.sign import sign_region
    from tests import trust
    spec = algorithm_for(alg or ES256)
    priv = generate_private_key(spec)
    if body is None:
        body = {"schema": 1, "product_id": 7, "payload_version": 33685760,
                "min_platform_version": 0, "sha256": "ab" * 32,
                "representations": [{"format": "full", "url": "https://x/f.gz", "size": 9}]}
    m = Manifest(body=body, certificate=trust.certificate(priv, epoch=epoch, kind=kind),
                 sig_alg=spec.cose_id)
    m.signature = sign_region(priv, signed_region(m), spec)
    return pack_manifest(m)


def _resealed(raw):
    import binascii
    import struct
    raw = bytes(raw)
    return raw[:-4] + struct.pack("<I", binascii.crc32(raw[:-4]) & 0xFFFFFFFF)


def test_manifest_parse_mirrors_host():
    from openmv_ota.ota import certificate as C
    from openmv_ota.ota.manifest import parse_manifest, signed_region
    raw = _host_manifest(epoch=5)
    got = inst("_manifest_parse")(raw)
    host = parse_manifest(raw)
    cert = C.parse(host.certificate)
    assert got["body"] == host.body
    assert got["sig_alg"] == host.sig_alg
    assert got["signature"] == host.signature
    assert got["region"] == signed_region(raw)            # the bytes the signature covers
    assert (got["cert"]["root_id"], got["cert"]["epoch"], got["cert"]["kind"]) == (0, 5, C.KIND_OTA)
    assert got["cert"]["pubkey"] == cert.pubkey
    assert got["cert"]["region"] == C.signed_region(host.certificate)   # what the root signed
    assert got["cert"]["signature"] == cert.signature


def test_manifest_parse_rejects_a_bad_certificate():
    import struct
    good = _host_manifest()
    bad = bytearray(good)
    struct.pack_into("<I", bad, 16, 159)                         # cert_size
    with pytest.raises(ValueError, match="cert_size"):
        inst("_manifest_parse")(_resealed(bad))
    for off in (24, 28, 32, 44, 48):                              # magic, version, kind, alg, pubkey[0]
        bad = bytearray(good)
        bad[off] ^= 0xFF
        with pytest.raises(ValueError, match="certificate"):
            inst("_manifest_parse")(_resealed(bad))


def test_manifest_parse_rejections():
    import struct
    from openmv_ota.ota import ES384
    good = _host_manifest()
    with pytest.raises(ValueError, match="too small"):
        inst("_manifest_parse")(b"\x00" * 4)
    bad = bytearray(good)
    bad[0:4] = b"XXXX"
    with pytest.raises(ValueError, match="magic"):
        inst("_manifest_parse")(bytes(bad))
    bad = bytearray(good)
    struct.pack_into("<I", bad, 4, 1)                            # header_version (v1 named a key id)
    with pytest.raises(ValueError, match="header_version"):
        inst("_manifest_parse")(bytes(bad))
    bad = bytearray(good)
    struct.pack_into("<i", bad, struct.calcsize("<4sIIII"), ES384)
    with pytest.raises(ValueError, match="alg/sig_size"):
        inst("_manifest_parse")(bytes(bad))
    with pytest.raises(ValueError, match="truncated"):
        inst("_manifest_parse")(good[:-1])
    bad = bytearray(good)
    bad[-1] ^= 0xFF
    with pytest.raises(ValueError, match="crc"):
        inst("_manifest_parse")(bytes(bad))


def test_connecting_is_not_the_download_s_time_up_to_five_minutes_an_install():
    """A slow handshake behind a redirect is not charged to the download. All of it free, a
    server that handed out a few bytes a connection held the install as long as it liked."""
    slack = [0, 60000, 0]
    inst("_slack_start")(slack, install=True)
    assert slack[1:] == [60000, 300000]
    inst("_slack_connect")(20000, slack)
    assert slack[1:] == [80000, 280000]
    inst("_slack_connect")(1 << 30, slack)                   # the rest of it, and no more
    assert slack[1:] == [360000, 0]
    inst("_slack_connect")(20000, slack)
    assert slack[1:] == [360000, 0]
    inst("_slack_start")(slack)                              # a retry's download: no more of it
    assert slack[1:] == [60000, 0]


@pytest.mark.parametrize("body", [[[]] * 70, [0] * 600])
def test_a_manifest_body_made_of_brackets_or_elements_is_refused_before_it_is_parsed(body,
                                                                                    monkeypatch):
    """The body is parsed ahead of its signatures, behind only a checksum: anyone's bytes,
    and an object to the parser for each bracket and each element of them."""
    from openmv_ota.ota import ES256, algorithm_for
    from openmv_ota.ota.keys import generate_private_key
    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.manifest import Manifest, pack_manifest, signed_region
    from tests import trust
    priv = generate_private_key(algorithm_for(ES256))
    m = Manifest(body={"x": body}, certificate=trust.certificate(priv), sig_alg=ES256,
                 signature=bytes(64))
    with pytest.raises(OtaError, match="than a camera reads"):  # refused where it is built
        pack_manifest(m)
    raw = _resealed(signed_region(m) + bytes(64) + bytes(4))
    monkeypatch.setattr(_mod.json, "loads",
                        lambda b: pytest.fail("parsed %d bytes" % len(b)))
    with pytest.raises(ValueError, match="nests too deep"):
        inst("_manifest_parse")(raw)


@pytest.mark.parametrize("body", [[], [1, 2], 7, None, "x"])
def test_manifest_body_that_is_not_an_object_is_a_value_error(body):
    """Vetting reads the body with .get(): a SIGNED manifest whose body is a list surfaced as an
    AttributeError out of install() -- not the ValueError/OSError an app is told to expect.
    Now the parse refuses it, like the host codec does."""
    from openmv_ota.ota import ES256, algorithm_for
    from openmv_ota.ota.keys import generate_private_key, public_point_hex
    from openmv_ota.ota.manifest import Manifest, pack_manifest, signed_region
    from openmv_ota.ota.sign import sign_region
    from tests import trust
    spec = algorithm_for(ES256)
    priv = generate_private_key(spec)
    m = Manifest(body=body, certificate=trust.certificate(priv), sig_alg=ES256)
    m.signature = sign_region(priv, signed_region(m), spec)
    raw = pack_manifest(m)
    with pytest.raises(ValueError, match="not an object"):
        inst("_manifest_parse")(raw)
    del public_point_hex                                   # the roots are the only keys a camera has

    class Cfg:
        ROOT_KEYS = trust.ROOTS
        PRODUCT_ID = 0
        PLATFORM_VERSION = 0
    with pytest.raises(ValueError, match="not an object"):
        inst("_vet_manifest")("https://h/m.bin", raw, Cfg, lambda *a: True, 0, 0, True, "")


def test_manifest_parse_unknown_alg():
    import struct
    bad = bytearray(_host_manifest())
    struct.pack_into("<i", bad, struct.calcsize("<4sIIII"), -99)
    with pytest.raises(ValueError, match="alg/sig_size"):
        inst("_manifest_parse")(bytes(bad))


@pytest.mark.parametrize(("body", "board", "plat", "floor"), [
    ({"schema": 2}, 7, 0, 0),
    ({"schema": 1, "product_id": 9}, 7, 0, 0),
    ({"schema": 1, "product_id": 7, "min_platform_version": 100}, 7, 50, 0),
    ({"schema": 1, "product_id": 7, "payload_version": 5}, 7, 0, 10),
    ({"schema": 1, "product_id": 7, "payload_version": 10}, 7, 0, 5),
    ({"schema": 1, "product_id": 9}, 0, 0, 0),               # device product_id 0 disables check
])
def test_update_reject_mirrors_host(body, board, plat, floor):
    from openmv_ota.ota.manifest import update_reject_reason
    assert (inst("_update_reject")(body, board, plat, floor)
            == update_reject_reason(body, board, plat, floor))


@pytest.mark.parametrize(("min_stub", "stub_version", "expect"), [
    (2, None, "stub"),        # a stub-gated image on a board with no stub
    (2, 1, "stub"),           # ...or an older stub
    (2, 2, None),             # the stub meets it
    (0, None, None),          # no stub needed
])
def test_update_reject_stub_mirrors_host(min_stub, stub_version, expect):
    from openmv_ota.ota.manifest import update_reject_reason
    body = {"schema": 1, "product_id": 7, "payload_version": 10, "min_stub": min_stub}
    got = inst("_update_reject")(body, 7, 0, 0, "", stub_version)
    assert got == expect == update_reject_reason(body, 7, 0, 0, "", stub_version)


@pytest.mark.parametrize(("body_account", "dev_account", "expect"), [
    ("acctB", "acctA", "account"),      # mismatch -> reject, mirroring the host
    ("acctA", "acctA", None),           # match -> pass
    ("acctB", "", None),                # device has no account ('' = self-host) -> no check
])
def test_update_reject_account_mirrors_host(body_account, dev_account, expect):
    from openmv_ota.ota.manifest import update_reject_reason
    body = {"schema": 1, "product_id": 7, "payload_version": 10, "account_id": body_account}
    got = inst("_update_reject")(body, 7, 0, 0, dev_account)
    assert got == expect == update_reject_reason(body, 7, 0, 0, dev_account)


@pytest.mark.parametrize(("capable", "golden", "sha"), [
    (False, 0, ""), (True, 100, "ab" * 32), (True, 100, "cd" * 32),   # sha mismatch -> full
    (True, 100, ""), (True, 999, "ab" * 32),
])
def test_select_rep_mirrors_host(capable, golden, sha):
    from openmv_ota.ota.manifest import select_representation
    body = {"representations": [
        {"format": "full", "url": "https://x/f.gz", "size": 900},
        {"format": "ocdl", "url": "https://x/d.gz", "size": 40, "base_payload_version": 100,
         "base_body_sha256": "ab" * 32},
        {"format": "lzma", "url": "https://x/w.gz", "size": 1},
    ]}
    assert (inst("_select_rep")(body, capable, golden, sha)
            == select_representation(body, capable, golden, sha))


def test_select_rep_skips_an_artifact_under_a_cipher_it_does_not_have():
    """A later release may carry a copy under a newer cipher beside the one every camera can
    open. A camera that only has today's must pass over the newer one, however small it is,
    and both pickers must agree."""
    from openmv_ota.ota import payload
    from openmv_ota.ota.manifest import PAYLOAD_ALG, select_representation
    assert PAYLOAD_ALG == payload.ALG
    ours = {"format": "full", "url": "https://x/f.gz", "size": 900,
            "enc": {"alg": "aes-256-cbc", "iv": "00" * 16, "size": 10, "wraps": {}}}
    newer = {"format": "full", "url": "https://x/n.gz", "size": 5,
             "enc": {"alg": "something-newer", "iv": "00" * 16, "size": 10}}
    clear = {"format": "full", "url": "https://x/c.gz", "size": 950}
    for reps, want in (([newer, ours], ours), ([newer, clear], clear), ([newer], None),
                       ([clear, ours], ours)):
        body = {"representations": reps}
        assert inst("_select_rep")(body, False, 0, "") == want
        assert select_representation(body, False, 0, "") == want


def test_select_rep_none_when_nothing_usable():
    body = {"representations": [
        {"format": "ocdl", "url": "https://x/d.gz", "size": 40, "base_payload_version": 1,
         "base_body_sha256": "ab" * 32}]}
    assert inst("_select_rep")(body, False, 0, "ab" * 32) is None


def test_trailer_version_mirrors_trailer():
    import hashlib

    from openmv_ota.ota import ES256, Trailer, algorithm_for, pack_trailer, signed_region
    from openmv_ota.ota.keys import generate_private_key
    from openmv_ota.ota.sign import sign_region
    from openmv_ota.ota.version import encode_app_version
    pv = encode_app_version("3.4.5")
    spec = algorithm_for(ES256)
    priv = generate_private_key(spec)
    body = b"B" * 48
    from tests import trust
    t = Trailer(body_size=len(body), meta={}, product_id=7, payload_version=pv,
                body_sha256=hashlib.sha256(body).digest(), certificate=trust.certificate(priv))
    t.signature = sign_region(priv, signed_region(t), spec)
    trailer = pack_trailer(t)
    assert inst("_trailer_version")(trailer) == pv            # reads payload_version
    assert inst("_trailer_version")(b"\x00" * 4) == 0         # too short -> 0
    assert inst("_trailer_version")(b"XXXX" + trailer[4:]) == 0  # bad magic -> 0
    # ...and the base-identity field, pinned against the same real trailer: this hex is
    # what _select_rep compares to a delta rep's base_body_sha256
    assert inst("_trailer_body_sha")(trailer) == hashlib.sha256(body).hexdigest()
    assert inst("_trailer_body_sha")(b"\x00" * 4) == ""       # too short -> ""
    assert inst("_trailer_body_sha")(b"XXXX" + trailer[4:]) == ""  # bad magic -> ""


# --- installing from a file on a mounted filesystem (SD card) ----------------

def test_is_path():
    assert inst("_is_path")("/sd/fw/m.bin")
    assert inst("_is_path")("fw/m.bin")
    assert not inst("_is_path")("https://host/m.bin")
    assert not inst("_is_path")("http://host/m.bin")     # scheme -> _parse_url's plaintext refusal


def test_resolve_url_for_paths():
    r = inst("_resolve_url")
    assert r("/sd/fw/m.bin", "img.gz") == "/sd/fw/img.gz"
    assert r("/sd/fw/m.bin", "./img.gz") == "/sd/fw/img.gz"
    assert r("m.bin", "img.gz") == "img.gz"              # bare relative base: sibling in cwd
    assert r("/sd/m.bin", "https://cdn/x.gz") == "https://cdn/x.gz"  # absolute rep: as-is


def test_read_manifest_file(tmp_path):
    p = tmp_path / "m.bin"
    p.write_bytes(b"M" * 100)
    assert inst("_read_manifest_file")(str(p)) == b"M" * 100
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (inst("_MANIFEST_MAX") + 1))
    with pytest.raises(ValueError):                      # the HTTPS manifest cap applies to files too
        inst("_read_manifest_file")(str(big))
    with pytest.raises(OSError):                         # unreadable path raises straight to the app
        inst("_read_manifest_file")(str(tmp_path / "absent.bin"))


def _vet_cfg(product_id=7, roots=None, last_epoch=0):
    import types
    from tests import trust
    return types.SimpleNamespace(ROOT_KEYS=trust.ROOTS if roots is None else roots,
                                 PRODUCT_ID=product_id, PLATFORM_VERSION=0, last_epoch=last_epoch)


def test_vet_manifest_trusts_only_a_root_signed_certificate():
    """The camera embeds roots, not keys: an unknown root, a certificate the root did not sign, a
    retired certificate (older than the epoch this camera confirmed) and a bad signature are the
    four refusals, in boot.py's order, and the first three read as one to the app: untrusted key."""
    from openmv_ota.ota import ES256, algorithm_for
    from openmv_ota.ota.keys import generate_private_key
    from openmv_ota.ota.manifest import Manifest, pack_manifest, signed_region
    from openmv_ota.ota.sign import sign_region
    from tests import trust
    vet = inst("_vet_manifest")
    verify = trust.verify                                   # real ECDSA, host-side
    good = _host_manifest(body=_sd_body(), epoch=2)
    assert vet("/sd/m.bin", good, _vet_cfg(), verify, 0, 0, True) is not None
    with pytest.raises(OSError, match="untrusted key"):                 # no such root
        vet("/sd/m.bin", good, _vet_cfg(roots={1: trust.ROOT_PUB}), verify, 0, 0, True)
    with pytest.raises(OSError, match="untrusted key"):                 # root bytes differ
        rogue = trust.pub_bytes(generate_private_key(trust.SPEC))
        vet("/sd/m.bin", good, _vet_cfg(roots={0: rogue}), verify, 0, 0, True)
    # a factory key's certificate is taken too: the factory build's image is published under
    # it, as a fleet's first release
    assert vet("/sd/m.bin", _host_manifest(body=_sd_body(), epoch=2, kind=1), _vet_cfg(), verify,
               0, 0, True) is not None
    with pytest.raises(OSError, match="retired key"):                   # epoch below the floor
        vet("/sd/m.bin", good, _vet_cfg(last_epoch=3), verify, 0, 0, True)
    with pytest.raises(OSError, match="retired key"):                   # ...or the floor on flash:
        vet("/sd/m.bin", good, _vet_cfg(), verify, 0, 0, True, epoch_floor=3)   # recovery mounts no image
    assert vet("/sd/m.bin", good, _vet_cfg(last_epoch=2), verify, 0, 0, True, epoch_floor=2) is not None
    for sha in (None, "ab" * 31, 7):                                    # no hash, no integrity gate
        body = _sd_body()
        body.pop("sha256") if sha is None else body.update(sha256=sha)
        with pytest.raises(OSError, match="names no image sha256"):
            vet("/sd/m.bin", _host_manifest(body=body), _vet_cfg(), verify, 0, 0, True)
    spec = algorithm_for(ES256)
    signer, other = generate_private_key(spec), generate_private_key(spec)
    m = Manifest(body=_sd_body(), certificate=trust.certificate(other), sig_alg=ES256)
    m.signature = sign_region(signer, signed_region(m), spec)           # a key the cert is not for
    with pytest.raises(OSError, match="does not verify"):
        vet("/sd/m.bin", pack_manifest(m), _vet_cfg(), verify, 0, 0, True)


def _sd_body(rep_url="img.gz", fmt="full", base=None):
    rep = {"format": fmt, "url": rep_url, "size": 9}
    if base is not None:
        rep["base_payload_version"] = base
    return {"schema": 1, "product_id": 7, "payload_version": 33685760,
            "min_platform_version": 0, "sha256": "ab" * 32, "representations": [rep]}


def test_vet_manifest_happy_path_resolves_beside_the_manifest():
    url, fmt, sha, wbits, alt, enc, crypt = inst("_vet_manifest")(
        "/sd/fw/m.bin", _host_manifest(body=_sd_body()), _vet_cfg(), lambda *a: True, 0, 0, True)
    assert (url, fmt, sha, wbits) == ("/sd/fw/img.gz", "full", "ab" * 32, 0)
    assert alt is None                                  # full chosen -> nothing to demote to
    assert enc is None                                  # this manifest declares no encryption


def test_vet_manifest_hands_back_the_full_fallback_when_a_delta_is_chosen():
    """The demote path's input: a chosen delta rides with the full rep's (url, wbits), so a
    delta that fails its post-write sha check costs one attempt, not the install."""
    base_pv, base_sha = 100, "ef" * 32
    body = _sd_body()
    body["representations"] = [
        {"format": "full", "url": "img.gz", "size": 900, "wbits": 13},
        {"format": inst("_DELTA_FORMAT"), "url": "d.gz", "size": 40,
         "base_payload_version": base_pv, "base_body_sha256": base_sha},
    ]
    url, fmt, sha, wbits, alt, _enc, _crypt = inst("_vet_manifest")(
        "/sd/fw/m.bin", _host_manifest(body=body), _vet_cfg(), lambda *a: True,
        0, base_pv, True, base_sha)
    assert (url, fmt) == ("/sd/fw/d.gz", inst("_DELTA_FORMAT"))
    # resolved like the chosen rep, and carrying how to decrypt it -- a demote that lost
    # the enc block would download the full image and inflate ciphertext
    assert alt == ("/sd/fw/img.gz", 13, None)
    # ...and the fallback is a full image this camera can open: one under a cipher it does
    # not have is passed over for the next
    body["representations"].insert(0, {"format": "full", "url": "newer.gz", "size": 2000,
                                       "enc": {"alg": "something-newer"}})
    alt = inst("_vet_manifest")("/sd/fw/m.bin", _host_manifest(body=body), _vet_cfg(),
                                lambda *a: True, 0, base_pv, True, base_sha)[4]
    assert alt == ("/sd/fw/img.gz", 13, None)


def test_vet_manifest_requires_the_base_sha_for_a_delta():
    """Version match alone no longer qualifies a delta (--allow-republish breaks version
    uniqueness); with the sha absent or wrong the device takes the full image."""
    base_pv = 100
    body = _sd_body()
    body["representations"] = [
        {"format": "full", "url": "img.gz", "size": 900},
        {"format": inst("_DELTA_FORMAT"), "url": "d.gz", "size": 40,
         "base_payload_version": base_pv, "base_body_sha256": "ef" * 32},
    ]
    raw = _host_manifest(body=body)
    for device_sha in ("", "00" * 32):                  # unparseable trailer / different bytes
        url, fmt, _sha, _wbits, alt, _enc, _crypt = inst("_vet_manifest")(
            "/sd/fw/m.bin", raw, _vet_cfg(), lambda *a: True, 0, base_pv, True, device_sha)
        assert fmt == "full" and alt is None


def test_vet_manifest_carries_wbits():
    body = _sd_body()
    body["representations"][0]["wbits"] = 13
    out = inst("_vet_manifest")("/sd/m.bin", _host_manifest(body=body), _vet_cfg(),
                                lambda *a: True, 0, 0, True)
    assert out[3] == 13                                 # the small-window hint, signed


def test_vet_manifest_rejections():
    raw = _host_manifest(body=_sd_body())
    ok = lambda *a: True                                              # noqa: E731
    with pytest.raises(OSError, match="untrusted key"):
        inst("_vet_manifest")("/sd/m.bin", raw, _vet_cfg(roots={}), ok, 0, 0, True)
    cert_ok_only = lambda alg, pub, sig, msg: len(msg) == 96   # noqa: E731  the root's 96 signed bytes pass
    with pytest.raises(OSError, match="does not verify"):      # ...the manifest signature does not
        inst("_vet_manifest")("/sd/m.bin", raw, _vet_cfg(), cert_ok_only, 0, 0, True)
    with pytest.raises(OSError, match="rejected \\(board\\)"):
        inst("_vet_manifest")("/sd/m.bin", raw, _vet_cfg(product_id=9), ok, 0, 0, True)
    with pytest.raises(OSError, match="rejected \\(rollback\\)"):  # the floor holds on-disk too
        inst("_vet_manifest")("/sd/m.bin", raw, _vet_cfg(), ok, 99999999, 0, True)
    delta_only = _host_manifest(body=_sd_body(fmt=inst("_DELTA_FORMAT"), base=1))
    with pytest.raises(OSError, match="no usable representation"):    # SINGLE mode: no delta base
        inst("_vet_manifest")("/sd/m.bin", delta_only, _vet_cfg(), ok, 0, 0, False)


def test_fetch_manifest_file_end_to_end(tmp_path):
    p = tmp_path / "OPENMV_N6-manifest.bin"
    p.write_bytes(_host_manifest(body=_sd_body(rep_url="OPENMV_N6-ota.img.gz")))
    url, fmt, sha, wbits, _alt, _enc, _crypt = inst("_fetch_manifest_file")(
        str(p), _vet_cfg(), lambda *a: True)
    assert url == str(tmp_path / "OPENMV_N6-ota.img.gz")  # resolved beside the manifest
    assert (fmt, sha, wbits) == ("full", "ab" * 32, 0)


def test_open_body_returns_the_file_stream(tmp_path):
    p = tmp_path / "i.gz"
    p.write_bytes(b"GZDATA")
    body = inst("_open_body")(str(p), None, None, None, inst("_noop"))
    try:
        buf = bytearray(8)
        assert body.readinto(buf) == 6 and bytes(buf[:6]) == b"GZDATA"  # what DeflateIO consumes
    finally:
        body.close()


# --- delta apply: device streaming mirror of ota.delta.apply_delta -----------

def _old_read_of(base):
    return lambda off, n: base[off:off + n]


class _SrcOf:
    """A src.read(n) over raw patch bytes (stands in for the DeflateIO patch stream)."""
    def __init__(self, data, step=7):
        self.data, self.pos, self.step = data, 0, step

    def read(self, n):
        n = min(n, self.step)                             # dribble it out to exercise buffering
        out = self.data[self.pos:self.pos + n]
        self.pos += len(out)
        return out


def test_delta_format_pinned_to_host():
    from openmv_ota.ota.manifest import DELTA_FORMAT
    assert inst("_DELTA_FORMAT") == DELTA_FORMAT


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_delta_stream_mirrors_host_apply(seed):
    from openmv_ota.ota.delta import apply_delta, make_delta
    base = bytes((i * 31 + seed) & 0xFF for i in range(8000))
    target = bytearray(base[:3000] + b"INSERTED-NEW-BYTES" + base[3200:] + b"tail" * 50)
    for i in range(0, len(target), 50):                   # scattered edits -> nonzero diffs
        target[i] ^= 0x5A
    target = bytes(target)
    patch = make_delta(base, target)
    gen = inst("_delta_stream")(inst("_PatchReader")(_SrcOf(patch)), _old_read_of(base), 256)
    assert b"".join(bytes(p) for p in gen) == apply_delta(base, patch) == target


def test_delta_stream_via_readinto_source():
    # drives _PatchReader's readinto() branch (the on-device DeflateIO path) rather than read()
    from openmv_ota.ota.delta import apply_delta, make_delta
    base = bytes((i * 17) & 0xFF for i in range(4000))
    target = base[:1000] + b"NEW-BYTES" + base[1009:]
    patch = make_delta(base, target)
    gen = inst("_delta_stream")(inst("_PatchReader")(_SourceOf(patch, step=100)),
                                _old_read_of(base), 256)
    assert b"".join(bytes(p) for p in gen) == apply_delta(base, patch) == target


def test_gen_reader_serves_readinto():
    # _GenReader re-chunks arbitrary delta pieces into the caller's fixed buffer via readinto,
    # carrying any partial piece across calls (buffer size 100 << the 512-byte delta chunk).
    from openmv_ota.ota.delta import make_delta
    base = bytes(range(256)) * 30
    target = base[:2000] + b"X" * 40 + base[2000:]
    patch = make_delta(base, target)
    gen = inst("_delta_stream")(inst("_PatchReader")(_SrcOf(patch)), _old_read_of(base), 512)
    rd = inst("_GenReader")(gen)
    out = bytearray()
    buf = bytearray(100)
    mv = memoryview(buf)
    while True:
        n = rd.readinto(mv)
        if n == 0:
            break
        out += mv[:n]
    assert bytes(out) == target


def test_delta_stream_bad_magic():
    gen = inst("_delta_stream")(inst("_PatchReader")(_SrcOf(b"NOPE\x00\x00")),
                                _old_read_of(b""), 64)
    with pytest.raises(OSError, match="bad delta"):
        list(gen)


def test_patch_reader_truncated_varint_and_exact():
    pr = inst("_PatchReader")(_SrcOf(b""))
    with pytest.raises(OSError, match="truncated"):
        pr.read_uvarint()
    pr2 = inst("_PatchReader")(_SrcOf(b"ab"))
    with pytest.raises(OSError, match="truncated"):
        pr2.read_exact(8)


def test_delta_varint_cap_is_pinned_to_host():
    from openmv_ota.ota.delta import _VARINT_MAX
    assert inst("_DELTA_VARINT_MAX") == _VARINT_MAX


def test_patch_reader_refuses_a_runaway_varint():
    """The patch is unverified while it is applied. A run of 0xFF bytes was one endless varint,
    growing a bigint 7 bits per byte on the device heap -- an allocation sized by the wire.
    Refused at the 11th byte; the longest legal varint (10 bytes) still decodes."""
    pr = inst("_PatchReader")(_SrcOf(b"\xff" * 5000 + b"\x01"))
    with pytest.raises(OSError, match="varint too long"):
        pr.read_uvarint()
    from openmv_ota.ota.delta import _write_uvarint
    ok = bytearray()
    _write_uvarint(ok, (1 << 64) - 1)
    assert inst("_PatchReader")(_SrcOf(bytes(ok))).read_uvarint() == (1 << 64) - 1


def _delta_ops(target_size, *ops):
    """A hand-built OCDL patch: ``ops`` are (extra_len, diff_len, seek, payload)."""
    from openmv_ota.ota.delta import MAGIC, _write_svarint, _write_uvarint
    out = bytearray(MAGIC)
    _write_uvarint(out, target_size)
    for extra_len, diff_len, seek, payload in ops:
        _write_uvarint(out, extra_len)
        _write_uvarint(out, diff_len)
        _write_svarint(out, seek)
        out += payload
    return bytes(out)


def test_delta_stream_refuses_a_seek_before_the_base():
    """Found by the fuzz suite: b'OCDL\\x01\\x00\\x01\\x01\\x01' seeks the base cursor to -1.
    run()'s base_read only guards the TOP of the base region, and on device the read is a raw
    XIP alias (uctypes.bytearray_at(base + off)) -- so a negative cursor read memory BEFORE the
    running slot. (On the host the slice wrapped silently, then IndexError'd.) The applier now
    refuses it before any base read happens."""
    reads = []

    def base_read(off, n):
        reads.append(off)
        return bytes(n)
    for patch in (b"OCDL\x01\x00\x01\x01\x01",                   # the fuzzer's find
                  _delta_ops(8, (0, 4, 0, bytes(4)), (0, 4, -9, bytes(4)))):
        with pytest.raises(OSError, match="before the base"):
            list(inst("_delta_stream")(inst("_PatchReader")(_SrcOf(patch)), base_read, 64))
    assert all(off >= 0 for off in reads)


def test_delta_stream_refuses_an_op_that_emits_nothing():
    """(extra 0, diff 0) consumes three patch bytes and yields nothing: no output, so no feed
    and no end until the patch runs out -- and a gzip of zeros inflates ~1000:1."""
    patch = _delta_ops(4, (0, 0, 0, b""), (4, 0, 0, b"abcd"))
    with pytest.raises(OSError, match="no progress"):
        list(inst("_delta_stream")(inst("_PatchReader")(_SrcOf(patch)), _old_read_of(b""), 64))


def test_delta_stream_refuses_an_op_past_target_size():
    patch = _delta_ops(3, (5, 0, 0, b"abcde"))
    with pytest.raises(OSError, match="overruns its target"):
        list(inst("_delta_stream")(inst("_PatchReader")(_SrcOf(patch)), _old_read_of(b""), 64))


def test_delta_stream_and_host_refuse_the_same_patches():
    """The device mirror and the host reference agree on every malformed op above."""
    from openmv_ota.ota.delta import apply_delta
    from openmv_ota.ota.errors import OtaError
    for patch in (_delta_ops(4, (0, 0, 0, b""), (4, 0, 0, b"abcd")),
                  _delta_ops(3, (5, 0, 0, b"abcde")),
                  _delta_ops(4, (0, 4, -1, bytes(4)))):
        with pytest.raises(OtaError):
            apply_delta(bytes(16), patch)
        with pytest.raises(OSError):
            list(inst("_delta_stream")(inst("_PatchReader")(_SrcOf(patch)),
                                       _old_read_of(bytes(16)), 64))


def test_add_zero_copy_and_pure_add():
    # all-zero diff -> straight copy; nonzero -> (old+diff) mod 256 (pure fallback on host)
    assert inst("_add")(b"\x10\x20", b"\x00\x00") == b"\x10\x20"
    assert inst("_add")(b"\xff\x02", b"\x01\x05") == b"\x00\x07"   # wraps mod 256


# --- _read_all (the manifest is read into RAM, not streamed) -----------------

class _FakeBody:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def readinto(self, buf):
        chunk = self.data[self.pos:self.pos + len(buf)]
        buf[:len(chunk)] = chunk
        self.pos += len(chunk)
        return len(chunk)


def test_read_all_reads_to_eof():
    assert inst("_read_all")(_FakeBody(b"manifest" * 200), 100000) == b"manifest" * 200


def test_read_all_keeps_whole_buffers_however_small_the_reads():
    """A body sent a byte a read was a bytes object a byte: for an 8 KiB manifest, a few
    hundred KiB of heap at the sender's pace."""
    class _Drip:
        def __init__(self, data):
            self.data, self.pos = data, 0

        def readinto(self, buf):
            if self.pos >= len(self.data) or not len(buf):
                return 0
            buf[0] = self.data[self.pos]
            self.pos += 1
            return 1
    data = bytes(range(256)) * 5 + b"tail"
    made = []
    real = bytes

    class _Counting(bytes):
        def __new__(cls, *a):
            made.append(1)
            return real.__new__(cls, *a)
    import builtins
    assert inst("_read_all")(_Drip(data), 100000) == data
    assert inst("_read_all")(_Drip(b""), 10) == b""
    _mod.bytes = _Counting
    try:
        assert inst("_read_all")(_Drip(data), 100000) == data
    finally:
        del _mod.bytes
    assert len(made) == 3 and builtins.bytes is real          # two whole buffers and the rest


def test_read_all_rejects_oversize():
    with pytest.raises(ValueError, match="larger than"):
        inst("_read_all")(_FakeBody(b"x" * 5000), 1000)


def test_install_stream_image_too_large():
    block = 4096
    front = 2 * block
    with pytest.raises(ValueError):
        _run_install(b"\xff" * (front + block), front, block)


def test_install_stream_image_too_small():
    block = 4096
    front = 3 * block
    with pytest.raises(ValueError):
        _run_install(b"\xff" * (front - block), front, block)


def test_install_stream_erase_verify_fails():
    block = 4096
    front = 2 * block

    class BadErase(_FakeFlash):
        def erase(self, total):
            pass                                  # erase silently does nothing

    flash = BadErase(front)
    flash.erase(front)                      # the caller's erase silently did nothing
    with pytest.raises(OSError):            # _install_stream's read-back verify catches it
        inst("_install_stream")(_SourceOf(b"\xff" * front), flash.write,
                                flash.readback, front, block, _noop)


def test_install_stream_write_verify_fails():
    block = 4096
    front = 3 * block

    class BadWrite(_FakeFlash):
        def write(self, off, data):
            self.mem[off:off + len(data)] = b"\x00" * len(data)  # corrupt the write

    image = bytearray(b"\xff" * front)
    image[:48] = b"DATA" * 12                # past the held-back first bytes
    flash = BadWrite(front)
    flash.erase(front)
    with pytest.raises(OSError, match="write verify failed"):
        inst("_install_stream")(_SourceOf(bytes(image)), flash.write,
                                flash.readback, front, block, _noop)


def test_install_stream_arm_verify_fails():
    block = 4096
    front = 2 * block

    class DropPending(_FakeFlash):
        def write(self, off, data):
            if data == inst("PENDING"):
                return                            # pretend the arm write vanished
            super().write(off, data)

    flash = DropPending(front)
    flash.erase(front)
    with pytest.raises(OSError):
        inst("_install_stream")(_SourceOf(b"\xff" * front), flash.write,
                                flash.readback, front, block, _noop)


def test_log_is_a_null_logger_on_host():
    # openmv_log is absent off-device, so the installer's `log` is a null logger -- the
    # device paths call log.debug/info/warning/error unconditionally (no is-not-None guard).
    log = inst("log")
    assert log.debug("d") is None
    assert log.info("i") is None
    assert log.warning("w") is None
    assert log.error("e") is None
    assert log.critical("c") is None


def test_the_host_tick_fallbacks_are_usable():
    """CPython's `time` has no ticks_ms/ticks_diff, so the installer defines no-op stand-ins. They
    exist so the erase loop's "worst single flash op" timing compiles and runs on the host; on
    device the real monotonic ones are imported. A stand-in that raised would only surface on
    hardware, mid-install, which is the worst possible place to find out."""
    assert _mod.ticks_ms() == 0
    assert _mod.ticks_diff(7, 2) == 5


# --- payload decryption -----------------------------------------------------
#
# The artifact a camera downloads is ciphertext. These pin the device side of that:
# what arrives on the socket, what DeflateIO is handed, and what happens when the
# stream is short, the algorithm is unknown, or this board holds none of the keys the
# release was encrypted for.

class _HostAes:
    """cryptolib.aes, as CPython. Same constructor and the same two decrypt forms the
    device uses -- ``decrypt(buf)`` for the key wrap, ``decrypt(in, out)`` for the
    stream -- so the installer code under test is the device's, not a host variant."""

    def __init__(self, key, mode, iv):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        assert mode == inst("_AES_CBC")
        self._d = Cipher(algorithms.AES(bytes(key)), modes.CBC(bytes(iv))).decryptor()

    def decrypt(self, data, out=None):
        plain = self._d.update(bytes(data))
        if out is None:
            return plain
        out[:len(plain)] = plain
        return len(plain)


class _Dribble:
    """A source that hands back at most ``n`` bytes per call -- what a real socket does,
    and what the resume path produces after a dropped connection."""

    def __init__(self, data, n=1):
        self._data, self._n, self._pos = data, n, 0

    def readinto(self, buf):
        take = min(len(buf), self._n, len(self._data) - self._pos)
        buf[:take] = self._data[self._pos:self._pos + take]
        self._pos += take
        return take

    def close(self):
        self._closed = True


def _drain(stream, chunk=7):
    out = bytearray()
    buf = bytearray(chunk)
    while True:
        n = stream.readinto(buf)
        if not n:
            return bytes(out)
        out += buf[:n]


def test_the_artifact_comes_back_out_of_the_stream_byte_for_byte():
    """Odd read sizes on both sides: the consumer asks for 7 bytes at a time, the socket
    delivers 3. Neither is a multiple of the block, and the artifact is not block-aligned
    either -- which is the case that would quietly hand DeflateIO a padded stream."""
    import gzip

    from openmv_ota.ota import payload

    artifact = gzip.compress(b"slot image bytes" * 61, mtime=0)
    keys = {1: payload.new_key()}
    ciphertext, enc = payload.encrypt_artifact(artifact, keys)
    assert len(artifact) % 16                            # the case that needs the size field

    stream = inst("_decrypting")(_Dribble(ciphertext, 3), enc, keys, _HostAes)
    out = _drain(stream)
    assert out == artifact                               # no padding bytes, no short read
    assert gzip.decompress(out) == b"slot image bytes" * 61


def test_a_one_byte_read_of_the_artifact_does_not_slice():
    """DeflateIO's read pattern: one byte per call, over the whole artifact."""
    import gzip

    from openmv_ota.ota import payload

    artifact = gzip.compress(b"slot image bytes" * 61, mtime=0)
    keys = {1: payload.new_key()}
    ciphertext, enc = payload.encrypt_artifact(artifact, keys)
    stream = inst("_decrypting")(_Dribble(ciphertext, 100), enc, keys, _HostAes)
    assert _drain_bytes(stream) == artifact


def test_each_ciphertext_refill_feeds_the_watchdog():
    """The same feed for an image read from a file, where no body sits under the decrypt."""
    from openmv_ota.ota import payload

    artifact = bytes(range(256)) * 16
    keys = {1: payload.new_key()}
    ciphertext, enc = payload.encrypt_artifact(artifact, keys)
    fed = []
    stream = inst("_decrypting")(_Dribble(ciphertext, 100), enc, keys, _HostAes, None,
                                 lambda: fed.append(1))
    assert _drain_bytes(stream) == artifact
    assert len(fed) >= len(artifact) // inst("_DEC_CHUNK")


def test_decryption_costs_the_same_memory_whatever_the_image_is():
    """The RAM rule, at the layer that would be easiest to break it in: the buffers are
    fixed, not sized by the image, the response, or a length field in the manifest."""
    from openmv_ota.ota import payload

    keys = {1: payload.new_key()}
    small, enc_small = payload.encrypt_artifact(b"x" * 32, keys)
    big, enc_big = payload.encrypt_artifact(b"y" * (4 * 1024 * 1024), keys)
    a = inst("_decrypting")(_Dribble(small, 64), enc_small, keys, _HostAes)
    b = inst("_decrypting")(_Dribble(big, 64), enc_big, keys, _HostAes)
    for s in (a, b):
        assert len(s._cbuf) == inst("_DEC_CHUNK") and len(s._pbuf) == inst("_DEC_CHUNK")


def test_a_short_download_is_a_truncation_not_an_end_of_file():
    """The manifest says how long the artifact is. A stream that stops earlier has been
    cut off, and saying so beats handing the decompressor a plausible prefix."""
    from openmv_ota.ota import payload

    keys = {1: payload.new_key()}
    ciphertext, enc = payload.encrypt_artifact(b"z" * 600, keys)
    stream = inst("_decrypting")(_Dribble(ciphertext[:-16], 64), enc, keys, _HostAes)
    with pytest.raises(ValueError, match="ended early"):
        _drain(stream)


def test_a_camera_uses_the_newest_key_both_sides_hold():
    """Through a rotation a release carries a wrap per live key. A camera that has been
    updated uses the one it was updated to, so dropping the old wrap later is a non-event."""
    from openmv_ota.ota import payload

    old, new = payload.new_key(), payload.new_key()
    ciphertext, enc = payload.encrypt_artifact(b"payload" * 100, {1: old, 2: new})
    for held in ({1: old}, {1: old, 2: new}, {2: new}):
        stream = inst("_decrypting")(_Dribble(ciphertext, 128), enc, held, _HostAes)
        assert _drain(stream) == b"payload" * 100
    # and the newest is the one actually used
    assert inst("_unwrap_key")(enc, {1: old, 2: new}, _HostAes) \
        == payload.unwrap_key(new, bytes.fromhex(enc["wraps"]["2"]))


def test_a_release_encrypted_for_keys_this_board_does_not_have_says_so():
    """Better than downloading four megabytes and inflating noise: this is a device that
    was never built for this release, and the message names what it does hold."""
    from openmv_ota.ota import payload

    _ct, enc = payload.encrypt_artifact(b"data", {7: payload.new_key()})
    with pytest.raises(ValueError, match=r"no payload key for this image \(have \[1\]\)"):
        inst("_unwrap_key")(enc, {1: payload.new_key()}, _HostAes)


def test_an_unknown_algorithm_or_a_bad_length_is_refused_before_the_download():
    from openmv_ota.ota import payload

    keys = {1: payload.new_key()}
    _ct, enc = payload.encrypt_artifact(b"data", keys)
    bad_alg = dict(enc, alg="aes-256-gcm")
    with pytest.raises(ValueError, match="unsupported payload encryption"):
        inst("_decrypting")(None, bad_alg, keys, _HostAes)
    for bad_size in (-1, "12", None):
        with pytest.raises(ValueError, match="bad encrypted payload size"):
            inst("_decrypting")(None, dict(enc, size=bad_size), keys, _HostAes)
    with pytest.raises(ValueError, match="payload key wrap is 31 bytes"):
        inst("_unwrap_key")({"wraps": {"1": "aa" * 31}}, keys, _HostAes)


def test_closing_the_decrypting_stream_closes_the_socket_under_it():
    """The retry path closes the body to release whichever socket a resume left it
    holding. With a layer in between, that has to reach through it."""
    from openmv_ota.ota import payload

    keys = {1: payload.new_key()}
    ciphertext, enc = payload.encrypt_artifact(b"q" * 64, keys)
    src = _Dribble(ciphertext, 16)
    inst("_decrypting")(src, enc, keys, _HostAes).close()
    assert src._closed


# --- the compare window: small at import, widened on a board with heap to spare ------------

def test_is_all_compares_a_chunk_in_windows():
    """The compare constants are _CMP bytes (a whole chunk's worth cost the M4 8 KiB of a 43 KB
    heap at import); a longer chunk is compared window by window, tail included."""
    cmp_, ff, zero, is_all = inst("_CMP"), inst("_FF_MV"), inst("_ZERO_MV"), inst("_is_all")
    assert cmp_ < inst("_CHUNK")
    assert is_all(b"\xff" * (3 * cmp_ + 5), ff) is True            # whole windows + a tail
    assert is_all(bytearray(b"\xff" * cmp_), ff) is True           # exactly one window
    assert is_all(memoryview(b"\xff" * (2 * cmp_)), ff) is True    # a view input
    assert is_all(b"\xff" * 3, ff) is True                         # shorter than a window
    assert is_all(b"", ff) is True
    bad = bytearray(b"\xff" * (3 * cmp_ + 5))
    bad[cmp_ + 3] = 0                                              # inside the second window
    assert is_all(bad, ff) is False
    bad = bytearray(b"\xff" * (3 * cmp_ + 5))
    bad[-1] = 0                                                    # in the tail
    assert is_all(bad, ff) is False
    assert is_all(bytes(4 * cmp_), zero) is True
    assert is_all(b"\x00" * cmp_ + b"\x01", zero) is False
    assert inst("_add")(b"\x10" * (cmp_ + 1), bytes(cmp_ + 1)) == b"\x10" * (cmp_ + 1)


def test_set_compare_widens_to_a_chunk_and_back():
    small, chunk = inst("_CMP"), inst("_CHUNK")
    try:
        inst("_set_compare")(chunk)
        assert inst("_CMP") == chunk == len(inst("_FF_MV")) == len(inst("_ZERO_MV"))
        assert inst("_is_blank")(b"\xff" * chunk) is True          # one compare, no slice
        assert inst("_is_blank")(b"\xff" * (chunk - 1) + b"\x00") is False
        assert inst("_is_blank")(b"\xff" * (chunk + 7)) is True    # still windowed past it
        ff = inst("_FF_MV")
        inst("_set_compare")(chunk)                                # same size: a no-op
        assert inst("_FF_MV") is ff
    finally:
        inst("_set_compare")(small)
    assert inst("_CMP") == small and len(inst("_FF_MV")) == small


def test_fill_takes_several_short_reads_and_feeds_each():
    feeds = []
    mv = memoryview(bytearray(10))
    assert inst("_fill")(_SourceOf(b"abcdefghij", step=3), mv, 10, lambda: feeds.append(1)) == 10
    assert bytes(mv) == b"abcdefghij"
    assert len(feeds) == 4                                          # one feed per read
    mv = memoryview(bytearray(10))
    assert inst("_fill")(_SourceOf(b"abcd", step=3), mv, 10, _noop) == 4   # short only at EOF
    assert bytes(mv[:4]) == b"abcd"
    mv = memoryview(bytearray(10))
    assert inst("_fill")(_SourceOf(b"abcdef", step=100), mv, 4, _noop) == 4  # want < buffer
    assert bytes(mv[:4]) == b"abcd"


def test_install_stream_takes_a_primed_first_chunk():
    """A file image's first chunk is read into `work` BEFORE the erase (so DeflateIO's window is
    allocated ahead of the commit point); the loop takes it as its first fill, then reads on."""
    block = 4096
    front = 4 * block
    body = b"PRIMED." + b"\x01" * 5000                              # spans two chunks
    image = bytearray(b"\xff" * front)
    image[:len(body)] = body
    flash = _FakeFlash(front)
    flash.erase(front)
    src = _SourceOf(bytes(image))
    work = bytearray(block)
    n = inst("_fill")(src, memoryview(work), block, _noop)           # what run() does pre-erase
    assert n == block and src.pos == block
    inst("_install_stream")(src, flash.write, flash.readback, front, block, _noop,
                            None, None, None, None, work, None, 0, primed=n)
    assert flash.mem[:len(body)] == body
    assert flash.mem[front - 2 * block:front - 2 * block + 16] == inst("PENDING")


def test_a_stream_that_ends_short_has_its_last_odd_bytes_refused_unwritten():
    """The size check refuses a short image, and used to after its last chunk was programmed:
    an odd count of bytes, which is not a whole flash write unit on any board."""
    block = 4096
    front = 4 * block
    flash = _FakeFlash(front)
    flash.erase(front)
    wrote = []
    real = flash.write

    def write(off, data):
        wrote.append((off, len(data)))
        real(off, data)
    with pytest.raises(ValueError, match="image is %d bytes" % (block + 5)):
        inst("_install_stream")(_SourceOf(b"\x5a" * (block + 5)), write, flash.readback, front,
                                block, _noop, None, None, None, None, bytearray(block), None, 0)
    assert wrote and all(off % 16 == 0 and n % 16 == 0 for off, n in wrote)
    assert flash.mem[:32] == b"\xff" * 32                     # and never an image's head


def test_install_stream_primed_short_image_is_still_rejected():
    block = 4096
    front = 4 * block
    flash = _FakeFlash(front)
    flash.erase(front)
    src = _SourceOf(b"tiny")
    work = bytearray(block)
    n = inst("_fill")(src, memoryview(work), block, _noop)
    assert n == 4
    with pytest.raises(ValueError, match="image is 4 bytes"):
        inst("_install_stream")(src, flash.write, flash.readback, front, block, _noop,
                                None, None, None, None, work, None, 0, primed=n)


# --- the one-buffer reader: no per-recv allocation ------------------------------------------

def test_reader_reads_into_one_preallocated_buffer():
    seen = []

    def readinto(mv):
        seen.append(mv.obj if hasattr(mv, "obj") else None)
        mv[:2] = b"ok"
        return 2
    r = inst("_Reader")(readinto, size=64)
    assert r.read_exact(2) == b"ok" and r.read_exact(2) == b"ok"
    assert seen[0] is seen[1] is r._mem            # every recv lands in the SAME buffer


def test_reader_line_straddling_the_buffer_end_is_moved_to_the_front():
    r = _R(_recv_of(b"abcdefg\nhij", b"kl\nmore\n"), size=12)
    assert r.readline() == b"abcdefg\n"
    assert r.readline() == b"hijkl\n"               # "hij" was compacted to make room
    assert r.readline() == b"more\n"


def test_reader_line_longer_than_the_buffer_is_refused():
    r = _R(_recv_of(b"x" * 40), size=16)
    with pytest.raises(ValueError, match="too long"):
        r.readline()


def test_reader_readinto_some_copies_into_the_callers_buffer():
    r = _R(_recv_of(b"HTTP/1.1 200 OK\r\n\r\nBODYBYTES"), size=64)
    inst("_read_response")(r)
    out = bytearray(4)
    assert r.readinto_some(memoryview(out), 4) == 4 and out == b"BODY"
    assert r.readinto_some(memoryview(out), 2) == 2 and out[:2] == b"BY"
    assert r.read_some(100) == b"TES"
    assert r.readinto_some(memoryview(out), 4) == 0   # EOF


def test_body_readinto_of_an_empty_buffer_reads_nothing():
    body = inst("_make_body")(_R(_recv_of(b"abc")), {b"content-length": b"3"})
    assert body.readinto(bytearray(0)) == 0
    assert body.readinto(bytearray(8)) == 3


# --- the pre-erase window probe + the post-commit log mute ----------------------------------

def test_window_bytes_is_the_reps_wbits_or_the_gzip_default():
    assert inst("_window_bytes")(0) == 32768       # wbits 0 = gzip's default 15
    assert inst("_window_bytes")(12) == 4096       # a small-window image


def test_heap_fits_reports_a_failed_allocation():
    assert inst("_heap_fits")(32768) is True

    def full(_n):
        raise MemoryError
    assert inst("_heap_fits")(32768, alloc=full) is False


def test_quiet_past_commit_mutes_a_logger_with_no_handlers_of_its_own():
    import logging
    lg = logging.getLogger("test_quiet_past_commit_bare")
    lg.setLevel(logging.WARNING)
    inst("_quiet_past_commit")(lg)                 # records would fall through to ROMFS handlers
    assert lg.level == inst("_SILENT") > logging.CRITICAL


def test_quiet_past_commit_keeps_only_the_frozen_handler():
    import logging

    class Cloud(logging.Handler):                  # romfs code (openmv_cloud.logs)
        pass
    lg = logging.getLogger("test_quiet_past_commit_uart")
    lg.setLevel(logging.DEBUG)
    uart, cloud = logging.StreamHandler(), Cloud()
    lg.addHandler(uart)
    lg.addHandler(cloud)
    try:
        inst("_quiet_past_commit")(lg)             # the bench's UART handler keeps logging
        assert lg.handlers == [uart] and lg.level == logging.DEBUG
    finally:
        lg.removeHandler(uart)


def test_quiet_past_commit_mutes_when_only_romfs_handlers_were_attached():
    import logging
    lg = logging.getLogger("test_quiet_past_commit_cloud_only")
    lg.setLevel(logging.WARNING)
    lg.addHandler(logging.NullHandler())
    inst("_quiet_past_commit")(lg, keep=logging.StreamHandler)
    assert lg.handlers == [] and lg.level == inst("_SILENT")


def test_quiet_past_commit_ignores_the_null_logger():
    inst("_quiet_past_commit")(object())           # no handlers, no setLevel: nothing to do


def test_reader_readline_limit_below_the_buffer_size():
    r = _R(_recv_of(b"abcdefgh"), size=64)
    with pytest.raises(ValueError, match="too long"):
        r.readline(limit=4)


# --- the TLS rule, standalone (the installer cannot import openmv_ota) --------

class _Warns:
    def __init__(self):
        self.lines = []

    def warning(self, msg, *a):
        self.lines.append(msg)


@pytest.mark.parametrize(("ca", "cfg", "want"), [
    (b"PEM", type("C", (), {"TLS_VERIFY": True}), b"PEM"),     # anchors: always verified
    (b"PEM", type("C", (), {"TLS_VERIFY": False}), b"PEM"),    # ... even where it may skip
    (b"PEM", type("C", (), {}), b"PEM"),
    (b"", type("C", (), {"TLS_VERIFY": False}), None),         # M4/M7/H7: unverified
    (None, type("C", (), {"TLS_VERIFY": False}), None),
])
def test_tls_anchors_allows(monkeypatch, ca, cfg, want):
    monkeypatch.setattr(_mod, "_tls_warned", False)
    monkeypatch.setattr(_mod, "log", _Warns())
    assert inst("_tls_anchors")(ca, cfg) == want
    assert bool(_mod.log.lines) is (want is None)


@pytest.mark.parametrize("cfg", [type("C", (), {"TLS_VERIFY": True}), type("C", (), {}), None])
def test_tls_anchors_refuses_without_anchors_unless_built_unverified(cfg):
    """A True stamp, a missing stamp (an older firmware), or no cfg at all: refuse, pre-erase,
    exactly as before -- never a silent unverified download on a board that can verify."""
    for ca in (b"", None):
        with pytest.raises(OSError, match="no TLS trust anchors"):
            inst("_tls_anchors")(ca, cfg)


def test_tls_anchors_warns_once(monkeypatch):
    """Recovery retries the install with backoff; the warning is once per boot, not per try."""
    monkeypatch.setattr(_mod, "_tls_warned", False)
    monkeypatch.setattr(_mod, "log", _Warns())
    cfg = type("C", (), {"TLS_VERIFY": False})
    inst("_tls_anchors")(b"", cfg)
    inst("_tls_anchors")(b"", cfg)
    assert _mod.log.lines == ["tls: server not verified (this camera has no trust anchors)"]


def test_an_update_encrypted_for_each_camera_opens_with_its_lockbox():
    """One content key for the release, sealed to keykeeper; the camera gets it in a lockbox
    opened BEFORE the erase, and every representation decrypts with it."""
    import gzip

    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    from openmv_ota.build.device.openmv_se import trust
    from openmv_ota.ota import lockbox, payload

    class Camera:
        key = ec.generate_private_key(ec.SECP256R1())

        @classmethod
        def ecdh(cls, peer):
            return cls.key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(
                ec.SECP256R1(), bytes(peer)))

    class Se:
        @staticmethod
        def open_lockbox(box):
            return trust.open_lockbox(box, Camera, _HostAes)

    content_key = payload.new_key()
    publisher_keys = {1: payload.new_key()}                # NOT on the camera
    artifact = gzip.compress(b"per-camera image" * 40, mtime=0)
    sealed = {"v": 1, "key_id": 1, "eph": "", "nonce": "", "ct": ""}   # opaque to the camera
    ciphertext, enc = payload.encrypt_artifact(artifact, publisher_keys,
                                               content_key=content_key, sealed=sealed)
    point = Camera.key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    box = lockbox.make_lockbox(content_key, point).hex()
    key = inst("_lockbox_key")(box, enc, Se)
    assert key == content_key
    stream = inst("_decrypting")(_Dribble(ciphertext, 5), enc, {}, _HostAes, key)
    assert _drain(stream) == artifact
    assert payload.decrypt_artifact(ciphertext, publisher_keys, enc) == artifact   # the publisher
    assert inst("_lockbox_key")(None, {"wraps": {}}) is None             # not per-camera
    assert inst("_lockbox_key")(box, None) is None
    with pytest.raises(ValueError, match="without this camera's lockbox"):
        inst("_lockbox_key")(None, enc, Se)
    with pytest.raises(ValueError, match="without this camera's lockbox"):
        inst("_unwrap_key")(enc, publisher_keys, _HostAes)
    other = lockbox.make_lockbox(content_key, ec.generate_private_key(ec.SECP256R1())
                                 .public_key().public_bytes(Encoding.X962,
                                                            PublicFormat.UncompressedPoint))
    with pytest.raises(ValueError, match="isn't for this camera"):
        inst("_lockbox_key")(other.hex(), enc, Se)


def test_the_lockbox_opens_with_the_frozen_key_code(monkeypatch):
    import sys
    import types
    calls = []
    fake = types.SimpleNamespace(open_lockbox=lambda box: calls.append(box) or b"k" * 32)
    monkeypatch.setitem(sys.modules, "openmv_se", types.SimpleNamespace(trust=fake))
    assert inst("_lockbox_key")("ab", {"sealed": {}}) == b"k" * 32
    assert calls == [b"\xab"]


# --- the WINC's recv blocks: each one runs under relax() ---------------------

def test_recv_blocks_only_on_a_winc_transport():
    nic = object()

    class Winc:
        WINC = nic

    class Aliased(Winc):                                   # what the WINC boards' firmware exports
        WLAN = nic

    class Cyw43:
        WLAN = object()

    class Plain:
        pass
    assert inst("_recv_blocks")(Winc) is True              # the H7 Plus shield: recv waits for data
    assert inst("_recv_blocks")(Aliased) is True           # WLAN aliases the WINC: still the WINC
    assert inst("_recv_blocks")(Cyw43) is False            # cyw43 boards: non-blocking works
    assert inst("_recv_blocks")(Plain) is False            # LAN-only
    assert inst("_recv_blocks")() is False                 # the host has no `network` module


def test_relaxed_wraps_every_recv_in_a_bounded_relax():
    seen = []

    class Region:
        def __enter__(self):
            seen.append("enter")

        def __exit__(self, *a):
            seen.append("exit")
            return False

    class Wdt:
        def relax(self, max_ms):
            seen.append(max_ms)
            return Region()

    def readinto(mv):
        seen.append("recv")
        return 7
    call = inst("_relaxed")(readinto, Wdt())
    assert seen == [inst("_SOCK_TIMEOUT") * 1000]          # looked up once, before any recv
    assert call(memoryview(bytearray(8))) == 7
    assert call(memoryview(bytearray(8))) == 7
    assert seen == [inst("_SOCK_TIMEOUT") * 1000, "enter", "recv", "exit", "enter", "recv", "exit"]


def test_collect_fed_feeds_on_both_sides_of_a_relaxed_collect(monkeypatch):
    seen = []

    class Region:
        def __enter__(self):
            seen.append("enter")

        def __exit__(self, *a):
            seen.append("exit")
            return False

    class Wdt:
        @staticmethod
        def feed():
            seen.append("feed")

        @staticmethod
        def relax(max_ms=None):
            seen.append(("relax", max_ms))
            return Region()
    monkeypatch.setattr(_mod, "openmv_wdt", Wdt)
    monkeypatch.setattr(_mod.gc, "collect", lambda: seen.append("collect"))
    inst("_collect_fed")()
    assert seen == ["feed", ("relax", None), "enter", "collect", "exit", "feed"]


def test_collect_fed_is_a_no_op_without_a_watchdog(monkeypatch):
    monkeypatch.setattr(_mod, "openmv_wdt", None)
    monkeypatch.setattr(_mod.gc, "collect", lambda: pytest.fail("nothing to feed -> no collect"))
    assert inst("_collect_fed")() is None


def test_open_collects_fed_right_after_the_handshake():
    """Pinned by source: `_open` is device-only (pragma: no cover). The collect must sit between
    the connect (the handshake's churn) and the first allocation after it (the GET)."""
    import inspect
    src = inspect.getsource(inst("_open"))
    connect = src.index("_connect(host, port, ca_pem, socket, ssl)")
    collect = src.index("_collect_fed()")
    get = src.index("sock.write(_request_bytes(")
    reader = src.index("_Reader(readinto, feed, slack=_SLACK)")
    assert connect < collect < get < reader


# --- the status sector is the camera's: a stream may not carry a byte of it -------------------

@pytest.mark.parametrize("where", ["confirmed", "floor", "epoch", "last"])
def test_install_stream_refuses_status_bytes_before_writing_them(where):
    """The sha256 gate runs after the last chunk is on flash. A stream that put a CONFIRMED
    marker beside an old signed image, zeroed the carried floor, or wrote a floor of its own
    would leave that for the next boot to read, whatever the gate said afterwards."""
    from openmv_ota.ota import status
    block, front = 4096, 6 * 4096
    so = front - 2 * block
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    image[front - block:front - block + 4] = b"OMVR"       # a trailer is the image's to carry
    at = {"confirmed": so + status.CONFIRMED_OFFSET, "floor": so + inst("_FLOOR_OFF"),
          "epoch": so + inst("_EPOCH_OFF"), "last": so + block - 1}[where]
    image[at] = 0x00
    flash = _FakeFlash(front)
    flash.erase(front)
    with pytest.raises(OSError, match="status-sector bytes"):
        inst("_install_stream")(_SourceOf(bytes(image), step=1000), flash.write, flash.readback,
                                front, block, _noop, None, "00" * 32, None, None, None,
                                counter=5, floor=7, epoch=1)
    sector = bytes(flash.mem[so:so + block])
    carried = {so + inst("_FLOOR_OFF"), so + inst("_EPOCH_OFF")}
    # what the installer carried is there; nothing of the stream's is
    assert all(o in carried for o, _n in flash.writes if so <= o < so + block)
    assert sector[status.PENDING_OFFSET:status.PENDING_OFFSET + 16] == b"\xff" * 16
    assert sector[at - so] == 0xFF or (at in carried)
    assert flash.mem[front - block:front - block + 4] == b"\xff" * 4    # refused before the trailer


def test_install_stream_takes_a_blank_status_sector_split_across_fills():
    block, front = 4096, 5 * 4096
    image = bytearray(b"\xff" * front)
    image[:4] = b"DATA"
    image[front - block:front - block + 4] = b"OMVR"
    flash = _FakeFlash(front)
    flash.erase(front)
    inst("_install_stream")(_SourceOf(bytes(image), step=777), flash.write, flash.readback,
                            front, block, _noop, None, None, None, None, None, counter=1)
    assert flash.mem[front - 2 * block:front - 2 * block + 16] == inst("PENDING")


# --- an offer has to be NEWER than what runs --------------------------------------------------

def test_a_manifest_for_the_release_already_running_is_refused_before_the_erase():
    """The floor admits the running release itself. Whoever answers the check-in could
    replay its manifest with junk for an image: the other slot is erased, the install fails,
    the camera resets and does it again, with no fallback left."""
    reject = inst("_update_reject")
    body = {"schema": 1, "product_id": 7, "payload_version": 0x01010000, "publish_seq": 40}
    assert reject(body, 7, 0, 0x01000000) is None                          # no image running: recovery
    assert reject(body, 7, 0, 0x01000000, running=0x01000000) is None      # newer than what runs
    assert reject(body, 7, 0, 0x01000000, running=0x01010000) == "not-newer"
    assert reject(body, 7, 0, 0x01000000, running=0x02000000) == "not-newer"
    # a camera that changes product orders by the publish counter, here too
    assert reject(body, 0, 0, 10, running=39) is None
    assert reject(body, 0, 0, 10, running=40) == "not-newer"
    # through the vet: the running image's key comes off the config boot.py filled in
    vet, verify = inst("_vet_manifest"), __import__("tests.trust", fromlist=["x"]).verify
    raw = _host_manifest(body=_sd_body())
    cfg = _vet_cfg()
    cfg.last_payload_version = _sd_body()["payload_version"]
    with pytest.raises(OSError, match="not-newer"):
        vet("/sd/m.bin", raw, cfg, verify, 0, 0, True)
    cfg.last_payload_version -= 1
    assert vet("/sd/m.bin", raw, cfg, verify, 0, 0, True) is not None


def test_the_decrypt_layer_lets_a_held_block_go_on_its_first_read():
    """On a small heap the installer holds the inflate window's place with a placeholder, so
    DeflateIO's state lands in a smaller hole; the decrypt layer drops it on the first read,
    which DeflateIO makes between allocating its state and its window. (Measured on the M7:
    15.7 KB free, largest hole 5328 bytes, and the state then the window missed it by a
    hundred.)"""
    import gzip

    from openmv_ota.ota import payload

    artifact = gzip.compress(b"slot image bytes" * 61, mtime=0)
    keys = {1: payload.new_key()}
    ciphertext, enc = payload.encrypt_artifact(artifact, keys)
    stream = inst("_decrypting")(_Dribble(ciphertext, 64), enc, keys, _HostAes)
    assert stream.hold is None                           # nothing held unless the installer asks
    stream.hold = bytearray(4096)
    first = bytearray(16)
    assert stream.readinto(first) == 16 and stream.hold is None
    assert bytes(first) + _drain(stream) == artifact


# What json.loads took at its peak, in bytes, for each shape: MicroPython v1.29 (openmv's fork),
# the unix port built for 32 bits (-m32: the cameras' 16-byte heap blocks and 4-byte slots), with
# a counter in gc.c of blocks allocated and not freed, read after gc.collect() and gc.disable()
# around the call (so garbage the parse made counts, as it would on a camera that did not
# collect). The shapes are the ones the estimate comes closest on, and the ones a hostile
# answer would pick: short strings, numbers, empty containers, one long string.
_MEASURED = (
    (b"[" + b" ".join(b'"%s"' % (b"y" * 15) for _ in range(440)) + b"]", 16176),
    (b"[" + b" ".join(b'"%s"' % (b"x" * k) for k in range(60) for _ in range(3)) + b"]", 10816),
    (b"[" + b'"" ' * 2600 + b"]", 16416),
    (b"[" + b"1 " * 3000 + b"]", 16416),
    (b"[" + b"1.5 " * 1500 + b"]", 32224),
    (b"[" + b"1e300 " * 1000 + b"]", 20128),
    (b"[" + b"1073741824 " * 700 + b"]", 26544),
    (b"[" + b"12345678901234567890 " * 380 + b"]", 20336),
    (b"[" + (b"9" * 200 + b" ") * 30 + b"]", 7072),
    (b"[" + b"[]" * 1500 + b"]", 56240),
    (b"[" + b"{}" * 1500 + b"]", 32240),
    (b"[" + b"[[]]" * 1500 + b"]", 104240),
    (b"[" + b'{"a":1}' * 1100 + b"]", 78640),
    (b"{" + b" ".join(b'"k%d" %d' % (i, i) for i in range(700)) + b"}", 35072),
    (b"{" + b" ".join(b'"k%d" "%s"' % (i, b"v" * (i % 40)) for i in range(400)) + b"}", 36848),
    (b'["' + b"a" * 8000 + b'"]', 16064),
    (b'{"' + b"k" * 4000 + b'":"' + b"v" * 4000 + b'"}', 12112),
    (b'["' + b"\\u00e9" * 1300 + b'"]', 5264),
    (b"[" + b"true false null " * 500 + b"]", 12320),
    (b"[" * 64 + b"1" + b"]" * 64, 2320),
    (b'{"update":true,"manifest_url":"https://ota.example/m","release_id":"r1",'
     b'"poll_after_s":300}', 256),
    # the answer Round 21 measured: 8 KB sent, 455 strings of 16 characters
    (b"[" + b'"%s"' % (b"x" * 16) * 455 + b"]", 23936),
)


def _costs():
    from openmv_ota.build.device import openmv_ota as rt
    from openmv_ota.build.device import openmv_recovery as rec
    from openmv_ota.build.device.openmv_cloud import _lib
    from openmv_ota.ota.manifest import json_cost
    return (inst("_json_cost"), rt._json_cost, rec._json_cost, _lib._json_cost, json_cost)


def test_the_heap_estimate_is_never_less_than_the_parse_took():
    """Each cap is a bound on heap only if the estimate never comes in under what the parser
    takes; the five copies give one figure."""
    for b, peak in _MEASURED:
        got = {f(b) for f in _costs()}
        assert len(got) == 1 and got.pop() >= peak, (b[:40], peak)


def test_every_json_cost_is_one_cost():
    """The four device copies and the packer's are one function, over shapes like the ones
    json.dumps writes and the ones it doesn't."""
    import json
    import random
    rnd = random.Random(7)
    alphabet = 'ab"\\/[]{},:tfn0123 eE+-.é\n'

    def gen(depth):
        r = rnd.random()
        if depth > 3 or r < 0.3:
            return rnd.choice([rnd.randint(-10 ** 6, 10 ** 6), rnd.uniform(-1e9, 1e9) * 1e-12,
                               True, False, None,
                               "".join(rnd.choice(alphabet) for _ in range(rnd.randrange(40)))])
        if r < 0.65:
            return [gen(depth + 1) for _ in range(rnd.randrange(4))]
        return {"".join(rnd.choice(alphabet) for _ in range(rnd.randrange(5))): gen(depth + 1)
                for _ in range(rnd.randrange(4))}
    corpus = [json.dumps(gen(0), ensure_ascii=rnd.random() < 0.5).encode() for _ in range(400)]
    corpus += [b"".join(rnd.choice([b'"', b"\\", b"u", b"1", b"e", b"+", b"-", b".", b"[",
                                    b"{", b"t", b" ", b"x"]) for _ in range(rnd.randrange(60)))
               for _ in range(400)]
    for b in corpus:
        assert len({f(b) for f in _costs()}) == 1, b


def test_the_estimate_reads_strings_and_numbers_as_the_parser_does():
    """The parser takes the four bytes after `\\u` unread, a quote or a backslash among them,
    so `"\\uabc\\"` and `"\\u"abc"` are each one string of six bytes to it; `+`, `e` and `E`
    belong to a number only inside one (the `e` of `true` is no number)."""
    for f in _costs():
        six = f(b'["xxxxxx" 1 1 1]')
        assert f(b'["\\uabc\\" 1 1 1]') == six and f(b'["\\u"abc" 1 1 1]') == six
        assert f(b'["\\u00e9\\"" 1]') == f(b'["xxxxxxxx" 1]')       # what json.dumps writes
        assert f(b"[true]") == f(b"[null]") and f(b"[1e+300]") == f(b"[1000000]")
        assert f(b'["open') == f(b'["xxx"]')                    # unended: its bytes, no close


def test_the_five_caps_are_the_device_s_own():
    from openmv_ota.build.device import openmv_ota as rt
    from openmv_ota.build.device import openmv_recovery as rec
    from openmv_ota.ota.manifest import MANIFEST_COST
    assert inst("_MANIFEST_COST") == MANIFEST_COST
    assert rec._ANSWER_COST == rt._ANSWER_COST


def _json_cost_body(src):
    """``_json_cost`` in a module's source, from the end of its docstring to the next
    top-level definition: the docstrings say where each copy is used, the code is one."""
    start = src.index("def _json_cost(b):")
    start = src.index('"""', src.index('"""', start) + 3) + 3
    return src[start:src.index("\n\n\n", start)]


def test_the_four_device_json_costs_are_one_text():
    """Each cap is as good as its copy of the estimate: a fix made to one copy alone leaves
    the other three caps open."""
    device = _SRC.parents[2]
    texts = {_json_cost_body((device / p).read_text(encoding="utf-8"))
             for p in ("openmv_ota/data/installer.py", "openmv_ota/__init__.py",
                       "openmv_recovery.py", "openmv_cloud/_lib.py")}
    assert len(texts) == 1 and "(b[i] == 117)" in texts.pop()


def _raw_manifest(body):
    """A manifest around ``body`` exactly as given (the packer would refuse it)."""
    import struct

    from openmv_ota.ota import ES256, algorithm_for
    from openmv_ota.ota.keys import generate_private_key
    from openmv_ota.ota.manifest import CERT_SIZE, HEADER_STRUCT, HEADER_VERSION, MAGIC
    from tests import trust
    cert = trust.certificate(generate_private_key(algorithm_for(ES256)))
    head = struct.pack(HEADER_STRUCT, MAGIC, HEADER_VERSION, len(body), 64, CERT_SIZE, ES256)
    return _resealed(head + cert + body + bytes(64) + bytes(4))


def test_a_manifest_body_of_values_without_commas_is_refused_before_it_is_parsed(monkeypatch):
    """`[1 1 1 ...]` is a list to the camera's parser: no comma, 2000 elements, 80 KB of heap
    by the estimate."""
    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.manifest import Manifest, pack_manifest
    raw = _raw_manifest(b'{"x":[' + b"1 " * 2000 + b"]}")
    monkeypatch.setattr(_mod.json, "loads",
                        lambda b: pytest.fail("parsed %d bytes" % len(b)))
    with pytest.raises(ValueError, match="too much heap"):
        inst("_manifest_parse")(raw)
    from tests import trust
    from openmv_ota.ota import ES256, algorithm_for
    from openmv_ota.ota.keys import generate_private_key
    m = Manifest(body={"x": ["k"] * 600}, sig_alg=ES256, signature=bytes(64),
                 certificate=trust.certificate(generate_private_key(algorithm_for(ES256))))
    with pytest.raises(OtaError, match="more heap parsed"):
        pack_manifest(m)


def test_a_manifest_body_whose_values_follow_a_u_escape_is_refused_before_it_is_parsed(
        monkeypatch):
    """The parser takes the four bytes after `\\u` unread, so `"\\uabc\\"` and `"\\u"abc"` are
    each one string to it. The count took the `\\"` for an escaped quote, or the `"` after
    `\\u` for the string's end, and counted the 2000 numbers after it as one unended string."""
    monkeypatch.setattr(_mod.json, "loads",
                        lambda b: pytest.fail("parsed %d bytes" % len(b)))
    for lead in (b'"\\uabc\\" ', b'"\\u"abc" '):
        with pytest.raises(ValueError, match="too much heap"):
            inst("_manifest_parse")(_raw_manifest(b'{"x":[' + lead + b"1 " * 2000 + b"]}"))


# --- the hold: an image whose install failed after the erase waits before the next one ---
# A hostile answer to the check-in (a real signed release, junk image bytes) made every install
# erase the slot, stream junk and fail its sha256; the reset forgot it, the boot check-in was
# offered the same release, and on a single-slot board that erased the flash several times a
# boot, every boot. The installer now writes the failure to /flash and holds the image back.

import types  # noqa: E402

_SHA_A = b"a" * 64
_SHA_B = b"b" * 64


class _Relax:
    """openmv_wdt.relax() as the installer calls it: counts the writes made under it."""

    def __init__(self):
        self.entered = 0

    def __call__(self):
        return self

    def __enter__(self):
        self.entered += 1

    def __exit__(self, *exc):
        return False


def _boot():
    """A fresh ``_ota_config`` as a boot leaves it: nothing about the hold remembered."""
    return types.SimpleNamespace()


def _hold(sha, up, path, cfg=None, relax=None):
    return inst("_hold")(sha, up, cfg if cfg is not None else _boot(), relax or _Relax(), path)


def _wait(sha, up, path):
    """The wait as a check-in that boot has counted already would see it (writes nothing)."""
    return _hold(sha, up, path, types.SimpleNamespace(hold_seen=1))[0]


def _fail(path, sha, up=0):
    """One install of ``sha`` that fails past the erase: what run() writes before its reset."""
    _w, line, _rec = _hold(sha, up, path, types.SimpleNamespace(hold_seen=1))
    inst("_hold_write")(line, _Relax(), path)


def test_the_hold_record_lives_on_the_cameras_own_filesystem():
    import inspect
    for fn in ("_hold", "_hold_write"):
        assert inspect.signature(inst(fn)).parameters["path"].default == \
            "/flash/openmv-ota-hold.txt"


def test_a_failed_image_is_held_back_across_boots_with_growing_gaps(tmp_path):
    """gate_probe's scenario: every boot's first check-in is offered the release again, and the
    runtime's gate says install on every boot. The installer now waits, longer each time."""
    import tests.build.test_openmv_ota_runtime as rt_test     # noqa: PLC0415  (the runtime)
    path = str(tmp_path / "hold.txt")
    attempts = []                       # the uptime of each boot's install that went ahead
    for _boot_n in range(12):
        assert rt_test.rt._InstallGate().plan("rel-42", 5) == "install"
        cfg, up = _boot(), 0
        while _hold(_SHA_A, up, path, cfg)[0]:
            up += 60                    # a check-in a minute, none of them erasing anything
        attempts.append(up)
        _fail(path, _SHA_A, up)         # the junk arrives, fails its sha256, the camera resets
    assert attempts == [0, 600, 1200, 2400, 4800, 9600, 19200, 38400, 76800, 86400, 86400, 86400]
    assert open(path, "rb").read() == _SHA_A + b" 12 1 0"


def test_the_wait_counts_this_boots_uptime(tmp_path):
    path = str(tmp_path / "hold.txt")
    _fail(path, _SHA_A)
    assert [_wait(_SHA_A, up, path) for up in (0, 1, 599, 600, 10 ** 6)] == [600, 599, 1, 0, 0]


def test_a_sleepy_camera_retries_after_1_2_4_boots(tmp_path):
    """A camera that wakes for a minute and sleeps never reaches the uptime: the boots it was held
    for end the hold instead, more of them after each failure, up to 64."""
    path = str(tmp_path / "hold.txt")
    held = []
    for _failure in range(9):
        _fail(path, _SHA_A)
        boots = 0
        while _hold(_SHA_A, 30, path, _boot())[0]:      # every boot shorter than the wait
            boots += 1
        held.append(boots)
    assert held == [1, 2, 4, 8, 16, 32, 64, 64, 64]


def test_a_boot_counts_once_however_many_offers_it_sees(tmp_path):
    path = str(tmp_path / "hold.txt")
    _fail(path, _SHA_A)
    _fail(path, _SHA_A)                                   # held for 1200 s or 2 boots
    cfg, relax = _boot(), _Relax()
    assert [_hold(_SHA_A, up, path, cfg, relax)[0] for up in (0, 60, 120)] == [1200, 1140, 1080]
    assert relax.entered == 1 and open(path, "rb").read() == _SHA_A + b" 2 1 1"
    cfg, relax = _boot(), _Relax()                        # the next boot is counted, and held on
    assert [_hold(_SHA_A, up, path, cfg, relax)[0] for up in (0, 60)] == [1200, 1140]
    assert relax.entered == 1 and open(path, "rb").read() == _SHA_A + b" 2 1 2"
    assert _hold(_SHA_A, 0, path)[0] == 0                 # the boot after that installs


def test_a_held_boot_writes_once_and_a_boot_holding_nothing_writes_nothing(tmp_path):
    path = str(tmp_path / "hold.txt")
    relax = _Relax()
    assert _hold(_SHA_A, 0, path, relax=relax)[0] == 0    # no record
    _fail(path, _SHA_A)
    assert _hold(_SHA_B, 0, path, relax=relax)[0] == 0    # another image: nothing held
    assert _hold(_SHA_A, 600, path, relax=relax)[0] == 0  # this one, once its wait is up
    assert relax.entered == 0 and open(path, "rb").read() == _SHA_A + b" 1 1 0"
    assert _hold(_SHA_A, 0, path, relax=relax)[0] == 600 and relax.entered == 1


def test_forced_reboots_still_decay(tmp_path):
    """Whoever can reboot the camera at will counts boots for it: the erases it gets still thin
    out, one in 2, 3, 5, 9 ... boots (the boot that fails, then the boots held), up to 65."""
    path = str(tmp_path / "hold.txt")
    erases = []
    for boot in range(1, 201):
        if not _hold(_SHA_A, 0, path)[0]:
            erases.append(boot)
            _fail(path, _SHA_A)
    assert erases == [1, 3, 6, 11, 20, 37, 70, 135, 200]


def test_the_hold_record_survives_a_reset(tmp_path):
    """A reset is a fresh installer: a new module, nothing in RAM, the record still on /flash."""
    path = str(tmp_path / "hold.txt")
    _fail(path, _SHA_A)
    spec = importlib.util.spec_from_file_location("openmv_ota._installer_after_reset", str(_SRC))
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    wait, line, rec = fresh._hold(_SHA_A, 0, _boot(), _Relax(), path)
    assert (wait, line, rec) == (600, _SHA_A + b" 2 1 0", _SHA_A + b" 1 1 0")


def test_a_different_release_is_not_held_back(tmp_path):
    """However often one image failed, the next release goes ahead at once."""
    path = str(tmp_path / "hold.txt")
    for _ in range(10):
        _fail(path, _SHA_A)
    assert _wait(_SHA_A, 0, path) == 86400
    assert _hold(_SHA_B, 0, path) == (0, _SHA_B + b" 1 2 0", _SHA_A + b" 10 1 0")


def test_turning_releases_over_buys_no_more_erases(tmp_path):
    """Alternating real releases was the way around a hold keyed by one image: from the third
    image in a row that fails, a new one waits as a repeated one does."""
    path = str(tmp_path / "hold.txt")
    waits = []
    for i in range(8):
        sha = (_SHA_A, _SHA_B)[i % 2]
        waits.append(_wait(sha, 0, path))
        _fail(path, sha)
    assert waits == [0, 0, 0, 600, 1200, 2400, 4800, 9600]


def test_a_good_install_clears_the_record(tmp_path):
    path = str(tmp_path / "hold.txt")
    _fail(path, _SHA_A)
    _fail(path, _SHA_A)
    relax = _Relax()
    inst("_hold_write")(b"", relax, path)              # run(), after the slot committed
    assert relax.entered == 1
    assert _hold(_SHA_A, 0, path) == (0, _SHA_A + b" 1 1 0", b"")
    assert _hold(_SHA_B, 0, path)[0] == 0


def test_nothing_is_written_under_an_armed_watchdog(tmp_path):
    """run() hands the hold no relax while a watchdog is armed: a FAT write is one call nothing
    can feed through, and the RT1060's and the N6's 100 ms watchdog bit inside it, before every
    install's erase. A record already there still holds; it is neither counted nor emptied."""
    import os
    path = str(tmp_path / "hold.txt")
    inst("_hold_write")(_SHA_A + b" 1 1 0", None, path)
    assert not os.path.exists(path)
    _fail(path, _SHA_A)                                  # written by a boot that armed none
    before = open(path, "rb").read()
    cfg = _boot()
    assert inst("_hold")(_SHA_A, 0, cfg, None, path)[0] == 600
    assert cfg.hold_seen == 1 and open(path, "rb").read() == before
    inst("_hold_write")(b"", None, path)
    assert open(path, "rb").read() == before


def test_the_record_is_written_under_relax_and_synced(tmp_path, monkeypatch):
    import os
    synced = []
    monkeypatch.setattr(os, "sync", lambda: synced.append(1))
    relax = _Relax()
    inst("_hold_write")(_SHA_A + b" 1 1 0", relax, str(tmp_path / "hold.txt"))
    assert relax.entered == 1 and synced == [1]


@pytest.mark.parametrize("record", [
    b"", b"\xff\xfe\x00\x81 garbage junk more", _SHA_A, _SHA_A + b" 3 1", _SHA_A + b" x 1 0",
    _SHA_A + b" 1 2 3 4", b"\n".join([_SHA_A + b" 3 1 0"] * 50),
    _SHA_A + b" " * 100 + b"3 1 0",           # its counts lie past what is read
    _SHA_A + b" -1000 1 0",                   # below zero, a count turned the hold off for good,
    b"b" * 64 + b" 1 -100 0",                 # ...or, for another image, as good as
    _SHA_A + b" 5 1 -99999999999999999999",   # ...or held a sleepy camera until it was deleted
])
def test_a_corrupt_record_holds_nothing_back(tmp_path, record):
    path = tmp_path / "hold.txt"
    path.write_bytes(record)
    relax = _Relax()
    wait, line, rec = _hold(_SHA_A, 0, str(path), relax=relax)
    assert wait == 0 and line == _SHA_A + b" 1 1 0" and rec == record[:128]
    assert relax.entered == 0 and path.read_bytes() == record


@pytest.mark.parametrize("record, wait", [
    (_SHA_A + b" " + b"9" * 50 + b" 1 0", 86400),   # a count no camera reaches: a day, no more
    (_SHA_B + b" 1 99 0", 86400),                   # images in a row: a day too, then it goes
    (_SHA_A + b" 5 1 " + b"9" * 50, 0),             # boots no camera reaches: it goes at once
])
def test_a_hostile_record_is_bounded_by_a_day(tmp_path, record, wait):
    path = tmp_path / "hold.txt"
    path.write_bytes(record)
    assert _wait(_SHA_A, 0, str(path)) == wait
    assert _wait(_SHA_A, 86400, str(path)) == 0


def test_a_record_that_cannot_be_read_or_written_never_fails_the_install(tmp_path):
    write = inst("_hold_write")
    assert _hold(_SHA_A, 0, str(tmp_path))[0] == 0                       # a directory
    assert _hold(_SHA_A, 0, str(tmp_path / "none" / "hold.txt"))[2] == b""
    assert write(_SHA_A + b" 1 1 0", _Relax(), str(tmp_path / "none" / "hold.txt")) is None
    assert write(_SHA_A + b" 1 1 0", _Relax(), str(tmp_path)) is None


def test_a_transport_error_still_retries():
    stops = inst("_stops")
    e = inst("_TransportError")("download failed: OSError(104)")
    assert [stops(e, a, 3, "full", None) for a in range(3)] == [False, False, True]


@pytest.mark.parametrize("e", [OSError(22), OSError("inflate"), ValueError("bad padding"),
                               MemoryError(4096), OSError(104)])
def test_junk_that_fails_past_the_erase_stops_at_once(e):
    """Junk that fails to inflate or decrypt fails the same way again, and each try was a
    whole-slot erase: only the link's failures, which _open_body and _ResumingBody raise as a
    _TransportError, are retried. A bare errno is not one: inflate raises those too."""
    assert inst("_stops")(e, 0, 3, "full", None) is True
    assert inst("_stops")(e, 0, 3, inst("_DELTA_FORMAT"), ("https://h/full.gz", 0, None)) is False


def test_a_download_that_stays_dropped_is_a_transport_error(clock, monkeypatch):
    monkeypatch.setattr(_mod, "_open", lambda *a, **k: pytest.fail("reopened when out of time"))
    rb = inst("_ResumingBody")("u", None, None, None, lambda: None, None, None)
    inst("_slack_start")()
    clock[0] += inst("_SLOW_MS") + 1
    with pytest.raises(OSError, match="download failed: .*ECONNRESET") as err:
        rb._reopen(OSError(104, "ECONNRESET"))
    assert inst("_is_transport_error")(err.value)
    assert inst("_stops")(err.value, 0, 3, "full", None) is False


def test_the_failure_is_kept_before_the_erase_and_cleared_after_an_install(tmp_path):
    """A session that dies past the erase -- a watchdog bite in a dripped handshake, a WINC recv,
    a power cut -- never reached the code after a failure, so it kept nothing and erased again on
    every boot. run() now writes the failure before the first erase."""
    src = _SRC.read_text()
    run = src[src.index("def run(manifest_url"):]
    kept = run.index("_hold_write(on_fail, hold_relax)")
    assert kept < run.index("erase(target_off, slot_size)") and run.count("_hold_write(on_fail") == 1
    assert run.index("if rec or not from_file:\n        _hold_write(b\"\", hold_relax)") > \
        run.index("_install_stream(source, write")
    # ...under an armed watchdog none of it is written (see _hold_write), and a file install
    # reads no record before its erase: the M7's inflate window had no room left after it
    assert 'hold_relax = None if getattr(openmv_wdt, "_wdt", None) is not None else relax' in run
    assert "    if not from_file:\n        left, on_fail, rec = _hold(" in run
    assert run.index("else os.stat(_HOLD)") > run.index("_install_stream(source, write")
    path = str(tmp_path / "hold.txt")
    _w, on_fail, _rec = _hold(_SHA_A, 0, path)
    inst("_hold_write")(on_fail, _Relax(), path)          # what run() writes before the erase
    spec = importlib.util.spec_from_file_location("openmv_ota._installer_after_bite", str(_SRC))
    fresh = importlib.util.module_from_spec(spec)          # ...then the bite: a new boot
    spec.loader.exec_module(fresh)
    assert fresh._hold(_SHA_A, 0, _boot(), _Relax(), path)[0] == 600


def test_a_flash_that_did_not_read_back_is_retried():
    """An erase or a write that did not read back is the flash's fault, not the image's, and no
    server can cause one: the M7's first erase read back unerased at offset 0, the attempt after
    it installed, and with only the link's failures retried it reset into an erased slot."""
    stops, flash = inst("_stops"), inst("_FlashError")
    for e in (flash("erase verify failed at 0"), flash("write verify failed at 4096"), flash(5)):
        assert isinstance(e, OSError) and stops(e, 0, 3, "full", None) is False
        assert stops(e, 2, 3, "full", None) is True          # the last attempt still ends it
    assert inst("_is_transport_error")(flash("arm verify failed"))      # a delta is kept
    src = _SRC.read_text()
    for msg in ("erase verify failed at", "write verify failed at", "arm verify failed",
                "carried floor verify failed", "image head verify failed"):
        assert 'raise _FlashError("%s' % msg in src, msg
    assert "raise OSError(-rc)" not in src


def test_a_full_image_that_hashed_wrong_stops_at_once():
    """The retries are for a dropped link: bytes that arrived and hashed wrong hash wrong again,
    and each attempt is a whole-slot erase."""
    stops = inst("_stops")
    bad = OSError("image sha256 does not match the manifest")
    assert stops(bad, 0, 3, "full", None) is True
    alt = ("https://h/full.gz", 0, None)
    assert stops(bad, 0, 3, inst("_DELTA_FORMAT"), alt) is False   # demoted to the full image
    assert stops(bad, 0, 3, inst("_DELTA_FORMAT"), None) is True    # nothing to demote to
    assert stops(bad, 2, 3, inst("_DELTA_FORMAT"), alt) is True     # the last attempt


# --- the hold record in backup memory (openmv_backup) ------------------------------------------

class _Backup:
    """openmv_backup on a board with backup memory: the hold record in RAM that outlives a reset."""

    def __init__(self, rec=b""):
        self.rec, self.writes = rec, []

    def hold(self):
        return self.rec

    def set_hold(self, rec):
        self.writes.append(rec)
        self.rec = rec
        return True


def test_with_backup_memory_the_hold_is_kept_under_an_armed_watchdog(tmp_path, monkeypatch):
    """The FAT record could not be written with a watchdog armed (no feed reaches through a flash
    erase), so an armed camera was never held back. Backup memory takes no erase."""
    import sys
    store = _Backup()
    monkeypatch.setitem(sys.modules, "openmv_backup", store)
    path = str(tmp_path / "hold.txt")
    wait, line, rec = inst("_hold")(_SHA_A, 0, _boot(), None, path)      # relax None: armed
    assert (wait, rec) == (0, b"") and line == _SHA_A[:6] + b" 1 1 0"
    inst("_hold_write")(line, None, path)                                  # the failure, kept
    assert store.rec == line and not (tmp_path / "hold.txt").exists()     # no flash written
    cfg = _boot()
    assert inst("_hold")(_SHA_A, 0, cfg, None, path)[0] == 600            # the next boot waits
    assert store.rec == _SHA_A[:6] + b" 1 1 1"                             # ...and counts itself
    assert inst("_hold")(_SHA_B, 0, _boot(), None, path)[0] == 0          # another image does not
    inst("_hold_write")(b"", None, path)                                   # an install that works
    assert store.rec == b""


def test_without_backup_memory_the_hold_is_the_file_as_before(tmp_path, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "openmv_backup", _Backup(rec=None))  # no mem_backup: None
    path = str(tmp_path / "hold.txt")
    _fail(path, _SHA_A)
    assert open(path, "rb").read() == _SHA_A + b" 1 1 0"
    assert inst("_backup")() is None
