"""The admin API: rollout control (auth + scopes + audit) and fleet observability."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from openmv_ota.server.app import create_app
from openmv_ota.server.auth import hash_token
from openmv_ota.server.metastore import SqliteMetadataStore
from openmv_ota.server.settings import ServerSettings
from openmv_ota.server.storage import LocalArtifactStorage
from openmv_ota.server.verify import Registration


class _Verifier:
    def verify(self, board, device_id):
        return Registration(True)


def _app(tmp_path, scopes=("manage", "observe")):
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    store.add_token(hash_token("admintok"), "ci", list(scopes))
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t"),
                     metastore=store, storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     verifier=_Verifier())
    return app, store


AUTH = {"Authorization": "Bearer admintok"}


BID = 7

def _seed_release(store, rid="rel1", product_id=BID, pv=0x02000000):
    store.add_release(release_id=rid, product_id=product_id, product="P", version="2.0.0",
                      payload_version=pv, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=10, representations=[{"format": "full", "url": "x.img.gz",
                                                       "size": 9}],
                      manifest_key="m/%s" % rid, image_key="i/%s" % rid)


# --- auth + scopes --------------------------------------------------------------------------

def test_no_token_401(tmp_path):
    app, store = _app(tmp_path)
    assert TestClient(app).post("/api/v1/admin/rollouts",
                                json={"release_id": "x", "percent": 5}).status_code == 401


def test_wrong_scope_403(tmp_path):
    app, store = _app(tmp_path, scopes=("observe",))       # can't control rollouts
    _seed_release(store)
    r = TestClient(app).post("/api/v1/admin/rollouts", headers=AUTH,
                             json={"release_id": "rel1", "percent": 5})
    assert r.status_code == 403


# --- cohorts --------------------------------------------------------------------------------

def test_cohorts_list_and_assign(tmp_path):
    app, store = _app(tmp_path)
    store.upsert_device(device_id="d1", product_id=BID)
    store.upsert_device(device_id="d2", product_id=BID)
    c = TestClient(app)
    assert c.get("/api/v1/admin/cohorts", headers=AUTH).json() == {
        "cohorts": [{"cohort": "__default__", "devices": 2,
                     "by_product": {str(BID): 2}, "pins": {}}], "total": 1}
    r = c.post("/api/v1/admin/cohorts/assign", headers=AUTH,
               json={"cohort": "beta", "device_ids": ["d1", "ghost"]})   # ghost doesn't exist
    assert r.json() == {"cohort": "beta", "assigned": 1}                 # only d1 was updated
    got = {x["cohort"]: x["devices"]
           for x in c.get("/api/v1/admin/cohorts", headers=AUTH).json()["cohorts"]}
    assert got == {"__default__": 1, "beta": 1}
    empty = c.post("/api/v1/admin/cohorts/assign", headers=AUTH,
                   json={"cohort": "beta", "device_ids": []})
    assert empty.json() == {"cohort": "beta", "assigned": 0}   # no-op when nothing to assign


def test_cohort_assign_by_product_and_selector_rule(tmp_path):
    """product_id is the bulk selector (every device of the product, same account scoping);
    exactly one of device_ids/product_id must be given -- both or neither is a 400."""
    app, store = _app(tmp_path)
    for d in ("d1", "d2"):
        store.upsert_device(device_id=d, product_id=BID)
    store.upsert_device(device_id="other", product_id=BID + 1)
    c = TestClient(app)
    r = c.post("/api/v1/admin/cohorts/assign", headers=AUTH,
               json={"cohort": "beta", "product_id": BID})
    assert r.json() == {"cohort": "beta", "assigned": 2}
    assert store.get_device("other")["cohort"] == "__default__"
    both = c.post("/api/v1/admin/cohorts/assign", headers=AUTH,
                  json={"cohort": "b", "device_ids": ["d1"], "product_id": BID})
    neither = c.post("/api/v1/admin/cohorts/assign", headers=AUTH, json={"cohort": "b"})
    assert both.status_code == 400 and neither.status_code == 400


def test_cohort_rename_and_delete_validation(tmp_path):
    """The 400s: empty/equal names, __default__ on either side of rename, deleting
    __default__ -- each refused with a reason, nothing touched."""
    app, store = _app(tmp_path)
    c = TestClient(app)
    rn = "/api/v1/admin/cohorts/rename"
    dl = "/api/v1/admin/cohorts/delete"
    assert c.post(rn, headers=AUTH, json={"cohort": "a", "name": "a"}).status_code == 400
    assert c.post(rn, headers=AUTH, json={"cohort": "", "name": "b"}).status_code == 400
    assert c.post(rn, headers=AUTH, json={"cohort": "__default__", "name": "b"}).status_code == 400
    assert c.post(rn, headers=AUTH, json={"cohort": "a", "name": "__default__"}).status_code == 400
    assert c.post(dl, headers=AUTH, json={"cohort": "__default__"}).status_code == 400
    assert c.post(dl, headers=AUTH, json={"cohort": ""}).status_code == 400


def test_cohort_create_declares_an_empty_label(tmp_path):
    """A declared label exists with 0 devices (it shows in list), is refused when the
    name is in use anywhere (device rows, rollouts, pins, or declared) or is __default__,
    follows a rename, and goes away on delete. `assign` auto-declares, so a label that
    sprang into being on a device row is on the books the same way."""
    app, store = _app(tmp_path)
    store.upsert_device(device_id="d1", product_id=BID)
    c = TestClient(app)
    cr = "/api/v1/admin/cohorts/create"
    assert c.post(cr, headers=AUTH, json={"cohort": "staging"}).json() == {"cohort": "staging"}
    rows = {x["cohort"]: x for x in c.get("/api/v1/admin/cohorts", headers=AUTH).json()["cohorts"]}
    assert rows["staging"] == {"cohort": "staging", "devices": 0, "by_product": {},
                               "pins": {}}
    assert c.post(cr, headers=AUTH, json={"cohort": "staging"}).status_code == 409     # declared
    assert c.post(cr, headers=AUTH, json={"cohort": "__default__"}).status_code == 400
    assert c.post(cr, headers=AUTH, json={"cohort": " "}).status_code == 400
    # a label in use only on device rows is just as taken
    c.post("/api/v1/admin/cohorts/assign", headers=AUTH, json={"cohort": "beta", "device_ids": ["d1"]})
    assert c.post(cr, headers=AUTH, json={"cohort": "beta"}).status_code == 409
    # rename carries the declaration; delete drops it
    c.post("/api/v1/admin/cohorts/rename", headers=AUTH, json={"cohort": "staging", "name": "pilot"})
    names = {x["cohort"] for x in c.get("/api/v1/admin/cohorts", headers=AUTH).json()["cohorts"]}
    assert "pilot" in names and "staging" not in names
    c.post("/api/v1/admin/cohorts/delete", headers=AUTH, json={"cohort": "pilot"})
    names = {x["cohort"] for x in c.get("/api/v1/admin/cohorts", headers=AUTH).json()["cohorts"]}
    assert "pilot" not in names
    # the auto-declared 'beta' survives its devices leaving (still listed, at 0)
    c.post("/api/v1/admin/cohorts/assign", headers=AUTH,
           json={"cohort": "__default__", "device_ids": ["d1"]})
    rows = {x["cohort"]: x for x in c.get("/api/v1/admin/cohorts", headers=AUTH).json()["cohorts"]}
    assert rows["beta"]["devices"] == 0
    assert "__default__" not in {r for r in rows if rows[r]["devices"] == 0 and r != "beta"}


def test_cohort_list_shows_pins(tmp_path):
    """A pin is per (product, cohort); the list carries it so a dashboard can show
    'pinned to X' -- and drops it on clear."""
    app, store = _app(tmp_path)
    store.upsert_device(device_id="d1", product_id=BID, cohort="beta")
    _seed_release(store, "rel_p")
    c = TestClient(app)
    c.post("/api/v1/admin/cohorts/pin", headers=AUTH,
           json={"product_id": BID, "cohort": "beta", "release_id": "rel_p"})
    rows = {x["cohort"]: x for x in c.get("/api/v1/admin/cohorts", headers=AUTH).json()["cohorts"]}
    assert rows["beta"]["pins"] == {str(BID): "rel_p"}
    # one cohort by name is the listing's row; a name nothing is in is 404
    assert c.get("/api/v1/admin/cohorts/beta", headers=AUTH).json() == rows["beta"]
    assert c.get("/api/v1/admin/cohorts/gamma", headers=AUTH).status_code == 404
    c.post("/api/v1/admin/cohorts/pin", headers=AUTH,
           json={"product_id": BID, "cohort": "beta", "release_id": None})
    rows = {x["cohort"]: x for x in c.get("/api/v1/admin/cohorts", headers=AUTH).json()["cohorts"]}
    assert rows["beta"]["pins"] == {}


def test_cohort_assign_audit_lists_the_devices(tmp_path):
    """The audit row for an assign names the devices (capped at 100 with a
    truncated count), so a history view can say WHAT moved, not just how many."""
    app, store = _app(tmp_path)
    store.upsert_device(device_id="d1", product_id=BID)
    c = TestClient(app)
    c.post("/api/v1/admin/cohorts/assign", headers=AUTH,
           json={"cohort": "beta", "device_ids": ["d1", "ghost"]})
    ev = [e for e in c.get("/api/v1/admin/audit", headers=AUTH).json()["events"]
          if e["action"] == "cohort.assign"][-1]
    assert ev["data"]["device_ids"] == ["d1", "ghost"] and "truncated" not in ev["data"]
    big = ["d%03d" % i for i in range(130)]
    c.post("/api/v1/admin/cohorts/assign", headers=AUTH, json={"cohort": "beta", "device_ids": big})
    ev = [e for e in c.get("/api/v1/admin/audit", headers=AUTH).json()["events"]
          if e["action"] == "cohort.assign"][-1]
    assert len(ev["data"]["device_ids"]) == 100 and ev["data"]["truncated"] == 30


def test_list_contract_sort_page_and_filtered_totals(tmp_path):
    """Every collection endpoint: ?sort/?dir order (whitelisted -- an unknown key falls
    back to natural order, never an error), ?limit/?offset page, and `total` counts
    the FILTERED set. Devices also take ?q (name-or-id substring) and ?cohort_not."""
    app, store = _app(tmp_path)
    for rid, pv in (("r1", 0x01000000), ("r2", 0x03000000), ("r3", 0x02000000)):
        _seed_release(store, rid, pv=pv)
    for d, cohort in (("d1", "beta"), ("d2", "__default__"), ("d3", "beta")):
        store.upsert_device(device_id=d, product_id=BID, cohort=cohort)
    store.set_device_name("d2", "Dock east")
    for rid, cohort, state in (("ro_a", "beta", "active"), ("ro_b", "beta", "stopped")):
        store.add_rollout(rollout_id=rid, release_id="r1", product_id=BID, cohort=cohort,
                          percent=10, state=state)
    c = TestClient(app)
    g = lambda path, **q: c.get("/api/v1/admin/" + path, headers=AUTH, params=q).json()  # noqa: E731
    # releases: sort asc/desc by version, paged, total = all
    body = g("releases", sort="version", dir="asc", limit=2)
    assert [r["release_id"] for r in body["releases"]] == ["r1", "r3"] and body["total"] == 3
    assert [r["release_id"] for r in g("releases", sort="version", dir="desc")["releases"]] == ["r2", "r3", "r1"]
    assert g("releases", sort="bogus")["releases"][0]["release_id"] == "r2"   # natural order
    assert g("releases", offset=2, limit=2)["releases"] == g("releases")["releases"][2:]
    # rollouts: total respects state + cohort; up_to_date counts the audience on the
    # release or newer (d1 runs past r1; d3 has reported nothing yet)
    store.upsert_device(device_id="d1", product_id=BID, cohort="beta",
                        current_payload_version=0x02000000)
    row = next(r for r in g("rollouts", cohort="beta", state="active")["rollouts"])
    assert row["cohort_devices"] == 2 and row["up_to_date"] == 1 and row["pause_reason"] is None
    assert g("rollouts", cohort="beta")["total"] == 2
    # why a rollout is paused rides on the row, and filters: an operator's pause, a
    # supersession, and (elsewhere) the failure limit; resuming or stopping clears it
    assert c.patch("/api/v1/admin/rollouts/ro_a", headers=AUTH, json={"state": "paused"}).status_code == 200
    assert g("rollouts", pause_reason="operator")["total"] == 1
    assert g("rollouts", pause_reason="operator")["rollouts"][0]["rollout_id"] == "ro_a"
    assert c.patch("/api/v1/admin/rollouts/ro_a", headers=AUTH, json={"state": "active"}).status_code == 200
    assert g("rollouts", pause_reason="operator")["total"] == 0
    newer = c.post("/api/v1/admin/rollouts", headers=AUTH,
                   json={"release_id": "r2", "cohort": "beta", "percent": 5})
    assert newer.status_code == 200
    assert g("rollouts", state="paused", pause_reason="superseded")["rollouts"][0]["rollout_id"] == "ro_a"
    # devices: the attention filters (fell back, unconfirmed, quiet since an instant)
    store.upsert_device(device_id="d2", product_id=BID, fallback_reason="A:body-sha", confirmed=0)
    assert [d["device_id"] for d in g("devices", fell_back="true")["devices"]] == ["d2"]
    assert g("devices", unconfirmed="true")["total"] == 1
    assert g("devices", not_seen_since=2_000_000_000)["total"] == 3          # nobody seen after 2033
    assert g("devices", not_seen_since=0)["total"] == 0                      # everyone since 1970
    # seen_since is its exact complement: the two always partition the fleet
    assert g("devices", seen_since=0)["total"] == 3
    assert g("devices", seen_since=2_000_000_000)["total"] == 0
    assert g("rollouts", cohort="beta", state="stopped")["total"] == 1
    assert g("rollouts", sort="state", dir="asc")["rollouts"][0]["state"] == "active"
    # devices: q, cohort_not, sort by device name (display name counts), filtered total
    assert [d["device_id"] for d in g("devices", q="dock")["devices"]] == ["d2"]
    assert g("devices", q="D")["total"] == 3                                    # case-insensitive
    assert sorted(d["device_id"] for d in g("devices", cohort_not="beta")["devices"]) == ["d2"]
    assert g("devices", cohort="beta")["total"] == 2                            # not the fleet
    names = [d["device_id"] for d in g("devices", sort="device", dir="asc")["devices"]]
    assert names[0] == "d1" and "d2" in names                                    # 'dock east' sorts after 'd1'
    # cohorts: sort by devices, paged, total
    body = g("cohorts", sort="devices", dir="desc", limit=1)
    assert body["cohorts"][0]["cohort"] == "beta" and body["total"] == 2
    # the fleet summary links each version string to its release (newest when republished)
    assert g("fleet")["products"][str(BID)]["releases"] == {
        "2.0.0": {"release_id": "r2", "display_name": ""}}
    # products: the directory on the contract too -- sort by device count, page, total,
    # the newest release's version rides along, and up_to_date counts devices at or
    # past it (d1 runs 0x02000000 = r1... the newest is r2 at 0x03000000: none yet)
    body = g("products", sort="devices", dir="desc", limit=1)
    assert body["total"] == 1 and body["products"][0]["devices"] == 3
    assert body["products"][0]["up_to_date"] == 0
    store.upsert_device(device_id="d3", product_id=BID, cohort="beta", current_payload_version=0x03000000)
    assert g("products", sort="share", dir="desc")["products"][0]["up_to_date"] == 1
    assert body["products"][0]["newest_version"] == g("releases", sort="version", dir="desc")["releases"][0]["version"]
    assert g("products", offset=1)["products"] == []
    # audit: total + offset + sort by action; newest still works. Store-seeded rows
    # write no audit, so two API actions make the entries.
    assert c.post("/api/v1/admin/cohorts/create", headers=AUTH, json={"cohort": "staging"}).status_code == 200
    assert c.patch("/api/v1/admin/rollouts/" + newer.json()["rollout_id"], headers=AUTH,
                   json={"percent": 50}).status_code == 200
    a = g("audit")
    assert a["total"] == len(a["events"]) >= 2
    assert g("audit", action="cohort.create")["total"] == 1
    assert g("audit", action="cohort.create")["events"][0]["action"] == "cohort.create"
    assert g("audit", action="nope")["total"] == 0
    assert g("audit", sort="action", dir="asc")["events"][0]["action"] <= \
        g("audit", sort="action", dir="desc")["events"][0]["action"]
    assert g("audit", offset=1)["events"] == a["events"][1:]
    hidden = g("audit", action_not=a["events"][0]["action"])
    assert hidden["total"] == a["total"] - sum(1 for e in a["events"] if e["action"] == a["events"][0]["action"])
    assert all(e["action"] != a["events"][0]["action"] for e in hidden["events"])
    assert g("audit", newest="true")["events"][0]["seq"] == a["events"][-1]["seq"]
    # devices ?version; rollouts ?release_id (both counted)
    store.upsert_device(device_id="d1", product_id=BID, cohort="beta", current_version="2.0.0")
    assert g("devices", version="2.0.0")["total"] == 1
    assert [d["device_id"] for d in g("devices", version="2.0.0")["devices"]] == ["d1"]
    assert g("rollouts", release_id="r1")["total"] == 2 and g("rollouts", release_id="nope")["total"] == 0
    # devices ?older_than_release: running something older than a release (NULL counts
    # as older; an unknown/foreign release is a 404)
    store.upsert_device(device_id="d2", product_id=BID, cohort="__default__",
                        current_payload_version=0x01000000)         # older than r3 (0x02..)
    store.upsert_device(device_id="d3", product_id=BID, cohort="__default__",
                        current_payload_version=0x03000000)         # newer
    older = g("devices", older_than_release="r3")
    assert older["total"] == 2 and sorted(d["device_id"] for d in older["devices"]) == ["d1", "d2"]
    assert c.get("/api/v1/admin/devices", headers=AUTH,
                 params={"older_than_release": "nope"}).status_code == 404
    # products: the directory
    prods = g("products")
    assert prods["total"] == 1 and prods["products"][0] == {
        "product_id": BID, "product_id_str": str(BID),   # the JS-safe form rides along
        "product": "P", "display_name": "", "manifest_name": "P",
        "devices": 3, "releases": 3, "up_to_date": 1,                     # d3 reached r2 above
        "newest_version": "2.0.0", "newest_payload_version": 0x03000000}   # the seed stamps every release 2.0.0
    # a display name is the label shown; clearing it brings the manifest name back;
    # an id the account never saw is a 404; every change is audited
    r = c.patch(f"/api/v1/admin/products/{BID}/name", headers=AUTH, json={"name": "Orchard"})
    assert r.status_code == 200 and r.json() == {"product_id": BID, "product_id_str": str(BID),
                                                "display_name": "Orchard"}
    row = g("products")["products"][0]
    assert row["product"] == "Orchard" and row["display_name"] == "Orchard" and row["manifest_name"] == "P"
    assert c.patch(f"/api/v1/admin/products/{BID}/name", headers=AUTH, json={"name": ""}).status_code == 200
    assert g("products")["products"][0]["product"] == "P"
    assert c.patch("/api/v1/admin/products/999/name", headers=AUTH, json={"name": "x"}).status_code == 404
    assert [e["action"] for e in store.read_audit()].count("product.rename") == 2


def test_advisories_list_contract(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store, "r1")
    store.upsert_advisories("r1", [
        {"vuln_id": "CVE-1", "component": "a", "version": "1", "severity": "low", "summary": ""},
        {"vuln_id": "CVE-2", "component": "b", "version": "1", "severity": "critical", "summary": ""},
        {"vuln_id": "CVE-3", "component": "c", "version": "1", "severity": "medium", "summary": ""},
    ], account_id="")
    c = TestClient(app)
    g = lambda **q: c.get("/api/v1/admin/advisories", headers=AUTH, params=q).json()  # noqa: E731
    store.set_release_name("r1", "Night vision")
    rows = g(sort="severity", dir="asc")["advisories"]
    assert [a["vuln_id"] for a in rows] == ["CVE-2", "CVE-3", "CVE-1"]
    assert all(a["release_name"] == "Night vision" for a in rows)            # no second lookup
    body = g(sort="advisory", dir="asc", limit=2)
    assert [a["vuln_id"] for a in body["advisories"]] == ["CVE-1", "CVE-2"] and body["total"] == 3
    assert g(release_id="r1", offset=2, sort="advisory")["advisories"][0]["vuln_id"] == "CVE-3"


def test_rollout_patch_failure_threshold(tmp_path):
    """The limit is changeable mid-rollout (0..1, validated) and audited; changing it
    on a paused rollout does NOT resume it."""
    app, store = _app(tmp_path)
    _seed_release(store, "r1")
    store.add_rollout(rollout_id="ro_a", release_id="r1", product_id=BID, cohort="beta",
                      percent=10, state="paused")
    c = TestClient(app)
    r = c.patch("/api/v1/admin/rollouts/ro_a", headers=AUTH, json={"failure_threshold": 0.2})
    assert r.status_code == 200 and r.json()["failure_threshold"] == 0.2
    assert r.json()["state"] == "paused"                                   # still paused
    assert c.patch("/api/v1/admin/rollouts/ro_a", headers=AUTH,
                   json={"failure_threshold": 1.5}).status_code == 422
    # A percent no rollout has is refused as a new one's is: stored, an infinite one could
    # not be written as JSON, so the account's whole rollout list stopped answering.
    for bad in ("Infinity", "1e9", "-1", "NaN"):
        r = c.patch("/api/v1/admin/rollouts/ro_a", content='{"percent": %s}' % bad,
                    headers={**AUTH, "Content-Type": "application/json"})
        assert r.status_code == 422, bad
    assert c.get("/api/v1/admin/rollouts", headers=AUTH).status_code == 200
    assert c.post("/api/v1/admin/products", headers=AUTH,
                  json={"product_id": -5, "name": "n"}).status_code == 422
    ev = [e for e in c.get("/api/v1/admin/audit", headers=AUTH).json()["events"]
          if e["action"] == "rollout.update"][-1]
    assert ev["data"] == {"failure_threshold": 0.2}


def test_account_device_limit_is_set_by_operator(tmp_path):
    """PUT /accounts/{id}/limit sets the entitlement (null lifts it, negatives are a 400);
    over_device_limit answers 'would one more exceed it'."""
    app, store = _app(tmp_path, scopes=("accounts",))          # operator token
    c = TestClient(app)
    aid = c.post("/api/v1/admin/accounts", headers=AUTH, json={"name": "Lim"}).json()["account_id"]
    for d in ("d1", "d2"):
        store.upsert_device(device_id=d, product_id=BID, account_id=aid)
    r = c.put(f"/api/v1/admin/accounts/{aid}/limit", headers=AUTH, json={"device_limit": 2})
    assert r.json() == {"account_id": aid, "device_limit": 2, "devices": 2}
    assert store.over_device_limit(aid) is True
    assert c.put(f"/api/v1/admin/accounts/{aid}/limit", headers=AUTH,
                 json={"device_limit": -1}).status_code == 400
    assert c.put("/api/v1/admin/accounts/nope/limit", headers=AUTH,
                 json={"device_limit": 1}).status_code == 404
    r = c.put(f"/api/v1/admin/accounts/{aid}/limit", headers=AUTH, json={"device_limit": None})
    assert r.json()["device_limit"] is None and store.over_device_limit(aid) is False
    assert store.over_device_limit("") is False               # no account: never limited
    assert [e for e in store.read_audit(100) if e["action"] == "account.limit"]


def test_cohort_assign_requires_scope(tmp_path):
    app, store = _app(tmp_path, scopes=("observe",))
    r = TestClient(app).post("/api/v1/admin/cohorts/assign", headers=AUTH,
                             json={"cohort": "b", "device_ids": ["x"]})
    assert r.status_code == 403


# --- pins -----------------------------------------------------------------------------------

def test_device_pin_set_and_clear(tmp_path):
    app, store = _app(tmp_path)
    store.upsert_device(device_id="d1", product_id=BID)
    c = TestClient(app)
    assert c.patch("/api/v1/admin/devices/d1/pin", headers=AUTH,
                   json={"release_id": "rel1"}).json() == {"device_id": "d1", "pinned_release_id": "rel1"}
    assert store.get_device("d1")["pinned_release_id"] == "rel1"
    c.patch("/api/v1/admin/devices/d1/pin", headers=AUTH, json={"release_id": None})   # unpin
    assert store.get_device("d1")["pinned_release_id"] is None


def test_a_device_can_be_pinned_before_it_has_ever_checked_in(tmp_path):
    """A pin is an intent about a device id, not a field on a fleet row. A platform claims
    hardware when it ships -- before anything has been powered on -- and the claim has to
    be waiting on that camera's FIRST check-in, not the one after the row appears."""
    app, store = _app(tmp_path)
    r = TestClient(app).patch("/api/v1/admin/devices/OPENMV_N6:never-seen/pin", headers=AUTH,
                              json={"release_id": "rel1"})
    assert r.status_code == 200
    assert store.get_device_pin("OPENMV_N6:never-seen") == "rel1"
    assert store.get_device("OPENMV_N6:never-seen") is None    # still no fleet row


def test_an_id_already_bound_elsewhere_cannot_be_pinned(tmp_path):
    """The only thing there is to check on an unseen id: without a fleet row there is no
    account on it, so the binding is what says whose it is."""
    app, store = _app(tmp_path)
    store.bind_device_account("OPENMV_N6:theirs", "other_acct", source="admin")
    assert TestClient(app).patch("/api/v1/admin/devices/OPENMV_N6:theirs/pin", headers=AUTH,
                                 json={"release_id": "rel1"}).status_code == 404


def test_cohort_pin_set_and_clear(tmp_path):
    app, store = _app(tmp_path)
    c = TestClient(app)
    c.post("/api/v1/admin/cohorts/pin", headers=AUTH,
           json={"product_id": BID, "cohort": "beta", "release_id": "rel1"})
    assert store.get_cohort_pin(BID, "beta") == "rel1"
    c.post("/api/v1/admin/cohorts/pin", headers=AUTH,
           json={"product_id": BID, "cohort": "beta", "release_id": None})
    assert store.get_cohort_pin(BID, "beta") is None


def test_pin_requires_scope(tmp_path):
    app, store = _app(tmp_path, scopes=("observe",))
    store.upsert_device(device_id="d1", product_id=BID)
    assert TestClient(app).patch("/api/v1/admin/devices/d1/pin", headers=AUTH,
                                 json={"release_id": "r"}).status_code == 403


# --- create rollout -------------------------------------------------------------------------

def test_create_rollout(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    r = TestClient(app).post("/api/v1/admin/rollouts", headers=AUTH,
                             json={"release_id": "rel1", "percent": 5})
    assert r.status_code == 200
    body = r.json()
    assert body["product_id"] == BID and body["state"] == "active" and body["percent"] == 5
    assert store.get_rollout(body["rollout_id"])["release_id"] == "rel1"
    assert any(e["action"] == "rollout.create" for e in store.read_audit())


def test_create_rollout_missing_release_404(tmp_path):
    app, store = _app(tmp_path)
    r = TestClient(app).post("/api/v1/admin/rollouts", headers=AUTH,
                             json={"release_id": "ghost", "percent": 5})
    assert r.status_code == 404


def test_create_rollout_supersedes_active(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store, rid="rel1", pv=0x02000000)
    _seed_release(store, rid="rel2", pv=0x02010000)
    c = TestClient(app)
    first = c.post("/api/v1/admin/rollouts", headers=AUTH,
                   json={"release_id": "rel1", "percent": 5}).json()["rollout_id"]
    c.post("/api/v1/admin/rollouts", headers=AUTH, json={"release_id": "rel2", "percent": 5})
    assert store.get_rollout(first)["state"] == "paused"      # the older active was superseded
    assert any(e["action"] == "rollout.superseded" for e in store.read_audit())


def test_create_rollout_supersedes_a_paused_one_too(tmp_path):
    """A rollout paused (by its failures, or by hand) when a newer one took its cohort stayed
    resumable: a resume left two active for one product and cohort."""
    app, store = _app(tmp_path)
    for rid, pv in (("rel1", 0x02000000), ("rel2", 0x02010000), ("rel3", 0x02020000)):
        _seed_release(store, rid=rid, pv=pv)
    c = TestClient(app)
    failed = c.post("/api/v1/admin/rollouts", headers=AUTH,
                    json={"release_id": "rel1", "percent": 5}).json()["rollout_id"]
    store.update_rollout(failed, state="paused", pause_reason="failure_limit")
    held = c.post("/api/v1/admin/rollouts", headers=AUTH,
                  json={"release_id": "rel2", "percent": 5, "cohort": "beta"}).json()["rollout_id"]
    assert c.patch("/api/v1/admin/rollouts/" + held, headers=AUTH,
                   json={"state": "paused"}).status_code == 200      # another cohort's: untouched
    newest = c.post("/api/v1/admin/rollouts", headers=AUTH,
                    json={"release_id": "rel3", "percent": 5}).json()["rollout_id"]
    assert store.get_rollout(failed)["pause_reason"] == "superseded"
    assert c.patch("/api/v1/admin/rollouts/" + failed, headers=AUTH,
                   json={"state": "active"}).status_code == 409
    assert store.get_rollout(held)["pause_reason"] == "operator"
    assert [ro["rollout_id"] for ro in store.list_rollouts(state="active")] == [newest]
    assert store.rollout_successor(store.get_rollout(failed))["rollout_id"] == newest


def _active(store):
    return [ro["rollout_id"] for ro in store.list_rollouts(state="active")]


def test_two_creates_at_once_leave_one_rollout_active(tmp_path):
    """Each create read the cohort's live rollouts, superseded them and inserted: two at once
    both read before either wrote, and both went active."""
    import threading
    app, store = _app(tmp_path)
    for rid, pv in (("rel0", 0x02000000), ("rel1", 0x02010000), ("rel2", 0x02020000)):
        _seed_release(store, rid=rid, pv=pv)
    c = TestClient(app)
    old = c.post("/api/v1/admin/rollouts", headers=AUTH,
                 json={"release_id": "rel0", "percent": 5}).json()["rollout_id"]
    read, both = store.live_rollouts, threading.Barrier(2, timeout=10)
    waits = [2]

    def live(*a, **k):
        out = read(*a, **k)
        if waits[0] > 0:                 # the first read of each: both have read, neither written
            waits[0] -= 1
            both.wait()
        return out
    store.live_rollouts = live
    codes = []
    ts = [threading.Thread(target=lambda r=r: codes.append(TestClient(app).post(
        "/api/v1/admin/rollouts", headers=AUTH, json={"release_id": r, "percent": 5}).status_code))
        for r in ("rel1", "rel2")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert codes == [200, 200]
    assert len(_active(store)) == 1                           # the later insert superseded the first
    assert store.get_rollout(old)["pause_reason"] == "superseded"


def test_a_create_that_loses_the_cohort_twice_is_a_409(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store, rid="rel1")
    store.add_rollout = lambda **kw: False                    # another create wins every time
    r = TestClient(app).post("/api/v1/admin/rollouts", headers=AUTH,
                             json={"release_id": "rel1", "percent": 5})
    assert r.status_code == 409 and "try again" in r.json()["detail"]


def test_a_create_audits_what_it_superseded_by_the_rollout_that_landed(tmp_path):
    """The supersede was audited (and webhooked) before the insert: a create that lost the
    cohort twice had named, as what superseded the old rollout, one that never existed."""
    app, store = _app(tmp_path)
    _seed_release(store, rid="rel0")
    _seed_release(store, rid="rel1", pv=0x02010000)
    c = TestClient(app)
    old = c.post("/api/v1/admin/rollouts", headers=AUTH,
                 json={"release_id": "rel0", "percent": 5}).json()["rollout_id"]
    add = store.add_rollout
    store.add_rollout = lambda **kw: False
    assert c.post("/api/v1/admin/rollouts", headers=AUTH,
                  json={"release_id": "rel1", "percent": 5}).status_code == 409
    sup = [e for e in store.read_audit() if e["action"] == "rollout.superseded"]
    assert [(e["entity_id"], e["data"]) for e in sup] == [(old, {"by": None})]
    store.add_rollout = add
    store.update_rollout(old, state="active", pause_reason=None)
    new = c.post("/api/v1/admin/rollouts", headers=AUTH,
                 json={"release_id": "rel1", "percent": 5}).json()["rollout_id"]
    sup = [e for e in store.read_audit() if e["action"] == "rollout.superseded"]
    assert sup[-1]["entity_id"] == old and sup[-1]["data"] == {"by": new}
    assert store.get_rollout(new) is not None


def _raced_patch(store, rid, race):
    """The store, with ``race`` landing between the PATCH's read of ``rid`` and its write."""
    read = store.get_rollout
    armed = [True]

    def get(r):
        out = read(r)
        if r == rid and armed[0]:
            armed[0] = False
            race()
        return out
    store.get_rollout = get


def test_a_create_between_a_resume_s_read_and_write_leaves_one_active(tmp_path):
    """A resume decided on a read of a paused rollout landed after a create superseded it:
    two active for one product and cohort."""
    app, store = _app(tmp_path)
    _seed_release(store, rid="rel0")
    _seed_release(store, rid="rel1", pv=0x02010000)
    c = TestClient(app)
    old = c.post("/api/v1/admin/rollouts", headers=AUTH,
                 json={"release_id": "rel0", "percent": 5}).json()["rollout_id"]
    store.update_rollout(old, state="paused", pause_reason="failure_limit")
    new = []
    _raced_patch(store, old, lambda: new.append(c.post(
        "/api/v1/admin/rollouts", headers=AUTH,
        json={"release_id": "rel1", "percent": 5}).json()["rollout_id"]))
    r = c.patch("/api/v1/admin/rollouts/" + old, headers=AUTH, json={"state": "active"})
    assert r.status_code == 409 and "read it again" in r.json()["detail"]
    assert store.get_rollout(old)["pause_reason"] == "superseded"
    assert _active(store) == new


def test_a_pause_by_hand_racing_a_create_keeps_it_superseded(tmp_path):
    """A pause by hand landing after a create superseded the rollout rewrote why it was
    paused to `operator`, and a resume of it then went through."""
    app, store = _app(tmp_path)
    _seed_release(store, rid="rel0")
    _seed_release(store, rid="rel1", pv=0x02010000)
    c = TestClient(app)
    old = c.post("/api/v1/admin/rollouts", headers=AUTH,
                 json={"release_id": "rel0", "percent": 5}).json()["rollout_id"]
    _raced_patch(store, old, lambda: c.post("/api/v1/admin/rollouts", headers=AUTH,
                                            json={"release_id": "rel1", "percent": 5}))
    assert c.patch("/api/v1/admin/rollouts/" + old, headers=AUTH,
                   json={"state": "paused"}).status_code == 409
    assert store.get_rollout(old)["pause_reason"] == "superseded"
    r = c.patch("/api/v1/admin/rollouts/" + old, headers=AUTH, json={"state": "active"})
    assert r.status_code == 409 and len(_active(store)) == 1
    # nor is anything else about a superseded rollout changed
    assert c.patch("/api/v1/admin/rollouts/" + old, headers=AUTH,
                   json={"percent": 50}).status_code == 409


def test_resuming_beside_another_active_rollout_is_a_409(tmp_path):
    """What a race could leave: a paused rollout a create did not supersede, beside an active
    one. The database holds one active per cohort; the resume it refuses is a 409, not a 500."""
    app, store = _app(tmp_path)
    _seed_release(store)
    store.add_rollout(rollout_id="ro_old", release_id="rel1", product_id=BID,
                      cohort="__default__", percent=5)
    store.update_rollout("ro_old", state="paused", pause_reason="operator")
    store.add_rollout(rollout_id="ro_new", release_id="rel1", product_id=BID,
                      cohort="__default__", percent=5)
    r = TestClient(app).patch("/api/v1/admin/rollouts/ro_old", headers=AUTH,
                              json={"state": "active"})
    assert r.status_code == 409
    assert _active(store) == ["ro_new"] and store.get_rollout("ro_old")["state"] == "paused"


def test_a_raise_decided_on_a_stale_read_never_lowers_the_percent(tmp_path):
    """Two raises at once: each checked "only rises" against its own read, and the one with
    the lower percent, written last, lowered the dial."""
    app, store = _app(tmp_path)
    c = TestClient(app)
    rid = _make_rollout(c, store)
    _raced_patch(store, rid, lambda: store.update_rollout(rid, percent=50))
    assert c.patch("/api/v1/admin/rollouts/" + rid, headers=AUTH,
                   json={"percent": 30}).status_code == 200
    assert store.get_rollout(rid)["percent"] == 50


# --- patch / rollback -----------------------------------------------------------------------

def _make_rollout(c, store):
    _seed_release(store)
    return c.post("/api/v1/admin/rollouts", headers=AUTH,
                  json={"release_id": "rel1", "percent": 10}).json()["rollout_id"]


def test_patch_raise_percent_and_pause_resume(tmp_path):
    app, store = _app(tmp_path)
    c = TestClient(app)
    rid = _make_rollout(c, store)
    assert c.patch("/api/v1/admin/rollouts/%s" % rid, headers=AUTH,
                   json={"percent": 50}).json()["percent"] == 50
    assert c.patch("/api/v1/admin/rollouts/%s" % rid, headers=AUTH,
                   json={"state": "paused"}).json()["state"] == "paused"


def test_patch_rejects_lowering_percent(tmp_path):
    app, store = _app(tmp_path)
    c = TestClient(app)
    rid = _make_rollout(c, store)
    assert c.patch("/api/v1/admin/rollouts/%s" % rid, headers=AUTH,
                   json={"percent": 5}).status_code == 400


def test_patch_bad_state_and_empty_and_missing(tmp_path):
    app, store = _app(tmp_path)
    c = TestClient(app)
    rid = _make_rollout(c, store)
    assert c.patch("/api/v1/admin/rollouts/%s" % rid, headers=AUTH,
                   json={"state": "weird"}).status_code == 400
    assert c.patch("/api/v1/admin/rollouts/%s" % rid, headers=AUTH, json={}).status_code == 400
    assert c.patch("/api/v1/admin/rollouts/nope", headers=AUTH,
                   json={"percent": 90}).status_code == 404


def test_stop(tmp_path):
    app, store = _app(tmp_path)
    c = TestClient(app)
    rid = _make_rollout(c, store)
    assert c.post("/api/v1/admin/rollouts/%s/stop" % rid,
                  headers=AUTH).json()["state"] == "stopped"
    assert store.get_rollout(rid)["state"] == "stopped"
    assert c.post("/api/v1/admin/rollouts/nope/stop", headers=AUTH).status_code == 404
    # stop is TERMINAL: the docs promise it, so resume must refuse rather than quietly
    # re-offer a release the operator ended -- create a new rollout instead
    r = c.patch("/api/v1/admin/rollouts/%s" % rid, headers=AUTH, json={"state": "active"})
    assert r.status_code == 409 and "stopped" in r.json()["detail"]
    assert store.get_rollout(rid)["state"] == "stopped"


# --- observability --------------------------------------------------------------------------

def test_list_rollouts_cohort_filter(tmp_path):
    """?cohort narrows to the rollouts targeting one label (any product); with
    ?state it separates a cohort's live rollouts from its history."""
    app, store = _app(tmp_path)
    _seed_release(store, "r1")
    for rid, cohort, state in (("ro_a", "beta", "active"), ("ro_b", "beta", "stopped"),
                               ("ro_c", "canary", "active")):
        store.add_rollout(rollout_id=rid, release_id="r1", product_id=BID, cohort=cohort,
                          percent=10, state=state)
    c = TestClient(app)
    def ids(q):
        return sorted(r["rollout_id"] for r in
                      c.get("/api/v1/admin/rollouts", headers=AUTH, params=q).json()["rollouts"])
    assert ids({"cohort": "beta"}) == ["ro_a", "ro_b"]
    assert ids({"cohort": "beta", "state": "active"}) == ["ro_a"]
    assert ids({"cohort": "nope"}) == []


def test_list_rollouts_and_status(tmp_path):
    app, store = _app(tmp_path)
    c = TestClient(app)
    rid = _make_rollout(c, store)
    assert [r["rollout_id"] for r in c.get("/api/v1/admin/rollouts", headers=AUTH).json()
            ["rollouts"]] == [rid]
    st = c.get("/api/v1/admin/rollouts/%s/status" % rid, headers=AUTH).json()
    assert st["rates"] is None                               # nothing staged yet
    store.bump_rollout(rid, attempted=4, updated=3)
    st2 = c.get("/api/v1/admin/rollouts/%s/status" % rid, headers=AUTH).json()
    assert st2["attempted"] == 4 and st2["updated"] == 3
    assert c.get("/api/v1/admin/rollouts/nope/status", headers=AUTH).status_code == 404


def test_list_releases(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store, rid="rel1", pv=0x02000000)
    _seed_release(store, rid="rel2", pv=0x02010000)
    c = TestClient(app)
    got = c.get("/api/v1/admin/releases", headers=AUTH).json()["releases"]
    assert {r["release_id"] for r in got} == {"rel1", "rel2"}
    assert got[0]["representations"][0]["format"] == "full"          # json-decoded, not a string
    assert [r["release_id"] for r in
            c.get("/api/v1/admin/releases?product_id=999", headers=AUTH).json()["releases"]] == []


def test_releases_and_rollouts_paging(tmp_path):
    app, store = _app(tmp_path)
    for i in range(3):
        _seed_release(store, rid="r%d" % i, pv=0x02000000 + i)
        store.add_rollout(rollout_id="ro%d" % i, release_id="r%d" % i, product_id=BID,
                          cohort="c%d" % i, percent=5)
    c = TestClient(app)
    assert len(c.get("/api/v1/admin/releases?limit=2", headers=AUTH).json()["releases"]) == 2
    assert len(c.get("/api/v1/admin/releases?limit=2&offset=2", headers=AUTH).json()["releases"]) == 1
    assert len(c.get("/api/v1/admin/rollouts?limit=1", headers=AUTH).json()["rollouts"]) == 1


def test_accounts_endpoint_create_list_and_scope(tmp_path):
    app, store = _app(tmp_path, scopes=("accounts",))          # a super-admin (operator) token
    c = TestClient(app)
    r = c.post("/api/v1/admin/accounts", headers=AUTH, json={"name": "DroneCo"})
    assert r.status_code == 200
    body = r.json()
    assert body["account_id"].startswith("acct_") and body["token"] and body["name"] == "DroneCo"
    assert store.get_account(body["account_id"])["name"] == "DroneCo"
    tok = store.get_token(hash_token(body["token"]))               # its token acts for that account,
    assert tok["account_id"] == body["account_id"] and "accounts" not in tok["scopes"]  # not privileged
    assert body["account_id"] in [a["account_id"]
                                  for a in c.get("/api/v1/admin/accounts", headers=AUTH).json()["accounts"]]


def test_accounts_endpoint_requires_super_admin(tmp_path):
    app, store = _app(tmp_path, scopes=("manage", "observe"))   # no accounts
    c = TestClient(app)
    assert c.post("/api/v1/admin/accounts", headers=AUTH, json={"name": "X"}).status_code == 403
    assert c.get("/api/v1/admin/accounts", headers=AUTH).status_code == 403


def test_token_management_api(tmp_path):
    app, store = _app(tmp_path, scopes=("accounts",))
    store.add_account(created_by="ci", account_id="acctA", name="A")
    c = TestClient(app)
    # issue with default (worker) scopes; the secret is returned exactly here
    body = c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH, json={"name": "ci"}).json()
    assert body["scopes"] == ["publish", "manage", "observe"] and body["account_id"] == "acctA"
    th = body["token_hash"]
    assert body["token"] and store.get_token(th)["account_id"] == "acctA"
    # audited under the token's account (the caller is an operator with no account)
    assert [(e["action"], e["entity_id"]) for e in store.read_audit(account_id="acctA")] \
        == [("token.issue", th)]
    ev = store.read_audit(account_id="acctA")[0]
    assert ev["actor"] == "ci" and "via" not in ev["data"]             # the operator itself
    # on a person's behalf (a web console): actor is the person, via is the operator
    hinted = c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
                    json={"name": "for-kwabena", "actor": "kwabena"}).json()["token_hash"]
    ev = next(e for e in store.read_audit(account_id="acctA") if e["entity_id"] == hinted)
    assert ev["actor"] == "kwabena" and ev["data"]["via"] == "ci"
    assert c.post("/api/v1/admin/tokens/%s/revoke" % hinted, headers=AUTH,
                  json={"actor": "kwabena"}).json()["revoked"] is True
    ev = [e for e in store.read_audit(account_id="acctA") if e["action"] == "token.revoke"][-1]
    assert ev["actor"] == "kwabena" and ev["data"] == {"name": "for-kwabena", "via": "ci"}
    # explicit scopes, a bad scope, and a missing account
    assert c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
                  json={"name": "ro", "scopes": ["observe"]}).json()["scopes"] == ["observe"]
    # the ladder: naming a rung stores the rungs below it too
    assert c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
                  json={"name": "ops", "scopes": ["manage"]}).json()["scopes"] == ["manage", "observe"]
    # names are unique among an account's LIVE tokens (the audit actor); revoking frees one
    dup = c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH, json={"name": "ops"})
    assert dup.status_code == 409 and "ops" in dup.json()["detail"]
    store.add_account(created_by="ci", account_id="acctB", name="B")
    assert c.post("/api/v1/admin/accounts/acctB/tokens", headers=AUTH,
                  json={"name": "ops"}).status_code == 200          # other account: fine
    assert c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
                  json={"name": "x", "scopes": ["god"]}).status_code == 400
    assert c.post("/api/v1/admin/accounts/ghost/tokens", headers=AUTH,
                  json={"name": "x"}).status_code == 404
    # list is metadata only -- never the secret
    toks = c.get("/api/v1/admin/accounts/acctA/tokens", headers=AUTH).json()["tokens"]
    assert len(toks) == 4 and all("token" not in t for t in toks)
    ops = next(x for x in toks if x["name"] == "ops")["token_hash"]
    assert c.post("/api/v1/admin/tokens/%s/revoke" % ops, headers=AUTH).status_code == 200
    assert c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
                  json={"name": "ops"}).status_code == 200          # name freed by the revoke
    assert c.get("/api/v1/admin/accounts/ghost/tokens", headers=AUTH).status_code == 404
    # revoke
    assert c.post("/api/v1/admin/tokens/%s/revoke" % th, headers=AUTH).json()["revoked"] is True
    assert store.get_token(th)["revoked"] == 1
    assert [(e["action"], e["data"]["name"]) for e in store.read_audit(account_id="acctA")
            if e["action"] == "token.revoke" and e["entity_id"] == th] \
        == [("token.revoke", "ci")]                              # also under the token's account
    assert c.post("/api/v1/admin/tokens/ghosthash/revoke", headers=AUTH).status_code == 404


def test_token_rotate_api(tmp_path):
    app, store = _app(tmp_path, scopes=("accounts",))
    store.add_account(created_by="ci", account_id="acctA", name="A")
    c = TestClient(app)
    th = c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
                json={"name": "ci", "scopes": ["manage"]}).json()["token_hash"]
    new = c.post("/api/v1/admin/tokens/%s/rotate" % th, headers=AUTH,
                 json={"actor": "kwabena"}).json()
    rot = [e for e in store.read_audit(account_id="acctA") if e["action"] == "token.rotate"][-1]
    assert rot["actor"] == "kwabena" and rot["data"]["via"] == "ci"
    assert new["token"] and new["scopes"] == ["manage", "observe"] and new["account_id"] == "acctA"
    assert new["token_hash"] != th
    assert store.get_token(th)["revoked"] == 1                  # old revoked
    assert store.get_token(new["token_hash"])["revoked"] == 0   # replacement live
    assert c.post("/api/v1/admin/tokens/ghost/rotate", headers=AUTH).status_code == 404
    # two rotations at once: both read it live, one revokes it, and only that one mints
    live = new["token_hash"]
    store.revoke_token(live)
    seen = store.get_token
    store.get_token = lambda h: dict(seen(h), revoked=0)
    assert c.post("/api/v1/admin/tokens/%s/rotate" % live, headers=AUTH).status_code == 409
    store.get_token = seen
    assert len(store.list_tokens("acctA")) == 2                 # the old one and its replacement
    # a rotation that fails hands nothing over, so the token it would have replaced stands
    th2 = c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
                 json={"name": "ci2", "scopes": ["manage"]}).json()["token_hash"]
    audit = store.append_audit

    def broken(**kw):
        raise RuntimeError("no audit")
    store.append_audit = broken
    with pytest.raises(RuntimeError):
        c.post("/api/v1/admin/tokens/%s/rotate" % th2, headers=AUTH)
    store.append_audit = audit
    assert store.get_token(th2)["revoked"] == 0


def test_account_lifecycle_api(tmp_path):
    app, store = _app(tmp_path, scopes=("accounts",))
    store.add_account(created_by="ci", account_id="acctA", name="A")
    c = TestClient(app)
    # rename
    assert c.patch("/api/v1/admin/accounts/acctA", headers=AUTH,
                   json={"name": "Renamed"}).json()["name"] == "Renamed"
    assert store.get_account("acctA")["name"] == "Renamed"
    assert c.patch("/api/v1/admin/accounts/ghost", headers=AUTH, json={"name": "x"}).status_code == 404
    # deactivate -> revokes the account's tokens + flips active; then no mint (issue/rotate -> 409)
    th = c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH, json={"name": "ci"}).json()["token_hash"]
    d = c.post("/api/v1/admin/accounts/acctA/deactivate", headers=AUTH,
               json={"actor": "kwabena@openmv.io"}).json()
    assert d["active"] is False and d["tokens_revoked"] == 1
    # who ended the tenant, not just which credential made the call. A console drives
    # this with an operator token, and after the tenant's own rows are gone this log is
    # the only place the answer survives.
    ended = next(e for e in store.read_audit() if e["action"] == "account.deactivate")
    assert ended["actor"] == "kwabena@openmv.io" and ended["data"]["via"] == "ci"
    assert store.get_token(th)["revoked"] == 1 and store.get_account("acctA")["active"] == 0
    assert c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
                  json={"name": "x"}).status_code == 409
    assert c.post("/api/v1/admin/tokens/%s/rotate" % th, headers=AUTH).status_code == 409
    # activate -> minting works again
    assert c.post("/api/v1/admin/accounts/acctA/activate", headers=AUTH).json()["active"] is True
    assert c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
                  json={"name": "y"}).status_code == 200
    assert c.post("/api/v1/admin/accounts/ghost/deactivate", headers=AUTH).status_code == 404
    assert c.post("/api/v1/admin/accounts/ghost/activate", headers=AUTH).status_code == 404


def test_a_token_minted_while_its_account_is_deactivated_does_not_work(tmp_path):
    """Issue checked the account was active and then minted; a deactivate landing between
    the two revoked every token there was, and the new one, minted after, worked."""
    app, store = _app(tmp_path, scopes=("accounts",))
    store.add_account(created_by="ci", account_id="acctA", name="A")
    c = TestClient(app)
    in_use = store.token_name_in_use

    def deactivated_meanwhile(*a, **k):
        out = in_use(*a, **k)
        assert c.post("/api/v1/admin/accounts/acctA/deactivate", headers=AUTH).status_code == 200
        return out
    store.token_name_in_use = deactivated_meanwhile
    r = c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
               json={"name": "late", "scopes": ["observe"]})
    store.token_name_in_use = in_use
    assert r.status_code == 409 and "token" not in r.json()
    # ...and the one it made is revoked, so reactivating the account does not revive it
    assert c.post("/api/v1/admin/accounts/acctA/activate", headers=AUTH).status_code == 200
    late = [t for t in store.list_tokens(account_id="acctA") if t["name"] == "late"]
    assert len(late) == 1 and late[0]["revoked"]


def test_a_rotate_that_meets_a_deactivate_does_not_put_the_leaked_token_back(tmp_path):
    """Rotate revoked the old token, a deactivate landed, the replacement was refused, and
    rotate's undo un-revoked the old one: reactivating the account let the leaked token in."""
    app, store = _app(tmp_path, scopes=("accounts",))
    store.add_account(created_by="ci", account_id="acctA", name="A")
    c = TestClient(app)
    issued = c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
                    json={"name": "leaky", "scopes": ["manage"]}).json()
    old, secret = issued["token_hash"], issued["token"]
    revoke = store.revoke_token

    def deactivated_meanwhile(h):
        out = revoke(h)
        if h == old:
            store.revoke_token = revoke
            assert c.post("/api/v1/admin/accounts/acctA/deactivate",
                          headers=AUTH).status_code == 200
        return out
    store.revoke_token = deactivated_meanwhile
    assert c.post("/api/v1/admin/tokens/%s/rotate" % old, headers=AUTH).status_code == 409
    store.revoke_token = revoke
    assert c.post("/api/v1/admin/accounts/acctA/activate", headers=AUTH).status_code == 200
    assert store.get_token(old)["revoked"]
    assert c.get("/api/v1/admin/devices",
                 headers={"Authorization": "Bearer " + secret}).status_code == 401
    # an undo with the account still active puts it back, as before
    store.revoke_token(old)
    store.restore_token(old)
    assert not store.get_token(old)["revoked"]


def test_account_name_validation_api(tmp_path):
    app, store = _app(tmp_path, scopes=("accounts",))
    c = TestClient(app)
    assert c.post("/api/v1/admin/accounts", headers=AUTH, json={"name": "  "}).status_code == 400
    assert c.post("/api/v1/admin/accounts", headers=AUTH, json={"name": "DroneCo"}).status_code == 200
    assert c.post("/api/v1/admin/accounts", headers=AUTH,       # case-insensitive dup
                  json={"name": "droneco"}).status_code == 409
    store.add_account(created_by="ci", account_id="acctX", name="LockCo")
    assert c.patch("/api/v1/admin/accounts/acctX", headers=AUTH, json={"name": " "}).status_code == 400
    assert c.patch("/api/v1/admin/accounts/acctX", headers=AUTH,
                   json={"name": "DroneCo"}).status_code == 409
    assert c.patch("/api/v1/admin/accounts/acctX", headers=AUTH,   # renaming to its own name is fine
                   json={"name": "LockCo"}).status_code == 200


def test_token_management_needs_accounts_scope(tmp_path):
    # a worker token (manage) must NOT mint/list/revoke/rotate -> a stolen worker token is a dead end
    app, store = _app(tmp_path, scopes=("manage", "observe"))
    store.add_account(created_by="ci", account_id="acctA", name="A")
    c = TestClient(app)
    assert c.post("/api/v1/admin/accounts/acctA/tokens", headers=AUTH,
                  json={"name": "x"}).status_code == 403
    assert c.get("/api/v1/admin/accounts/acctA/tokens", headers=AUTH).status_code == 403
    assert c.post("/api/v1/admin/tokens/h/revoke", headers=AUTH).status_code == 403
    assert c.post("/api/v1/admin/tokens/h/rotate", headers=AUTH).status_code == 403


def test_devices_cohort_filter_and_paging(tmp_path):
    app, store = _app(tmp_path)
    for i in range(3):
        store.upsert_device(device_id="d%d" % i, product_id=BID, cohort="beta")
    store.upsert_device(device_id="x", product_id=BID, cohort="__default__")
    c = TestClient(app)
    beta = c.get("/api/v1/admin/devices?cohort=beta", headers=AUTH).json()["devices"]
    assert {d["device_id"] for d in beta} == {"d0", "d1", "d2"}     # cohort filter
    assert len(c.get("/api/v1/admin/devices?limit=2", headers=AUTH).json()["devices"]) == 2
    assert len(c.get("/api/v1/admin/devices?limit=2&offset=2",     # 4 total -> 2 left on page 2
                     headers=AUTH).json()["devices"]) == 2


def test_release_image_is_retained_and_downloadable(tmp_path):
    """Retention is what makes multi-base deltas practical. A delta must be named in the
    SIGNED manifest and the server never holds signing keys, so it can never build one itself
    -- the maker does, locally, and therefore needs the OLD images. Keeping them server-side
    means a build machine does not have to hoard artifacts for every version in the field."""
    app, store = _app(tmp_path)
    storage = app.state.storage
    storage.put("image/rel1", b"OLD-IMAGE-BYTES", "application/gzip")
    store.add_release(release_id="rel1", product_id=BID, product="P", version="1.0.0",
                      payload_version=0x01000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=15, representations=[{"format": "full", "url": "x.img.gz",
                                                       "size": 15}],
                      manifest_key="m/rel1", image_key="image/rel1")
    r = TestClient(app).get("/api/v1/admin/releases/rel1/image", headers=AUTH)
    assert r.status_code == 200 and r.content == b"OLD-IMAGE-BYTES"
    assert r.headers["content-type"] == "application/gzip"


def test_release_image_404s_when_not_retained(tmp_path):
    app, store = _app(tmp_path)
    store.add_release(release_id="rel1", product_id=BID, product="P", version="1.0.0",
                      payload_version=0x01000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=1, representations=[{"format": "full", "url": "x.img.gz",
                                                      "size": 1}],
                      manifest_key="m/rel1", image_key="image/gone")
    r = TestClient(app).get("/api/v1/admin/releases/rel1/image", headers=AUTH)
    assert r.status_code == 404 and "no longer retained" in r.json()["detail"]
    # ...and an unknown release is a plain 404, indistinguishable from another account's
    assert TestClient(app).get("/api/v1/admin/releases/nope/image",
                               headers=AUTH).status_code == 404


def _seeded_release(app, store, *, release_id="rel1", deltas=()):
    storage = app.state.storage
    storage.put("m/%s" % release_id, b"MANIFEST", "application/octet-stream")
    storage.put("i/%s" % release_id, b"IMAGE", "application/gzip")
    reps = [{"format": "full", "url": "x-ota.img.gz", "size": 5}]
    for name in deltas:
        storage.put("artifacts/%s/%s" % (release_id, name), b"PATCH", "application/gzip")
        reps.append({"format": "ocdl", "url": name, "size": 1, "base_payload_version": 1})
    store.add_release(release_id=release_id, product_id=BID, product="P", version="1.0.0",
                      payload_version=0x01000000, min_platform_version=0,
                      image_sha256="ab" * 32, image_size=5, representations=reps,
                      manifest_key="m/%s" % release_id, image_key="i/%s" % release_id)
    return storage






def test_fleet_devices_audit(tmp_path):
    app, store = _app(tmp_path)
    store.upsert_device(device_id="d1", product_id=BID, board="OPENMV_N6", current_version="1.0.0",
                        slot="A", confirmed=1, fallback_payload_version=0x01000000)
    store.append_audit(actor="ci", action="release.publish", entity_type="release", entity_id="r1")
    c = TestClient(app)
    assert c.get("/api/v1/admin/fleet", headers=AUTH).json()["total"] == 1
    dev = c.get("/api/v1/admin/devices", headers=AUTH).json()["devices"][0]
    assert dev["device_id"] == "d1"
    # the packed number is what the store keeps; a READER gets it decoded, so nobody has to
    # work out that 16777216 means 1.0.0 to answer "what would this device fall back to"
    assert dev["fallback_payload_version"] == 0x01000000 and dev["fallback_version"] == "1.0.0"
    assert (dev["stub_version"], dev["stub_reason"]) == (None, None)   # no stub boot recorded
    assert dev["firmware_updates"] is True        # ...but the N6 has one: firmware releases reach it
    events = c.get("/api/v1/admin/audit", headers=AUTH).json()["events"]
    assert events[0]["action"] == "release.publish"


def test_device_row_carries_the_boot_stub(tmp_path):
    """A stub board's row says which stub installed its firmware and why -- the one fact an
    operator needs to know which cameras a release with a min_stub can reach."""
    app, store = _app(tmp_path)
    store.upsert_device(device_id="d1", product_id=BID, board="OPENMV_N6", current_version="1.0.0",
                        stub=(1, "reverted"))
    c = TestClient(app)
    dev = c.get("/api/v1/admin/devices/d1", headers=AUTH).json()
    assert (dev["stub_version"], dev["stub_reason"]) == (1, "reverted")


def test_fleet_breakdowns_and_cohort_filter(tmp_path):
    """The account view structures itself: device counts per product and per cohort ride
    in every summary, and ?cohort= scopes the whole summary to one rollout's audience."""
    app, store = _app(tmp_path)
    store.upsert_device(device_id="a1", product_id=BID, cohort="beta", current_version="1.2.0")
    store.upsert_device(device_id="a2", product_id=BID, cohort="__default__",
                        current_version="1.1.0")
    store.upsert_device(device_id="b1", product_id=BID + 1, cohort="beta",
                        current_version="3.0.0")
    c = TestClient(app)
    body = c.get("/api/v1/admin/fleet", headers=AUTH).json()
    # the dashboard shape: every breakdown nests under its product -- version strings
    # and cohort composition only mean anything within one
    assert body["total"] == 3
    assert body["products"][str(BID)]["by_cohort"] == {"beta": 1, "__default__": 1}
    assert body["products"][str(BID)]["by_version"] == {"1.2.0": 1, "1.1.0": 1}
    assert body["products"][str(BID + 1)] == {
        "total": 1, "by_version": {"3.0.0": 1}, "by_fallback": {"unknown": 1},
        "by_cohort": {"beta": 1}, "releases": {}, "fell_back": 0, "unconfirmed": 0,
        "up_to_date": 0, "measured": 0}
    scoped = c.get("/api/v1/admin/fleet?cohort=beta&product_id=%d" % BID, headers=AUTH).json()
    assert scoped["total"] == 1
    assert scoped["products"][str(BID)]["by_version"] == {"1.2.0": 1}
    assert scoped["products"][str(BID)]["by_cohort"] == {"beta": 1}


def test_fleet_summary_reports_exposure_not_slot_names(tmp_path):
    """What an operator watching a rollout needs: who fell back, who is still unproven, and
    what the fleet would fall back TO. A slot NAME answers none of those under A/B."""
    app, store = _app(tmp_path)
    store.upsert_device(device_id="ok", product_id=BID, current_version="1.1.0", slot="B",
                        confirmed=1, fallback_payload_version=0x01000000)
    store.upsert_device(device_id="trial", product_id=BID, current_version="1.1.0", slot="A",
                        confirmed=0, fallback_payload_version=0x01000000)
    store.upsert_device(device_id="back", product_id=BID, current_version="1.0.0", slot="B",
                        confirmed=1, fallback_reason="A:body-sha")
    fs = TestClient(app).get("/api/v1/admin/fleet", headers=AUTH).json()
    assert fs["total"] == 3 and fs["fell_back"] == 1 and fs["unconfirmed"] == 1
    prod = fs["products"][str(BID)]
    # decoded, and a device that did not report its slots reads as "unknown" -- never as 0.0.0
    assert prod["by_fallback"] == {"1.0.0": 2, "unknown": 1}
    assert prod["by_version"] == {"1.1.0": 2, "1.0.0": 1}


def test_fleet_summary_counts_adoption_per_product_and_account_wide(tmp_path):
    """Adoption is COUNTED HERE, not derived by the caller: by_version is keyed by version
    string, and "2.0.0" vs "10.0.0" cannot be compared as text. Each product measures against
    its OWN newest release (five products have five version histories), and the top level
    carries the sum so a dashboard reads fleet adoption in one call."""
    app, store = _app(tmp_path)
    for rid, ver, pv in (("old", "1.0.0", 0x01000000), ("new", "2.0.0", 0x02000000)):
        store.add_release(release_id=rid, product_id=BID, product="P", version=ver,
                          payload_version=pv, min_platform_version=0, image_sha256="ab" * 32,
                          image_size=1, representations=[], manifest_key="m/" + rid,
                          image_key="i/" + rid)
    store.upsert_device(device_id="cur", product_id=BID, current_version="2.0.0",
                        current_payload_version=0x02000000)
    store.upsert_device(device_id="ahead", product_id=BID, current_version="2.1.0",
                        current_payload_version=0x02010000)   # past it: still up to date
    store.upsert_device(device_id="behind", product_id=BID, current_version="1.0.0",
                        current_payload_version=0x01000000)
    # a product with devices but nothing published yet: nothing to be up to date WITH
    store.upsert_device(device_id="unpub", product_id=BID + 1, current_version="9.9.9",
                        current_payload_version=0x09090900)
    body = TestClient(app).get("/api/v1/admin/fleet", headers=AUTH).json()
    assert body["products"][str(BID)]["up_to_date"] == 2
    assert body["products"][str(BID + 1)]["up_to_date"] == 0
    assert body["total"] == 4 and body["up_to_date"] == 2
    # the unpublished product's device is OUTSIDE the ratio: 2 of the 3 measured, not
    # 2 of 4. Nothing published means nothing to be behind of.
    assert body["measured"] == 3
    assert body["products"][str(BID)]["measured"] == 3
    assert body["products"][str(BID + 1)]["measured"] == 0
    # the two halves of that ratio are device filters too, so a dashboard's bar can be
    # clicked: behind + up_to_date partition exactly the `measured` devices, and the
    # unpublished product's device is in neither
    g = lambda **kw: TestClient(app).get(  # noqa: E731 - one-line query helper
        "/api/v1/admin/devices", headers=AUTH, params=kw).json()
    assert g(behind=True)["total"] == 1
    assert g(up_to_date=True)["total"] == 2
    assert {d["device_id"] for d in g(behind=True)["devices"]} == {"behind"}
    assert {d["device_id"] for d in g(up_to_date=True)["devices"]} == {"cur", "ahead"}
    # totals: the same four numbers without shipping a breakdown per product. An account
    # with thousands of products would otherwise send all of them to render an overview.
    only = TestClient(app).get("/api/v1/admin/fleet?totals=true", headers=AUTH).json()
    assert only == {"total": 4, "fell_back": 0, "unconfirmed": 0, "up_to_date": 2,
                    "measured": 3, "products": {}}


def test_activity_groups_a_burst_instead_of_being_buried_by_it(tmp_path):
    """Onboarding a fleet writes one audit row per device. A tail of the log is then
    that one act repeated, however deep you page, and everything before it is out of
    view. Grouped, it is one row carrying its count, and the rest is still there."""
    app, store = _app(tmp_path)
    # nothing has happened yet: an empty log is an empty panel, not an error
    assert TestClient(app).get("/api/v1/admin/activity", headers=AUTH).json() == {"events": []}
    store.append_audit(actor="ci", action="release.publish", entity_type="release",
                       entity_id="rel_a")
    for i in range(40):                                   # the burst, newest in the log
        store.append_audit(actor="kwabena", action="cohort.assign", entity_type="cohort",
                           entity_id="beta", data={"device_ids": ["d%d" % i]})
    store.append_audit(actor="scheduler", action="advisory.scan", entity_type="release",
                       entity_id="rel_a")
    c = TestClient(app)
    events = c.get("/api/v1/admin/activity", headers=AUTH).json()["events"]
    assert [(e["action"], e["count"]) for e in events] == [
        ("advisory.scan", 1), ("cohort.assign", 40), ("release.publish", 1)]
    # the row carried is the group's NEWEST, with its data intact
    burst = events[1]
    assert burst["data"] == {"device_ids": ["d39"]} and burst["actor"] == "kwabena"
    # the periodic scan can be left out, and the same actor doing two things is two rows
    quiet = c.get("/api/v1/admin/activity?action_not=advisory.scan", headers=AUTH).json()
    assert [e["action"] for e in quiet["events"]] == ["cohort.assign", "release.publish"]
    assert c.get("/api/v1/admin/activity?limit=1", headers=AUTH).json()["events"][0][
        "action"] == "advisory.scan"
    assert c.get("/api/v1/admin/activity?limit=0", headers=AUTH).status_code == 422


def test_fleet_installs_is_a_zero_filled_series_oldest_first(tmp_path):
    """Whether updates are LANDING, which no other read answers. Every day in the
    window comes back so the caller draws the series as given: a quiet day is a zero
    column, not a missing one that shortens the chart."""
    app, store = _app(tmp_path)
    for d in ("a", "b", "c"):                     # the rows the series is about
        store.upsert_device(device_id=d, product_id=BID, current_version="1.0.0")
    store.record_deployment(device_id="a", release_id="r1", product_id=BID, status="installed")
    store.record_deployment(device_id="b", release_id="r1", product_id=BID, status="installed")
    store.record_deployment(device_id="c", release_id="r1", product_id=BID, status="failed")
    c = TestClient(app)
    body = c.get("/api/v1/admin/fleet/installs?days=7", headers=AUTH).json()
    assert len(body["days"]) == 7
    assert [d["day"] for d in body["days"]] == sorted(d["day"] for d in body["days"])
    assert body["installed"] == 2 and body["failed"] == 1
    today = body["days"][-1]                      # recorded now: the newest column
    assert today["installed"] == 2 and today["failed"] == 1
    assert sum(d["installed"] + d["failed"] for d in body["days"][:-1]) == 0
    # and each column is a LIST: the same day, as devices
    import datetime
    day = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    devs = c.get("/api/v1/admin/devices?installed_on=" + day, headers=AUTH).json()
    assert {d["device_id"] for d in devs["devices"]} == {"a", "b"} and devs["total"] == 2
    bad = c.get("/api/v1/admin/devices?failed_on=" + day, headers=AUTH).json()
    assert {d["device_id"] for d in bad["devices"]} == {"c"}
    assert c.get("/api/v1/admin/devices?installed_on=1999-01-01", headers=AUTH).json()["total"] == 0
    # the window is the caller's, within bounds the server states
    assert len(c.get("/api/v1/admin/fleet/installs?days=1", headers=AUTH).json()["days"]) == 1
    assert c.get("/api/v1/admin/fleet/installs?days=0", headers=AUTH).status_code == 422
    assert c.get("/api/v1/admin/fleet/installs?days=91", headers=AUTH).status_code == 422
    # and it is scoped to the product when asked
    assert c.get("/api/v1/admin/fleet/installs?product_id=%d" % (BID + 1),
                 headers=AUTH).json()["installed"] == 0


# --- account isolation (adversarial: B must never see or touch A's data) --------------------

def _two_accounts(tmp_path):
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    for acc in ("acctA", "acctB"):
        store.add_account(acc, acc)
        store.add_token(hash_token("tok" + acc[-1]), acc,
                        ["publish", "manage", "observe"], account_id=acc)
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t"),
                     metastore=store, storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     verifier=_Verifier())
    return app, store


def _seed_for(store, account, rid, pv=0x02000000):
    store.add_release(release_id=rid, product_id=BID, product="P", version="2.0.0",
                      payload_version=pv, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=10, representations=[{"format": "full", "url": "x.img.gz",
                                                       "size": 9}],
                      manifest_key="m/%s" % rid, image_key="i/%s" % rid, account_id=account)


A = {"Authorization": "Bearer tokA"}
B = {"Authorization": "Bearer tokB"}


def test_admin_bind_device_override_and_no_theft(tmp_path):
    app, store = _two_accounts(tmp_path)
    c = TestClient(app)
    # A claims a device currently in B's fleet -> admin binding + the devices row syncs immediately
    store.upsert_device(device_id="d1", product_id=BID, account_id="acctB")
    assert c.post("/api/v1/admin/devices/d1/account", headers=A).json()["account_id"] == "acctA"
    assert store.device_account("d1") == {"account_id": "acctA", "source": "admin"}
    assert store.get_device("d1")["account_id"] == "acctA"         # row synced, not waiting for check-in
    assert c.get("/api/v1/admin/devices", headers=B).json()["devices"] == []   # B no longer sees it
    # A recovers a device wrongly *learned* onto acctB (learned is overridable)
    store.bind_device_account("d2", "acctB", source="learned")
    assert c.post("/api/v1/admin/devices/d2/account", headers=A).status_code == 200
    assert store.device_account("d2")["account_id"] == "acctA"
    # but B cannot STEAL a device A has admin-bound -> 404, and the binding is untouched
    assert c.post("/api/v1/admin/devices/d1/account", headers=B).status_code == 404
    assert store.device_account("d1")["account_id"] == "acctA"
    assert any(e["action"] == "device.bind"
               for e in c.get("/api/v1/admin/audit", headers=A).json()["events"])


def test_injected_website_auth_scopes_by_account(tmp_path):
    # the website injects its own admin_auth that resolves identity -> account; the scoping must
    # honor whatever account that Principal carries (the hosted path, no admin_tokens rows).
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    store.upsert_device(device_id="dz", product_id=BID, account_id="acctZ")
    store.upsert_device(device_id="dq", product_id=BID, account_id="acctQ")

    class WebsiteAuth:
        def authenticate(self, authorization):
            from openmv_ota.server.auth import Principal
            return Principal(name="web-user", scopes=["observe"], account_id="acctZ")

    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t"),
                     metastore=store, storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     verifier=_Verifier(), admin_auth=WebsiteAuth())
    devs = TestClient(app).get("/api/v1/admin/devices", headers={"Authorization": "x"}).json()["devices"]
    assert [d["device_id"] for d in devs] == ["dz"]           # only acctZ, as the injected auth said


def test_account_isolation(tmp_path):
    app, store = _two_accounts(tmp_path)
    _seed_for(store, "acctA", "relA")
    _seed_for(store, "acctB", "relB")
    store.upsert_device(device_id="dA", product_id=BID, account_id="acctA")
    store.upsert_device(device_id="dB", product_id=BID, account_id="acctB")
    c = TestClient(app)

    # reads are scoped: A sees only its own device + fleet count
    assert [d["device_id"] for d in c.get("/api/v1/admin/devices", headers=A).json()["devices"]] == ["dA"]
    assert c.get("/api/v1/admin/fleet", headers=A).json()["total"] == 1

    # A creates a rollout on its release; B can neither see nor touch it (404, not 403 -> no leak)
    roA = c.post("/api/v1/admin/rollouts", headers=A,
                 json={"release_id": "relA", "percent": 5}).json()["rollout_id"]
    assert c.get("/api/v1/admin/rollouts", headers=B).json()["rollouts"] == []
    assert c.get("/api/v1/admin/rollouts/%s/status" % roA, headers=B).status_code == 404
    assert c.patch("/api/v1/admin/rollouts/%s" % roA, headers=B, json={"percent": 50}).status_code == 404
    assert c.post("/api/v1/admin/rollouts/%s/stop" % roA, headers=B).status_code == 404

    # B cannot roll out, or pin its cohort to, A's release
    assert c.post("/api/v1/admin/rollouts", headers=B,
                  json={"release_id": "relA", "percent": 5}).status_code == 404
    assert c.post("/api/v1/admin/cohorts/pin", headers=B,
                  json={"product_id": BID, "cohort": "beta", "release_id": "relA"}).status_code == 404

    # B cannot pin or reassign A's device
    assert c.patch("/api/v1/admin/devices/dA/pin", headers=B,
                   json={"release_id": None}).status_code == 404
    assert c.post("/api/v1/admin/cohorts/assign", headers=B,
                  json={"cohort": "beta", "device_ids": ["dA"]}).json()["assigned"] == 0

    # audit is per-account: B sees only its OWN events (its cohort.assign), never A's rollout.create
    b_events = c.get("/api/v1/admin/audit", headers=B).json()["events"]
    assert b_events and all(e["action"] != "rollout.create" for e in b_events)
    assert any(e["action"] == "rollout.create" for e in
               c.get("/api/v1/admin/audit", headers=A).json()["events"])


# --- viewer grants: the dashboard's issuer ---------------------------------------------------

def _live_app(tmp_path, scopes=("manage", "observe")):
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    store.add_token(hash_token("admintok"), "ci", list(scopes))
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t",
                                    live_relay_url="https://live.test",
                                    live_token_secret="s3cret",
                                    datalake_url="https://data.test",
                                    datalake_token_secret="dl-s3cret"),
                     metastore=store, storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     verifier=_Verifier())
    return app, store


def _seed_device(store, device_id="dev1", account_id="", streams="0,thermal"):
    store.upsert_device(device_id=device_id, product_id=BID, board="B",
                        account_id=account_id, streams=streams.split(","))
    return device_id


def test_product_viewer_grant_opens_a_products_data(tmp_path):
    """One credential for a product's data across all its devices: the datalake's
    product token and its two URLs. Only the account's own products; a server without
    a datalake says so."""
    app, store = _live_app(tmp_path)
    _seed_device(store)
    c = TestClient(app)
    r = c.post("/api/v1/admin/products/%d/viewer-grant" % BID, headers=AUTH)
    assert r.status_code == 200
    dl = r.json()["datalake"]
    assert dl["topics_url"] == "https://data.test/api/v1/products/default/%d/topics" % BID
    assert dl["series_url"].endswith("/products/default/%d/series" % BID)
    assert dl["token"] and dl["expires_in_s"] == r.json()["expires_in_s"] > 0
    assert c.post("/api/v1/admin/products/999/viewer-grant", headers=AUTH).status_code == 404
    app2, store2 = _app(_mk(tmp_path, "plain"))
    _seed_device(store2)
    assert TestClient(app2).post("/api/v1/admin/products/%d/viewer-grant" % BID,
                                 headers=AUTH).status_code == 503


def _mk(tmp_path, name):
    d = tmp_path / name
    d.mkdir()
    return d


def test_viewer_grant_returns_watch_and_read_urls(tmp_path):
    app, store = _live_app(tmp_path)
    _seed_device(store)
    store.bind_device_account("dev1", "", source="learned")
    r = TestClient(app).post("/api/v1/admin/devices/dev1/viewer-grant", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert set(body["streams"]) == {"0", "thermal"}      # persisted at check-in
    assert body["streams"]["0"]["watch_url"].startswith("wss://live.test/watch/dev1/0?token=")
    assert body["datalake"]["topics_url"] == "https://data.test/api/v1/devices/default/*/dev1/topics"
    assert body["token"] and body["datalake"]["token"] != body["token"]


def test_a_viewer_grant_names_the_credential_it_was_minted_for(tmp_path):
    """The relay holds a member's viewers to a few per room: every grant one token mints names
    the same member, so a fresh grant a second is still one member; another token is another."""
    from openmv_ota.server import live as live_mod
    app, store = _live_app(tmp_path)
    _seed_device(store)
    store.bind_device_account("dev1", "", source="learned")
    store.add_token(hash_token("second"), "s", ["observe"])
    c = TestClient(app)
    mine = [c.post("/api/v1/admin/devices/dev1/viewer-grant", headers=AUTH).json()["token"]
            for _ in range(2)]
    other = c.post("/api/v1/admin/devices/dev1/viewer-grant",
                   headers={"Authorization": "Bearer second"}).json()["token"]
    assert {t.split(".")[1] for t in mine} == {live_mod.member_of(hash_token("admintok"))}
    assert other.split(".")[1] == live_mod.member_of(hash_token("second")) != mine[0].split(".")[1]
    # the batch call names it too
    batch = c.post("/api/v1/admin/devices/viewer-grants", headers=AUTH,
                   json={"device_ids": ["dev1"]}).json()["grants"]["dev1"]["token"]
    assert batch.split(".")[1] == mine[0].split(".")[1]


def test_a_device_grant_reads_under_the_product_the_camera_is_in(tmp_path):
    """A camera moved to another product keeps its id: a grant for the id under the account
    read what it sent under the product it left, to a token limited to the one it is in. A
    token for the whole account reads all of it (every product's: the account's data)."""
    app, store = _live_app(tmp_path)
    _seed_device(store)
    store.bind_device_account("dev1", "", source="learned")
    store.add_token(hash_token("limited"), "p8", ["observe"], products=[8])
    c = TestClient(app)
    lim = {"Authorization": "Bearer limited"}
    assert c.post("/api/v1/admin/devices/dev1/viewer-grant", headers=lim).status_code == 404
    store.upsert_device(device_id="dev1", product_id=8, board="B", account_id="")   # moved
    lake = c.post("/api/v1/admin/devices/dev1/viewer-grant", headers=lim).json()["datalake"]
    assert lake["logs_url"] == "https://data.test/api/v1/devices/default/8/dev1/logs"
    lake = c.post("/api/v1/admin/devices/dev1/viewer-grant", headers=AUTH).json()["datalake"]
    assert lake["logs_url"] == "https://data.test/api/v1/devices/default/*/dev1/logs"


def test_viewer_grants_mint_a_page_in_one_call(tmp_path):
    """A dashboard drawing a hundred tiles should not make a hundred round trips. Each
    entry is what the single-device call would have returned; a device this credential
    may not view -- missing, bound elsewhere -- is null, and the page still renders."""
    app, store = _live_app(tmp_path)
    _seed_device(store)                                        # dev1, ours
    store.bind_device_account("dev1", "", source="learned")
    _seed_device(store, device_id="dev2", account_id="acct_other")
    store.bind_device_account("dev2", "acct_other", source="admin")
    c = TestClient(app)
    single = c.post("/api/v1/admin/devices/dev1/viewer-grant", headers=AUTH).json()
    r = c.post("/api/v1/admin/devices/viewer-grants", headers=AUTH,
               json={"device_ids": ["dev1", "dev2", "nope", "dev1"]})
    assert r.status_code == 200
    grants = r.json()["grants"]
    assert set(grants) == {"dev1", "dev2", "nope"}             # duplicates collapse
    assert grants["dev2"] is None and grants["nope"] is None   # not ours: no 404, no grant
    assert set(grants["dev1"]["streams"]) == set(single["streams"])
    assert grants["dev1"]["datalake"]["topics_url"] == single["datalake"]["topics_url"]
    # a page, not a fleet
    too_many = c.post("/api/v1/admin/devices/viewer-grants", headers=AUTH,
                      json={"device_ids": ["d%d" % i for i in range(101)]})
    assert too_many.status_code == 400
    # and a deployment with no live/viewing at all says so once, for the whole call
    plain, pstore = _app(_mk(tmp_path, "plain"))
    _seed_device(pstore)
    pstore.bind_device_account("dev1", "", source="learned")
    assert TestClient(plain).post("/api/v1/admin/devices/viewer-grants", headers=AUTH,
                                  json={"device_ids": ["dev1"]}).status_code == 503


def test_viewer_grant_needs_the_observe_scope(tmp_path):
    app, store = _live_app(tmp_path, scopes=("accounts",))     # off the ladder: no observe
    _seed_device(store)
    r = TestClient(app).post("/api/v1/admin/devices/dev1/viewer-grant", headers=AUTH)
    assert r.status_code == 403


def test_viewer_grant_hides_another_accounts_device_as_a_404(tmp_path):
    # a device that exists but isn't ours must be indistinguishable from one that
    # doesn't -- otherwise this endpoint enumerates the fleet
    app, store = _live_app(tmp_path)
    _seed_device(store, account_id="acct_other")
    store.bind_device_account("dev1", "acct_other", source="admin")
    r = TestClient(app).post("/api/v1/admin/devices/dev1/viewer-grant", headers=AUTH)
    assert r.status_code == 404
    missing = TestClient(app).post("/api/v1/admin/devices/nope/viewer-grant", headers=AUTH)
    assert missing.status_code == 404


def test_viewer_grant_uses_the_sticky_binding_not_the_reported_account(tmp_path):
    # a device reporting someone else's account (or a golden's blank one) must not
    # move ownership -- the binding is authoritative
    app, store = _live_app(tmp_path)
    _seed_device(store, account_id="acct_other")
    store.bind_device_account("dev1", "", source="admin")     # really ours
    r = TestClient(app).post("/api/v1/admin/devices/dev1/viewer-grant", headers=AUTH)
    assert r.status_code == 200


def test_viewer_grant_503s_when_live_is_not_configured(tmp_path):
    app, store = _app(tmp_path)                              # no relay configured
    _seed_device(store)
    store.bind_device_account("dev1", "", source="learned")
    r = TestClient(app).post("/api/v1/admin/devices/dev1/viewer-grant", headers=AUTH)
    assert r.status_code == 503


# --- single-resource reads (a UI's detail pages) ------------------------------------------------
# A UI can render a list from GET /devices and GET /releases, but a detail page had nothing to ask:
# it would have to page the list until the row appeared, which on a fleet with real history is a
# lot of requests to answer "show me this device".

def test_device_detail_matches_the_list_row(tmp_path):
    """Same shape as a list row -- including the decoded fallback_version -- so a UI can drive a
    list item and a detail page off ONE model instead of two that drift."""
    app, store = _app(tmp_path)
    store.upsert_device(device_id="d1", product_id=BID, board="OPENMV_N6", current_version="1.0.0",
                        slot="A", confirmed=1, fallback_payload_version=0x01000000)
    c = TestClient(app)
    one = c.get("/api/v1/admin/devices/d1", headers=AUTH).json()
    listed = c.get("/api/v1/admin/devices", headers=AUTH).json()["devices"][0]
    assert one == listed
    assert one["fallback_version"] == "1.0.0" and one["firmware_updates"] is True


def test_device_rows_say_whether_firmware_ever_reaches_them(tmp_path):
    """From the board table, not the camera: an H7's releases carry the app alone, a board
    the table does not know (or a row without one) is "no idea", never "no"."""
    from openmv_ota.server import admin as admin_mod
    assert admin_mod._firmware_updates("OPENMV4") is False
    assert admin_mod._firmware_updates("OPENMV_RT1060") is True
    assert admin_mod._firmware_updates("ARDUINO_NANO_33_BLE_SENSE") is None   # no OTA partition
    assert admin_mod._firmware_updates("NOT_A_BOARD") is None
    assert admin_mod._firmware_updates(None) is None and admin_mod._firmware_updates("") is None
    app, store = _app(tmp_path)
    store.upsert_device(device_id="h7", product_id=BID, board="OPENMV4", current_version="1.0.0")
    store.upsert_device(device_id="x", product_id=BID, board="B", current_version="1.0.0")
    c = TestClient(app)
    rows = {d["device_id"]: d for d in c.get("/api/v1/admin/devices", headers=AUTH).json()["devices"]}
    assert rows["h7"]["firmware_updates"] is False and rows["x"]["firmware_updates"] is None


def test_release_detail_returns_the_release(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    r = TestClient(app).get("/api/v1/admin/releases/rel1", headers=AUTH).json()
    assert r["release_id"] == "rel1" and r["version"] == "2.0.0"
    assert r["representations"][0]["format"] == "full"   # parsed, not the stored JSON string
    assert r["firmware"] is False                         # no stub floor: the app alone
    listed = TestClient(app).get("/api/v1/admin/releases", headers=AUTH).json()["releases"]
    assert [x["firmware"] for x in listed] == [False]
    from openmv_ota.server import admin as admin_mod
    assert admin_mod._with_contents([{"min_stub": 1}, {"min_stub": 0}, {}]) == [
        {"min_stub": 1, "firmware": True}, {"min_stub": 0, "firmware": False}, {"firmware": False}]


def test_detail_reads_need_observe_scope(tmp_path):
    app, store = _app(tmp_path, scopes=("accounts",))          # off the ladder: no observe
    store.upsert_device(device_id="d1", product_id=BID)
    _seed_release(store)
    c = TestClient(app)
    assert c.get("/api/v1/admin/devices/d1", headers=AUTH).status_code == 403
    assert c.get("/api/v1/admin/releases/rel1", headers=AUTH).status_code == 403


def test_detail_reads_hide_other_accounts_behind_404(tmp_path):
    """A missing row and another account's row must be indistinguishable, or the endpoint becomes
    a probe for which device ids exist."""
    app, store = _app(tmp_path)
    store.upsert_device(device_id="d1", product_id=BID)
    # what an admin rebind does: the authoritative binding AND the fleet-view column
    store.bind_device_account("d1", "someone-else", source="admin")
    store.set_device_account("d1", "someone-else")
    _seed_release(store, rid="theirs")
    store.execute("UPDATE releases SET account_id = ? WHERE release_id = ?",
                  ("someone-else", "theirs"))
    c = TestClient(app)
    assert c.get("/api/v1/admin/devices/d1", headers=AUTH).status_code == 404
    assert c.get("/api/v1/admin/releases/theirs", headers=AUTH).status_code == 404
    # ...and indistinguishable from a row that simply is not there
    assert c.get("/api/v1/admin/devices/nope", headers=AUTH).status_code == 404
    assert c.get("/api/v1/admin/releases/nope", headers=AUTH).status_code == 404


# --- pagination: uniform, bounded, and never silently truncating -------------------------------

def test_list_endpoints_are_bounded_by_default_and_report_the_total(tmp_path):
    """`/releases` and `/rollouts` used to default to NO limit while `/devices` capped at 100.

    Two problems in one: a caller had to remember which collection happened to be unbounded, and
    a fleet with thousands of releases returned all of them in a single response. Now every
    paginated list defaults to the same page size AND carries `total`, so a full page can be told
    apart from a truncated list -- without it, `limit=100` on 400 releases looks exactly like a
    fleet that has 100.
    """
    app, store = _app(tmp_path)
    for i in range(7):
        _seed_release(store, rid="rel%d" % i, pv=0x02000000 + i)
    c = TestClient(app)
    body = c.get("/api/v1/admin/releases?limit=3", headers=AUTH).json()
    assert len(body["releases"]) == 3, "the page is honoured"
    assert body["total"] == 7, "...and the caller can see what it is a page OF"
    # the default is a bound, not unlimited -- and so is the ceiling. Without one,
    # `?limit=100000000` builds a hundred million rows on a server every other fleet
    # shares, so one account's token is a denial of service for all of them.
    for path in ("releases", "rollouts", "devices", "products", "audit", "cohorts"):
        over = c.get(f"/api/v1/admin/{path}?limit=100000000", headers=AUTH)
        assert over.status_code == 422, path
    assert c.get("/api/v1/admin/releases?limit=1000", headers=AUTH).status_code == 200
    import inspect

    from openmv_ota.server import admin
    for fn in (admin.releases, admin.list_rollouts, admin.devices):
        assert inspect.signature(fn).parameters["limit"].default.default == admin._PAGE


def test_total_is_account_scoped_like_the_rows_it_counts(tmp_path):
    """A `total` that ignored the account scope would leak the size of other tenants' fleets."""
    app, store = _app(tmp_path)
    _seed_release(store, rid="mine")
    _seed_release(store, rid="theirs")
    store.execute("UPDATE releases SET account_id = ? WHERE release_id = ?", ("other", "theirs"))
    body = TestClient(app).get("/api/v1/admin/releases", headers=AUTH).json()
    assert [r["release_id"] for r in body["releases"]] == ["mine"]
    assert body["total"] == 1, "counts what this caller may see, not the table"


def test_fleet_bases_names_the_bytes_a_release_must_cover(tmp_path):
    """The release-planning read behind `build ota-romfs --delta-fleet`: distinct
    (version, body_sha256) with device counts, versions decoded for the reader."""
    app, store = _app(tmp_path)
    store.upsert_device(device_id="d1", product_id=BID, current_payload_version=0x01000000,
                        body_sha256="aa" * 32)
    store.upsert_device(device_id="d2", product_id=BID, current_payload_version=0x01000000,
                        body_sha256="aa" * 32)
    store.upsert_device(device_id="d3", product_id=BID, current_payload_version=0x01000100)
    c = TestClient(app)
    bases = c.get("/api/v1/admin/fleet/bases", headers=AUTH,
                  params={"product_id": BID}).json()["bases"]
    assert bases[0] == {"payload_version": 0x01000000, "version": "1.0.0",
                        "body_sha256": "aa" * 32, "devices": 2}
    # the sha-less device is its own row: it can only take full images, and a reader
    # deserves to see that population rather than have it folded into a sha group
    assert {"payload_version": 0x01000100, "version": "1.0.1",
            "body_sha256": "", "devices": 1} in bases


def test_release_sbom_served_and_404s(tmp_path):
    app, store = _app(tmp_path)
    storage = app.state.storage
    store.add_release(release_id="rs", product_id=BID, product="P", version="1.0.0",
                      payload_version=1, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=1, representations=[], manifest_key="m", image_key="i",
                      sbom_key="sbom/rs/sbom.cdx.json")
    storage.put("sbom/rs/sbom.cdx.json", b'{"bomFormat": "CycloneDX"}', "application/json")
    store.add_release(release_id="nosbom", product_id=BID, product="P", version="1.0.1",
                      payload_version=2, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=1, representations=[], manifest_key="m", image_key="i")
    store.add_release(release_id="gone", product_id=BID, product="P", version="1.0.2",
                      payload_version=3, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=1, representations=[], manifest_key="m", image_key="i",
                      sbom_key="sbom/gone/sbom.cdx.json")   # row survives its bytes
    c = TestClient(app)
    r = c.get("/api/v1/admin/releases/rs/sbom", headers=AUTH)
    assert r.status_code == 200 and r.json()["bomFormat"] == "CycloneDX"
    assert c.get("/api/v1/admin/releases/nosbom/sbom", headers=AUTH).status_code == 404
    assert c.get("/api/v1/admin/releases/gone/sbom", headers=AUTH).status_code == 404


def test_account_delete_api_is_root_only_and_final(tmp_path, monkeypatch):
    """The API's one hard delete: a partner (accounts) credential cannot make it, an
    active account is refused, a deactivated one goes with everything it owned and its
    artifacts, the audit log keeps the history and names the person, and an artifact the
    storage would not release is counted rather than fatal."""
    from openmv_ota.server.storage import LocalArtifactStorage
    app, store = _app(tmp_path, scopes=("accounts.all",))
    store.add_account(created_by="ci", account_id="acctA", name="A")
    store.add_token(hash_token("partner"), "acme-platform", ["accounts"])
    store.add_release(release_id="relA", product_id=BID, product="P", version="2.0.0",
                      payload_version=2, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=3, representations=[{"format": "full", "url": "x.img.gz"}],
                      manifest_key="manifests/relA/manifest.bin", image_key="artifacts/relA/x.img.gz",
                      account_id="acctA")
    blobs = app.state.storage
    blobs.put("manifests/relA/manifest.bin", b"m", "application/octet-stream")
    blobs.put("artifacts/relA/x.img.gz", b"i", "application/gzip")
    c = TestClient(app)
    assert c.delete("/api/v1/admin/accounts/acctA",
                    headers={"Authorization": "Bearer partner"}).status_code == 403
    assert c.delete("/api/v1/admin/accounts/acctA", headers=AUTH).status_code == 409     # active
    assert c.post("/api/v1/admin/accounts/acctA/deactivate", headers=AUTH).status_code == 200
    from openmv_ota.server import admin as admin_mod
    logged = []
    monkeypatch.setattr(admin_mod.log, "exception", lambda msg, *a: logged.append(msg % a))
    real = LocalArtifactStorage.delete
    monkeypatch.setattr(LocalArtifactStorage, "delete",
                        lambda self, key: (_ for _ in ()).throw(OSError("no")) if key.endswith("manifest.bin") else real(self, key))
    r = c.request("DELETE", "/api/v1/admin/accounts/acctA", headers=AUTH,
                  json={"actor": "kwabena@openmv.io"})
    assert r.status_code == 200
    body = r.json()
    assert body["deleted"] and body["rows"]["releases"] == 1 and body["rows"]["accounts"] == 1
    assert body["artifacts"] == 2 and body["artifacts_removed"] == 1
    # the orphan is named in the log -- with the rows gone, nothing else records it
    assert any("manifests/relA/manifest.bin" in m for m in logged)
    assert store.get_account("acctA") is None and store.get_release("relA") is None
    assert not blobs.exists("artifacts/relA/x.img.gz") and blobs.exists("manifests/relA/manifest.bin")
    gone = next(e for e in store.read_audit() if e["action"] == "account.delete")
    assert gone["actor"] == "kwabena@openmv.io" and gone["data"]["via"] == "ci"
    assert gone["data"]["rows"]["releases"] == 1 and gone["data"]["name"] == "A"
    assert c.delete("/api/v1/admin/accounts/acctA", headers=AUTH).status_code == 404


def test_create_rollout_with_stages_starts_at_stage_zero(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    r = TestClient(app).post("/api/v1/admin/rollouts", headers=AUTH,
                             json={"release_id": "rel1", "percent": 99,   # ignored when stages given
                                   "stages": [{"percent": 1, "min_soak": 3600, "min_attempted": 50},
                                              {"percent": 10}, {"percent": 100}]})
    assert r.status_code == 200
    body = r.json()
    assert body["percent"] == 1 and len(body["stages"]) == 3         # starts at stage 0, not 99
    ro = store.get_rollout(body["rollout_id"])
    assert ro["percent"] == 1 and ro["stage_index"] == 0 and ro["stage_entered_at"]
    import json as _json
    assert _json.loads(ro["stages"])[1]["percent"] == 10


def test_create_rollout_rejects_a_bad_ramp(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    r = TestClient(app).post("/api/v1/admin/rollouts", headers=AUTH,
                             json={"release_id": "rel1", "percent": 5,
                                   "stages": [{"percent": 10}, {"percent": 5}]})   # decreasing
    assert r.status_code == 400 and "decrease" in r.json()["detail"]


def test_create_rollout_needs_percent_or_stages(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    r = TestClient(app).post("/api/v1/admin/rollouts", headers=AUTH,
                             json={"release_id": "rel1"})            # neither percent nor stages
    assert r.status_code == 400 and "percent, stages or ramp" in r.json()["detail"]


def test_rollout_status_reports_ramp_progress(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    c = TestClient(app)
    rid = c.post("/api/v1/admin/rollouts", headers=AUTH,
                 json={"release_id": "rel1",
                       "stages": [{"percent": 1, "min_soak": 3600, "min_attempted": 50},
                                  {"percent": 10}, {"percent": 100}]}).json()["rollout_id"]
    store.update_rollout(rid, stage_index=1)                       # simulate an auto-raise to stage 1
    b = c.get("/api/v1/admin/rollouts/%s/status" % rid, headers=AUTH).json()
    assert isinstance(b["stages"], list) and len(b["stages"]) == 3  # parsed, not a JSON string
    assert b["ramp"]["stage"] == 1 and b["ramp"]["of"] == 3
    assert b["ramp"]["current"]["percent"] == 10 and b["ramp"]["next"]["percent"] == 100
    assert "stage_attempted_base" not in b and "stage_failures_base" not in b   # internals hidden
    store.update_rollout(rid, stage_index=2)                       # the final stage: no next
    last = c.get("/api/v1/admin/rollouts/%s/status" % rid, headers=AUTH).json()
    assert last["ramp"]["stage"] == 2 and last["ramp"]["next"] is None


def test_rollout_status_manual_rollout_has_no_ramp(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    c = TestClient(app)
    rid = c.post("/api/v1/admin/rollouts", headers=AUTH,
                 json={"release_id": "rel1", "percent": 5}).json()["rollout_id"]
    b = c.get("/api/v1/admin/rollouts/%s/status" % rid, headers=AUTH).json()
    assert b["ramp"] is None and b["stages"] == []                  # last stage of a manual rollout


def _ramp_rollout(c, stages=None):
    return c.post("/api/v1/admin/rollouts", headers=AUTH,
                  json={"release_id": "rel1",
                        "stages": stages or [{"percent": 5, "min_soak": 3600, "min_attempted": 10},
                                             {"percent": 25, "min_soak": 3600},
                                             {"percent": 50}, {"percent": 100}]}).json()["rollout_id"]


def test_rollout_status_reports_stage_progress_toward_its_gates(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    c = TestClient(app)
    rid = _ramp_rollout(c, [{"percent": 5, "min_soak": 3600, "min_attempted": 10,
                             "max_failure_rate": 0.2}, {"percent": 100}])
    store.update_rollout(rid, stage_attempted_base=2, stage_failures_base=1)
    store.bump_rollout(rid, attempted=6, failures=2)            # 4 attempts, 1 failure this stage
    p = c.get("/api/v1/admin/rollouts/%s/status" % rid, headers=AUTH).json()["ramp"]["progress"]
    assert p["attempted"] == 4 and p["failures"] == 1 and p["failure_rate"] == 0.25
    assert p["attempted_left"] == 6 and p["max_failure_rate"] == 0.2
    assert 3500 < p["soak_left_s"] <= 3600 and p["soaked_s"] < 100


def test_stage_progress_defaults_the_ceiling_and_reads_zero_rate_before_any_attempt(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    c = TestClient(app)
    rid = _ramp_rollout(c)
    p = c.get("/api/v1/admin/rollouts/%s/status" % rid, headers=AUTH).json()["ramp"]["progress"]
    assert p["failure_rate"] == 0.0 and p["attempted"] == 0
    assert p["max_failure_rate"] == store.get_rollout(rid)["failure_threshold"]


def test_hand_raise_on_a_ramp_skips_to_the_stage_it_reaches(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    c = TestClient(app)
    rid = _ramp_rollout(c)
    store.bump_rollout(rid, attempted=7, failures=1)
    store.update_rollout(rid, stage_entered_at="2020-01-01T00:00:00+00:00")
    b = c.patch("/api/v1/admin/rollouts/" + rid, headers=AUTH, json={"percent": 30}).json()
    assert b["percent"] == 30 and b["ramp"]["stage"] == 1      # past 25, short of 50
    assert b["ramp"]["next"]["percent"] == 50
    assert b["ramp"]["progress"]["attempted"] == 0             # the stage window starts afresh
    assert not b["stage_entered_at"].startswith("2020")        # and so does its soak
    assert "stage_attempted_base" not in b
    upd = [e for e in store.read_audit() if e["action"] == "rollout.update"][-1]
    assert upd["data"] == {"percent": 30, "stage": 1}


def test_a_hand_change_does_not_land_on_a_stage_the_ramp_has_left(tmp_path):
    """Decided on a read at stage 0, a raise to 30 landing after the soak's auto-raise moved the
    ramp on would rewrite its stage and stage window from the old read."""
    app, store = _app(tmp_path)
    _seed_release(store)
    c = TestClient(app)
    rid = _ramp_rollout(c)
    _raced_patch(store, rid, lambda: store.update_rollout(rid, if_state="active", if_stage=0,
                                                          percent=25, stage_index=1))
    r = c.patch("/api/v1/admin/rollouts/" + rid, headers=AUTH, json={"percent": 30})
    assert r.status_code == 409 and "read it again" in r.json()["detail"]
    assert store.get_rollout(rid)["stage_index"] == 1
    b = c.patch("/api/v1/admin/rollouts/" + rid, headers=AUTH, json={"percent": 30}).json()
    assert b["percent"] == 30 and b["ramp"]["stage"] == 1      # read again, it goes through


def test_hand_raise_within_a_stage_keeps_its_soak(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    c = TestClient(app)
    rid = _ramp_rollout(c)
    store.update_rollout(rid, stage_entered_at="2020-01-01T00:00:00+00:00")
    b = c.patch("/api/v1/admin/rollouts/" + rid, headers=AUTH, json={"percent": 10}).json()
    assert b["percent"] == 10 and b["ramp"]["stage"] == 0
    assert b["stage_entered_at"].startswith("2020")
    upd = [e for e in store.read_audit() if e["action"] == "rollout.update"][-1]
    assert upd["data"] == {"percent": 10}


def test_resuming_a_ramp_restarts_the_stage_window(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    c = TestClient(app)
    rid = _ramp_rollout(c)
    store.bump_rollout(rid, attempted=10, failures=5)
    store.update_rollout(rid, state="paused", pause_reason="failure_limit",
                         stage_entered_at="2020-01-01T00:00:00+00:00")
    b = c.patch("/api/v1/admin/rollouts/" + rid, headers=AUTH, json={"state": "active"}).json()
    assert b["state"] == "active" and b["ramp"]["stage"] == 0
    assert b["ramp"]["progress"]["failures"] == 0              # not re-paused by the old window
    assert not b["stage_entered_at"].startswith("2020")
    # pausing does not touch the window
    store.bump_rollout(rid, attempted=3)
    b = c.patch("/api/v1/admin/rollouts/" + rid, headers=AUTH, json={"state": "paused"}).json()
    assert b["ramp"]["progress"]["attempted"] == 3


def test_patch_on_a_manual_rollout_returns_no_ramp(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    c = TestClient(app)
    rid = c.post("/api/v1/admin/rollouts", headers=AUTH,
                 json={"release_id": "rel1", "percent": 5}).json()["rollout_id"]
    b = c.patch("/api/v1/admin/rollouts/" + rid, headers=AUTH, json={"percent": 50}).json()
    assert b["percent"] == 50 and b["ramp"] is None and b["stages"] == []


def test_list_rollouts_rows_carry_the_ramp_stage(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    c = TestClient(app)
    ramp = _ramp_rollout(c)
    manual = c.post("/api/v1/admin/rollouts", headers=AUTH,
                    json={"release_id": "rel1", "percent": 5, "cohort": "other"}).json()["rollout_id"]
    store.update_rollout(ramp, stage_index=2)
    rows = {r["rollout_id"]: r for r in
            c.get("/api/v1/admin/rollouts", headers=AUTH).json()["rollouts"]}
    assert rows[ramp]["ramp"] == {"stage": 2, "of": 4}
    assert rows[manual]["ramp"] is None


def test_device_neighbors_step_through_a_product_in_name_order(tmp_path):
    """Name order (a display name wins over the id, case-insensitively), ties broken by id,
    other products and other accounts left out; the ends have no neighbor."""
    app, store = _app(tmp_path)
    for d in ("c3", "a1", "b2", "z9"):
        store.upsert_device(device_id=d, product_id=BID, account_id="")
    store.set_device_name("z9", "Bench")                  # sorts as "bench", before "c3"
    store.upsert_device(device_id="b0", product_id=BID + 1, account_id="")
    store.upsert_device(device_id="b1", product_id=BID, account_id="acctX")
    c = TestClient(app)
    got = c.get("/api/v1/admin/devices/b2/neighbors", headers=AUTH).json()
    assert got == {"product_id": BID, "prev": {"device_id": "a1", "display_name": ""},
                   "next": {"device_id": "z9", "display_name": "Bench"},
                   "position": 2, "total": 4}
    first = c.get("/api/v1/admin/devices/a1/neighbors", headers=AUTH).json()
    assert first["prev"] is None and first["position"] == 1
    last = c.get("/api/v1/admin/devices/c3/neighbors", headers=AUTH).json()
    assert last["next"] is None and last["position"] == 4 and last["prev"]["device_id"] == "z9"
    assert c.get("/api/v1/admin/devices/b1/neighbors", headers=AUTH).status_code == 404
    assert c.get("/api/v1/admin/devices/nope/neighbors", headers=AUTH).status_code == 404


def test_dashboard_counts_match_the_lists_they_link_to(tmp_path):
    """One read answers every count an overview shows, and each is the same number the
    matching list filter totals -- so a dashboard can link a count straight into its list.
    Other accounts' devices are left out; quiet_hours moves the checked-in / quiet line."""
    import time
    from openmv_ota.server.metastore import _iso_at
    app, store = _app(tmp_path)
    store.upsert_device(device_id="ok", product_id=BID, account_id="")
    store.upsert_device(device_id="fb", product_id=BID, account_id="", fallback_reason="trial-failed")
    store.upsert_device(device_id="uc", product_id=BID, account_id="", confirmed=0)
    store.upsert_device(device_id="old", product_id=BID, account_id="")
    store.execute("UPDATE devices SET last_seen = ? WHERE device_id = 'old'",
                  (_iso_at(time.time() - 5 * 3600),))
    store.upsert_device(device_id="theirs", product_id=BID, account_id="acctX")
    c = TestClient(app)

    def total(q):
        return c.get("/api/v1/admin/devices?limit=1&" + q, headers=AUTH).json()["total"]
    got = c.get("/api/v1/admin/dashboard", headers=AUTH).json()
    fleet = c.get("/api/v1/admin/fleet?totals=true", headers=AUTH).json()
    assert got["devices"] == fleet["total"] == 4
    assert (got["up_to_date"], got["measured"]) == (fleet["up_to_date"], fleet["measured"])
    assert got["fell_back"] == total("fell_back=true") == 1
    assert got["unconfirmed"] == total("unconfirmed=true") == 1
    assert got["quiet"] == 1 and got["checked_in"] == 3 and got["quiet_hours"] == 2
    assert got["products"] == 1
    assert (got["rollouts_active"], got["rollouts_paused_failure"],
            got["advisories"], got["refused"]) == (0, 0, 0, 0)
    wide = c.get("/api/v1/admin/dashboard?quiet_hours=10", headers=AUTH).json()
    assert (wide["quiet"], wide["checked_in"]) == (0, 4)
    assert c.get("/api/v1/admin/dashboard?quiet_hours=0", headers=AUTH).status_code == 422


def test_out_of_range_numbers_are_a_422_not_a_500(tmp_path):
    """Found by Schemathesis: epochs past what a timestamp holds and integers past a 64-bit
    column took the server down with a 500. A timestamp filter is clamped (far future means
    none, far past all); any other oversized number is the request's fault -- a 422."""
    app, store = _app(tmp_path)
    store.upsert_device(device_id="d1", product_id=BID, account_id="")
    c = TestClient(app, raise_server_exceptions=False)
    for q in ("seen_since=1e300", "not_seen_since=-1e300", "seen_since=nan"):
        r = c.get("/api/v1/admin/devices?" + q, headers=AUTH)
        assert r.status_code == 200, (q, r.text)
    assert c.get("/api/v1/admin/devices?seen_since=1e300", headers=AUTH).json()["total"] == 0
    assert c.get("/api/v1/admin/devices?not_seen_since=1e300", headers=AUTH).json()["total"] == 1
    r = c.get("/api/v1/admin/devices?product_id=%d" % (2 ** 70), headers=AUTH)
    assert r.status_code == 422                          # bounded where it is declared now
    r = c.get("/api/v1/admin/devices?offset=%d" % (2 ** 70), headers=AUTH)
    assert r.status_code == 422                          # ...and anything else, at the store
    assert r.json()["detail"][0]["msg"] == "a number in the request is out of range"


def test_iso_at_clamps_to_what_a_timestamp_holds():
    from openmv_ota.server.metastore import _iso_at
    assert _iso_at(float("nan")) == _iso_at(0) == "1970-01-01T00:00:00+00:00"
    assert _iso_at(-1e300) == _iso_at(0)
    assert _iso_at(1e300).startswith("9999-12-31T23:59:59")


def _audience(store):
    """A rollout's audience in every state: rel1 is payload 0x02000000 in __default__."""
    pv = 0x02000000
    for did, kw in (("d-failed", {"current_payload_version": pv - 1, "fallback_reason": "crc"}),
                    ("d-updated", {"current_payload_version": pv, "current_version": "2.0.0"}),
                    ("d-ahead", {"current_payload_version": pv + 1}),
                    ("d-offered", {"current_payload_version": pv - 1,
                                   "last_offered_release_id": "rel1"}),
                    ("d-waiting", {"current_payload_version": pv - 1}),
                    ("d-never", {})):
        store.upsert_device(device_id=did, product_id=BID, **kw)
    store.upsert_device(device_id="d-beta", product_id=BID, cohort="beta")   # not the audience


def test_rollout_devices_says_where_each_camera_stands(tmp_path):
    """Each audience device against the release, in the order the offer takes, with every
    state's count over the whole audience; q and state narrow the rows, never the counts."""
    app, store = _app(tmp_path)
    _seed_release(store)
    _audience(store)
    c = TestClient(app)
    rid = c.post("/api/v1/admin/rollouts", headers=AUTH,
                 json={"release_id": "rel1", "percent": 50}).json()["rollout_id"]
    url = "/api/v1/admin/rollouts/%s/devices" % rid
    b = c.get(url, headers=AUTH, params={"sort": "device"}).json()
    assert {d["device_id"]: d["rollout_state"] for d in b["devices"]} == {
        "d-failed": "failed", "d-updated": "updated", "d-ahead": "ahead",
        "d-offered": "offered", "d-waiting": "unoffered", "d-never": "unoffered"}
    assert b["total"] == 6 and b["states"] == {"failed": 1, "updated": 1, "ahead": 1,
                                               "offered": 1, "unoffered": 2}
    only = c.get(url, headers=AUTH, params={"state": "unoffered", "q": "WAIT"}).json()
    assert [d["device_id"] for d in only["devices"]] == ["d-waiting"] and only["total"] == 1
    assert only["states"] == b["states"]
    page = c.get(url, headers=AUTH, params={"sort": "device", "limit": 2, "offset": 2}).json()
    assert [d["device_id"] for d in page["devices"]] == ["d-never", "d-offered"]
    assert c.get(url, headers=AUTH, params={"state": "lost"}).status_code == 400
    assert c.get("/api/v1/admin/rollouts/ro_nope/devices", headers=AUTH).status_code == 404
    # the status read's progress: on this release or past it
    st = c.get("/api/v1/admin/rollouts/%s/status" % rid, headers=AUTH).json()
    assert st["on_release"] == 2 and st["cohort_devices"] == 6 and st["superseded_by"] is None


def test_a_camera_ordered_by_publish_counter_stands_where_the_offer_puts_it(tmp_path):
    """A camera built with PRODUCT_ID 0 is offered a release by the account's publish counter;
    its payload version says nothing about order. Its rollout state, the status read's
    progress and the device list's `older_than_release` go by that counter too."""
    app, store = _app(tmp_path)
    store.add_release(release_id="rel1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, publish_seq=5, min_platform_version=0,
                      image_sha256="ab" * 32, image_size=10,
                      representations=[{"format": "full", "url": "x.img.gz", "size": 9}],
                      manifest_key="m/rel1", image_key="i/rel1")
    # each payload version points the other way from the publish counter that orders it
    for did, pv, seq in (("s-behind", 0x02000001, 4), ("s-on", 0x01000000, 5),
                         ("s-ahead", 0x01000000, 6)):
        store.upsert_device(device_id=did, product_id=BID, current_payload_version=pv,
                            publish_seq=seq, orders_by_seq=True)
    c = TestClient(app)
    rid = c.post("/api/v1/admin/rollouts", headers=AUTH,
                 json={"release_id": "rel1", "percent": 50}).json()["rollout_id"]
    b = c.get("/api/v1/admin/rollouts/%s/devices" % rid, headers=AUTH).json()
    assert {d["device_id"]: d["rollout_state"] for d in b["devices"]} == {
        "s-behind": "unoffered", "s-on": "updated", "s-ahead": "ahead"}
    st = c.get("/api/v1/admin/rollouts/%s/status" % rid, headers=AUTH).json()
    assert st["on_release"] == 2 and st["cohort_devices"] == 3
    older = c.get("/api/v1/admin/devices", headers=AUTH,
                  params={"older_than_release": "rel1"}).json()
    assert [d["device_id"] for d in older["devices"]] == ["s-behind"] and older["total"] == 1


def test_a_superseded_rollout_names_the_one_that_took_its_cohort(tmp_path):
    app, store = _app(tmp_path)
    _seed_release(store)
    _seed_release(store, rid="rel2", pv=0x02010000)
    c = TestClient(app)
    first = c.post("/api/v1/admin/rollouts", headers=AUTH,
                   json={"release_id": "rel1", "percent": 5}).json()["rollout_id"]
    second = c.post("/api/v1/admin/rollouts", headers=AUTH,
                    json={"release_id": "rel2", "percent": 5, "display_name": "Fix"}).json()["rollout_id"]
    st = c.get("/api/v1/admin/rollouts/%s/status" % first, headers=AUTH).json()
    assert st["pause_reason"] == "superseded"
    assert st["superseded_by"] == {"rollout_id": second, "display_name": "Fix"}
    # ...and stays behind it: resumed, there were two active for one product and cohort
    r = c.patch("/api/v1/admin/rollouts/%s" % first, headers=AUTH, json={"state": "active"})
    assert r.status_code == 409 and "superseded" in r.json()["detail"]
    assert store.get_rollout(first)["state"] == "paused"
    # ...nor paused by hand first: that rewrote why it was paused, and the resume went through
    r = c.patch("/api/v1/admin/rollouts/%s" % first, headers=AUTH, json={"state": "paused"})
    assert r.status_code == 409
    assert store.get_rollout(first)["pause_reason"] == "superseded"
    assert c.get("/api/v1/admin/rollouts/%s/status" % second, headers=AUTH).json()["superseded_by"] is None
    ev = [e for e in c.get("/api/v1/admin/audit", headers=AUTH).json()["events"]
          if e["action"] == "rollout.superseded"]
    assert ev[0]["entity_id"] == first and ev[0]["data"] == {"by": second}


def test_release_coverage_answers_the_release_page_in_one_read(tmp_path):
    """Adoption by payload version, the bases below the release that no delta of it was built
    from (exact bytes; bases at or above it never take it), and the cohorts pinned to it."""
    app, store = _app(tmp_path)
    pv = 0x02000000
    store.add_release(release_id="rel1", product_id=BID, product="P", version="2.0.0",
                      payload_version=pv, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=10, manifest_key="m", image_key="i",
                      representations=[{"format": "full", "url": "x.img.gz", "size": 9},
                                       {"format": "delta", "url": "d.gz", "size": 3,
                                        "base_payload_version": 0x01000000,
                                        "base_body_sha256": "aa" * 32}])
    for did, cur, sha in (("on-1", pv, "cc" * 32), ("on-2", pv, "cc" * 32),
                          ("covered", 0x01000000, "aa" * 32),
                          ("republished", 0x01000000, "bb" * 32),   # same version, other bytes
                          ("older", 0x00090000, "dd" * 32),
                          ("newer", pv + 1, "ee" * 32)):
        store.upsert_device(device_id=did, product_id=BID, current_payload_version=cur,
                            body_sha256=sha)
    store.set_cohort_pin(BID, "beta", "rel1")
    c = TestClient(app)
    b = c.get("/api/v1/admin/releases/rel1/coverage", headers=AUTH).json()
    assert b["release_id"] == "rel1" and b["adoption"] == {"on": 2, "total": 6}
    assert sorted((x["version"], x["body_sha256"][:2], x["devices"]) for x in b["uncovered_bases"]) == [
        ("0.9.0", "dd", 1), ("1.0.0", "bb", 1)]
    assert b["pinned_cohorts"] == ["beta"]
    assert c.get("/api/v1/admin/releases/nope/coverage", headers=AUTH).status_code == 404


def test_a_named_ramp_starts_a_rollout_and_a_refused_one_leaves_the_live_one_alone(tmp_path):
    """`ramp` names a preset (GET /ramp-presets lists them). Every refusal comes BEFORE the
    active rollout is superseded: a malformed ramp used to pause the live rollout and then 400."""
    app, store = _app(tmp_path)
    _seed_release(store)
    c = TestClient(app)
    presets = c.get("/api/v1/admin/ramp-presets", headers=AUTH).json()["presets"]
    assert [s["percent"] for s in presets["cautious"]] == [5, 25, 50, 100]
    assert presets["quick"][0] == {"percent": 10, "min_soak": 3600, "min_attempted": 0}
    live = c.post("/api/v1/admin/rollouts", headers=AUTH,
                  json={"release_id": "rel1", "percent": 20}).json()["rollout_id"]
    for bad in ({"ramp": "reckless"}, {"ramp": "quick", "stages": [{"percent": 1}]},
                {"stages": [{"percent": 50}, {"percent": 10}]}, {}):
        r = c.post("/api/v1/admin/rollouts", headers=AUTH, json=dict(bad, release_id="rel1"))
        assert r.status_code == 400, bad
        assert store.get_rollout(live)["state"] == "active", bad
    ro = c.post("/api/v1/admin/rollouts", headers=AUTH,
                json={"release_id": "rel1", "ramp": "cautious"}).json()
    assert ro["percent"] == 5 and [s["percent"] for s in ro["stages"]] == [5, 25, 50, 100]
    assert store.get_rollout(live)["pause_reason"] == "superseded"


def test_a_pin_is_its_accounts_and_no_other_account_can_set_move_or_clear_it(tmp_path):
    """Pins are keyed by the device id alone. Another account that knew an id could write a
    pin on it -- to a release the camera would never be offered, which holds it on its
    current build for good -- or overwrite and clear the owner's own."""
    app, store = _app(tmp_path)
    store.add_token(hash_token("othertok"), "other", ["manage", "observe"], account_id="b")
    other = {"Authorization": "Bearer othertok"}
    c = TestClient(app)
    dev = "OPENMV_N6:ships-tomorrow"
    assert c.patch("/api/v1/admin/devices/%s/pin" % dev, headers=AUTH,
                   json={"release_id": "rel1"}).status_code == 200
    for body in ({"release_id": None}, {"release_id": "rel1"}):          # clear it, move it
        assert c.patch("/api/v1/admin/devices/%s/pin" % dev, headers=other,
                       json=body).status_code == 404
    assert store.get_device_pin(dev) == "rel1"
    # a pin another account did get onto an id is not this account's camera's pin: not read
    # when the camera checks in, not shown on its fleet row
    store.upsert_device(device_id="d1", product_id=BID)
    store.set_device_pin("d1", "rel_theirs", account_id="b")
    assert store.get_device_pin("d1", "") is None and store.get_device_pin("d1", "b") == "rel_theirs"
    assert store.get_device("d1")["pinned_release_id"] is None
    assert [d["pinned_release_id"] for d in store.list_devices() if d["device_id"] == "d1"] == [None]
    # ...and the camera's own account pins it whatever is there (it has the fleet row)
    assert c.patch("/api/v1/admin/devices/d1/pin", headers=AUTH,
                   json={"release_id": "rel1"}).status_code == 200
    assert store.get_device("d1")["pinned_release_id"] == "rel1"
    # a camera REGISTERED to an account is that account's to pin over a squatter's
    from tests.server import camera
    store.set_device_pin("OPENMV_N6:mine", "rel_theirs", account_id="b")
    camera.register(store, "OPENMV_N6:mine", "")
    assert c.patch("/api/v1/admin/devices/OPENMV_N6:mine/pin", headers=AUTH,
                   json={"release_id": "rel1"}).status_code == 200


def test_a_scan_already_running_is_a_409(tmp_path, monkeypatch):
    from openmv_ota.server import advisor
    app, _store = _app(tmp_path)

    def busy(*_a, **kw):
        assert kw.get("wait") is False               # the API never queues behind a scan
        raise advisor.ScanBusy
    monkeypatch.setattr(advisor, "scan_account", busy)
    r = TestClient(app).post("/api/v1/admin/advisories/scan", headers=AUTH, json={})
    assert r.status_code == 409 and "already running" in r.json()["detail"]


def test_a_product_id_past_a_64_bit_column_is_refused_not_a_500(tmp_path):
    """A product id in a path or a query reached the database as given, and a number past a
    signed 64-bit column was a 500 there; it is a 422 now, as in a body."""
    app, _store = _app(tmp_path)
    c = TestClient(app)
    huge = str(1 << 64)
    for path in ("/api/v1/admin/products/%s" % huge, "/api/v1/admin/fleet?product_id=%s" % huge,
                 "/api/v1/admin/releases?product_id=-1", "/api/v1/admin/devices?product_id=%s" % huge,
                 "/api/v1/admin/fleet/installs?product_id=%s" % huge):
        assert c.get(path, headers=AUTH).status_code == 422, path
    assert c.get("/api/v1/admin/fleet?product_id=%d" % ((1 << 63) - 1), headers=AUTH).status_code == 200
