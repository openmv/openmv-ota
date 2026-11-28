"""The device-facing API + capability gateway, via FastAPI's TestClient."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from openmv_ota.server import capability
from openmv_ota.server.app import create_app
from openmv_ota.server.errors import ServerError
from openmv_ota.server.metastore import SqliteMetadataStore
from openmv_ota.server.settings import ServerSettings
from openmv_ota.server.storage import LocalArtifactStorage
from openmv_ota.server.verify import Registration
from tests.server import camera

SECRET = "test-secret"


class _Verifier:
    def __init__(self, registered=True, registrar_ref="o1", unregistered_type=False):
        self._reg = Registration(registered, registrar_ref,
                                 unregistered_board_type=unregistered_type)
        self.calls = 0
        self.last_board = None
        self.last_device_id = None      # the registry must see the RAW unit id

    def verify(self, board, device_id):
        self.calls += 1
        self.last_device_id = device_id
        self.last_board = board
        return self._reg


def _app(tmp_path, *, registered=True, base_url="https://ota.test", rate=0,
         unregistered_type=False, downgrades=False, cors="", registrar="u"):
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", SECRET)
    storage = LocalArtifactStorage(str(tmp_path / "blobs"))
    settings = ServerSettings(base_url=base_url, checkin_rate_per_min=rate,
                              swd_ids_verify_url=registrar, swd_ids_verify_token="t",
                              test_offer_downgrades=downgrades,
                              cors_allow_origins=cors,
                              poll_jitter=0)   # deterministic poll_after_s; jitter tested separately
    verifier = _Verifier(registered, unregistered_type=unregistered_type)
    app = create_app(settings, storage=storage, metastore=store, verifier=verifier)
    return app, store, storage, verifier


BID = 7

def _seed(store, *, pv=0x02000000, percent=100, storage=None, manifest=b"MANI", image=b"IMG",
          account_id="", min_stub=0):
    store.add_release(release_id="rel1", product_id=BID, product="P", version="2.0.0",
                      payload_version=pv, min_platform_version=0, min_stub=min_stub,
                      image_sha256="ab" * 32,
                      image_size=len(image),
                      representations=[{"format": "full", "url": "OPENMV_N6-ota.img.gz",
                                        "size": len(image)}],
                      manifest_key="manifest/rel1", image_key="image/rel1",
                      account_id=account_id)
    store.add_rollout(rollout_id="ro1", release_id="rel1", product_id=BID, cohort="__default__",
                      percent=percent, account_id=account_id)
    if storage is not None:
        storage.put("manifest/rel1", manifest, "application/octet-stream")
        storage.put("image/rel1", image, "application/gzip")


def _checkin(dev="dev1", product_id=BID, pv=0x01000000, **kw):
    return {"device_id": dev, "product_id": product_id, "payload_version": pv, **kw}


# --- health + validation --------------------------------------------------------------------

def test_healthz(tmp_path, monkeypatch):
    """Liveness, plus the build commit when the host sets one. The commit is how a
    deploy that never ran becomes visible: a platform that skips a service whose files
    did not change -- and does not retry one it skipped after a red run -- otherwise
    leaves a green repo serving an older build, with nothing to see from outside."""
    app, *_ = _app(tmp_path)
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    assert TestClient(app).get("/healthz").json() == {"ok": True, "commit": ""}
    monkeypatch.setenv("RENDER_GIT_COMMIT", "0123456789abcdef")
    assert TestClient(app).get("/healthz").json() == {"ok": True, "commit": "0123456"}


def test_check_requires_device_id_and_board(tmp_path):
    app, *_ = _app(tmp_path)
    assert TestClient(app).post("/api/v1/check", json={"board": "X"}).status_code == 422


# --- the registration gate + zero footprint -------------------------------------------------

def test_unregistered_gets_nothing_and_writes_nothing(tmp_path):
    app, store, storage, v = _app(tmp_path, registered=False)
    _seed(store, percent=100)
    r = camera.check(TestClient(app), _checkin())
    assert r.json() == {"update": False, "poll_after_s": 3600}
    assert store.get_device("dev1") is None                  # zero footprint
    assert store.get_rollout("ro1")["attempted"] == 0


def test_new_device_past_the_account_limit_is_refused_but_the_fleet_keeps_working(tmp_path):
    """A device limit binds NEW devices only: the (limit+1)th id -- a camera registered to no
    account, so it holds no seat here and is this account's on its own say -- is served nothing and never written (zero
    footprint), audited once; devices already in keep checking in. Lifting the limit lets the
    refused device in on its next check-in."""
    app, store, storage, v = _app(tmp_path)
    c = TestClient(app)
    store.add_account("acctL", "Limited")
    camera.check(c, _checkin("dev1", account_id="acctL"))   # learned binding
    store.set_device_limit("acctL", 1)
    camera.register(store, "dev2")
    for _ in range(2):                                        # refused, and refused again
        assert camera.check(c, _checkin("dev2", account_id="acctL")).json()["update"] is False
    assert store.get_device("dev2") is None
    refusals = [e for e in store.read_audit(100, account_id="acctL") if e["action"] == "device.refused"]
    assert len(refusals) == 1 and refusals[0]["entity_id"] == "dev2"     # audited ONCE
    assert camera.check(c, _checkin("dev1", account_id="acctL")).status_code == 200
    assert store.get_device("dev1") is not None               # existing: unaffected
    store.set_device_limit("acctL", None)
    camera.check(c, _checkin("dev2", account_id="acctL"))
    assert store.get_device("dev2") is not None               # lifted -> registers


def test_registered_no_rollout_writes_registry(tmp_path):
    app, store, storage, v = _app(tmp_path)
    assert camera.check(TestClient(app), _checkin()).json()["update"] is False
    assert store.get_device("dev1") is not None


def test_firmware_board_sent_to_the_registry_verbatim(tmp_path):
    """The registry owns board identity (it normalizes names to its stored codes), so
    this server sends the check-in's canonical firmware name untouched -- no local
    translation table to drift."""
    app, store, storage, v = _app(tmp_path)
    camera.check(TestClient(app), _checkin(board="OPENMV_N6"))
    assert v.last_board == "OPENMV_N6"                       # verbatim, no translation
    # The registry is asked about the RAW unit id; the device is STORED under a
    # board-qualified one, because machine.unique_id() is only unique per board type.
    assert v.last_device_id == "dev1"
    assert store.get_device("dev1") is None
    assert store.get_device("OPENMV_N6:dev1")["board"] == "OPENMV_N6"


def test_two_board_types_may_share_a_unit_id_and_stay_two_devices(tmp_path):
    """`machine.unique_id()` is the MCU die id: unique among boards of ITS type, and
    nothing makes it unique across types. Two different cameras can report the same
    bytes, and this id keys the device table, the viewer grant's subject, the relay's
    room and the datalake's path -- so a clash would merge two cameras into one row and
    let one customer's live view and telemetry open onto another's.

    The registry has always keyed on (board, id); the server now stores the same way."""
    app, store, _storage, v = _app(tmp_path)
    c = TestClient(app)
    same_uid = "3c0021000c51"
    for board in ("OPENMV_N6", "OPENMV_RT1062"):
        assert camera.check(c, _checkin(dev=same_uid, board=board)).status_code == 200

    # two rows, not one, and each remembers which board it is
    assert store.get_device(same_uid) is None            # never the bare unit id
    n6 = store.get_device("OPENMV_N6:" + same_uid)
    rt = store.get_device("OPENMV_RT1062:" + same_uid)
    assert n6 is not None and rt is not None
    assert (n6["board"], rt["board"]) == ("OPENMV_N6", "OPENMV_RT1062")
    assert store.count_devices() == 2

    # and the registry still sees the raw unit id, which is what it stores
    assert v.last_device_id == same_uid


def test_a_device_that_reports_no_board_keeps_its_raw_id(tmp_path):
    """Nothing to qualify with. Such a device cannot pass the registration gate anyway
    (the registry is asked about a board), so it is served read-only and never stored --
    this pins that the fallback does not invent a key like ':abc'."""
    app, store, _storage, _v = _app(tmp_path, registered=False)
    assert camera.check(TestClient(app), _checkin(dev="abc")).status_code == 200
    assert store.count_devices() == 0


def test_unregistered_board_type_served_readonly_zero_footprint(tmp_path):
    """The REGISTRY flags board types it structurally never registers; this server keeps
    no list of its own. The flagged answer is served read-only: offers work, no writes."""
    app, store, storage, v = _app(tmp_path, registered=False, unregistered_type=True)
    _seed(store, storage=storage, percent=100)
    r = TestClient(app).post("/api/v1/check", json=_checkin(board="ARDUINO_GIGA"))
    assert r.json()["update"] is True                        # got the update
    assert v.calls == 1 and v.last_board == "ARDUINO_GIGA"  # asked VERBATIM, no translation
    assert store.get_device("dev1") is None                 # zero footprint — no device row
    assert store.get_rollout("ro1")["attempted"] == 0       # and no rollout accounting


def test_no_registrar_serves_everyone_readonly(tmp_path, capsys):
    """A self-host with no registration server attached (it may not be able to reach
    OpenMV's) still serves updates -- READ-ONLY: offers work, scoped by the account the
    device claims, but nothing is logged: no device row, no rollout accounting, no
    feedback rows, no grants. Data collection is the registration gate's privilege."""
    app, store, storage, v = _app(tmp_path, registered=False, registrar="")
    _seed(store, storage=storage, percent=100)
    c = TestClient(app)
    r = c.post("/api/v1/check", json=_checkin())
    assert r.json()["update"] is True                        # served
    assert v.calls == 0                                      # never asked a registrar
    assert store.get_device("dev1") is None                  # nothing written
    assert store.get_rollout("ro1")["attempted"] == 0
    assert "live" not in r.json() and "ingest" not in r.json()

    fb = c.post("/api/v1/feedback", json={
        "device_id": "dev1", "product_id": 7, "board": "OPENMV_N6",
        "release_id": "rel1", "status": "installed"})
    assert fb.json() == {"ok": False}                        # read-only: not logged
    assert store.deployment_counts("rel1") == {"installed": 0, "failed": 0}


def test_no_registrar_offer_scopes_by_claimed_account(tmp_path):
    """Without a registrar there is no sticky binding, so the CLAIMED account scopes the
    offer -- safe, because a mis-claimed offer still cannot install (firmware-baked keys).
    A device claiming another account gets that account's releases or nothing, never a
    cross-account leak of yours."""
    app, store, storage, v = _app(tmp_path, registered=False, registrar="")
    _seed(store, storage=storage, percent=100)               # release under account ''
    r = TestClient(app).post("/api/v1/check", json=_checkin(account_id="acct_other"))
    assert r.json()["update"] is False                       # '' release never offered to them


def test_unregistered_board_type_offer_scopes_by_claimed_account(tmp_path):
    """Regression (Nicla + Giga bring-up on the hosted cloud): the read-only branch decided
    under account '' whatever the device claimed, so a release published under a real
    account -- every release on a multi-tenant server -- was never offered to an Arduino
    board. The claimed account scopes it now, exactly as with no registrar."""
    app, store, storage, v = _app(tmp_path, registered=False, unregistered_type=True)
    _seed(store, storage=storage, percent=100, account_id="acctA")
    c = TestClient(app)
    r = c.post("/api/v1/check", json=_checkin(board="ARDUINO_GIGA", account_id="acctA"))
    assert r.json()["update"] is True, r.json()
    r = c.post("/api/v1/check", json=_checkin(board="ARDUINO_GIGA", account_id="acctB"))
    assert r.json()["update"] is False                       # never another account's release
    assert store.get_device("ARDUINO_GIGA:dev1") is None     # still zero footprint


def test_unregistered_board_type_no_rollout_returns_nothing(tmp_path):
    app, store, *_ = _app(tmp_path, registered=False, unregistered_type=True)
    r = TestClient(app).post("/api/v1/check", json=_checkin(board="ARDUINO_GIGA"))
    assert r.json() == {"update": False, "poll_after_s": 3600}
    assert store.get_device("dev1") is None


# --- A/B slots: what the device reports, and what the server does with it --------------------

_TRIAL = [{"slot": "B", "running": True, "payload_version": 0x01000000, "counter": 5,
           "pending": True, "confirmed": False},
          {"slot": "A", "running": False, "payload_version": 0x00FF0000, "counter": 4,
           "pending": True, "confirmed": True}]
_SETTLED = [{"slot": "B", "running": True, "payload_version": 0x01000000, "counter": 5,
             "pending": True, "confirmed": True},
            {"slot": "A", "running": False, "payload_version": 0x00FF0000, "counter": 4,
             "pending": True, "confirmed": True}]


def test_mid_trial_device_is_not_offered_an_update(tmp_path):
    """It would be offered a release it is going to refuse anyway (the device defers too), and
    taking it would overwrite the confirmed image that is its only fallback."""
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage, percent=100)
    c = TestClient(app)
    assert camera.check(c, _checkin(slots=_TRIAL)).json()["update"] is False
    # ...and the moment it confirms, the same rollout reaches it
    assert camera.check(c, _checkin(slots=_SETTLED)).json()["update"] is True


def test_mid_trial_device_is_not_offered_a_pin_either(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage, percent=0)                 # rollout reaches nobody
    store.set_cohort_pin(BID, "__default__", "rel1")         # ...but a pin would
    c = TestClient(app)
    assert camera.check(c, _checkin(slots=_TRIAL)).json()["update"] is False
    assert camera.check(c, _checkin(slots=_SETTLED)).json()["release_id"] == "rel1"


def test_a_stub_gated_release_is_offered_only_to_cameras_whose_stub_can_install_it(tmp_path):
    """min_stub is a hard gate on the offer: a camera with no stub, or an older one, would only
    download an image its stub refuses on boot. Pins are held to the same gate."""
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage, percent=100, min_stub=2)
    c = TestClient(app)
    assert camera.check(c, _checkin()).json()["update"] is False                  # no stub
    assert camera.check(c, _checkin(stub={"version": 1, "reason": 0})).json()["update"] is False
    assert camera.check(c, _checkin(stub={"version": 2, "reason": 0})).json()["update"] is True
    store.set_cohort_pin(BID, "__default__", "rel1")
    assert camera.check(c, _checkin(stub={"version": 1, "reason": 0})).json()["update"] is False
    assert camera.check(c, _checkin(stub={"version": 3, "reason": 0})).json()["release_id"] == "rel1"


def test_fallback_version_is_recorded_and_survives_a_silent_checkin(tmp_path):
    app, store, storage, v = _app(tmp_path)
    c = TestClient(app)
    camera.check(c, _checkin(slots=_SETTLED))
    assert store.get_device("dev1")["fallback_payload_version"] == 0x00FF0000
    # a later check-in that says nothing about slots keeps what we were last told, rather than
    # blanking the operator's view of the fleet
    camera.check(c, _checkin())
    assert store.get_device("dev1")["fallback_payload_version"] == 0x00FF0000


def test_stub_is_recorded_decoded_and_cleared_when_the_camera_stops_reporting_one(tmp_path):
    """A stub board reports {version, reason}; the row keeps the version and the reason's WORD.
    Unlike the slot columns this is not coalesced: a camera reflashed with stock firmware
    stops reporting a stub, and the fleet view must say so."""
    app, store, storage, v = _app(tmp_path)
    c = TestClient(app)
    camera.check(c, _checkin(stub={"version": 2, "reason": 1}))
    dev = store.get_device("dev1")
    assert (dev["stub_version"], dev["stub_reason"]) == (2, "trial")
    camera.check(c, _checkin(stub={"version": 2, "reason": 9}))         # a code this server lacks
    assert store.get_device("dev1")["stub_reason"] == "unknown-9"
    camera.check(c, _checkin(stub={"version": 2, "reason": 4}))
    assert store.get_device("dev1")["stub_reason"] == "repaired"
    camera.check(c, _checkin())
    dev = store.get_device("dev1")
    assert (dev["stub_version"], dev["stub_reason"]) == (None, None)


def test_the_boot_journal_becomes_audit_events_once_each(tmp_path):
    """The stub's journal rides in ``stub.journal``; each entry the server has not seen is a
    ``device.boot`` audit event, in words. The camera sends its newest entries every time."""
    app, store, storage, v = _app(tmp_path)
    c = TestClient(app)

    def boots():
        return [e["data"] for e in store.read_audit(limit=100) if e["action"] == "device.boot"]

    first = [[0, 0, 1, 0, 2, 1 << 8], [1, 0, 0, 0, 2, 0]]
    camera.check(c, _checkin(stub={"version": 1, "reason": 1, "journal": first}))
    assert [(b["seq"], b["slot"], b["reason"], b["slot_a"], b["slot_b"], b["events"]) for b in boots()] == [
        (0, "A", "trial", "ok", "magic", ["journal-restarted"]), (1, "A", "normal", "ok", "magic", [])]
    assert store.get_device("dev1")["journal_seq"] == 1
    camera.check(c, _checkin(stub={"version": 1, "reason": 1, "journal": first}))     # again: nothing new
    camera.check(c, _checkin())                                                       # no journal: nothing lost
    assert len(boots()) == 2 and store.get_device("dev1")["journal_seq"] == 1
    # A repair from the other slot, and a boot a newer stub describes in numbers we lack.
    camera.check(c, _checkin(stub={"journal": first + [[2, 1, 4, 26, 0, 1 << 4], [3, 0xFF, 77, 99, 0, 1 << 30]]}))
    assert [(b["seq"], b["slot"], b["reason"], b["slot_a"], b["events"]) for b in boots()[2:]] == [
        (2, "B", "repaired", "blob", ["flash-reset-retry"]), (3, None, "unknown-77", "unknown-99", ["unknown-30"])]
    # The one the server saw is gone from what the camera sends (a journal that restarted,
    # or more boots than a check-in carries): everything sent is new.
    camera.check(c, _checkin(stub={"journal": [[0, 1, 0, 0, 0, 1 << 8]]}))
    assert len(boots()) == 5 and store.get_device("dev1")["journal_seq"] == 0
    # Whatever is not an entry is left out, and the check-in still answers.
    for bad in ("x", [1], [[1, 2, 3]], [[True, 0, 0, 0, 0, 0]], [[9, 0, 0, 0, 0, -1]], [[70000, 0, 0, 0, 0, 0]],
                [[9, 300, 0, 0, 0, 0]], [["9", 0, 0, 0, 0, 0]]):
        camera.check(c, _checkin(stub={"version": 1, "reason": 0, "journal": bad}))
    assert len(boots()) == 5
    assert store.get_device("dev1")["stub_reason"] == "normal"


def test_a_checkin_with_fields_this_server_has_never_heard_of_is_served(tmp_path):
    """The check-in is a frozen shape that grows: a camera running a later release sends what
    this server knows plus more, and must be served, not refused, with what it knows kept."""
    app, store, storage, v = _app(tmp_path)
    c = TestClient(app)
    body = {"device_id": "dev1", "product_id": BID, "account_id": "", "board": None,
            "product": "p", "app_version": "1.0.0", "payload_version": 0x01000000,
            "publish_seq": 0, "orders_by_seq": False, "slot": "A", "representation": "full",
            "fallback_reason": None, "confirmed": True, "streams": [], "slots": [],
            "stub": {"version": 1, "reason": 0, "journal": [[0, 0, 0, 0, 0, 256, 9]],
                     "later": {"x": 1}},
            "a_later_field": [1, 2, 3]}
    r = camera.check(c, body)
    assert r.status_code == 200
    dev = store.get_device("dev1")
    assert (dev["slot"], dev["stub_version"], dev["stub_reason"]) == ("A", 1, "normal")
    boots = [e for e in store.read_audit(limit=100) if e["action"] == "device.boot"]
    assert len(boots) == 1                       # the journal entry counted, its extra number ignored


def test_a_malformed_stub_report_never_refuses_the_checkin(tmp_path):
    """The camera is the one party this endpoint must never refuse over a cosmetic field."""
    app, store, storage, v = _app(tmp_path)
    c = TestClient(app)
    for bad in ({"version": "2"}, {"version": True}, {"version": -1, "reason": 0}, {}):
        camera.check(c, _checkin(stub=bad))
        dev = store.get_device("dev1")
        assert (dev["stub_version"], dev["stub_reason"]) == (None, None), bad
    camera.check(c, _checkin(stub={"version": 3, "reason": True}))
    assert store.get_device("dev1")["stub_reason"] == "unknown"
    camera.check(c, _checkin(stub={"version": 3}))                     # a version with no reason
    assert (store.get_device("dev1")["stub_version"],
            store.get_device("dev1")["stub_reason"]) == (3, "unknown")


def test_running_body_sha_is_recorded_and_survives_a_silent_checkin(tmp_path):
    """The RUNNING slot's exact bytes land on the device record -- what GET /fleet/bases
    aggregates -- and a slots-less check-in keeps the last report, like the fallback column."""
    app, store, storage, v = _app(tmp_path)
    c = TestClient(app)
    slots = [dict(_SETTLED[0], body_sha256="aa" * 32),
             dict(_SETTLED[1], body_sha256="bb" * 32)]
    camera.check(c, _checkin(slots=slots))
    assert store.get_device("dev1")["body_sha256"] == "aa" * 32     # the RUNNING slot's
    camera.check(c, _checkin())
    assert store.get_device("dev1")["body_sha256"] == "aa" * 32


def test_a_device_that_reports_no_slots_is_still_offered_updates(tmp_path):
    """The gate protects a fallback. A single-image device has none and must not be held back."""
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage, percent=100)
    assert camera.check(TestClient(app), _checkin()).json()["update"] is True


# --- version pins (override rollouts) -------------------------------------------------------

def _seed_rel2(store):
    store.add_release(release_id="rel2", product_id=BID, product="P", version="3.0.0",
                      payload_version=0x03000000, min_platform_version=0, image_sha256="cd" * 32,
                      image_size=5, representations=[{"format": "full", "url": "x.img.gz", "size": 4}],
                      manifest_key="m/rel2", image_key="i/rel2")


def test_device_pin_overrides_rollout(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage, percent=100)               # rollout offers rel1
    _seed_rel2(store)
    c = TestClient(app)
    assert camera.check(c, _checkin()).json()["release_id"] == "rel1"
    store.set_device_pin("dev1", "rel2")                     # pin this device to a different release
    assert camera.check(c, _checkin()).json()["release_id"] == "rel2"


def test_cohort_pin_offers_despite_zero_percent(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage, percent=0)                 # 0% -> the rollout offers nobody
    store.set_cohort_pin(BID, "__default__", "rel1")
    assert camera.check(TestClient(app), _checkin()).json()["release_id"] == "rel1"


def test_pin_to_current_holds(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage, percent=100)
    store.set_cohort_pin(BID, "__default__", "rel1")         # pin to a release the device already runs
    r = camera.check(TestClient(app), _checkin(pv=0x02000000))
    assert r.json() == {"update": False, "poll_after_s": 3600}   # held, rollout bypassed


def test_pin_to_unknown_release_holds(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage, percent=100)
    store.set_cohort_pin(BID, "__default__", "ghost")
    assert camera.check(TestClient(app), _checkin()).json() == {
        "update": False, "poll_after_s": 3600}


# --- POST /feedback (explicit terminal outcomes) --------------------------------------------

def _feedback(dev="dev1", product_id=BID, release_id="rel1", status="installed", **kw):
    return {"device_id": dev, "product_id": product_id, "release_id": release_id, "status": status, **kw}


def test_feedback_records_for_registered_device(tmp_path):
    app, store, *_ = _app(tmp_path)
    _seed(store)
    c = TestClient(app)
    # A camera with no fleet row has been offered nothing: it has no install to report.
    camera.register(store, "dev1")
    assert camera.feedback(c, _feedback()).json() == {"ok": False}
    assert store.deployment_counts("rel1") == {"installed": 0, "failed": 0}
    camera.check(c, _checkin())
    assert camera.feedback(c, _feedback()).json() == {"ok": True}
    assert store.deployment_counts("rel1") == {"installed": 1, "failed": 0}


def test_feedback_upserts_one_row_per_device_release(tmp_path):
    app, store, *_ = _app(tmp_path)
    _seed(store)
    c = TestClient(app)
    camera.check(c, _checkin())
    camera.feedback(c, _feedback(status="installed"))
    camera.feedback(c, _feedback(status="failed", reason="sha"))                 # same (dev, rel)
    assert store.deployment_counts("rel1") == {"installed": 0, "failed": 1}      # overwritten, not doubled


def test_feedback_takes_the_cameras_signature_its_own_account_and_a_release_of_it(tmp_path):
    """It writes a fleet row and an audit entry. Unsigned, with the account read from the
    body, anyone who knew one registered camera id could file failures, and audit entries
    in their own words, under any account."""
    app, store, *_ = _app(tmp_path)
    _seed(store, account_id="victim")                        # rel1 is the victim account's
    store.add_release(release_id="mine", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=1, representations=[], manifest_key="m", image_key="i")
    camera.register(store, "dev1")                           # a camera of the '' account
    c = TestClient(app)
    nothing = {"installed": 0, "failed": 0}
    # unsigned, or signed by another key: nothing
    assert camera.feedback(c, _feedback(status="failed"), signed=False).json() == {"ok": False}
    assert camera.feedback(c, _feedback(status="failed"),
                           key=camera.key_for("someone-else")).json() == {"ok": False}
    # signed, but naming another account and one of ITS releases: the body's account is not read
    assert camera.feedback(c, _feedback(status="failed", account_id="victim")).json() == {"ok": False}
    assert camera.feedback(c, _feedback(release_id="no-such-release")).json() == {"ok": False}
    assert store.deployment_counts("rel1") == nothing
    assert store.count_audit(account_id="victim") == 0
    store.upsert_device(device_id="dev1", product_id=BID)    # in the fleet, under BID
    # its own account's release: recorded, the reason cut to a short code
    assert camera.feedback(c, _feedback(release_id="mine", status="failed",
                                        reason="x" * 5000)).json() == {"ok": True}
    assert store.deployment_counts("mine") == {"installed": 0, "failed": 1}
    # ...and of the product the camera runs: a camera that has checked in reports on its own
    store.add_release(release_id="sibling", product_id=BID + 1, product="Q", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=1, representations=[], manifest_key="m2", image_key="i2")
    assert camera.feedback(c, _feedback(release_id="sibling", status="failed")).json() == {"ok": False}
    assert store.deployment_counts("sibling") == nothing
    events = store.read_audit(account_id="")
    assert [len(e["data"]["reason"]) for e in events if e["action"] == "install.failed"] == [200]


def test_feedback_unregistered_is_noop(tmp_path):
    app, store, v = _app(tmp_path, registered=False)[:3]
    assert TestClient(app).post("/api/v1/feedback", json=_feedback()).json() == {"ok": False}
    assert store.deployment_counts("rel1") == {"installed": 0, "failed": 0}


def test_feedback_unregistered_board_type_is_noop(tmp_path):
    app, store, storage, v = _app(tmp_path, registered=False, unregistered_type=True)
    assert TestClient(app).post("/api/v1/feedback",
                                json=_feedback(board="ARDUINO_GIGA")).json() == {"ok": False}
    assert v.calls == 1                                       # asked; the FLAG says read-only


def test_feedback_bad_status_400(tmp_path):
    app, *_ = _app(tmp_path)
    assert TestClient(app).post("/api/v1/feedback", json=_feedback(status="weird")).status_code == 400


def test_feedback_rate_limited(tmp_path):
    app, *_ = _app(tmp_path, rate=1)
    c = TestClient(app)
    c.post("/api/v1/feedback", json=_feedback())
    assert c.post("/api/v1/feedback", json=_feedback()).status_code == 429


# --- the rollout decision -------------------------------------------------------------------

def test_offer_mints_capability_url_and_accounts(tmp_path):
    app, store, storage, v = _app(tmp_path, base_url="https://ota.test/")
    _seed(store, pv=0x02000000, percent=100)
    body = camera.check(TestClient(app), _checkin(pv=0x01000000)).json()
    assert body["update"] is True and body["release_id"] == "rel1"
    assert body["manifest_url"].startswith("https://ota.test/d/")
    assert body["manifest_url"].endswith("/manifest.bin")
    assert store.get_device("dev1")["last_offered_release_id"] == "rel1"
    assert store.get_rollout("ro1")["attempted"] == 1


def test_release_is_scoped_to_its_account(tmp_path):
    # a release+rollout published under account 'acctA' (same product_id) must reach only
    # acctA devices -- a device in acctB (or the '' self-host account) sees nothing.
    app, store, storage, v = _app(tmp_path)
    store.add_release(release_id="relA", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=3, representations=[{"format": "full", "url": "x.img.gz",
                                                      "size": 3}],
                      manifest_key="m/relA", image_key="i/relA", account_id="acctA")
    store.add_rollout(rollout_id="roA", release_id="relA", product_id=BID, cohort="__default__",
                      percent=100, account_id="acctA")
    c = TestClient(app)
    assert camera.check(c, _checkin(dev="a", account_id="acctA")).json()["update"] is True
    assert camera.check(c, _checkin(dev="b", account_id="acctB")).json()["update"] is False
    assert camera.check(c, _checkin(dev="c")).json()["update"] is False   # '' account


def _seed_account_rollout(store, account="acctA"):
    store.add_release(release_id="relA", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=3, representations=[{"format": "full", "url": "x.img.gz", "size": 3}],
                      manifest_key="m/relA", image_key="i/relA", account_id=account)
    store.add_rollout(rollout_id="roA", release_id="relA", product_id=BID, cohort="__default__",
                      percent=100, account_id=account)


def test_account_binding_learn_sticky_and_golden_recovery(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed_account_rollout(store, "acctA")
    c = TestClient(app)
    # LEARN: the first valid check-in binds the device to acctA and gets its release
    assert camera.check(c, _checkin(dev="d", account_id="acctA")).json()["update"] is True
    assert store.device_account("d") == {"account_id": "acctA", "source": "learned"}
    # GOLDEN RECOVERY: a later fallback reporting '' still resolves to acctA (not stranded)
    assert camera.check(c, _checkin(dev="d", account_id="")).json()["update"] is True
    assert store.device_account("d")["account_id"] == "acctA"          # sticky: not downgraded
    # SPOOF: a check-in claiming another account can't move the binding either
    camera.check(c, _checkin(dev="d", account_id="acctEvil"))
    assert store.device_account("d")["account_id"] == "acctA"
    assert store.get_device("d")["account_id"] == "acctA"             # the row reflects the binding


def test_never_onboarded_device_stays_unbound(tmp_path):
    app, store, *_ = _app(tmp_path)
    camera.check(TestClient(app), _checkin(dev="d", account_id=""))
    assert store.device_account("d") is None                          # only '' seen -> no binding


def test_unregistered_device_never_binds(tmp_path):
    app, store, *_ = _app(tmp_path, registered=False)
    camera.check(TestClient(app), _checkin(dev="d", account_id="acctA"))
    assert store.device_account("d") is None                          # gate stands in front


def test_success_counted_when_device_runs_offered_release(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, pv=0x02000000, percent=100)
    c = TestClient(app)
    camera.check(c, _checkin(pv=0x01000000))     # offered -> attempted 1
    assert store.get_rollout("ro1")["attempted"] == 1 and store.get_rollout("ro1")["updated"] == 0
    camera.check(c, _checkin(pv=0x02000000))     # now running it -> updated 1
    assert store.get_rollout("ro1")["updated"] == 1
    # ...and the install lands in the install history the dashboards chart (the device
    # never POSTs /feedback itself; this used to read 0 after a day of real updates)
    assert store.installs_by_day(days=1)["installed"] == 1
    camera.check(c, _checkin(pv=0x02000000))     # a repeat check-in: still one
    assert store.installs_by_day(days=1)["installed"] == 1


def test_not_in_staged_percent(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, pv=0x02000000, percent=0)
    assert camera.check(TestClient(app), _checkin(pv=1)).json()["update"] is False


def test_anti_rollback_not_offered(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, pv=0x02000000, percent=100)
    assert camera.check(TestClient(app), _checkin(pv=0x02000000)).json()["update"] is False


def test_test_offer_downgrades_offers_anti_rollback(tmp_path, capsys):
    # The TEST-ONLY hook: the server offers an equal/older release so the device's own
    # anti-rollback can be exercised on hardware. create_app also warns loudly when it is on.
    app, store, storage, v = _app(tmp_path, downgrades=True)
    assert "test_offer_downgrades is ON" in capsys.readouterr().err
    _seed(store, pv=0x02000000, percent=100, storage=storage)
    assert camera.check(TestClient(app), _checkin(pv=0x02000000)).json()["update"] is True


def test_rollout_pointing_at_missing_release(tmp_path):
    app, store, storage, v = _app(tmp_path)
    store.add_rollout(rollout_id="ro1", release_id="ghost", product_id=BID,
                      cohort="__default__", percent=100)
    assert camera.check(TestClient(app), _checkin(pv=1)).json()["update"] is False


def test_rate_limited(tmp_path):
    app, store, storage, v = _app(tmp_path, rate=1)
    c = TestClient(app)
    assert camera.check(c, _checkin()).status_code == 200
    r = camera.check(c, _checkin())
    assert r.status_code == 429
    # come back in minutes, at a random point, and say so in the body the device reads
    retry = int(r.headers["Retry-After"])
    assert 60 <= retry <= 300
    assert r.json() == {"update": False, "poll_after_s": retry}


def test_a_rollout_every_camera_fails_pauses_however_few_it_reaches(tmp_path):
    """The floor counted the whole cohort, cameras already on the release among them: two
    cameras that could take it both failed, the floor said five, and it never paused."""
    app, store, storage, v = _app(tmp_path)
    _seed(store, pv=0x02000000, percent=100)
    store.update_rollout("ro1", state="paused")
    c = TestClient(app)
    for n in range(6):
        camera.check(c, _checkin(dev="d%d" % n, pv=0x03000000 if n < 4 else 0x01000000))
    store.update_rollout("ro1", state="active")
    for n in (4, 5):                                          # the two behind it: offered...
        camera.check(c, _checkin(dev="d%d" % n, pv=0x01000000))
    camera.check(c, _checkin(dev="d4", pv=0x01000000, fallback_reason="crc"))
    ro = store.get_rollout("ro1")                             # one of the two it can reach
    assert (ro["attempted"], ro["failures"], ro["state"]) == (2, 1, "paused")


def test_a_camera_the_rollout_never_offers_is_not_counted_toward_the_floor(tmp_path):
    """A pin (the camera's own, or its cohort's) takes a camera out of every rollout, and a
    boot stub older than the image needs is never offered it. The floor counted them: with
    two cameras that could take the release, both failing, it said five and never paused."""
    app, store, storage, v = _app(tmp_path)
    _seed(store, pv=0x02000000, percent=100, min_stub=3)
    store.update_rollout("ro1", state="paused")
    c = TestClient(app)
    for n in range(6):
        camera.check(c, _checkin(dev="d%d" % n, stub={"version": 2 if n in (2, 3) else 3,
                                                      "reason": 0}))
    for n in (0, 1):
        store.set_device_pin("d%d" % n, "rel1")
    store.update_rollout("ro1", state="active")
    for n in (4, 5):                                          # the two it can reach: offered...
        assert camera.check(c, _checkin(dev="d%d" % n, stub={"version": 3, "reason": 0})
                            ).json()["update"] is True
    camera.check(c, _checkin(dev="d4", fallback_reason="crc", stub={"version": 3, "reason": 0}))
    ro = store.get_rollout("ro1")                             # ...and one of them failed
    assert (ro["attempted"], ro["failures"], ro["state"]) == (2, 1, "paused")


def test_a_cohort_pin_holds_every_camera_from_the_rollout_s_reach(tmp_path):
    from openmv_ota.server import app as app_mod
    app, store, storage, v = _app(tmp_path)
    _seed(store, pv=0x02000000, percent=100)
    for n in range(6):
        store.upsert_device(device_id="d%d" % n, product_id=BID, current_payload_version=1)
    store.set_cohort_pin(BID, "__default__", "rel1")
    app_mod._REACH.clear()
    assert app_mod._rollout_reach(store, store.get_rollout("ro1"), store.get_release("rel1"),
                                  "", BID) == 0


def test_the_reach_counts_the_slice_and_is_remembered(tmp_path):
    """Only cameras in the staged slice can be reached; counting them is a hash each, so the
    answer is kept until the percent or the number of cameras behind the release changes."""
    from openmv_ota.server import app as app_mod
    app, store, storage, v = _app(tmp_path)
    _seed(store, pv=0x02000000, percent=100)
    c = TestClient(app)
    for n in range(40):
        camera.check(c, _checkin(dev="e%d" % n, pv=0x01000000))
    ro = dict(store.get_rollout("ro1"), percent=10.0, updated=0, stage_attempted_base=0)
    rel = store.get_release("rel1")
    want = sum(app_mod.staged_in("ro1", "e%d" % n, 10.0) for n in range(40))
    app_mod._REACH.clear()
    got = app_mod._rollout_reach(store, ro, rel, "", BID)
    assert got == min(want, app_mod.AUTOPAUSE_MIN_ATTEMPTED)
    store.execute("DELETE FROM devices")                       # remembered: not counted again
    assert app_mod._rollout_reach(store, ro, rel, "", BID) == app_mod._rollout_reach(
        store, dict(ro), rel, "", BID)
    for n in range(1100):                                      # and bounded
        app_mod._REACH[("x", n, 0, 0)] = 0
    app_mod._rollout_reach(store, dict(ro, percent=11.0), rel, "", BID)
    assert len(app_mod._REACH) == 1


def test_a_resumed_ramp_is_judged_on_what_its_new_stage_can_reach(tmp_path):
    """A resume starts the stage's window afresh and keeps the percent. The reach was
    remembered without the window's start, so the resumed stage was handed the old stage's
    figure, a floor of 1, and its first failure paused it again."""
    from openmv_ota.server import app as app_mod
    from openmv_ota.server.app import _ramp_or_autopause
    from openmv_ota.server.auth import hash_token
    app, store, storage, v = _app(tmp_path)
    store.add_token(hash_token("admintok"), "ci", ["manage", "observe"])
    _seed_ramp(store, [{"percent": 50, "min_soak": 99999, "min_attempted": 999,
                        "max_failure_rate": 0.1}, {"percent": 100}])
    for n in range(400):                                      # the fleet, all behind the release
        store.upsert_device(device_id="c%03d" % n, product_id=BID,
                            current_payload_version=0x01000000)
    app_mod._REACH.clear()

    def judge():
        _ramp_or_autopause(store, "ro1", {"account_id": "", "product_id": BID})
    store.bump_rollout("ro1", attempted=40, failures=5)       # 12.5% over a 10% ceiling
    judge()
    assert store.get_rollout("ro1")["pause_reason"] == "failure_limit"
    r = TestClient(app).patch("/api/v1/admin/rollouts/ro1", json={"state": "active"},
                              headers={"Authorization": "Bearer admintok"})
    assert r.status_code == 200 and r.json()["percent"] == 50
    store.bump_rollout("ro1", attempted=1, failures=1)        # one failure in one attempt
    judge()
    assert store.get_rollout("ro1")["state"] == "active"
    store.bump_rollout("ro1", attempted=4, failures=4)        # five: a rate
    judge()
    assert store.get_rollout("ro1")["pause_reason"] == "failure_limit"


def test_one_camera_ordered_by_the_publish_counter_does_not_pause_a_rollout(tmp_path):
    """A camera built with PRODUCT_ID 0 is offered a release by the account's publish
    counter. The reach counted cameras behind it by payload version alone, so a fleet of
    them, every one offered the release, counted as none: a floor of 1."""
    app, store, storage, v = _app(tmp_path)
    store.add_release(release_id="rel1", product_id=0, product="P", version="2.0.0",
                      payload_version=0x01000000, publish_seq=5, min_platform_version=0,
                      image_sha256="ab" * 32, image_size=3,
                      representations=[{"format": "full", "url": "OPENMV_N6-ota.img.gz",
                                        "size": 3}],
                      manifest_key="manifest/rel1", image_key="image/rel1")
    store.add_rollout(rollout_id="ro1", release_id="rel1", product_id=0, cohort="__default__",
                      percent=100, state="paused")
    c = TestClient(app)
    moved = dict(product_id=0, pv=0x03000000, publish_seq=1, orders_by_seq=True)
    for n in range(6):                    # moved in from a product line with higher versions
        camera.check(c, _checkin(dev="s%d" % n, **moved))
    store.update_rollout("ro1", state="active")
    assert camera.check(c, _checkin(dev="s0", **moved)).json()["update"] is True
    camera.check(c, _checkin(dev="s0", fallback_reason="crc", **moved))
    ro = store.get_rollout("ro1")
    assert (ro["attempted"], ro["failures"], ro["state"]) == (1, 1, "active")
    for n in range(1, 5):
        camera.check(c, _checkin(dev="s%d" % n, **moved))
    ro = store.get_rollout("ro1")
    assert (ro["attempted"], ro["failures"], ro["state"]) == (5, 1, "paused")


def test_a_rollout_superseded_while_it_is_judged_stays_superseded(tmp_path):
    """The auto-pause and the auto-raise decide on a read of the rollout. A supersede that
    landed before the write was overwritten: "superseded" became "failure_limit", which a
    resume lets through, and two rollouts were then active for one cohort."""
    from openmv_ota.server.app import _ramp_or_autopause
    from openmv_ota.server.auth import hash_token

    class Raced:
        """The store, with a supersede landing between the evaluator's read and its write."""
        def __getattr__(self, name):
            return getattr(store, name)

        def get_rollout(self, rid):
            seen = store.get_rollout(rid)
            store.update_rollout(rid, state="paused", pause_reason="superseded")
            return seen

    def judge():
        _ramp_or_autopause(Raced(), "ro1", {"account_id": "", "product_id": BID})
        ro = store.get_rollout("ro1")
        assert (ro["state"], ro["pause_reason"]) == ("paused", "superseded")
        assert not [e for e in store.read_audit() if e["action"].startswith("rollout.auto")]
        return ro

    app, store, storage, v = _app(tmp_path)
    _seed(store, pv=0x02000000, percent=100)
    store.bump_rollout("ro1", attempted=10, failures=10)      # every camera failed: a pause
    judge()
    store.add_token(hash_token("admintok"), "ci", ["manage"])
    r = TestClient(app).patch("/api/v1/admin/rollouts/ro1", json={"state": "active"},
                              headers={"Authorization": "Bearer admintok"})
    assert r.status_code == 409                               # and it cannot be resumed

    (tmp_path / "ramp").mkdir()
    app, store, storage, v = _app(tmp_path / "ramp")
    _seed_ramp(store, [{"percent": 5, "min_soak": 0, "min_attempted": 1}, {"percent": 50}])
    store.bump_rollout("ro1", attempted=1)                    # the stage's gates: a raise
    ro = judge()
    assert (ro["stage_index"], ro["percent"]) == (0, 5)


def test_one_camera_does_not_pause_a_rollout_by_itself(tmp_path):
    """One failure in one attempt is not a rate. A fleet of six pauses at five attempts."""
    app, store, storage, v = _app(tmp_path)
    _seed(store, pv=0x02000000, percent=100)
    store.update_rollout("ro1", state="paused")
    c = TestClient(app)
    for n in range(6):                                        # the fleet, before the rollout
        camera.check(c, _checkin(dev="d%d" % n, pv=0x01000000))
    store.update_rollout("ro1", state="active")
    camera.check(c, _checkin(dev="d0", pv=0x01000000))
    camera.check(c, _checkin(dev="d0", pv=0x01000000, fallback_reason="crc"))
    ro = store.get_rollout("ro1")
    assert (ro["attempted"], ro["failures"], ro["state"]) == (1, 1, "active")
    for n in range(1, 5):
        camera.check(c, _checkin(dev="d%d" % n, pv=0x01000000))
    ro = store.get_rollout("ro1")
    assert (ro["attempted"], ro["failures"], ro["state"]) == (5, 1, "paused")


def test_an_install_that_failed_before_its_commit_counts_as_a_failure(tmp_path):
    """Such a camera reboots into the image it came from and reports no fallback: no rollout
    counted it, so one whose every camera failed that way never paused. Its hold record names
    the image; once a camera, like a fallback."""
    app, store, storage, v = _app(tmp_path)
    _seed(store, pv=0x02000000, percent=100)
    store.update_rollout("ro1", failure_threshold=0.4)
    c = TestClient(app)
    for d in ("d1", "d2", "d3"):
        camera.check(c, _checkin(dev=d, pv=0x01000000))
    hold = {"image": "ababab", "fails": 1}                    # the release's image_sha256 prefix
    camera.check(c, _checkin(dev="d1", pv=0x01000000, install_hold=hold))
    camera.check(c, _checkin(dev="d1", pv=0x01000000, install_hold={**hold, "fails": 2}))
    ro = store.get_rollout("ro1")
    assert ro["failures"] == 1 and ro["state"] == "active"    # one camera, counted once
    camera.check(c, _checkin(dev="d2", pv=0x01000000,
                             install_hold={"image": "cdcdcd", "fails": 4}))   # another image's
    assert store.get_rollout("ro1")["failures"] == 1
    camera.check(c, _checkin(dev="d2", pv=0x01000000, install_hold=hold))
    ro = store.get_rollout("ro1")
    assert ro["failures"] == 2 and ro["state"] == "paused"    # 2/3 past 0.4
    assert store.installs_by_day(days=1)["failed"] == 2


@pytest.mark.parametrize("hold", [None, "ababab", {"image": "ABABAB", "fails": 1},
                                  {"image": "abab", "fails": 1}, {"image": "ababab", "fails": 0},
                                  {"image": "ababab", "fails": True},
                                  {"image": "ababab", "fails": 256}, {"image": 7, "fails": 1}],
                         ids=["none", "text", "upper", "short", "zero", "bool", "big", "int"])
def test_a_hold_report_that_is_not_one_reads_as_none(hold):
    from openmv_ota.server.app import _hold_fields
    assert _hold_fields(hold) is None


def test_autopause_on_fallback_threshold(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, pv=0x02000000, percent=100)
    store.update_rollout("ro1", failure_threshold=0.4)
    c = TestClient(app)
    for d in ("d1", "d2", "d3"):                              # offered to 3 -> attempted 3
        camera.check(c, _checkin(dev=d, pv=0x01000000))
    assert store.get_rollout("ro1")["attempted"] == 3
    for d in ("d1", "d2"):                                    # 2 fall back -> 2/3 > 0.4 -> paused
        camera.check(c, _checkin(dev=d, pv=0x01000000, fallback_reason="crc"))
    ro = store.get_rollout("ro1")
    assert ro["failures"] == 2 and ro["state"] == "paused" and ro["pause_reason"] == "failure_limit"
    assert store.installs_by_day(days=1)["failed"] == 2       # and in the install history
    assert any(e["action"] == "rollout.autopause" for e in store.read_audit())


# --- the capability gateway -----------------------------------------------------------------

def test_gateway_streams_local_artifacts(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage, manifest=b"MANIFEST", image=b"IMAGE")
    c = TestClient(app)
    tok = capability.mint(SECRET, "rel1")
    m = c.get("/d/%s/manifest.bin" % tok)
    assert m.status_code == 200 and m.content == b"MANIFEST"
    assert m.headers["content-type"] == "application/octet-stream"
    i = c.get("/d/%s/OPENMV_N6-ota.img.gz" % tok)
    assert i.status_code == 200 and i.content == b"IMAGE"
    assert i.headers["content-type"] == "application/gzip"


def test_gateway_serves_byte_ranges(tmp_path):
    # A device on a poor link cannot finish a long download in one connection (the WINC1500 aborts
    # every transfer at ~50 s), so the installer RESUMES at the compressed offset it reached rather
    # than restarting. That needs ranges. Prod already has them -- it 302s to object storage -- so
    # this is the self-hosted path, which is also what the HIL bench runs: without it, resume could
    # not be tested on the one rig that reproduces the failure.
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage, manifest=b"MANIFEST", image=b"0123456789")
    c = TestClient(app)
    url = "/d/%s/OPENMV_N6-ota.img.gz" % capability.mint(SECRET, "rel1")

    full = c.get(url)
    assert full.status_code == 200 and full.content == b"0123456789"
    assert full.headers["accept-ranges"] == "bytes"      # advertised even without a Range

    r = c.get(url, headers={"Range": "bytes=4-"})        # the resume case: an open-ended suffix
    assert r.status_code == 206 and r.content == b"456789"
    assert r.headers["content-range"] == "bytes 4-9/10"

    r = c.get(url, headers={"Range": "bytes=2-5"})       # a closed range
    assert r.status_code == 206 and r.content == b"2345"
    assert r.headers["content-range"] == "bytes 2-5/10"

    # Past the end -> 416 with the true length, so a device that over-resumes learns the real size
    # instead of silently receiving nothing and writing a truncated image.
    r = c.get(url, headers={"Range": "bytes=99-"})
    assert r.status_code == 416 and r.headers["content-range"] == "bytes */10"

    # A range we do not implement (multi-range) must fall back to the WHOLE body, never a partial
    # one: answering a multi-range request with one arbitrary slice would corrupt the download.
    r = c.get(url, headers={"Range": "bytes=0-1,5-6"})
    assert r.status_code == 200 and r.content == b"0123456789"


class _Tracked:
    """A file whose close is seen, standing in for an artifact the route opened."""

    def __init__(self, data):
        import io
        self._f = io.BytesIO(data)
        self.closed = False

    def seek(self, *a):
        return self._f.seek(*a)

    def read(self, n):
        return self._f.read(n)

    def close(self):
        self.closed = True


def test_gateway_streams_with_a_length_and_closes_the_file(tmp_path, monkeypatch):
    # The artifact streams from its file (never read whole), with its length up front: the
    # device's reader takes a Content-Length body, not chunked encoding.
    from openmv_ota.server import app as app_mod
    monkeypatch.setattr(app_mod, "_SEND_CHUNK", 3)                  # several chunks per body
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage, manifest=b"MANIFEST", image=b"0123456789")
    opened = []
    real = storage.open
    monkeypatch.setattr(storage, "open", lambda key: opened.append(_Tracked(real(key).read()))
                        or opened[-1])
    c = TestClient(app)
    url = "/d/%s/OPENMV_N6-ota.img.gz" % capability.mint(SECRET, "rel1")
    r = c.get(url)
    assert r.content == b"0123456789" and r.headers["content-length"] == "10"
    assert "transfer-encoding" not in r.headers
    r = c.get(url, headers={"Range": "bytes=3-7"})
    assert r.content == b"34567" and r.headers["content-length"] == "5"
    assert c.get(url, headers={"Range": "bytes=10-"}).status_code == 416
    assert [f.closed for f in opened] == [True, True, True]          # the 416's too


def test_gateway_send_stops_at_a_file_shorter_than_it_was():
    from openmv_ota.server import app as app_mod
    f = _Tracked(b"0123")
    assert b"".join(app_mod._sent(f, 1, 10)) == b"123"              # stops; does not spin
    assert f.closed


def test_gateway_bad_token_404(tmp_path):
    app, *_ = _app(tmp_path)
    assert TestClient(app).get("/d/not-a-token/manifest.bin").status_code == 404


def test_gateway_unknown_filename_404(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage)
    tok = capability.mint(SECRET, "rel1")
    assert TestClient(app).get("/d/%s/other.bin" % tok).status_code == 404


def test_gateway_missing_release_404(tmp_path):
    app, *_ = _app(tmp_path)
    tok = capability.mint(SECRET, "gone")
    assert TestClient(app).get("/d/%s/manifest.bin" % tok).status_code == 404


def test_gateway_missing_blob_404(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store)                                              # release row but no blobs stored
    tok = capability.mint(SECRET, "rel1")
    assert TestClient(app).get("/d/%s/manifest.bin" % tok).status_code == 404


class _RedirStorage(LocalArtifactStorage):
    def url_for(self, key, *, expires=300):
        return "https://s3/%s" % key


def test_gateway_redirects_to_presigned(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed(store, storage=storage)
    app.state.storage = _RedirStorage(str(tmp_path / "blobs"))
    tok = capability.mint(SECRET, "rel1")
    r = TestClient(app).get("/d/%s/manifest.bin" % tok, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://s3/manifest/rel1"


# --- create_app factory ---------------------------------------------------------------------

def test_create_app_requires_secret(tmp_path):
    store = SqliteMetadataStore(":memory:")
    store.migrate()                                          # no capability_secret seeded
    with pytest.raises(ServerError, match="no server secret"):
        create_app(ServerSettings(swd_ids_verify_url="u", swd_ids_verify_token="t"),
                   metastore=store, storage=LocalArtifactStorage(str(tmp_path)), verifier=_Verifier())


def test_create_app_default_admin_auth_is_token_auth(tmp_path):
    from openmv_ota.server.auth import TokenAuth
    app, *_ = _app(tmp_path)
    assert isinstance(app.state.admin_auth, TokenAuth)


def test_create_app_injected_admin_auth(tmp_path):
    sentinel = object()
    store = SqliteMetadataStore(":memory:")
    store.migrate()
    store.set_meta("capability_secret", "x")
    app = create_app(ServerSettings(swd_ids_verify_url="u", swd_ids_verify_token="t"),
                     metastore=store, storage=LocalArtifactStorage(str(tmp_path)),
                     verifier=_Verifier(), admin_auth=sentinel)
    assert app.state.admin_auth is sentinel


def test_create_app_builds_defaults(tmp_path):
    s = SqliteMetadataStore(str(tmp_path / "ota.db"))
    s.migrate()
    s.set_meta("capability_secret", "x")
    s.close()
    settings = ServerSettings(database_url="sqlite:///" + str(tmp_path / "ota.db"),
                              storage_location=str(tmp_path / "blobs"),
                              swd_ids_verify_url="u", swd_ids_verify_token="t")
    app = create_app(settings)                               # builds storage/metastore/verifier
    assert TestClient(app).get("/healthz").json()["ok"] is True


# --- CORS -------------------------------------------------------------------------------------
# A browser UI on another origin cannot read this API without it, and a wrong default here is a
# security bug in both directions: too open and any page can read admin responses, too closed and
# the UI silently fails. So both states are pinned.

def test_cors_is_off_by_default(tmp_path):
    """No allowlist configured -> no CORS headers at all, so a cross-origin page cannot read us."""
    app, _, _, _ = _app(tmp_path)
    r = TestClient(app).get("/healthz", headers={"Origin": "https://evil.test"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}


def test_cors_allows_only_the_configured_origins(tmp_path):
    """A named origin is echoed back; anything else gets nothing -- no wildcard fallback."""
    app, _, _, _ = _app(tmp_path, cors="https://cloud.openmv.io, https://staging.openmv.io")
    c = TestClient(app)
    r = c.get("/healthz", headers={"Origin": "https://cloud.openmv.io"})
    assert r.headers["access-control-allow-origin"] == "https://cloud.openmv.io"
    r = c.get("/healthz", headers={"Origin": "https://evil.test"})
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}


def test_cors_refuses_a_wildcard_origin(tmp_path):
    """`*` must not boot. Starlette reads a "*" in allow_origins as allow-all, so a setting
    documented as "name your origins" would otherwise hand a wildcard to anyone who typed the
    obvious thing -- and that is a silent hole, not a visible one."""
    with pytest.raises(ServerError) as e:
        _app(tmp_path, cors="https://cloud.openmv.io, *")
    assert "does not accept '*'" in str(e.value)


def test_cors_preflight_permits_the_admin_verbs_and_bearer_header(tmp_path):
    """The UI sends `Authorization: Bearer ...` on PATCH/DELETE, so the preflight must allow both,
    and must NOT allow credentials -- this API is token-authenticated, never cookie-authenticated."""
    app, _, _, _ = _app(tmp_path, cors="https://cloud.openmv.io")
    r = TestClient(app).options("/api/v1/admin/rollouts", headers={
        "Origin": "https://cloud.openmv.io",
        "Access-Control-Request-Method": "PATCH",
        "Access-Control-Request-Headers": "authorization",
    })
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "https://cloud.openmv.io"
    assert "PATCH" in r.headers["access-control-allow-methods"]
    assert "authorization" in r.headers["access-control-allow-headers"].lower()
    assert "access-control-allow-credentials" not in {k.lower() for k in r.headers}


# --- the API describes its responses, without filtering them -----------------------------------

def test_every_operation_documents_its_200(tmp_path):
    """`/openapi.json` used to describe zero of the 33 operations' responses, so `/docs` showed
    blank responses and a generated client got `Any` back from every call."""
    app, _, _, _ = _app(tmp_path)
    sch = TestClient(app).get("/openapi.json").json()
    missing = [f"{v.upper()} {p}" for p, ops in sch["paths"].items() for v, op in ops.items()
               if not op.get("responses", {}).get("200", {}).get("content")]
    assert missing == [], "undocumented 200s: %s" % missing


def test_response_schemas_document_but_do_not_filter(tmp_path):
    """THE property that makes this safe, and the reason `response_model` was not used.

    Rows come from `SELECT *`, so a schema that lags a migration by one column would, under
    `response_model`, make that column silently disappear from the API — the same silent-loss
    class as an unbounded list quietly truncating. Attached via `responses={200: ...}` the models
    are documentation only, so a field they omit is still delivered.

    Demonstrated on real undeclared columns rather than a synthetic one, so this keeps testing
    something true as the schema grows.
    """
    from openmv_ota.server.auth import hash_token
    from openmv_ota.server.schemas import Device
    app, store, _, _ = _app(tmp_path)
    store.add_token(hash_token("admintok"), "ci", ["observe"])
    store.upsert_device(device_id="d1", product_id=BID, board="OPENMV_N6",
                        current_version="1.0.0")
    row = TestClient(app).get("/api/v1/admin/devices",
                              headers={"Authorization": "Bearer admintok"}).json()["devices"][0]
    undeclared = set(row) - set(Device.model_fields)
    assert undeclared, "pick a column the model does not declare, or this proves nothing"
    for f in undeclared:
        assert f in row, "%s is delivered by the store but was dropped in transit" % f


# --- the platform lifecycle primitives (one account, a product per end customer) ----------------------------
# One partner account, a custom PRODUCT per end customer, stock hardware manufactured before any
# customer exists. Claim, transfer and factory-reset are all the SAME primitive: a device pin to a
# release of another product in the same account. These tests make that behavior contract rather
# than an accident of which checks _decide happens to apply.

STOCK, CUST_A, CUST_B = 900, 901, 902          # product ids: the stock SKU + two end customers


def _rel(store, rid, product_id, pv):
    store.add_release(release_id=rid, product_id=product_id, product="P%d" % product_id,
                      version="0.0.0", payload_version=pv, min_platform_version=0,
                      image_sha256="ab" * 32, image_size=3,
                      representations=[{"format": "full", "url": "x.img.gz", "size": 3}],
                      manifest_key="m/" + rid, image_key="i/" + rid)


def test_device_pin_crosses_products_within_the_account(tmp_path):
    """THE claim primitive: stock hardware reports the stock product, and the claim pins it to a
    release of the customer's product. The pin checks the release's ACCOUNT and that it is an
    upgrade -- deliberately not its product -- so one manufactured SKU can become any customer's
    product after unboxing."""
    app, store, storage, v = _app(tmp_path)
    c = TestClient(app)
    # the stock device has checked in at least once (that is what creates its fleet row --
    # a pin on a never-seen device is a no-op by design)
    camera.check(c, _checkin(product_id=STOCK, pv=1))
    _rel(store, "cust_a_r1", CUST_A, pv=2)
    store.set_device_pin("dev1", "cust_a_r1")
    r = camera.check(c, _checkin(product_id=STOCK, pv=1)).json()
    assert r["update"] is True and r["release_id"] == "cust_a_r1"


def test_lifecycle_claim_update_reset_reclaim(tmp_path):
    """Stock -> claim -> customer updates -> forward-reset to stock -> re-claim by ANOTHER
    customer. Every hop is an upgrade under one global build counter, which is why that counter is
    the integration's one hard requirement: the device's rollback floor is product-agnostic, so
    only globally monotonic versions keep every future assignment installable."""
    app, store, storage, v = _app(tmp_path)
    c = TestClient(app)

    # the stock device checks in from unboxing (creates its fleet row)
    camera.check(c, _checkin(product_id=STOCK, pv=1))

    # claim: stock device (counter=1) pinned to customer A's product (counter=2)
    _rel(store, "a1", CUST_A, pv=2)
    store.set_device_pin("dev1", "a1")
    assert camera.check(c, _checkin(product_id=STOCK, pv=1)).json()["release_id"] == "a1"

    # installed; A ships an update through a normal rollout in THEIR product (counter=3)
    store.set_device_pin("dev1", None)
    _rel(store, "a2", CUST_A, pv=3)
    store.add_rollout(rollout_id="roA", release_id="a2", product_id=CUST_A, cohort="__default__",
                      percent=100)
    assert camera.check(c, _checkin(product_id=CUST_A, pv=2)).json()["release_id"] == "a2"

    # forward-reset: pin back to the CURRENT stock release (counter=4) -- de-association is OTA,
    # not a factory reflash; the floor keeps rising and nothing ever needs to go backwards
    _rel(store, "stock_now", STOCK, pv=4)
    store.set_device_pin("dev1", "stock_now")
    assert camera.check(c, _checkin(product_id=CUST_A, pv=3)).json()["release_id"] == "stock_now"

    # re-claim by customer B (counter=5): same primitive again
    _rel(store, "b1", CUST_B, pv=5)
    store.set_device_pin("dev1", "b1")
    assert camera.check(c, _checkin(product_id=STOCK, pv=4)).json()["release_id"] == "b1"


def test_transfer_to_a_numerically_older_stream_is_refused(tmp_path):
    """WHY the global counter is a requirement and not advice: a pin to a release below the
    device's current version holds (the offer is upgrade-only), and the on-device floor would
    refuse it anyway. A partner who versions per-product independently will wedge every transfer
    to a customer whose stream happens to be numerically behind."""
    app, store, storage, v = _app(tmp_path)
    c = TestClient(app)
    camera.check(c, _checkin(product_id=CUST_A, pv=7))
    _rel(store, "b_old", CUST_B, pv=3)
    store.set_device_pin("dev1", "b_old")
    r = camera.check(c, _checkin(product_id=CUST_A, pv=7)).json()
    assert r == {"update": False, "poll_after_s": 3600}


def test_paced_disables_and_bounds_the_poll_backoff():
    from openmv_ota.server.app import _paced

    base = ServerSettings(poll_after_s=3600, poll_jitter=0)
    assert _paced(base) == 3600                                    # jitter 0 -> exact

    jit = ServerSettings(poll_after_s=3600, poll_jitter=0.2)
    seen = {_paced(jit) for _ in range(200)}
    assert len(seen) > 1                                           # it actually varies
    assert all(int(3600 * 0.8) <= v <= int(3600 * 1.2) + 1 for v in seen)   # within the band

    floored = ServerSettings(poll_after_s=1, poll_jitter=0.95)
    assert all(_paced(floored) >= 1 for _ in range(200))           # never below 1s


def test_check_jitters_the_poll_after_s(tmp_path):
    app, store, storage, v = _app(tmp_path)
    app.state.settings.poll_jitter = 0.25                          # turn jitter on for this app
    c = TestClient(app)
    vals = {camera.check(c, _checkin(product_id=BID, pv=4)).json()["poll_after_s"]
            for _ in range(60)}
    assert len(vals) > 1                                           # not a constant any more
    lo, hi = int(3600 * 0.75), int(3600 * 1.25) + 1
    assert all(lo <= x <= hi for x in vals)                        # every one within the band


# --- rollout ramps: lazy auto-raise / auto-pause on check-ins -------------------------------

def _seed_ramp(store, stages):
    """Seed the standard release plus a RAMP rollout (percent starts at stage 0's)."""
    from openmv_ota.server.rollout import validate_stages
    store.add_release(release_id="rel1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=3,
                      representations=[{"format": "full", "url": "OPENMV_N6-ota.img.gz", "size": 3}],
                      manifest_key="manifest/rel1", image_key="image/rel1")
    clean = validate_stages(stages)
    store.add_rollout(rollout_id="ro1", release_id="rel1", product_id=BID, cohort="__default__",
                      percent=clean[0]["percent"], stages=clean)


def test_ramp_auto_raises_when_a_stage_soaks_and_reaches_enough(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed_ramp(store, [{"percent": 5, "min_soak": 0, "min_attempted": 2}, {"percent": 50}])
    store.bump_rollout("ro1", attempted=2)                    # this stage has reached 2 devices
    camera.check(TestClient(app), _checkin(pv=0x01000000))   # any check-in re-evaluates
    ro = store.get_rollout("ro1")
    assert ro["percent"] == 50 and ro["stage_index"] == 1     # raised to stage 1
    assert ro["stage_attempted_base"] == ro["attempted"]      # the new stage's window starts here
    assert ro["stage_entered_at"]                             # and its soak clock restarts
    assert any(e["action"] == "rollout.autoraise" for e in store.read_audit())


def test_ramp_does_not_raise_before_its_gates(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed_ramp(store, [{"percent": 5, "min_soak": 99999, "min_attempted": 2}, {"percent": 50}])
    store.bump_rollout("ro1", attempted=5)                    # attempted met, but soak is not
    camera.check(TestClient(app), _checkin(pv=0x01000000))
    ro = store.get_rollout("ro1")
    assert ro["percent"] == 5 and ro["stage_index"] == 0      # still stage 0


def test_ramp_auto_pauses_when_a_stage_exceeds_its_ceiling(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed_ramp(store, [{"percent": 100, "min_soak": 99999, "min_attempted": 999,
                        "max_failure_rate": 0.1}, {"percent": 100}])
    store.bump_rollout("ro1", attempted=10, failures=2)       # 20% > 10% ceiling -> pause
    camera.check(TestClient(app), _checkin(pv=0x01000000))
    ro = store.get_rollout("ro1")
    assert ro["state"] == "paused" and ro["pause_reason"] == "failure_limit"
    assert ro["stage_index"] == 0                             # paused, not raised
    paused = [e for e in store.read_audit() if e["action"] == "rollout.autopause"]
    assert paused and paused[0]["data"]["stage"] == 0


def test_ramp_auto_raise_never_lowers_a_hand_raised_percent(tmp_path):
    app, store, storage, v = _app(tmp_path)
    _seed_ramp(store, [{"percent": 5, "min_soak": 0}, {"percent": 50}, {"percent": 100}])
    store.update_rollout("ro1", percent=70)                   # raised by hand past stage 1
    camera.check(TestClient(app), _checkin(pv=0x01000000))
    ro = store.get_rollout("ro1")
    assert ro["stage_index"] == 1 and ro["percent"] == 70


def test_a_hand_raise_landing_before_the_auto_raise_is_not_undone(tmp_path):
    """The auto-raise decided on a read of the ramp at stage 0. A hand raise to 60 landing
    before its write (stage 2, past the next stage) was rewound to stage 1 and 25%."""
    from openmv_ota.server.app import _ramp_or_autopause
    from openmv_ota.server.auth import hash_token
    app, store, storage, v = _app(tmp_path)
    store.add_token(hash_token("admintok"), "ci", ["manage"])
    _seed_ramp(store, [{"percent": 5, "min_soak": 0}, {"percent": 25}, {"percent": 50},
                       {"percent": 100}])

    class Raced:
        """The store, with a hand raise landing between the evaluator's read and its write."""
        def __getattr__(self, name):
            return getattr(store, name)

        def get_rollout(self, rid):
            seen = store.get_rollout(rid)
            assert TestClient(app).patch("/api/v1/admin/rollouts/ro1", json={"percent": 60},
                                         headers={"Authorization": "Bearer admintok"}
                                         ).status_code == 200
            return seen
    _ramp_or_autopause(Raced(), "ro1", {"account_id": "", "product_id": BID})
    ro = store.get_rollout("ro1")
    assert (ro["percent"], ro["stage_index"]) == (60, 2)
    assert not [e for e in store.read_audit() if e["action"] == "rollout.autoraise"]


def test_soak_elapsed_s_handles_missing_and_malformed():
    from datetime import datetime, timedelta, timezone

    from openmv_ota.server.app import _soak_elapsed_s
    assert _soak_elapsed_s(None) == 0.0
    assert _soak_elapsed_s("not-a-timestamp") == 0.0          # a torn stored value, not a crash
    past = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
    assert _soak_elapsed_s(past) >= 100


def test_ramp_or_autopause_ignores_an_inactive_or_missing_rollout(tmp_path):
    """The lazy evaluator is a no-op when the rollout it is handed is not active (paused/stopped
    between the decision and here) or gone -- it never resurrects or mutates one."""
    from openmv_ota.server.app import _ramp_or_autopause
    app, store, storage, v = _app(tmp_path)
    _seed_ramp(store, [{"percent": 5, "min_soak": 0, "min_attempted": 1}, {"percent": 50}])
    store.bump_rollout("ro1", attempted=5)
    store.update_rollout("ro1", state="paused")               # not active any more
    _ramp_or_autopause(store, "ro1", {"account_id": "", "product_id": BID})
    assert store.get_rollout("ro1")["stage_index"] == 0       # left untouched (no raise)
    _ramp_or_autopause(store, "ghost", {"account_id": "", "product_id": BID})   # missing -> no crash


def test_the_client_is_the_address_the_outermost_proxy_wrote(tmp_path):
    """Behind proxies that append to X-Forwarded-For, the leftmost entry is the client's own
    choice: a new address a request, and no rate limit. The entry `hops` from the right is
    what the outermost proxy saw."""
    import asyncio

    from openmv_ota.server.app import _ClientAddress
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope.get("client"))

    def client(headers, kind="http", hops=2, peer=None):
        scope = {"type": kind, "headers": headers}
        if peer is not None:
            scope["client"] = (peer, 1234)
        asyncio.run(_ClientAddress(inner, hops)(scope, None, None))
        return seen[-1]

    xff = b"x-forwarded-for"
    assert client([(xff, b"6.6.6.6, 1.1.1.1, 10.0.0.1")]) == ("1.1.1.1", 0)
    assert client([(xff, b"7.7.7.7,8.8.8.8"), (xff, b"1.1.1.1"), (xff, b" 10.0.0.1 ")]) \
        == ("1.1.1.1", 0)                                     # two headers are one list
    assert client([(xff, b"1.1.1.1")]) == ("-", 0)            # did not come through them all
    assert client([]) == ("-", 0)
    assert client([(xff, b"1.1.1.1, 10.0.0.1")], kind="websocket") == ("1.1.1.1", 0)
    assert client([(xff, b"x")], kind="lifespan") is None     # not a request: left alone
    # an address, in its one spelling, or "-": the host is the limiters' key and goes into
    # audit rows, and a port or a spelling of its own was a fresh key on every request
    for raw, want in ((b"1.2.3.4:5678", "1.2.3.4"), (b"[2001:DB8::1]:443", "2001:db8::1"),
                      (b"2001:db8:0::1", "2001:db8::1"), (b"a" * 200, "-"),
                      (b"acct:acctB", "-"), (b"for=1.2.3.4", "-"), (b"[2001:db8::1", "-")):
        assert client([(xff, raw)], hops=1) == (want, 0), raw
    # ...with no proxy hops set, the address the connection came from (or uvicorn's
    # reading of X-Forwarded-For), the same way
    assert client([], hops=0, peer="10.0.0.9") == ("10.0.0.9", 0)
    assert client([], hops=0, peer="acct:acctB") == ("-", 0)
    assert client([], hops=0, peer="testclient") == ("-", 0)
    assert client([], hops=0) == ("-", 0)

    # ...and it is what the rate limit keys on
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", SECRET)
    app = create_app(ServerSettings(base_url="https://ota.test", checkin_rate_per_min=2,
                                    trusted_proxy_hops=2, poll_jitter=0,
                                    swd_ids_verify_url="u", swd_ids_verify_token="t"),
                     storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     metastore=store, verifier=_Verifier(True))
    c = TestClient(app)
    codes = [c.post("/api/v1/check", json=_checkin(dev="d%d" % n),
                    headers={"X-Forwarded-For": "6.6.6.%d, 1.1.1.1, 10.0.0.1" % n}).status_code
             for n in range(4)]
    assert codes[:2] == [codes[0]] * 2 and codes[0] != 429 and codes[2:] == [429, 429]


def test_the_client_can_be_the_address_a_header_only_the_edge_sets_names(tmp_path):
    """Cloudflare refuses a request that brings its own CF-Connecting-IP (error 1000), so behind
    it that header is the edge's word: X-Forwarded-For, whatever its entries, is not read."""
    import asyncio

    from openmv_ota.server.app import _ClientAddress
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope.get("client"))

    def client(headers):
        scope = {"type": "http", "headers": headers, "client": ("10.0.0.9", 1)}
        asyncio.run(_ClientAddress(inner, hops=2, header="CF-Connecting-IP")(scope, None, None))
        return seen[-1]

    cf, xff = b"cf-connecting-ip", b"x-forwarded-for"
    assert client([(xff, b"6.6.6.6, 1.1.1.1, 10.0.0.1"), (cf, b" 2.2.2.2 ")]) == ("2.2.2.2", 0)
    assert client([(xff, b"6.6.6.6, 1.1.1.1, 10.0.0.1")]) == ("-", 0)   # not through the edge
    assert client([(cf, b"[2001:DB8::1]:443")]) == ("2001:db8::1", 0)
    # ...the rate limit keys on it
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", SECRET)
    app = create_app(ServerSettings(base_url="https://ota.test", checkin_rate_per_min=2,
                                    client_ip_header="cf-connecting-ip", poll_jitter=0,
                                    swd_ids_verify_url="u", swd_ids_verify_token="t"),
                     storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     metastore=store, verifier=_Verifier(True))
    c = TestClient(app)
    codes = [c.post("/api/v1/check", json=_checkin(dev="d%d" % n),
                    headers={"CF-Connecting-IP": "2.2.2.2",
                             "X-Forwarded-For": "6.6.6.%d" % n}).status_code
             for n in range(4)]
    assert codes[0] != 429 and codes[2:] == [429, 429]
    with pytest.raises(ValueError):
        ServerSettings(client_ip_header="cf-connecting-ip\r\nx: y")


def test_one_client_is_one_address_however_it_writes_it(tmp_path):
    """An IPv6 zone is any text the sender likes, and an IPv4 client can write its address
    as IPv6. Both were kept, so one client had as many rate-limit keys as spellings (one of
    them 300 characters long)."""
    from openmv_ota.server.app import _client_host
    for raw in ("1.2.3.4", "::ffff:1.2.3.4", "[::FFFF:102:304]:443"):
        assert _client_host(raw) == "1.2.3.4", raw
    for raw in ("fe80::1", "fe80::1%eth0", "fe80::1%" + "x" * 300, "[fe80::1%2]:443"):
        assert _client_host(raw) == "fe80::1", raw
    widest = ":".join(["ffff"] * 8)
    assert _client_host(widest) == widest                     # the longest there is, whole
    for raw in ("1.2.3.4%eth0", "fe80::1%", "%eth0"):
        assert _client_host(raw) == "-", raw
    # ...and the rate limit sees one client
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", SECRET)
    app = create_app(ServerSettings(base_url="https://ota.test", checkin_rate_per_min=2,
                                    trusted_proxy_hops=1, poll_jitter=0,
                                    swd_ids_verify_url="u", swd_ids_verify_token="t"),
                     storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     metastore=store, verifier=_Verifier(True))
    c = TestClient(app)
    codes = [c.post("/api/v1/check", json=_checkin(dev="d%d" % n),
                    headers={"X-Forwarded-For": raw}).status_code
             for n, raw in enumerate(("1.2.3.4", "::ffff:1.2.3.4", "[::ffff:1.2.3.4]:9",
                                      "fe80::1%a", "fe80::1%b", "fe80::1%c"))]
    assert codes[0] != 429 and codes == [codes[0], codes[0], 429] * 2

