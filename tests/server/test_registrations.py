"""Desk keys and camera registrations on the server: what makes a camera's keys the account's.

A token alone registers nothing: a record must carry a desk key's signature, from a key the
account recorded, unrevoked and unexpired, issued just now. And one account can't take another's
camera by registering it.

Nor does a token alone record a desk key: the account is pinned to its project's roots, and a
desk key is taken only with a certificate chaining to them (tests/server/trust.py builds that).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from openmv_ota.ota import registration as reg
from openmv_ota.ota.algorithms import ES256, algorithm_for
from openmv_ota.ota.keys import generate_private_key, public_point_hex
from openmv_ota.server.app import create_app
from openmv_ota.server.auth import hash_token
from openmv_ota.server.metastore import SqliteMetadataStore
from openmv_ota.server.settings import ServerSettings
from openmv_ota.server.storage import LocalArtifactStorage
from openmv_ota.server.verify import Registration
from tests.server.trust import Chain

ALG = algorithm_for(ES256)
CHAIN = Chain()
A = {"Authorization": "Bearer tokA"}
B = {"Authorization": "Bearer tokB"}
DESK = {"Authorization": "Bearer tokD"}           # acctA's factory: register, nothing else
OBSERVER = {"Authorization": "Bearer tokO"}       # acctA, observe only


class _Verifier:
    def verify(self, board, device_id):
        return Registration(True)


def _server(tmp_path):
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    for acc in ("acctA", "acctB"):
        store.add_account(acc, acc)
        store.add_token(hash_token("tok" + acc[-1]), acc, ["publish", "manage", "observe"],
                        account_id=acc)
    store.add_token(hash_token("tokD"), "factory-1", ["register"], account_id="acctA")
    store.add_token(hash_token("tokO"), "viewer", ["observe"], account_id="acctA")
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t"),
                     metastore=store, storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     verifier=_Verifier())
    c = TestClient(app)
    for headers in (A, B):                    # both accounts pinned to the same project's roots
        assert CHAIN.pin(c, headers).status_code == 200
    return c, store


def _desk():
    return CHAIN.desk()


def _expires(days=90):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _push(c, headers, pub, *, key_id=None, expires=None, revoked=False, label="bench-1"):
    return CHAIN.push(c, headers, pub, key_id=key_id, expires_at=expires, revoked=revoked,
                      label=label)


def _record(signer, *, account="acctA", device="OPENMV4:01", board="OPENMV4", identity=None,
            issued=None):
    identity = identity or public_point_hex(generate_private_key(ALG).public_key())
    record = reg.build(account=account, device_id=device, board=board, identity=identity,
                       exchange=public_point_hex(generate_private_key(ALG).public_key()),
                       desk=signer.key_id, issued=issued or datetime.now(timezone.utc))
    return {"record": record.decode(), "signature": reg.sign(record, signer)}, identity


def test_an_account_records_its_desk_keys(tmp_path, monkeypatch):
    c, store = _server(tmp_path)
    signer, pub = _desk()
    r = _push(c, A, pub)
    assert r.status_code == 200 and r.json()["pubkey"] == pub and not r.json()["revoked"]
    assert r.json()["cert"] == CHAIN.certs[pub] and r.json()["issuer_cert"] == CHAIN.issuer_cert
    listed = c.get("/api/v1/admin/desk-keys", headers=OBSERVER).json()["desk_keys"]
    assert [k["key_id"] for k in listed] == [signer.key_id]
    assert c.get("/api/v1/admin/desk-keys", headers=B).json()["desk_keys"] == []   # per account
    assert _push(c, A, pub, expires=_expires(180)).status_code == 200              # renewed
    _other, pub2 = _desk()
    # the id is the key's own: another key under this id is refused before the store sees it
    assert _push(c, A, pub2, key_id=signer.key_id).status_code == 400
    assert _push(c, A, pub, revoked=True).json()["revoked"]
    assert _push(c, A, pub, revoked=False).json()["revoked"]          # revoking is one-way
    assert _push(c, A, "04abcd", key_id=2).status_code == 400
    assert _push(c, A, pub2, expires="2027-01-01T00:00:00").status_code == 400     # no zone
    assert _push(c, A, pub2, expires="soon").status_code == 400
    assert _push(c, DESK, pub2).status_code == 403                    # a desk can't add keys
    # the store's own guard (a different public half under a recorded id) is still a 409
    real = store.put_desk_key
    monkeypatch.setattr(store, "put_desk_key",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("fixed")))
    assert _push(c, A, pub2).status_code == 409
    monkeypatch.setattr(store, "put_desk_key", real)
    actions = [e["action"] for e in c.get("/api/v1/admin/audit", headers=A).json()["events"]]
    assert "desk_key.put" in actions


def test_a_desk_signed_record_registers_and_binds_the_camera(tmp_path):
    c, store = _server(tmp_path)
    signer, pub = _desk()
    _push(c, A, pub)
    body, identity = _record(signer)
    r = c.post("/api/v1/admin/registrations", headers=DESK, json=body)
    assert r.status_code == 200, r.text
    got = r.json()
    assert (got["device_id"], got["account_id"], got["rekeyed"]) == ("OPENMV4:01", "acctA", False)
    assert store.device_account("OPENMV4:01") == {"account_id": "acctA", "source": "admin"}
    row = c.get("/api/v1/admin/devices/OPENMV4:01/registration", headers=OBSERVER).json()
    assert row["identity"] == identity and row["fingerprint"] == got["fingerprint"]
    assert row["record"] == body["record"] and row["registered_by"] == "factory-1"
    # the stored record still verifies: the exact bytes came back
    assert reg.verify(row["record"].encode(), row["signature"],
                      [reg.DeskKey(signer.key_id, pub, _expires())]).identity == identity
    assert c.get("/api/v1/admin/devices/OPENMV4:01/registration", headers=B).status_code == 404


def test_registering_again_with_new_keys_is_a_rekey(tmp_path):
    c, _store = _server(tmp_path)
    signer, pub = _desk()
    _push(c, A, pub)
    first, identity = _record(signer)
    c.post("/api/v1/admin/registrations", headers=DESK, json=first)
    same, _ = _record(signer, identity=identity)
    assert not c.post("/api/v1/admin/registrations", headers=DESK, json=same).json()["rekeyed"]
    fresh, _ = _record(signer)
    assert c.post("/api/v1/admin/registrations", headers=DESK, json=fresh).json()["rekeyed"]
    events = c.get("/api/v1/admin/audit", headers=A).json()["events"]
    rekey = [e for e in events if e["action"] == "device.rekeyed"]
    assert len(rekey) == 1 and "previous_fingerprint" in rekey[0]["data"]


def test_a_token_alone_registers_nothing(tmp_path):
    c, store = _server(tmp_path)
    signer, pub = _desk()
    body, _ = _record(signer)
    post = lambda b, h=DESK: c.post("/api/v1/admin/registrations", headers=h, json=b)  # noqa: E731
    assert post(body).status_code == 400                       # the account has no such desk key
    _push(c, A, pub)
    forged = dict(body, signature="00" * 64)
    assert post(forged).status_code == 400
    stale, _ = _record(signer, issued=datetime.now(timezone.utc) - timedelta(hours=3))
    assert "issued just now" in post(stale).json()["detail"]
    theirs, _ = _record(signer, account="acctB")
    assert "another account" in post(theirs).json()["detail"]
    mislabelled, _ = _record(signer, device="OPENMV_N6:01")
    assert "isn't the board's" in post(mislabelled).json()["detail"]
    assert post(body, OBSERVER).status_code == 403             # observe can't register
    _push(c, A, pub, revoked=True)
    assert "revoked" in post(body).json()["detail"]
    assert store.get_registration("OPENMV4:01") is None
    refused = [e for e in c.get("/api/v1/admin/audit", headers=A).json()["events"]
               if e["action"] == "device.register_refused"]
    assert len(refused) == 6                                  # the 403 never reached the handler


def test_an_expired_desk_key_cant_register(tmp_path):
    c, _store = _server(tmp_path)
    signer, pub = _desk()
    _push(c, A, pub, expires=(datetime.now(timezone.utc) - timedelta(minutes=1))
          .strftime("%Y-%m-%dT%H:%M:%SZ"))
    body, _ = _record(signer, issued=datetime.now(timezone.utc) - timedelta(minutes=10))
    assert "has expired" in c.post("/api/v1/admin/registrations", headers=DESK,
                                   json=body).json()["detail"]


def test_one_account_cant_take_another_s_camera(tmp_path):
    c, store = _server(tmp_path)
    sig_a, pub_a = _desk()
    sig_b, pub_b = _desk()
    _push(c, A, pub_a)
    _push(c, B, pub_b)
    body_a, _ = _record(sig_a)
    assert c.post("/api/v1/admin/registrations", headers=A, json=body_a).status_code == 200
    body_b, _ = _record(sig_b, account="acctB")
    assert c.post("/api/v1/admin/registrations", headers=B, json=body_b).status_code == 404
    assert store.get_registration("OPENMV4:01")["account_id"] == "acctA"


def test_one_camera_is_one_registration_whichever_sibling_name_it_takes(tmp_path):
    """The registrar files the H7, the H7 Plus and the Pure Thermal as one row: OPENMV4P:01 is
    OPENMV4:01 and OPENMVPT:01 there, so a registration under a sibling name is the 404 another
    account's camera always was, and takes no seat."""
    c, store = _server(tmp_path)
    sig_a, pub_a = _desk()
    sig_b, pub_b = _desk()
    _push(c, A, pub_a)
    _push(c, B, pub_b)
    body_a, _ = _record(sig_a, device="OPENMV4P:01", board="OPENMV4P")
    assert c.post("/api/v1/admin/registrations", headers=A, json=body_a).status_code == 200
    store.set_device_limit("acctB", 1)
    for board in ("OPENMV4", "OPENMVPT"):
        body_b, _ = _record(sig_b, account="acctB", device=board + ":01", board=board)
        assert c.post("/api/v1/admin/registrations", headers=B, json=body_b).status_code == 404
        assert store.get_registration(board + ":01") is None
    # another die-id space is another camera, and acctB's seat is still free for it
    body_b, _ = _record(sig_b, account="acctB", device="OPENMV2:01", board="OPENMV2")
    assert c.post("/api/v1/admin/registrations", headers=B, json=body_b).status_code == 200
    assert store.get_registration("OPENMV4P:01")["unit"] == "OPENMV4:01"


def test_a_revoked_issuer_s_desks_register_nothing_and_none_is_taken(tmp_path):
    """An issuer key may leak, and it is what certifies desks: revoking it stops every desk it
    certified registering, and the server taking any it certifies, in that account only. What
    its desks registered stays registered; the issuer that replaced it goes on as before."""
    from openmv_ota.ota import certificate as cert_mod
    c, store = _server(tmp_path)
    chain = Chain()                                   # the accounts' roots, an issuer of its own
    chain.root_privs, chain.roots = CHAIN.root_privs, CHAIN.roots
    chain.new_issuer()
    old_signer, old_pub = chain.desk()
    assert chain.push(c, A, old_pub).status_code == 200
    body, _ = _record(old_signer, device="OPENMV4:09")
    assert c.post("/api/v1/admin/registrations", headers=DESK, json=body).status_code == 200
    leaked_priv = chain.issuer_priv
    leaked = chain.new_issuer()
    new_signer, new_pub = chain.desk()
    assert chain.push(c, A, new_pub).status_code == 200
    old_issuer = cert_mod.parse(bytes.fromhex(leaked))
    _legacy, legacy_pub = _desk()            # recorded before desk keys carried their chain
    store.put_desk_key("acctA", 77, label="old", pubkey=legacy_pub, expires=_expires(),
                       revoked=False)
    r = c.post("/api/v1/admin/issuers/revoke", headers=A, json={"issuer_cert": leaked})
    assert r.status_code == 200, r.text
    assert r.json() == {"key_id": old_issuer.key_id, "pubkey": old_issuer.pubkey.hex(),
                        "desk_keys": [old_signer.key_id]}
    listed = {k["key_id"]: (k["revoked"], k["issuer_revoked"])
              for k in c.get("/api/v1/admin/desk-keys", headers=A).json()["desk_keys"]}
    assert listed == {old_signer.key_id: (False, True), new_signer.key_id: (False, False),
                      77: (False, False)}
    body, _ = _record(old_signer, device="OPENMV4:10")
    r = c.post("/api/v1/admin/registrations", headers=DESK, json=body)
    assert r.status_code == 400 and "revoked" in r.json()["detail"]
    body, _ = _record(new_signer, device="OPENMV4:10")
    assert c.post("/api/v1/admin/registrations", headers=DESK, json=body).status_code == 200
    assert store.get_registration("OPENMV4:09")["account_id"] == "acctA"     # stays registered
    # a desk the leaked issuer certifies is refused, unless it comes revoked
    current = (chain.issuer_priv, chain.issuer_cert)
    chain.issuer_priv, chain.issuer_cert = leaked_priv, leaked
    _later, later_pub = chain.desk()
    chain.issuer_priv, chain.issuer_cert = current
    r = chain.push(c, A, later_pub)
    assert r.status_code == 400 and "has been revoked" in r.json()["detail"]
    assert chain.push(c, A, old_pub, revoked=True).status_code == 200
    # another account pinned to the same roots still trusts it
    assert chain.push(c, B, later_pub).status_code == 200
    # once is enough, and the audit trail says it once
    assert c.post("/api/v1/admin/issuers/revoke", headers=A,
                  json={"issuer_cert": leaked}).status_code == 200
    events = [e for e in c.get("/api/v1/admin/audit", headers=A).json()["events"]
              if e["action"] == "issuer.revoked"]
    assert [(e["entity_id"], e["data"]) for e in events] == [
        (str(old_issuer.key_id), {"desk_keys": [old_signer.key_id]})]
    # only the account's own issuers, and only a manage token
    for bad in ("zz", chain.certs[new_pub], Chain().issuer_cert):
        r = c.post("/api/v1/admin/issuers/revoke", headers=A, json={"issuer_cert": bad})
        assert r.status_code == 400 and "not an issuer" in r.json()["detail"]
    assert c.post("/api/v1/admin/issuers/revoke", headers=DESK,
                  json={"issuer_cert": leaked}).status_code == 403


def test_a_bind_nobody_registered_gives_way_to_a_registration(tmp_path):
    """acctA's word alone (an admin bind of a camera it never registered) doesn't keep the camera
    from the account that registers it at a desk; acctA's audit trail says it went, naming no
    one, and acctA can't bind it back."""
    c, store = _server(tmp_path)
    sig_b, pub_b = _desk()
    _push(c, B, pub_b)
    assert c.post("/api/v1/admin/devices/OPENMV4:02/account", headers=A).status_code == 200
    body_b, _ = _record(sig_b, account="acctB", device="OPENMV4:02")
    r = c.post("/api/v1/admin/registrations", headers=B, json=body_b)
    assert r.status_code == 200 and r.json()["account_id"] == "acctB"
    assert store.device_account("OPENMV4:02") == {"account_id": "acctB", "source": "admin"}
    gone = [e for e in c.get("/api/v1/admin/audit", headers=A).json()["events"]
            if e["action"] == "device.released"]
    assert [(e["entity_id"], e["actor"], e["data"]) for e in gone] == [
        ("OPENMV4:02", "registration", {"reason": "registered_elsewhere"})]
    assert not [e for e in c.get("/api/v1/admin/audit", headers=B).json()["events"]
                if e["action"] == "device.released"]
    assert c.post("/api/v1/admin/devices/OPENMV4:02/account", headers=A).status_code == 404
    # a bind of acctB's own, or a learned one, is nobody else's: nothing is said about it
    store.bind_device_account("OPENMV4:03", "acctB", source="admin")
    store.bind_device_account("OPENMV4:04", "acctA", source="learned")
    for dev in ("OPENMV4:03", "OPENMV4:04"):
        body, _ = _record(sig_b, account="acctB", device=dev)
        assert c.post("/api/v1/admin/registrations", headers=B, json=body).status_code == 200
    assert len([e for e in c.get("/api/v1/admin/audit", headers=A).json()["events"]
                if e["action"] == "device.released"]) == 1



def test_a_camera_registered_by_another_account_between_the_check_and_the_write_stays_theirs(
        tmp_path, monkeypatch):
    """The endpoint reads who holds the camera, then writes: acctB's request that read it free
    while acctA's registration landed is refused by the write, not let overwrite it."""
    c, store = _server(tmp_path)
    sig_a, pub_a = _desk()
    sig_b, pub_b = _desk()
    _push(c, A, pub_a)
    _push(c, B, pub_b)
    body_a, identity = _record(sig_a)
    assert c.post("/api/v1/admin/registrations", headers=A, json=body_a).status_code == 200
    monkeypatch.setattr(store, "get_registration", lambda device_id: None)   # B's stale read
    monkeypatch.setattr(store, "device_account", lambda device_id: None)
    body_b, _ = _record(sig_b, account="acctB")
    assert c.post("/api/v1/admin/registrations", headers=B, json=body_b).status_code == 404
    monkeypatch.undo()
    row = store.get_registration("OPENMV4:01")
    assert (row["account_id"], row["identity"]) == ("acctA", identity)
    assert store.device_account("OPENMV4:01") == {"account_id": "acctA", "source": "admin"}


def test_new_cameras_take_the_account_s_seats_one_at_a_time(tmp_path):
    """The limit is counted inside the write: a new camera past it is a 403 and a refusal on
    the audit trail, a camera the account holds registers again, and the store refuses a new
    one past the limit itself, whatever its caller read before."""
    c, store = _server(tmp_path)
    signer, pub = _desk()
    _push(c, A, pub)
    store.set_device_limit("acctA", 1)
    one, _ = _record(signer)
    assert c.post("/api/v1/admin/registrations", headers=DESK, json=one).status_code == 200
    two, _ = _record(signer, device="OPENMV4:02")
    r = c.post("/api/v1/admin/registrations", headers=DESK, json=two)
    assert r.status_code == 403 and "device limit" in r.json()["detail"]
    assert store.get_registration("OPENMV4:02") is None
    again, _ = _record(signer)                                       # reflashed, new keys
    assert c.post("/api/v1/admin/registrations", headers=DESK, json=again).status_code == 200
    events = c.get("/api/v1/admin/audit", headers=A).json()["events"]
    assert [e["data"] for e in events if e["action"] == "device.refused"] == [
        {"reason": "device_limit", "at": "registration"}]
    kw = dict(record=b"r", signature="s", identity="04", exchange="04", desk_key_id=1,
              issued="2026-01-01T00:00:00Z", registered_by="d")
    assert store.put_registration("OPENMV4:03", "acctA", new=True, **kw) == "full"
    assert store.put_registration("OPENMV4:01", "acctB", **kw) == "taken"
    store.set_device_limit("acctA", None)
    assert store.put_registration("OPENMV4:03", "acctA", new=True, **kw) is None

def test_registrations_survive_forget_and_go_with_the_account(tmp_path):
    c, store = _server(tmp_path)
    signer, pub = _desk()
    _push(c, A, pub)
    body, _ = _record(signer)
    c.post("/api/v1/admin/registrations", headers=A, json=body)
    store.upsert_device(device_id="OPENMV4:01", product_id=7, account_id="acctA")
    assert c.delete("/api/v1/admin/devices/OPENMV4:01", headers=A).status_code == 200
    assert store.get_registration("OPENMV4:01") is not None    # the camera is still ours
    assert store.registrations_for(["OPENMV4:01", "nope"]).keys() == {"OPENMV4:01"}
    assert store.registrations_for([]) == {}
    store.set_account_active("acctA", False)
    store.delete_account("acctA")
    assert store.get_registration("OPENMV4:01") is None and store.desk_keys("acctA") == []
