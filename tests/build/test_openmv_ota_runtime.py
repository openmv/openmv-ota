"""Host tests for the device-side ``openmv_ota`` runtime library (the package
scaffolded into a project's ``app/lib/openmv_ota/``).

Like ``test_device_boot`` for ``boot.py``, this exercises the pure logic on the
host and pins the duplicated status-marker constants against the originals in
``openmv_ota.ota.status`` so they can't drift. The device entry points
(``status``/``confirm``/``sync``) wire MicroPython-only I/O and are covered under
QEMU, not here.
"""

from __future__ import annotations

import pytest

from openmv_ota.build.device import openmv_ota as rt
from openmv_ota.ota import status as host_status


def _sector(pending, tried, confirmed):
    return host_status.build_status_sector(4096, pending=pending, tried=tried,
                                           confirmed=confirmed)


def test_markers_and_offsets_pinned_to_host():
    # The library duplicates these from openmv_ota.ota.status; keep them identical.
    assert (rt.PENDING, rt.TRIED, rt.CONFIRMED) == (
        host_status.PENDING, host_status.TRIED, host_status.CONFIRMED)
    assert (rt.REPR_FULL, rt.REPR_DELTA) == (host_status.REPR_FULL, host_status.REPR_DELTA)
    assert (rt._PENDING_OFF, rt._TRIED_OFF, rt._CONFIRMED_OFF, rt._REPR_OFF) == (
        host_status.PENDING_OFFSET, host_status.TRIED_OFFSET, host_status.CONFIRMED_OFFSET,
        host_status.REPR_OFFSET)
    assert rt.MARKER_SIZE == host_status.MARKER_SIZE


def test_rollback_mirror_matches_host():
    from openmv_ota.ota import rollback as host
    assert rt._ROLLBACK_ENTRY == host.ENTRY_SIZE
    assert (rt._FLOOR_OFF, rt._EPOCH_OFF) == (host_status.FLOOR_OFFSET, host_status.EPOCH_OFFSET)
    assert rt._rollback_entry(0x01020000) == host.encode_entry(0x01020000)
    sector = bytearray(b"\xff" * 4096)
    sector[0:host.ENTRY_SIZE] = host.encode_entry(0x01000000)
    sector[host.ENTRY_SIZE:2 * host.ENTRY_SIZE] = host.encode_entry(0x01030000)
    assert rt._rollback_floor_of(sector) == host.floor_of(sector) == 0x01030000
    assert rt._rollback_append_offset(sector) == host.append_offset(sector) == 2 * host.ENTRY_SIZE
    assert rt._rollback_append_offset(b"\x00" * 4096) is None   # full -> no room


def test_representation_of_decodes_each():
    def sector(repr_marker):
        s = bytearray(_sector(True, True, False))
        if repr_marker is not None:
            s[rt._REPR_OFF:rt._REPR_OFF + rt.MARKER_SIZE] = repr_marker
        return bytes(s)
    assert rt._representation_of(sector(rt.REPR_FULL)) == "full"
    assert rt._representation_of(sector(rt.REPR_DELTA)) == "delta"
    assert rt._representation_of(sector(None)) is None        # unwritten (0xFF) -> None


def test_status_of_confirmed_image():
    s = rt._status_of(_sector(True, True, True))   # post-OTA confirmed / factory shape
    assert s == {"pending": True, "tried": True, "confirmed": True, "trial": False}
    assert rt._needs_confirm(_sector(True, True, True)) is False


def test_slot_bounds_mirror_boot():
    """The SDK reads the running slot's status and rollback sectors; boot.py decides where
    those are. A third copy of the split (boot.py, installer, here) is the price of device
    modules that cannot import the host package -- so pin it."""
    import tests.build.test_device_boot as boot_test        # noqa: PLC0415
    B = boot_test.B

    class _Cfg:
        CONTROL_BLOCK = 4096

    for partition, front in ((8192, 0), (8192, 8192), (8192, 4096), (12288, 4096)):
        _Cfg.PARTITION_SIZE, _Cfg.FRONT_SIZE = partition, front
        ob = B.OtaBoot(None, None, None, None, partition, front, 4096, 0, {}, 0)
        for name, off, size in ob._slots():
            assert rt._slot_bounds(_Cfg, name) == (off, size)
            assert rt._status_offset(_Cfg, name) == off + size - 2 * 4096
        # an unknown/None slot answers for A rather than raising -- a device that never ran
        # boot.py would be looking there anyway
        assert rt._slot_bounds(_Cfg, None) == rt._slot_bounds(_Cfg, "A")


def test_status_of_unconfirmed_trial():
    s = rt._status_of(_sector(True, True, False))  # booted a one-shot trial, not yet kept
    assert s["trial"] is True and s["confirmed"] is False
    assert rt._needs_confirm(_sector(True, True, False)) is True


# confirm() acts when we booted a slot AND that slot holds an un-confirmed trial. The caller
# passes the RUNNING slot's own status sector, so "don't confirm a slot we fell back from" is
# structural now rather than a name comparison -- there is no sector here for a slot we did not
# boot. What is left to guard is boot.py not having run at all.
@pytest.mark.parametrize(("slot", "pending", "tried", "confirmed", "expect"), [
    ("A",  True,  True,  False, True),    # booted a slot holding an un-confirmed trial
    ("B",  True,  False, False, True),    # ...and TRIED is no longer required (v2 counts attempts)
    (None, True,  True,  False, False),   # boot.py never ran -> nothing to confirm
    ("A",  True,  True,  True,  False),   # already confirmed
    ("A",  False, False, False, False),   # nothing set (a blank slot)
])
def test_should_confirm(slot, pending, tried, confirmed, expect):
    assert rt._should_confirm(slot, _sector(pending, tried, confirmed)) is expect


def test_log_reexport_is_a_null_logger_on_host():
    # openmv_log is absent off-device, so openmv_ota.log is a null logger -- the app can
    # call .info/.warning/etc. unconditionally (on-device it's logging.getLogger).
    assert rt.log.debug("d") is None
    assert rt.log.info("i") is None
    assert rt.log.warning("w") is None
    assert rt.log.error("e") is None
    assert rt.log.critical("c") is None


def test_status_of_pending_without_tried_is_still_a_trial():
    """v2: boot.py stopped writing TRIED -- a trial gets several attempts and each is recorded
    by consuming a byte of the attempt region. Requiring TRIED here would mean no trial was
    ever confirmable, so every update would roll back."""
    s = rt._status_of(_sector(True, False, False))
    assert s["trial"] is True and s["tried"] is False
    assert rt._needs_confirm(_sector(True, False, False)) is True


def test_status_of_erased_sector():
    s = rt._status_of(_sector(False, False, False))
    assert s == {"pending": False, "tried": False, "confirmed": False, "trial": False}


def test_markers_decodes_each_flag():
    assert rt._markers(_sector(True, False, True)) == (True, False, True)


def _target(buf):
    """A read_target(off, n) over an in-memory buffer (stands in for the partition)."""
    return lambda off, n: buf[off:off + n]


def test_streams_equal_matching():
    # multi-chunk file that matches the target byte-for-byte
    assert rt._streams_equal([b"abcd", b"ef"], _target(b"abcdef")) is True


def test_streams_equal_mismatch():
    assert rt._streams_equal([b"abcd", b"ef"], _target(b"abXdef")) is False


def test_streams_equal_offset_tracking():
    # a later chunk differing is still caught (offset advances per chunk)
    assert rt._streams_equal([b"ab", b"cd", b"ef"], _target(b"abcdXf")) is False


def test_streams_equal_feeds_per_chunk():
    # the watchdog is fed per compared chunk (the already-applied case reads it all)
    calls = []
    assert rt._streams_equal([b"ab", b"cd"], _target(b"abcd"), lambda: calls.append(1)) is True
    assert len(calls) == 2


class _RecordLog:
    def __init__(self):
        self.lines = []

    def info(self, msg, *a):
        self.lines.append(msg)


def test_progress_logs_only_on_each_ten_percent_step(monkeypatch):
    rec = _RecordLog()
    monkeypatch.setattr(rt, "log", rec)
    p = rt._Progress("coprocessor")
    # within the same 10% bucket -> one line; crossing into the next -> another
    for done in (3, 5, 9, 12, 19, 25):
        p(done, 100)
    assert rec.lines == [
        "coprocessor: 3% (3/100 bytes)",
        "coprocessor: 12% (12/100 bytes)",
        "coprocessor: 25% (25/100 bytes)",
    ]


def test_progress_zero_total_is_full(monkeypatch):
    rec = _RecordLog()
    monkeypatch.setattr(rt, "log", rec)
    rt._Progress("coprocessor")(0, 0)          # empty target -> 100%, never divides by zero
    assert rec.lines == ["coprocessor: 100% (0/0 bytes)"]


def test_check_readback_ok():
    rt._check_readback(b"\xff\xff", b"\xff\xff")          # match -> no raise
    rt._check_readback(bytearray(b"abc"), b"abc")         # bytearray vs bytes, by value


def test_check_readback_mismatch_raises():
    import pytest
    with pytest.raises(OSError):
        rt._check_readback(b"\xff\x00", b"\xff\xff")      # erase/write didn't take


# --- the check-in extension seam (registry + pure body/offer helpers) -----------------------

@pytest.fixture(autouse=True)
def _reset_checkin_registry():
    rt._checkin_contributors.clear()
    rt._checkin_observers.clear()
    yield
    rt._checkin_contributors.clear()
    rt._checkin_observers.clear()


def test_checkin_body_maps_identity_and_status():
    info = {"device_id": "d1", "product_id": 7, "account_id": "acct",
            "board": "OPENMV_N6", "product": "robot", "app_version": "1.2.0"}
    st = {"payload_version": 5, "publish_seq": 900, "orders_by_seq": True,
          "slot": "A", "representation": "full",
          "fallback_reason": None, "confirmed": True}
    reported = [{"slot": "A", "running": True, "payload_version": 5, "counter": 4,
                 "confirmed": True, "pending": True},
                {"slot": "B", "running": False, "payload_version": 4, "counter": 3,
                 "confirmed": True, "pending": True}]
    body = rt._checkin_body(info, st, reported)
    assert body == {
        "device_id": "d1", "product_id": 7, "account_id": "acct",
        "board": "OPENMV_N6", "product": "robot", "app_version": "1.2.0",
        "payload_version": 5, "publish_seq": 900, "orders_by_seq": True,
        "slot": "A", "representation": "full",
        "fallback_reason": None, "confirmed": True, "slots": reported,
        "cloud_level": "full",          # host: no _ota_config, so the firmware default
        "stub": None,
    }
    st["stub"] = {"version": 1, "reason": 1}
    assert rt._checkin_body(info, st, reported)["stub"] == {"version": 1, "reason": 1}


def test_stub_state_reads_the_record_boot_py_followed():
    import types
    assert rt._stub_state(types.SimpleNamespace()) is None                 # no stub board
    assert rt._stub_state(types.SimpleNamespace(last_stub=None)) is None   # no record followed
    assert rt._stub_state(types.SimpleNamespace(last_stub=(3, 2))) == {"version": 3, "reason": 2}


def test_stub_state_carries_the_boot_journals_newest_entries(monkeypatch):
    import types

    from openmv_ota.ota import boot_journal as bj
    entries = [bj.Entry(slot=i % 2, reason=0, cause_a=0, cause_b=2, seq=i, events=i) for i in range(11)]
    wire = [[e.seq, e.slot, e.reason, e.cause_a, e.cause_b, e.events] for e in entries]
    for stride in (16, 32):                                   # the H7's internal flash steps by 32
        half = bytearray(b"\xff" * 2048)
        for i, e in enumerate(entries):
            half[i * stride:i * stride + 16] = bj.pack(e)
        half[11 * stride:11 * stride + 16] = b"\x01" + bytes(15)      # a torn entry: stepped over
        assert rt._journal_parse(half) == wire[-rt._JOURNAL_KEEP:]
        assert bj.from_wire(rt._journal_parse(half)) == bj.parse(half)[-bj.WIRE_MAX:]
    assert rt._journal_parse(b"\xff" * 2048) == []
    assert (rt._JOURNAL_OFFSET, rt._JOURNAL_OFFSET + rt._JOURNAL_SIZE, rt._JOURNAL_KEEP) == (
        bj.OFFSET, bj.BLOCK, bj.WIRE_MAX)
    # A board without a stub has none, and is asked once.
    monkeypatch.setattr(rt, "_journal_cache", None)
    assert rt._journal(types.SimpleNamespace()) == [] and rt._journal_cache == []
    monkeypatch.setattr(rt, "_journal_cache", None)
    monkeypatch.setattr(rt, "_journal_flash", lambda addr: bj.pack(entries[0]) + b"\xff" * 32)
    assert rt._journal(types.SimpleNamespace(STUB_RECORD_ADDR=0x1000)) == wire[:1]
    # With one, the entries ride in the stub's state -- with or without a record followed.
    monkeypatch.setattr(rt, "_journal_cache", wire[-2:])
    assert rt._stub_state(types.SimpleNamespace(last_stub=(3, 2))) == {
        "version": 3, "reason": 2, "journal": wire[-2:]}
    assert rt._stub_state(types.SimpleNamespace(last_stub=None)) == {"journal": wire[-2:]}


def test_checkin_body_defaults_for_missing_fields():
    body = rt._checkin_body({}, {})
    assert body["device_id"] == "" and body["product_id"] == 0
    # an ordinary camera says so by omission: no counter, and it does not order by one
    assert body["publish_seq"] == 0 and body["orders_by_seq"] is False
    assert body["account_id"] == "" and body["confirmed"] is False
    assert body["payload_version"] == 0
    assert body["slots"] == []          # an older/simpler caller still produces a valid body


def test_slot_names_mirror_boot():
    """slots() must enumerate exactly the slots boot.py believes in -- reporting a B that
    boot.py never reads would put a phantom fallback on an operator's dashboard."""
    import tests.build.test_device_boot as boot_test        # noqa: PLC0415

    class _Cfg:
        CONTROL_BLOCK = 4096

    for partition, front in ((8192, 0), (8192, 8192), (8192, 4096), (12288, 4096)):
        _Cfg.PARTITION_SIZE, _Cfg.FRONT_SIZE = partition, front
        ob = boot_test.B.OtaBoot(None, None, None, None, partition, front, 4096, 0, {}, 0)
        assert rt._slot_names(_Cfg) == [name for name, _o, _s in ob._slots()]


def test_install_counter_mirrors_boot():
    from openmv_ota.ota import status as host_status

    sector = host_status.build_status_sector(4096, pending=True, tried=False,
                                             confirmed=False, counter=11)
    assert rt._install_counter(sector) == 11
    assert rt._install_counter(b"\xff" * 4096) is None     # blank -> unknown
    assert rt._install_counter(b"\xff" * 8) is None        # too short to hold the field


def test_slot_report_is_the_line_a_server_reads():
    from openmv_ota.ota import status as host_status

    sector = host_status.build_status_sector(4096, pending=True, tried=False,
                                             confirmed=False, counter=9)
    assert rt._slot_report("B", "A", sector, 0x01020000, "ab" * 32) == {
        "slot": "B", "running": False, "payload_version": 0x01020000,
        "body_sha256": "ab" * 32, "counter": 9,
        "confirmed": False, "pending": True}
    # a blank slot: no counter, nothing set -- reported as-is rather than guessed at
    blank = b"\xff" * 4096
    assert rt._slot_report("B", "B", blank, 0) == {
        "slot": "B", "running": True, "payload_version": 0, "body_sha256": "",
        "counter": None, "confirmed": False, "pending": False}


def test_trailer_body_sha_offset_matches_the_host_trailer():
    """The runtime reads body_sha256 at a PINNED offset (48) from a raw trailer block --
    the same read slots() reports to the fleet, so which delta bases exist in the field is
    named by exact bytes. Pin it against a real host-packed trailer, like the version
    offset above it."""
    import hashlib

    from openmv_ota.ota import ES256, Trailer, algorithm_for, pack_trailer, signed_region
    from openmv_ota.ota.keys import generate_private_key
    from openmv_ota.ota.sign import sign_region
    spec = algorithm_for(ES256)
    priv = generate_private_key(spec)
    body = b"R" * 32
    from tests import trust
    t = Trailer(body_size=len(body), meta={}, product_id=7, payload_version=0x01020000,
                body_sha256=hashlib.sha256(body).digest(), certificate=trust.certificate(priv))
    t.signature = sign_region(priv, signed_region(t), spec)
    trailer = pack_trailer(t)
    assert rt._trailer_body_sha(trailer) == hashlib.sha256(body).hexdigest()
    assert rt._trailer_body_sha(b"\xff" * 4096) == ""       # blank slot -> ""
    assert rt._trailer_body_sha(trailer[:10]) == ""          # torn -> ""


def test_counter_key_sorts_an_unreadable_counter_last():
    """slots() reports newest-first, and 'newest' has to mean what boot.select_slot means:
    a slot whose counter we cannot read is never claimed to be the newer one."""
    entries = [{"counter": None}, {"counter": 2}, {"counter": 7}]
    assert [e["counter"] for e in sorted(entries, key=rt._counter_key, reverse=True)] == [
        7, 2, None]


def test_trailer_version_offset_is_pinned_to_the_host_trailer():
    """The SDK reads ONE field out of a trailer by raw offset, because the app has no room
    for a trailer parser. Pin the offset against the real packer -- a silent drift here
    would report a plausible-looking wrong version for the fallback slot."""
    import hashlib

    from openmv_ota.ota import Trailer, signed_region
    from openmv_ota.ota.version import encode_app_version

    pv = encode_app_version("3.4.5")
    from tests import trust
    t = Trailer(body_size=8, meta={}, product_id=7, payload_version=pv,
                body_sha256=hashlib.sha256(b"x").digest(),
                certificate=trust.certificate(trust.ROOT_PRIV))
    assert rt._trailer_version(signed_region(t)) == pv
    assert rt._trailer_version(b"XXXX" + b"\x00" * 40) == 0     # bad magic -> 0
    assert rt._trailer_version(b"\xff" * 4) == 0                # too short -> 0


@pytest.mark.parametrize(("trial", "n_slots", "expect"), [
    (True,  2, "running an unconfirmed trial"),   # the fallback is a PROVEN release: protect it
    (False, 2, None),                             # settled -> the other slot is expendable
    (True,  1, None),                             # single-image: no fallback to protect...
    (False, 1, None),                             # ...and nothing to wait for either
])
def test_defer_install_protects_a_proven_fallback(trial, n_slots, expect):
    """The installer writes the slot we are NOT running -- during a trial, that is the last
    release known to work. Taking a new update then trades a proven fallback for an unproven
    one, at the moment the device has already said it is unsure of itself."""
    st = {"trial": trial}
    assert rt._defer_install(st, [{}] * n_slots) == expect


def test_contributors_merge_into_the_body_and_bad_ones_are_skipped():
    rt.register_checkin(contribute=lambda: {"streams": ["0", "tele"]})
    def boom():
        raise RuntimeError("nope")
    rt.register_checkin(contribute=boom)             # must not break collection
    rt.register_checkin(contribute=lambda: None)     # falsy -> ignored
    body = rt._collect_body({"device_id": "d1"}, {})
    assert body["streams"] == ["0", "tele"]
    assert body["device_id"] == "d1"


def test_observers_all_fire_and_a_raising_one_is_isolated():
    seen = []
    rt.register_checkin(on_response=lambda r: seen.append(("a", r["x"])))
    rt.register_checkin(on_response=lambda r: (_ for _ in ()).throw(ValueError()))
    rt.register_checkin(on_response=lambda r: seen.append(("b", r["x"])))
    rt._notify({"x": 42})
    assert seen == [("a", 42), ("b", 42)]            # both good ones ran


def test_register_with_a_key_is_idempotent_replaces_not_appends():
    calls = []
    rt.register_checkin(contribute=lambda: {"v": 1},
                        on_response=lambda r: calls.append(1), key="ext")
    rt.register_checkin(contribute=lambda: {"v": 2},   # re-import/reload: same key
                        on_response=lambda r: calls.append(2), key="ext")
    body = rt._collect_body({}, {})
    assert body["v"] == 2                              # replaced, not both
    rt._notify({})
    assert calls == [2]                                # only the latest observer


@pytest.mark.parametrize(("resp", "expect"), [
    ({"update": True, "manifest_url": "https://s/m.bin"}, "https://s/m.bin"),
    ({"update": False, "manifest_url": "https://s/m.bin"}, None),
    ({"update": True}, None),
    ({}, None),
    # the reply is unsigned: a path would send the installer to a file on the camera
    ({"update": True, "manifest_url": "/flash/m.bin"}, None),
    ({"update": True, "manifest_url": "http://s/m.bin"}, None),
    ({"update": True, "manifest_url": 7}, None),
])
def test_offer(resp, expect):
    assert rt._offer(resp) == expect


# --- builtin_ca: the firmware's frozen trust anchors -------------------------

def test_builtin_ca_reads_only_the_recovery_configs_copy(monkeypatch):
    """_ota_config.CA_PEM is the firmware's one frozen trust store, the same one recovery
    uses. A stray openmv_ca module (an older firmware's second copy) is not consulted, so
    the runtime and recovery can never trust different roots."""
    import sys
    import types
    monkeypatch.setitem(sys.modules, "openmv_ca", types.SimpleNamespace(PEM=b"stale"))
    monkeypatch.setitem(sys.modules, "_ota_config", types.SimpleNamespace(CA_PEM=b"root"))
    assert rt.builtin_ca() == b"root"


def test_builtin_ca_falls_back_to_the_recovery_configs_copy(monkeypatch):
    """A bundle-default firmware (no [ota].ca) carries the public bundle in
    _ota_config.CA_PEM, stamped for recovery, and the runtime reuses it."""
    import sys
    import types
    monkeypatch.setitem(sys.modules, "_ota_config", types.SimpleNamespace(CA_PEM=b"bundle"))
    assert rt.builtin_ca() == b"bundle"


def test_builtin_ca_is_none_without_frozen_anchors(monkeypatch):
    """An empty CA_PEM and a missing _ota_config both mean 'this firmware carries nothing':
    None, so _resolve_ca can refuse with a name for the problem instead of an anchorless
    TLS verify failing every connection."""
    import sys
    import types
    monkeypatch.setitem(sys.modules, "_ota_config", types.SimpleNamespace(CA_PEM=b""))
    assert rt.builtin_ca() is None
    monkeypatch.delitem(sys.modules, "_ota_config")
    assert rt.builtin_ca() is None


# --- the one TLS rule: _tls_verify / tls_configure --------------------------------

class _Warns:
    def __init__(self):
        self.lines = []

    def warning(self, msg, *a):
        self.lines.append(msg)


class _Ssl:
    """Just enough of MicroPython's ssl to see what tls_configure set."""
    PROTOCOL_TLS_CLIENT, CERT_NONE, CERT_REQUIRED = 1, 0, 2

    class SSLContext:
        def __init__(self, proto):
            self.proto, self.verify_mode, self.cadata = proto, None, None

        def load_verify_locations(self, cadata):
            self.cadata = cadata


def _stamp(monkeypatch, flag):
    """_ota_config with TLS_VERIFY = flag; "missing" = no attribute; "absent" = no module."""
    import sys
    import types
    monkeypatch.setattr(rt, "_tls_warned", False)
    monkeypatch.setattr(rt, "log", _Warns())
    if flag == "absent":
        monkeypatch.setitem(sys.modules, "_ota_config", None)   # import raises ImportError
    elif flag == "missing":
        monkeypatch.setitem(sys.modules, "_ota_config", types.SimpleNamespace(CA_PEM=b""))
    else:
        monkeypatch.setitem(sys.modules, "_ota_config",
                            types.SimpleNamespace(CA_PEM=b"", TLS_VERIFY=flag))


@pytest.mark.parametrize("flag", [True, False, "missing", "absent"])
def test_tls_verify_with_anchors_always_verifies(monkeypatch, flag):
    _stamp(monkeypatch, flag)
    assert rt._tls_verify(b"PEM") is True
    ctx = rt.tls_configure(_Ssl.SSLContext(_Ssl.PROTOCOL_TLS_CLIENT), _Ssl, b"PEM")
    assert ctx.verify_mode == _Ssl.CERT_REQUIRED and ctx.cadata == "PEM"
    assert rt.tls_configure(_Ssl.SSLContext(_Ssl.PROTOCOL_TLS_CLIENT), _Ssl, "PEM").cadata == "PEM"
    assert rt.log.lines == []


def test_tls_verify_without_anchors_skips_only_where_built_unverified(monkeypatch):
    """The M4/M7/H7 (TLS_VERIFY False): CERT_NONE, no anchors loaded, one warning however many
    connections follow."""
    _stamp(monkeypatch, False)
    for ca in (None, b"", ""):
        ctx = rt.tls_configure(_Ssl.SSLContext(_Ssl.PROTOCOL_TLS_CLIENT), _Ssl, ca)
        assert ctx.verify_mode == _Ssl.CERT_NONE and ctx.cadata is None
    assert rt.log.lines == ["tls: server not verified (this camera has no trust anchors)"]


def test_tls_configure_pins_tls12_where_the_context_can_say_so(monkeypatch):
    """CPython's SSLContext takes a protocol floor; MicroPython's (mbedtls, TLS 1.2+ only) has
    none, and the stub above stands in for it."""
    import ssl as cpython_ssl
    _stamp(monkeypatch, True)
    ctx = rt.tls_configure(cpython_ssl.SSLContext(cpython_ssl.PROTOCOL_TLS_CLIENT), cpython_ssl,
                           _cpython_pem())
    assert ctx.minimum_version == cpython_ssl.TLSVersion.TLSv1_2
    assert ctx.verify_mode == cpython_ssl.CERT_REQUIRED


def _cpython_pem():
    """A real self-signed PEM, so CPython's load_verify_locations accepts it."""
    from pathlib import Path
    return (Path(__file__).resolve().parents[2] / "src" / "openmv_ota" / "data"
            / "openmv-cloud-roots.pem").read_text()


@pytest.mark.parametrize("flag", [True, "missing", "absent"])
def test_tls_verify_without_anchors_refuses_everywhere_else(monkeypatch, flag):
    """A True stamp, a missing stamp (a firmware built before it existed) or no _ota_config at
    all: refused by name, never a silent fallback."""
    _stamp(monkeypatch, flag)
    with pytest.raises(OSError, match="no TLS trust anchors"):
        rt.tls_configure(_Ssl.SSLContext(_Ssl.PROTOCOL_TLS_CLIENT), _Ssl, None)
    assert rt.log.lines == []



# --- _InstallGate: install from a fresh heap ---------------------------------------------
# An in-place install on a periodic check-in ran out of heap on the Nicla (camera + two relay
# TLS sessions + the batchers), while the same release always installed from the boot check-in.

def test_gate_installs_in_place_on_the_boot_check_in():
    g = rt._InstallGate()
    assert g.plan("R1", uptime_s=5) == "install"


def test_gate_vets_a_release_offered_after_boot_before_it_reboots_for_it():
    g = rt._InstallGate()
    g.answered()                                    # boot check-in: nothing on offer
    assert g.plan("R1", uptime_s=900) == "vet"      # checked here; then the boot check-in takes it


def test_gate_a_new_release_id_each_poll_never_adds_up_to_a_reboot():
    """Whoever answers the check-in names the release. A new id in every answer once rebooted
    the camera every poll; now each is vetted, and a refusal is not a reboot."""
    g = rt._InstallGate()
    g.answered()
    for i in range(4 * rt._INPLACE_TRIES):
        assert g.plan("R%d" % i, uptime_s=10 * rt._REBOOT_GAP_S) == "vet"
        g.failed("R%d" % i, OSError("manifest signature does not verify"))


def test_gate_a_vet_that_keeps_failing_reboots_at_most_hourly():
    """One release whose manifest this heap cannot even fetch: the fresh heap is still the way
    to it, on a failed boot install's terms."""
    g = rt._InstallGate()
    g.answered()
    for _ in range(rt._INPLACE_TRIES):
        assert g.plan("R1", uptime_s=600) == "vet"
        g.failed("R1", OSError("manifest fetch failed: MemoryError()"))
    assert g.plan("R1", uptime_s=rt._REBOOT_GAP_S - 1) == "vet"
    assert g.plan("R1", uptime_s=rt._REBOOT_GAP_S) == "reboot"


def test_gate_reboot_is_followed_by_a_boot_install_not_another_reboot():
    # the next boot: a fresh gate, and the boot check-in is offered the same release
    g = rt._InstallGate()
    assert g.plan("R1", uptime_s=8) == "install"


def test_gate_never_loops_on_a_release_the_boot_install_failed():
    g = rt._InstallGate()
    assert g.plan("R1", uptime_s=8) == "install"    # boot install ...
    g.failed("R1")                                  # ... fails (say, a flaky link)
    for _ in range(10):                             # every later offer this boot: retry in place,
        assert g.plan("R1", uptime_s=600) == "install"   # never a reboot within the gap
        g.failed("R1")


def test_gate_escalates_after_repeated_failures_once_the_gap_has_passed():
    g = rt._InstallGate()
    g.plan("R1", uptime_s=8)
    for _ in range(rt._INPLACE_TRIES):
        g.failed("R1")
    assert g.plan("R1", uptime_s=rt._REBOOT_GAP_S - 1) == "install"   # not yet: at most 1/hour
    assert g.plan("R1", uptime_s=rt._REBOOT_GAP_S) == "reboot"


def test_gate_needs_the_failures_too_not_just_uptime():
    g = rt._InstallGate()
    g.plan("R1", uptime_s=8)
    g.failed("R1")
    assert g.plan("R1", uptime_s=10 * rt._REBOOT_GAP_S) == "install"


def test_gate_counts_failures_per_release():
    g = rt._InstallGate()
    g.plan("R1", uptime_s=8)
    for _ in range(rt._INPLACE_TRIES):
        g.failed("R2")                              # some other release's failures
    g.failed("R1")                                  # switching key restarts the count
    assert g._fails == 1
    assert g.plan("R1", uptime_s=rt._REBOOT_GAP_S) == "install"


def test_gate_a_release_the_installer_held_back_is_not_a_failed_install():
    """The installer holds back an image whose install failed after the erase (installer._hold).
    Counted as failures, those check-ins would reboot the camera, which starts the wait over."""
    g = rt._InstallGate()
    g.plan("R1", uptime_s=8)
    for _ in range(rt._INPLACE_TRIES + 2):
        g.failed("R1", OSError("install held back 540s"))
    assert g._fails == 0
    assert g.plan("R1", uptime_s=rt._REBOOT_GAP_S) == "install"
    g.failed("R1", OSError("manifest rejected (version)"))     # anything else still counts
    assert g._fails == 1


def test_gate_never_reboots_once_a_hold_was_in_force_this_boot():
    """Each boot counts toward a hold's end, so a new release id in every answer -- a fresh-heap
    reboot each -- would wear a day-long hold down in 64 boots."""
    g = rt._InstallGate()
    g.plan("R1", uptime_s=8)
    g.failed("R1", OSError("install held back 590s"))
    for key in ("R2", "R3", "R1"):
        assert g.plan(key, uptime_s=rt._REBOOT_GAP_S) == "install"


def test_gate_a_newer_release_after_a_failed_boot_install_reboots():
    g = rt._InstallGate()
    g.plan("R1", uptime_s=8)
    g.failed("R1")
    assert g.plan("R2", uptime_s=900) == "vet"      # R2 was never tried from a fresh heap


# --- the check-in comes first: out-of-memory relief ------------------------------------------
# Measured on a Nicla with two Live relays up: six periodic check-ins in a row died with
# OSError(12) as wrap_socket could not allocate its record buffers.

def _script(*outcomes):
    """An attempt() that raises/returns the given outcomes in order."""
    it = iter(outcomes)

    def attempt():
        o = next(it)
        if isinstance(o, BaseException):
            raise o
        return o
    return attempt


def test_is_enomem():
    assert rt._is_enomem(MemoryError())
    assert rt._is_enomem(OSError(12)) and rt._is_enomem(OSError(-12))
    assert not rt._is_enomem(OSError(110)) and not rt._is_enomem(OSError())
    assert not rt._is_enomem(ValueError("x"))


def test_an_exhausted_stack_is_rebuilt_at_once_then_rebooted():
    """Out of memory even after relief: rebuild the transport now, and reboot if that didn't
    help -- the H7 Plus WINC wedge (every check-in OSError(12) at 7% heap) never cleared alone."""
    assert rt._exhausted_step(1, can_recover=True, ever_ok=True) == "recover"
    assert rt._exhausted_step(2, can_recover=True, ever_ok=True) == "reboot"
    assert rt._exhausted_step(5, can_recover=True, ever_ok=True) == "reboot"
    assert rt._exhausted_step(0, can_recover=True, ever_ok=True) is None    # not exhausted


def test_a_rebuild_that_does_not_hold_ends_in_a_reboot():
    """The stalls came back every few minutes, each rebuild clearing them for a while: after
    _EXHAUSTED_REBUILDS of them this boot, the next exhausted cycle reboots instead."""
    n = rt._EXHAUSTED_REBUILDS
    assert rt._exhausted_step(1, can_recover=True, ever_ok=True, rebuilds=n - 1) == "recover"
    assert rt._exhausted_step(1, can_recover=True, ever_ok=True, rebuilds=n) == "reboot"
    assert rt._exhausted_step(1, can_recover=True, ever_ok=False, rebuilds=n) == "recover"


def test_a_device_that_never_checked_in_is_not_rebooted_for_memory():
    """Starved from boot by its own app: a reboot would only loop, so it keeps retrying."""
    assert rt._exhausted_step(2, can_recover=True, ever_ok=False) is None
    assert rt._exhausted_step(1, can_recover=False, ever_ok=True) is None   # no hook: wait a cycle
    assert rt._exhausted_step(2, can_recover=False, ever_ok=True) == "reboot"


def test_checkin_relieved_passes_a_good_checkin_straight_through():
    assert rt._checkin_relieved(_script({"ok": 1}), lambda lv: pytest.fail("no relief"),
                                lambda: pytest.fail("no gc")) == {"ok": 1}


def test_checkin_relieved_closes_idle_connections_and_retries_at_once():
    levels, collected = [], []
    resp = rt._checkin_relieved(_script(OSError(12), {"ok": 1}),
                                lambda lv: levels.append(lv) or 2, lambda: collected.append(1))
    assert resp == {"ok": 1} and levels == [0] and collected == [1]


def test_checkin_relieved_escalates_to_watched_connections():
    levels = []
    resp = rt._checkin_relieved(_script(OSError(12), MemoryError(), {"ok": 1}),
                                lambda lv: levels.append(lv) or 1, lambda: None)
    assert resp == {"ok": 1} and levels == [0, 1]


def test_checkin_relieved_skips_a_level_that_released_nothing():
    levels = []
    resp = rt._checkin_relieved(_script(OSError(12), {"ok": 1}),
                                lambda lv: levels.append(lv) or (1 if lv == 1 else 0),
                                lambda: None)
    assert resp == {"ok": 1} and levels == [0, 1]


def test_checkin_relieved_reraises_when_nothing_helps():
    with pytest.raises(OSError) as e:
        rt._checkin_relieved(_script(OSError(12)), lambda lv: 0, lambda: None)
    assert e.value.args[0] == 12
    with pytest.raises(MemoryError):
        rt._checkin_relieved(_script(OSError(12), MemoryError(), MemoryError()),
                             lambda lv: 1, lambda: None)


def test_checkin_relieved_never_hides_another_error():
    with pytest.raises(OSError, match="refused"):
        rt._checkin_relieved(_script(OSError(111, "refused")), lambda lv: 1, lambda: None)
    with pytest.raises(ValueError):
        rt._checkin_relieved(_script(OSError(12), ValueError("bad json")), lambda lv: 1,
                             lambda: None)


def test_relieve_sums_hooks_and_survives_a_broken_one(monkeypatch):
    monkeypatch.setattr(rt, "_pressure_hooks", {})
    rt.register_pressure(lambda lv: 2, key="a")
    rt.register_pressure(lambda lv: 1 / 0, key="b")      # broken: skipped
    rt.register_pressure(lambda lv: None)                 # unkeyed, returns nothing
    rt.register_pressure(lambda lv: lv, key="a")          # same key replaces
    assert rt._relieve(1) == 1 and rt._relieve(0) == 0


# --- the server's Date header: parsed here (romfs, OTA-updatable), applied by openmv_rtc ------

@pytest.mark.parametrize("y,m,d", [(1970, 1, 1), (2000, 2, 29), (2023, 11, 14), (2036, 2, 7),
                                   (2100, 3, 1), (1999, 12, 31)])
def test_days_from_civil_matches_the_calendar(y, m, d):
    import calendar
    assert rt._days_from_civil(y, m, d) * 86400 == calendar.timegm((y, m, d, 0, 0, 0))


def test_parse_http_date_reads_an_imf_fixdate():
    assert rt._parse_http_date(b" Tue, 14 Nov 2023 22:13:20 GMT\r\n") == 1_700_000_000
    assert rt._parse_http_date("Tue, 14 Nov 2023 22:13:20 GMT") == 1_700_000_000   # str too


@pytest.mark.parametrize("bad", [
    b"", b"garbage", b"Tue, 14 Nov 2023 22:13:20 PST",          # not GMT
    b"Tue, 14 Foo 2023 22:13:20 GMT",                            # no such month
    b"Tue, xx Nov 2023 22:13:20 GMT", b"Tue, 14 Nov 2023 22:13 GMT",
    b"Tue, 32 Nov 2023 22:13:20 GMT", b"Tue, 14 Nov 2023 24:00:00 GMT",
    b"Tue, 14 Nov 2023 22:60:00 GMT", b"Tue, 14 Nov 2023 22:13:61 GMT",
    b"Tuesday, 14-Nov-23 22:13:20 GMT",                          # obsolete RFC 850 form
])
def test_parse_http_date_rejects_what_is_not_an_imf_fixdate(bad):
    assert rt._parse_http_date(bad) is None



class _NewRtc:
    def __init__(self):
        self.got = []

    def server_time(self, unix):
        self.got.append(unix)
        return True


class _OldRtc:                          # a frozen openmv_rtc from before server_time existed
    BUILD_TIME = 1_600_000_000

    def __init__(self, now, trusted=True):
        self._now, self._trusted, self.set = now, trusted, []

    def trusted(self):
        return self._trusted

    def now(self):
        return self._now

    def set_time(self, unix):
        self.set.append(unix)


def test_apply_server_time_uses_the_frozen_policy_when_present():
    r = _NewRtc()
    assert rt._apply_server_time(r, 1_700_000_000) and r.got == [1_700_000_000]
    assert not rt._apply_server_time(r, None) and r.got == [1_700_000_000]


def test_apply_server_time_corrects_through_an_old_frozen_rtc(monkeypatch):
    # THE OTA case: the runtime updated, the frozen openmv_rtc did not -- the fix must still land
    warned = []
    monkeypatch.setattr(rt, "_legacy_rtc_warned", False)
    monkeypatch.setattr(rt.log, "warning", lambda m, *a: warned.append(m))
    old = _OldRtc(now=1_700_000_000 - 100)
    assert rt._apply_server_time(old, 1_700_000_000)
    assert old.set == [1_700_000_000]
    close = _OldRtc(now=1_700_000_000 + rt._DRIFT_S)
    assert rt._apply_server_time(close, 1_700_000_000) and close.set == []
    untrusted = _OldRtc(now=1_700_000_000, trusted=False)
    assert rt._apply_server_time(untrusted, 1_700_000_000) and untrusted.set == [1_700_000_000]
    assert not rt._apply_server_time(old, 1_500_000_000)       # before the build: ignored
    assert len(warned) == 1 and "rebuild the firmware" in warned[0]   # said ONCE


def test_an_unverified_server_s_time_only_moves_the_clock_forward():
    """On a board that does not verify TLS the Date is anyone's on the path. Rewound, a
    retired certificate is valid again; so it moves the clock forward or not at all, through
    the calls every frozen clock has, and is never taken as a network check."""
    now = 1_700_000_000
    new = _NewRtc()                                           # a current frozen clock
    new.set, new.trusted, new.now = [], lambda: True, lambda: now
    new.set_time = new.set.append
    for rtc in (new, _OldRtc(now=now)):
        assert not rt._apply_server_time(rtc, now - 86400, verified=False)     # back: no
        assert not rt._apply_server_time(rtc, now + rt._DRIFT_S, verified=False)   # within drift
        assert rt._apply_server_time(rtc, now + 86400, verified=False)
        assert rtc.set == [now + 86400]
        assert getattr(rtc, "got", []) == []                  # the frozen policy is not asked
    unset = _OldRtc(now=5, trusted=False)                     # a clock that was never set
    assert not rt._apply_server_time(unset, 1_500_000_000, verified=False)     # before the build
    assert rt._apply_server_time(unset, 1_700_000_000, verified=False)
    assert unset.set == [1_700_000_000]


def test_register_flush_is_idempotent_by_key(monkeypatch):
    monkeypatch.setattr(rt, "_flush_hooks", {})

    async def a(ms):
        return True
    rt.register_flush(a, key="logs")
    rt.register_flush(a, key="logs")
    rt.register_flush(a)
    assert len(rt._flush_hooks) == 2


# --- the recovery network memory ----------------------------------------------
# wifi() is remembered for firmware-resident recovery after the first check-in that gets
# through. What is decided here is WHETHER to write and WHAT: the file is on flash, so an
# unchanged network must not rewrite it every boot.

def _nc():
    from openmv_ota.build.device import openmv_netcfg
    return openmv_netcfg


_UID = b"\x01\x02\x03\x04"


def test_a_new_network_is_saved_obfuscated_and_recovery_reads_it_back():
    nc = _nc()
    out = rt._remembered({}, "Home", "pa#ss word", _UID, nc)
    assert out["interface"] == "wifi" and out["wifi.ssid"] == "Home"
    assert nc.is_obfuscated(out["wifi.psk"]) and "pa#ss" not in nc.render(out)
    back = nc.settings(nc.parse(nc.render(out)), _UID)      # exactly what recovery does
    assert (back["interface"], back["ssid"], back["psk"], back["ipv4"]) == \
        ("wifi", "Home", "pa#ss word", "dhcp")


def test_an_unchanged_network_writes_nothing():
    nc = _nc()
    saved = nc.parse(nc.render(rt._remembered({}, "Home", "pw", _UID, nc)))
    assert rt._remembered(saved, "Home", "pw", _UID, nc) is None
    # a hand-typed plaintext PSK that matches counts too (recovery obfuscates it itself)
    assert rt._remembered(nc.parse("wifi.ssid = Home\nwifi.psk = pw\n"), "Home", "pw", _UID,
                          nc) is None


def test_with_a_watchdog_armed_the_network_is_kept_for_the_next_boot_not_written():
    """A FAT write erases flash, and relax() cannot feed through an erase: on the N6 the 100 ms
    watchdog bit inside this write after every first check-in, and left /flash's root directory
    erased. Armed, the settings go to backup memory; boot.py writes them before the app runs."""
    cfg = {"interface": "wifi", "wifi.ssid": "Home"}
    written, kept = [], []
    assert rt._save_network(cfg, False, written.append, kept.append) == "saved"
    assert written == [cfg] and kept == []
    assert rt._save_network(cfg, True, written.append, kept.append) == "kept"
    assert written == [cfg] and kept == [cfg]                 # no second FAT write
    assert rt._save_network(cfg, True, written.append, None) is None   # no store: not saved
    assert written == [cfg]


def test_a_new_password_keeps_the_same_network_s_static_address():
    nc = _nc()
    cfg = nc.parse("interface = wifi\nwifi.ssid = Home\nwifi.psk = old\nipv4 = static\n"
                   "ipv4.address = 10.0.0.5\nipv4.netmask = 255.0.0.0\nipv4.gateway = 10.0.0.1\n")
    out = rt._remembered(cfg, "Home", "new", _UID, nc)
    assert out["ipv4"] == "static" and out["ipv4.address"] == "10.0.0.5"
    assert nc.deobfuscate(out["wifi.psk"], _UID) == "new"


def test_another_network_or_interface_starts_from_dhcp():
    """An address written for another network, or for the wired interface, would strand the
    device on this one."""
    nc = _nc()
    static = ("ipv4 = static\nipv4.address = 10.0.0.5\nipv4.netmask = 255.0.0.0\n"
              "ipv4.gateway = 10.0.0.1\n")
    for text in ("wifi.ssid = Old\nwifi.psk = pw\n" + static,
                 "interface = eth\nwifi.ssid = Home\nwifi.psk = pw\n" + static):
        out = rt._remembered(nc.parse(text), "Home", "pw", _UID, nc)
        assert out == {"ipv4": "dhcp", "interface": "wifi", "wifi.ssid": "Home",
                       "wifi.psk": nc.obfuscate("pw", _UID)}


def test_quiet_all_runs_every_hook_and_skips_one_that_raises(monkeypatch):
    """The before-reset hardware seam: every registered quiet hook runs, a raising one is
    skipped (quieting must never hold a reset back), and a key re-registers in place."""
    monkeypatch.setattr(rt, "_quiet_hooks", {})
    ran = []

    def bad():
        ran.append("bad")
        raise OSError("sensor gone")
    rt.register_quiet(lambda: ran.append("a"), key="a")
    rt.register_quiet(bad)
    rt.register_quiet(lambda: ran.append("a2"), key="a")      # same key: replaces "a"
    assert rt.quiet_all() == 1
    assert sorted(ran) == ["a2", "bad"]


# --- the check-in names the image that last failed to install --------------------------------

def test_the_check_in_reports_the_image_that_failed_before_its_commit(tmp_path, monkeypatch):
    """An install that fails before its commit reboots into the image it came from and reports
    no fallback: the server saw a camera that had not updated yet, and counted no failure."""
    import sys
    import types
    monkeypatch.setitem(sys.modules, "openmv_backup",
                        types.SimpleNamespace(hold=lambda: b"abcdef 3 1 0"))
    assert rt._install_hold() == {"image": "abcdef", "fails": 3}
    assert rt._collect_body({}, {})["install_hold"] == {"image": "abcdef", "fails": 3}
    monkeypatch.setitem(sys.modules, "openmv_backup", types.SimpleNamespace(hold=lambda: b""))
    assert rt._install_hold() is None and "install_hold" not in rt._collect_body({}, {})
    # no backup memory: the file on /flash, its full sha cut to the prefix the server matches
    monkeypatch.setitem(sys.modules, "openmv_backup", types.SimpleNamespace(hold=lambda: None))
    path = tmp_path / "hold.txt"
    assert rt._install_hold(str(path)) is None                       # no record at all
    path.write_bytes(b"a" * 64 + b" 2 1 0")
    assert rt._install_hold(str(path)) == {"image": "aaaaaa", "fails": 2}
    for junk in (b"garbage", b"abcdef x 1 0", b"abcdef 0 1 0"):
        path.write_bytes(junk)
        assert rt._install_hold(str(path)) is None, junk
    monkeypatch.delitem(sys.modules, "openmv_backup")
    monkeypatch.setattr("builtins.__import__", _no_backup(__import__))
    path.write_bytes(b"bbbbbb 1 1 0")
    assert rt._install_hold(str(path)) == {"image": "bbbbbb", "fails": 1}


def _no_backup(real):
    def imp(name, *a, **k):
        if name == "openmv_backup":
            raise ImportError(name)
        return real(name, *a, **k)
    return imp
