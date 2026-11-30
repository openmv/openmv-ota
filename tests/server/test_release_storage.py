"""An account's storage: bounded at publish, freed by deleting releases."""

from __future__ import annotations

from fastapi.testclient import TestClient

from openmv_ota.server.app import create_app
from openmv_ota.server.auth import hash_token
from openmv_ota.server.metastore import SqliteMetadataStore
from openmv_ota.server.settings import ServerSettings
from openmv_ota.server.storage import LocalArtifactStorage
from tests.server.test_publish import BID, _Verifier, _body, _files, _gz, _manifest

ACCT = "acct1"
AUTH = {"Authorization": "Bearer tok"}
OPS = {"Authorization": "Bearer ops"}


def _app(tmp_path):
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    store.add_account(ACCT, "Acme")
    store.add_token(hash_token("tok"), "ci", ["publish", "observe"], account_id=ACCT)
    store.add_token(hash_token("ops"), "ops", ["accounts.all", "accounts", "publish"])
    storage = LocalArtifactStorage(str(tmp_path / "blobs"))
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t"),
                     metastore=store, storage=storage, verifier=_Verifier())
    return TestClient(app), store, storage


def _publish(c, img, pv=0x02000000):
    body = {**_body(img, pv=pv), "account_id": ACCT}
    return c.post("/api/v1/admin/releases", headers=AUTH, files=_files(_manifest(body), _gz(img)))


def test_a_release_records_what_it_keeps_and_a_publish_past_the_limit_is_refused(tmp_path):
    c, store, storage = _app(tmp_path)
    assert c.get("/api/v1/admin/storage", headers=AUTH).json() == {"used_bytes": 0,
                                                                   "limit_bytes": None}
    r = _publish(c, b"\xA5" * 64)
    assert r.status_code == 200, r.text
    used = c.get("/api/v1/admin/storage", headers=AUTH).json()["used_bytes"]
    rel = store.get_release(r.json()["release_id"])
    assert used == rel["stored_bytes"] > len(_gz(b"\xA5" * 64))   # manifest + image
    r = c.put("/api/v1/admin/accounts/%s/storage-limit" % ACCT, headers=OPS,
              json={"storage_limit": used + 10})
    assert r.json() == {"account_id": ACCT, "storage_limit": used + 10, "storage_used": used}
    before = sorted(p.name for p in (tmp_path / "blobs").rglob("*") if p.is_file())
    r = _publish(c, b"\x5A" * 64, pv=0x02010000)
    assert r.status_code == 403 and "storage limit" in r.json()["detail"]
    assert "client release delete" in r.json()["detail"]
    assert sorted(p.name for p in (tmp_path / "blobs").rglob("*") if p.is_file()) == before
    assert c.get("/api/v1/admin/storage", headers=AUTH).json()["limit_bytes"] == used + 10
    r = c.put("/api/v1/admin/accounts/%s/storage-limit" % ACCT, headers=OPS,
              json={"storage_limit": None})                      # lifted
    assert r.status_code == 200 and _publish(c, b"\x5A" * 64, pv=0x02010000).status_code == 200
    assert any(e["action"] == "account.storage_limit" for e in store.read_audit())


def test_a_storage_limit_is_a_number_of_bytes_and_an_operators_to_set(tmp_path):
    c, store, storage = _app(tmp_path)
    assert c.put("/api/v1/admin/accounts/%s/storage-limit" % ACCT, headers=OPS,
                 json={"storage_limit": -1}).status_code == 400
    assert c.put("/api/v1/admin/accounts/%s/storage-limit" % ACCT, headers=AUTH,
                 json={"storage_limit": 1}).status_code == 403      # a publish token may not


def test_deleting_a_release_frees_its_storage_and_keeps_its_history(tmp_path):
    c, store, storage = _app(tmp_path)
    rid = _publish(c, b"\xA5" * 64).json()["release_id"]
    rel = store.get_release(rid)
    kept = rel["stored_bytes"]
    r = c.delete("/api/v1/admin/releases/%s" % rid, headers=AUTH)
    assert r.json() == {"release_id": rid, "freed_bytes": kept}
    assert c.get("/api/v1/admin/storage", headers=AUTH).json()["used_bytes"] == 0
    assert not storage.exists(rel["manifest_key"]) and not storage.exists(rel["image_key"])
    assert store.get_release(rid) is None                       # gone, to all that serves it
    assert store.get_release(rid, include_deleted=True)["deleted_at"]   # ...its row kept
    assert c.get("/api/v1/admin/releases", headers=AUTH).json()["total"] == 0
    assert c.get("/api/v1/admin/releases/%s" % rid, headers=AUTH).status_code == 404
    # its version is still the product's floor
    assert _publish(c, b"\x5A" * 64).status_code != 200
    # deleting it again frees nothing more, and clears what a failed delete left
    storage.put(rel["image_key"], b"left behind", "application/gzip")
    r = c.delete("/api/v1/admin/releases/%s" % rid, headers=AUTH)
    assert r.json()["freed_bytes"] == 0 and not storage.exists(rel["image_key"])
    assert [e["action"] for e in store.read_audit()].count("release.delete") == 1


def test_a_release_in_use_is_not_deleted(tmp_path):
    c, store, storage = _app(tmp_path)
    rid = _publish(c, b"\xA5" * 64).json()["release_id"]
    store.add_rollout(rollout_id="ro1", release_id=rid, product_id=7, cohort="__default__",
                      percent=10, account_id=ACCT)
    store.set_device_pin("cam1", rid, account_id=ACCT)
    store.set_cohort_pin(7, "lab", rid, account_id=ACCT)
    r = c.delete("/api/v1/admin/releases/%s" % rid, headers=AUTH)
    assert r.status_code == 409
    for why in ("rollout ro1 (active)", "the pin of camera cam1", "the pin of cohort lab"):
        assert why in r.json()["detail"]
    store.update_rollout("ro1", state="paused", pause_reason="operator")   # it can resume
    store.set_device_pin("cam1", None, account_id=ACCT)
    store.set_cohort_pin(7, "lab", None, account_id=ACCT)
    assert c.delete("/api/v1/admin/releases/%s" % rid, headers=AUTH).status_code == 409
    store.update_rollout("ro1", state="paused", pause_reason="superseded")  # it cannot
    assert c.delete("/api/v1/admin/releases/%s" % rid, headers=AUTH).status_code == 200
    # a rollout's history still reads; a pin to it is refused (the camera would wait forever)
    assert c.get("/api/v1/admin/rollouts/ro1/devices", headers=AUTH).status_code == 200
    r = c.patch("/api/v1/admin/devices/cam1/pin", headers=AUTH, json={"release_id": rid})
    assert r.status_code == 409 and "deleted" in r.json()["detail"]


def test_a_deleted_release_takes_its_sbom_with_it(tmp_path):
    c, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    files = _files(_manifest({**_body(img), "account_id": ACCT}), _gz(img))
    files["sbom"] = ("sbom.cdx.json", b'{"bomFormat": "CycloneDX"}', "application/json")
    rid = c.post("/api/v1/admin/releases", headers=AUTH, files=files).json()["release_id"]
    rel = store.get_release(rid)
    assert storage.exists(rel["sbom_key"])
    assert c.delete("/api/v1/admin/releases/%s" % rid, headers=AUTH).status_code == 200
    assert not storage.exists(rel["sbom_key"])


def test_a_deleted_release_is_not_the_newest_nor_one_a_camera_is_behind(tmp_path):
    """The product directory, the fleet summary and the fleet's behind filter measured a camera
    against a deleted release (one nothing offers), and the directory counted it."""
    c, store, storage = _app(tmp_path)
    old = _publish(c, b"\xA5" * 64).json()["release_id"]
    new = _publish(c, b"\x5A" * 64, pv=0x02010000).json()["release_id"]
    store.upsert_device(device_id="cam1", product_id=BID, current_payload_version=0x02000000,
                        current_version="2.0.0", account_id=ACCT)
    assert c.delete("/api/v1/admin/releases/%s" % new, headers=AUTH).status_code == 200
    (p,) = store.list_products(account_id=ACCT)
    assert (p["releases"], p["newest_payload_version"], p["up_to_date"]) == (1, 0x02000000, 1)
    s = store.fleet_summary(BID, account_id=ACCT)
    assert s["up_to_date"] == 1
    assert store.list_devices(account_id=ACCT, behind=True) == []
    assert [d["device_id"] for d in store.list_devices(account_id=ACCT,
                                                       up_to_date=True)] == ["cam1"]
    # every release deleted: still a product (its cameras report its id), with none to count
    assert c.delete("/api/v1/admin/releases/%s" % old, headers=AUTH).status_code == 200
    store.execute("DELETE FROM devices")
    (p,) = store.list_products(account_id=ACCT)
    assert (p["product_id"], p["releases"], p["newest_version"]) == (BID, 0, None)
    assert store.has_product(BID, account_id=ACCT)
    assert not store.has_product(BID + 1, account_id=ACCT)
    assert not store.has_product(BID, account_id="acct_other")
    r = c.patch("/api/v1/admin/products/%d/name" % BID, headers=AUTH, json={"name": "Sentry"})
    assert r.status_code == 200
    assert store.account_counts([ACCT])[ACCT]["releases"] == 0
