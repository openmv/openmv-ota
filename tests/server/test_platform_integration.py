"""A platform reselling this server to its own customers.

One server, more than one operator: ours, and a platform that provisions accounts for
its customers through the API and never logs in. Everything here is about the boundary
between those operators, and about the two verbs a platform needs that a single-tenant
operator never notices are missing -- declaring a product before there is anything to
publish to it, and ending an install.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from openmv_ota.server.app import create_app
from openmv_ota.server.auth import hash_token
from openmv_ota.server.metastore import SqliteMetadataStore
from openmv_ota.server.scopes import expand
from openmv_ota.server.settings import ServerSettings
from openmv_ota.server.storage import LocalArtifactStorage
from openmv_ota.server.verify import Registration


class _Verifier:
    def verify(self, board, device_id):
        return Registration(True)


def _app(tmp_path):
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    # the server's own root, and two platforms that resell it
    # the bootstrap token's shape: the root scope plus the read scope it serves the console with
    store.add_token(hash_token("root"), "openmv", ["accounts.all", "observe"])
    store.add_token(hash_token("rf"), "acme-platform", ["accounts"])
    store.add_token(hash_token("other"), "someone-else", ["accounts"])
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t"),
                     metastore=store, storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     verifier=_Verifier())
    return TestClient(app), store


ROOT = {"Authorization": "Bearer root"}
RF = {"Authorization": "Bearer rf"}
OTHER = {"Authorization": "Bearer other"}


def test_accounts_all_implies_accounts():
    """Seeing every account is `accounts` without the filter, not a different job -- a
    token issued with only the wider scope must still be able to provision."""
    assert "accounts" in expand(["accounts.all"])
    assert "accounts.all" not in expand(["accounts"])


def test_an_operator_sees_only_the_accounts_it_provisioned(tmp_path):
    """The whole point of the split. Handing a partner the ability to create customers
    used to hand them the customer list of everyone else on the server."""
    c, _ = _app(tmp_path)
    mine = c.post("/api/v1/admin/accounts", headers=RF, json={"name": "Acme"}).json()
    theirs = c.post("/api/v1/admin/accounts", headers=OTHER, json={"name": "Globex"}).json()

    assert [a["account_id"] for a in c.get("/api/v1/admin/accounts", headers=RF)
            .json()["accounts"]] == [mine["account_id"]]
    assert [a["account_id"] for a in c.get("/api/v1/admin/accounts", headers=OTHER)
            .json()["accounts"]] == [theirs["account_id"]]
    # the server's own root sees both, which is what `accounts.all` is for
    assert {a["account_id"] for a in c.get("/api/v1/admin/accounts", headers=ROOT)
            .json()["accounts"]} == {mine["account_id"], theirs["account_id"]}


def test_another_operators_account_is_not_even_there(tmp_path):
    """404 on every verb, not 403: the shape of the refusal must not confirm that an
    account exists. Knowing the id is not supposed to be enough."""
    c, _ = _app(tmp_path)
    theirs = c.post("/api/v1/admin/accounts", headers=OTHER,
                    json={"name": "Globex"}).json()["account_id"]
    aid = "/api/v1/admin/accounts/" + theirs
    assert c.patch(aid, headers=RF, json={"name": "mine now"}).status_code == 404
    assert c.put(aid + "/limit", headers=RF, json={"device_limit": 5}).status_code == 404
    assert c.post(aid + "/deactivate", headers=RF).status_code == 404
    assert c.post(aid + "/activate", headers=RF).status_code == 404
    assert c.post(aid + "/tokens", headers=RF, json={"name": "x"}).status_code == 404
    assert c.get(aid + "/tokens", headers=RF).status_code == 404
    # ...and the root operator can do all of it
    assert c.patch(aid, headers=ROOT, json={"name": "Globex Inc"}).status_code == 200
    assert c.get(aid + "/tokens", headers=ROOT).status_code == 200


def test_one_operator_cannot_revoke_or_rotate_anothers_token(tmp_path):
    """A token hash is not a secret -- it is printed by `tokens` listings and lands in
    audit rows. It must not be a lever on another operator's credential."""
    c, _ = _app(tmp_path)
    theirs = c.post("/api/v1/admin/accounts", headers=OTHER,
                    json={"name": "Globex"}).json()["account_id"]
    th = c.post("/api/v1/admin/accounts/%s/tokens" % theirs, headers=OTHER,
                json={"name": "ci"}).json()["token_hash"]
    assert c.post("/api/v1/admin/tokens/%s/revoke" % th, headers=RF).status_code == 404
    assert c.post("/api/v1/admin/tokens/%s/rotate" % th, headers=RF).status_code == 404
    assert c.post("/api/v1/admin/tokens/%s/revoke" % th, headers=OTHER).status_code == 200


def test_two_platforms_can_both_have_a_customer_called_acme(tmp_path):
    """Server-wide name uniqueness was one namespace for everybody: it blocked a name a
    platform is entitled to use, and the 409 saying so was a way to ask whether a rival
    had a customer by that name."""
    c, _ = _app(tmp_path)
    assert c.post("/api/v1/admin/accounts", headers=RF, json={"name": "Acme"}).status_code == 200
    assert c.post("/api/v1/admin/accounts", headers=OTHER,
                  json={"name": "Acme"}).status_code == 200
    # within one operator it is still unique, case-insensitively
    assert c.post("/api/v1/admin/accounts", headers=RF, json={"name": "acme"}).status_code == 409


def test_create_is_idempotent_under_a_client_ref(tmp_path):
    """A retry after a timeout must not make a second account -- and must not answer with
    a 409 the caller cannot tell apart from someone else owning the name."""
    c, _ = _app(tmp_path)
    first = c.post("/api/v1/admin/accounts", headers=RF,
                   json={"name": "Acme", "client_ref": "ws_42"}).json()
    assert first["created"] is True and first["token"]

    again = c.post("/api/v1/admin/accounts", headers=RF,
                   json={"name": "Acme", "client_ref": "ws_42"}).json()
    assert again["created"] is False
    assert again["account_id"] == first["account_id"]
    # no second token: it was handed over once, and minting another here would leave a
    # live credential nobody is tracking
    assert again["token"] is None

    # the reference belongs to the operator that used it, not to the server
    mine_too = c.post("/api/v1/admin/accounts", headers=OTHER,
                      json={"name": "Acme", "client_ref": "ws_42"}).json()
    assert mine_too["created"] is True and mine_too["account_id"] != first["account_id"]


def test_a_product_can_exist_before_anything_is_published_to_it(tmp_path):
    """The order a platform works in: make the project, name it, bind its first cameras,
    and only then build an image for them."""
    c, store = _app(tmp_path)
    store.add_token(hash_token("acct"), "ci", ["manage", "observe"], account_id="a1")
    auth = {"Authorization": "Bearer acct"}

    made = c.post("/api/v1/admin/products", headers=auth,
                  json={"product_id": 4242, "display_name": "Workflow runner"}).json()
    assert made["created"] is True and made["product_id_str"] == "4242"

    listed = c.get("/api/v1/admin/products", headers=auth).json()["products"]
    # the single read is the listing's row for that id; an unknown id is 404
    one = c.get(f"/api/v1/admin/products/{made['product_id']}", headers=auth).json()
    assert one == next(p for p in listed if p["product_id"] == made["product_id"])
    assert c.get("/api/v1/admin/products/424242", headers=auth).status_code == 404
    assert [(p["product_id"], p["releases"], p["devices"]) for p in listed] == [(4242, 0, 0)]
    assert listed[0]["product"] == "Workflow runner"

    # declaring it again is not an error, and can still set the name
    again = c.post("/api/v1/admin/products", headers=auth,
                   json={"product_id": 4242, "display_name": "Renamed"}).json()
    assert again["created"] is False and again["display_name"] == "Renamed"
    assert c.get("/api/v1/admin/products", headers=auth).json()["products"][0]["product"] \
        == "Renamed"
    # and the declaration is in the account's history, under the product
    hist = c.get("/api/v1/admin/audit", headers=auth).json()["events"]
    assert [e["action"] for e in hist] == ["product.create"]


def test_a_limited_token_cannot_declare_a_product_outside_its_list(tmp_path):
    c, store = _app(tmp_path)
    store.add_token(hash_token("lim"), "partner", ["manage"], account_id="a1", products=[1001])
    auth = {"Authorization": "Bearer lim"}
    assert c.post("/api/v1/admin/products", headers=auth,
                  json={"product_id": 1001}).status_code == 200
    assert c.post("/api/v1/admin/products", headers=auth,
                  json={"product_id": 2002}).status_code == 404


def test_forgetting_a_device_ends_the_install_but_not_the_history(tmp_path):
    """The other half of binding one. Without it a decommissioned camera sits in the
    fleet for good and keeps consuming the account's device limit."""
    c, store = _app(tmp_path)
    store.add_token(hash_token("acct"), "ci", ["manage", "observe"], account_id="a1")
    auth = {"Authorization": "Bearer acct"}
    store.upsert_device(device_id="OPENMV_N6:aa", product_id=7, board="OPENMV_N6",
                        account_id="a1")
    store.bind_device_account("OPENMV_N6:aa", "a1", source="admin")
    store.record_deployment(device_id="OPENMV_N6:aa", release_id="rel_1", product_id=7,
                            status="installed", account_id="a1")

    assert c.delete("/api/v1/admin/devices/OPENMV_N6:aa", headers=auth).json()["forgotten"] is True
    assert store.get_device("OPENMV_N6:aa") is None
    assert store.device_account("OPENMV_N6:aa") is None
    assert store.device_count("a1") == 0                      # the limit is freed
    # what it installed on a day that has passed is not restated
    assert store.query_all("SELECT status FROM deployments")[0]["status"] == "installed"
    # and the removal is itself in the log
    assert [e["action"] for e in c.get("/api/v1/admin/audit", headers=auth).json()["events"]] \
        == ["device.forget"]
    assert c.delete("/api/v1/admin/devices/OPENMV_N6:aa", headers=auth).status_code == 404


def test_a_device_of_another_account_or_product_cannot_be_forgotten(tmp_path):
    c, store = _app(tmp_path)
    store.add_token(hash_token("acct"), "ci", ["manage"], account_id="a1")
    store.add_token(hash_token("lim"), "partner", ["manage"], account_id="a1", products=[7])
    store.upsert_device(device_id="OPENMV_N6:bb", product_id=7, board="OPENMV_N6",
                        account_id="a2")
    store.upsert_device(device_id="OPENMV_N6:cc", product_id=9, board="OPENMV_N6",
                        account_id="a1")
    assert c.delete("/api/v1/admin/devices/OPENMV_N6:bb",
                    headers={"Authorization": "Bearer acct"}).status_code == 404
    assert c.delete("/api/v1/admin/devices/OPENMV_N6:cc",
                    headers={"Authorization": "Bearer lim"}).status_code == 404


def test_the_migration_does_not_orphan_a_running_servers_accounts(tmp_path):
    """The upgrade path, which is the part of this change that could break production.

    An account made before ownership existed still knows who made it -- `account.create`
    recorded the calling credential as its actor -- and an `accounts` token that could
    manage every account a moment ago keeps that authority. Only NEW tokens get the
    narrower scope."""
    from openmv_ota.server import metastore as M

    db = str(tmp_path / "before.db")
    full = M._MIGRATIONS
    try:
        M._MIGRATIONS = full[:23]                       # the schema before v24
        old = M.SqliteMetadataStore(db)
        assert old.migrate() == 23
        # the pre-v24 INSERT, written out: add_account now names columns that the old
        # schema does not have
        old.execute("INSERT INTO accounts (account_id, name, created_at) VALUES (?,?,?)",
                    ("acct_live", "Acme", "2026-01-01T00:00:00+00:00"))
        old.execute("INSERT INTO audit (seq, ts, actor, action, entity_type, entity_id, "
                    "data, prev_hash, entry_hash, account_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (1, "2026-01-01T00:00:00+00:00", "website", "account.create", "account",
                     "acct_live", "{}", "", "x", ""))
        old.add_token("h1", "website", ["publish", "manage", "observe", "accounts"])
        old.add_token("h2", "worker", ["manage", "observe"])
    finally:
        M._MIGRATIONS = full

    store = M.SqliteMetadataStore(db)
    store.migrate()
    assert store.get_account("acct_live")["created_by"] == "website"
    assert store.list_accounts(created_by="website")[0]["account_id"] == "acct_live"
    assert "accounts.all" in store.get_token("h1")["scopes"]     # authority preserved
    assert "accounts.all" not in store.get_token("h2")["scopes"]  # and not handed out


def test_a_camera_that_comes_back_enrols_as_a_new_device(tmp_path):
    """Forgetting is about the fleet, not about entitlement: the binding goes, so the
    next check-in learns one afresh rather than inheriting the old account."""
    c, store = _app(tmp_path)
    store.add_token(hash_token("acct"), "ci", ["manage"], account_id="a1")
    store.upsert_device(device_id="OPENMV_N6:dd", product_id=7, board="OPENMV_N6",
                        account_id="a1")
    store.bind_device_account("OPENMV_N6:dd", "a1", source="admin")
    c.delete("/api/v1/admin/devices/OPENMV_N6:dd", headers={"Authorization": "Bearer acct"})

    store.bind_device_account("OPENMV_N6:dd", "a2", source="learned")
    assert store.device_account("OPENMV_N6:dd")["account_id"] == "a2"
    assert store.device_account("OPENMV_N6:dd")["source"] == "learned"


# --- the operator's directory, and the two reads only the server's root has --------------

def test_the_account_directory_searches_pages_and_counts(tmp_path):
    """An operator's console lists accounts with what a directory shows beside a name --
    devices, releases, active rollouts, the newest check-in -- searches by name, id or
    client reference, and pages with a `total` that counts the match, not the page."""
    c, store = _app(tmp_path)
    ids = [c.post("/api/v1/admin/accounts", headers=RF,
                  json={"name": n, "client_ref": r}).json()["account_id"]
           for n, r in (("Acme", "cust_1"), ("Globex", "cust_2"), ("Initech", "cust_3"))]
    store.upsert_device(device_id="OPENMV_N6:a", product_id=7, board="OPENMV_N6",
                        account_id=ids[0])
    store.upsert_device(device_id="OPENMV_N6:b", product_id=7, board="OPENMV_N6",
                        account_id=ids[0])
    store.add_release(release_id="rel1", product_id=7, product="P", version="1.0.0",
                      payload_version=0x01000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=1, representations=[], manifest_key="m", image_key="i",
                      account_id=ids[0])
    store.add_rollout(rollout_id="ro1", release_id="rel1", product_id=7, cohort="__default__",
                      percent=5, account_id=ids[0])
    body = c.get("/api/v1/admin/accounts", headers=RF).json()
    assert body["total"] == 3
    acme = next(a for a in body["accounts"] if a["account_id"] == ids[0])
    assert (acme["devices"], acme["releases"], acme["active_rollouts"]) == (2, 1, 1)
    assert acme["last_seen"] is not None and acme["client_ref"] == "cust_1"
    globex = next(a for a in body["accounts"] if a["account_id"] == ids[1])
    assert (globex["devices"], globex["releases"], globex["last_seen"]) == (0, 0, None)
    # search: name (any case), id, client reference
    for q in ("acm", "ACME", ids[0][-6:], "cust_1"):
        found = c.get("/api/v1/admin/accounts", headers=RF, params={"q": q}).json()
        assert found["total"] == 1 and found["accounts"][0]["account_id"] == ids[0], q
    assert c.get("/api/v1/admin/accounts", headers=RF, params={"q": "zzz"}).json() == \
        {"accounts": [], "total": 0}
    # paging keeps the total
    page = c.get("/api/v1/admin/accounts", headers=RF, params={"limit": 2, "offset": 2}).json()
    assert page["total"] == 3 and [a["account_id"] for a in page["accounts"]] == [ids[2]]
    # another operator's search finds nothing of these
    assert c.get("/api/v1/admin/accounts", headers=OTHER, params={"q": "acme"}).json()["total"] == 0
    # one row by id, counts included; another operator's read of it is 404, not 403
    one = c.get(f"/api/v1/admin/accounts/{ids[0]}", headers=RF).json()
    assert (one["account_id"], one["devices"], one["releases"], one["active_rollouts"]) == \
        (ids[0], 2, 1, 1)
    assert one["client_ref"] == "cust_1" and one["last_seen"] is not None
    assert c.get(f"/api/v1/admin/accounts/{ids[1]}", headers=RF).json()["devices"] == 0
    assert c.get(f"/api/v1/admin/accounts/{ids[0]}", headers=OTHER).status_code == 404
    assert c.get("/api/v1/admin/accounts/acct_nope", headers=RF).status_code == 404
    # the active filter: "how many are switched off" is one bounded query
    c.post(f"/api/v1/admin/accounts/{ids[1]}/deactivate", headers=RF)
    off = c.get("/api/v1/admin/accounts", headers=RF, params={"active": "false", "limit": 1}).json()
    assert off["total"] == 1 and off["accounts"][0]["account_id"] == ids[1]
    assert c.get("/api/v1/admin/accounts", headers=RF, params={"active": "true"}).json()["total"] == 2
    assert c.get(f"/api/v1/admin/accounts/{ids[1]}", headers=RF).json()["active"] == 0
    # the CLI's full listing (no limit) still works for a platform with no page in mind
    assert len(c.get("/api/v1/admin/accounts", headers=ROOT).json()["accounts"]) == 3


def test_only_the_root_can_find_a_device_across_accounts(tmp_path):
    """"Which account is this camera in" is the first question a support request asks.
    The server's root answers it by a fragment of the id or the name; an operator or
    account credential cannot (the read does not exist for them, and their own device
    reads still answer 404 for a camera that is not theirs)."""
    c, store = _app(tmp_path)
    a = c.post("/api/v1/admin/accounts", headers=RF, json={"name": "Acme"}).json()
    b = c.post("/api/v1/admin/accounts", headers=OTHER, json={"name": "Globex"}).json()
    store.upsert_device(device_id="OPENMV_N6:30003d0008", product_id=7, board="OPENMV_N6",
                        account_id=a["account_id"])
    store.upsert_device(device_id="OPENMV_N6:ffff0000aa", product_id=7, board="OPENMV_N6",
                        account_id=b["account_id"])
    store.set_device_name("OPENMV_N6:ffff0000aa", "Loading dock")
    found = c.get("/api/v1/admin/devices/lookup", headers=ROOT, params={"q": "3d0008"}).json()
    assert found["total"] == 1
    assert found["devices"][0]["device_id"] == "OPENMV_N6:30003d0008"
    assert found["devices"][0]["account_id"] == a["account_id"]
    by_name = c.get("/api/v1/admin/devices/lookup", headers=ROOT, params={"q": "dock"}).json()
    assert [d["device_id"] for d in by_name["devices"]] == ["OPENMV_N6:ffff0000aa"]
    both = c.get("/api/v1/admin/devices/lookup", headers=ROOT, params={"q": "OPENMV_N6"}).json()
    assert both["total"] == 2
    assert c.get("/api/v1/admin/devices/lookup", headers=ROOT,
                 params={"q": "OPENMV_N6", "limit": 1}).json()["total"] == 2
    # too short to be a search, and not for anyone below root
    assert c.get("/api/v1/admin/devices/lookup", headers=ROOT, params={"q": "3"}).status_code == 422
    assert c.get("/api/v1/admin/devices/lookup", headers=RF, params={"q": "3d0008"}).status_code == 403
    acct = c.post("/api/v1/admin/accounts/%s/tokens" % a["account_id"], headers=RF,
                  json={"name": "ci", "scopes": ["observe"]}).json()["token"]
    assert c.get("/api/v1/admin/devices/lookup", headers={"Authorization": "Bearer " + acct},
                 params={"q": "3d0008"}).status_code == 403


def test_the_root_reads_any_accounts_audit_and_everyone_elses_stays_their_own(tmp_path):
    c, store = _app(tmp_path)
    a = c.post("/api/v1/admin/accounts", headers=RF, json={"name": "Acme"}).json()
    b = c.post("/api/v1/admin/accounts", headers=OTHER, json={"name": "Globex"}).json()
    ta = c.post("/api/v1/admin/accounts/%s/tokens" % a["account_id"], headers=RF,
                json={"name": "ci", "scopes": ["manage"]}).json()["token"]
    # one action in each account, under its own credential
    c.post("/api/v1/admin/cohorts/create", headers={"Authorization": "Bearer " + ta},
           json={"cohort": "beta"})
    tb = c.post("/api/v1/admin/accounts/%s/tokens" % b["account_id"], headers=OTHER,
                json={"name": "ci", "scopes": ["manage"]}).json()["token"]
    c.post("/api/v1/admin/cohorts/create", headers={"Authorization": "Bearer " + tb},
           json={"cohort": "canary"})
    own = c.get("/api/v1/admin/audit", headers={"Authorization": "Bearer " + ta},
                params={"action": "cohort.create"}).json()
    assert own["total"] == 1 and own["events"][0]["account_id"] == a["account_id"]
    # an account credential naming another account is ignored: it reads its own log
    theirs = c.get("/api/v1/admin/audit", headers={"Authorization": "Bearer " + ta},
                   params={"action": "cohort.create", "account_id": b["account_id"]}).json()
    assert theirs["total"] == 1 and theirs["events"][0]["account_id"] == a["account_id"]
    assert c.get("/api/v1/admin/audit", headers={"Authorization": "Bearer " + ta},
                 params={"action": "cohort.create", "all": "true"}).json()["total"] == 1
    # the root names an account, or asks for every one
    one = c.get("/api/v1/admin/audit", headers=ROOT,
                params={"action": "cohort.create", "account_id": b["account_id"]}).json()
    assert one["total"] == 1 and one["events"][0]["account_id"] == b["account_id"]
    every = c.get("/api/v1/admin/audit", headers=ROOT,
                  params={"action": "cohort.create", "all": "true"}).json()
    assert every["total"] == 2
    assert {e["account_id"] for e in every["events"]} == {a["account_id"], b["account_id"]}


class _FakeLake:
    """The datalake as the update server sees it: purges answer with counts, or fail."""
    def __init__(self, configured=True, fail=False):
        self.configured, self.fail, self.calls = configured, fail, []

    def purge_device(self, account_id, product, device_id):
        from openmv_ota.server.datalake import DatalakeError
        self.calls.append((account_id, product, device_id))
        if self.fail:
            raise DatalakeError("HTTP 503")
        return {"deleted": 3, "bytes": 4096}

    def account_usage(self, account):
        from openmv_ota.server.datalake import DatalakeError
        self.calls.append(("usage", account))
        if self.fail:
            raise DatalakeError("HTTP 503")
        return {"stored_bytes": 10, "ingested_today": 52428900, "quota_bytes_per_day": 52428800,
                "rejected_today": 3021, "retention_days": 30}


def test_forgetting_a_device_erases_its_data_first(tmp_path):
    """Forget is the erasure a retired camera (or a data-subject request) calls for: the
    datalake purges what the device stored under the account BEFORE the fleet row goes,
    so a datalake that will not answer leaves the device in place to be retried."""
    lake = _FakeLake()
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    store.add_token(hash_token("acct"), "ci", ["manage", "observe"], account_id="a1")
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t"),
                     metastore=store, storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     verifier=_Verifier(), datalake=lake)
    c = TestClient(app)
    auth = {"Authorization": "Bearer acct"}
    for did in ("OPENMV_N6:aa", "OPENMV_N6:bb", "OPENMV_N6:cc"):
        store.upsert_device(device_id=did, product_id=7, board="OPENMV_N6", account_id="a1")
    out = c.delete("/api/v1/admin/devices/OPENMV_N6:aa", headers=auth).json()
    assert out == {"device_id": "OPENMV_N6:aa", "forgotten": True, "data_deleted": 3, "data_bytes": 4096}
    assert lake.calls == [("a1", "*", "OPENMV_N6:aa")] and store.get_device("OPENMV_N6:aa") is None
    # keep_data: the fleet row goes, the data stays, and the audit says so
    out = c.delete("/api/v1/admin/devices/OPENMV_N6:bb", headers=auth, params={"keep_data": "true"}).json()
    assert out["forgotten"] is True and out["data_deleted"] is None
    assert lake.calls == [("a1", "*", "OPENMV_N6:aa")]
    events = {e["entity_id"]: e["data"] for e in c.get("/api/v1/admin/audit", headers=auth).json()["events"]}
    assert events["OPENMV_N6:aa"]["data_deleted"] == 3 and events["OPENMV_N6:bb"]["data_kept"] is True
    # the datalake down: 502, the device is still in the fleet, nothing half-done
    lake.fail = True
    r = c.delete("/api/v1/admin/devices/OPENMV_N6:cc", headers=auth)
    assert r.status_code == 502 and "retry" in r.json()["detail"]
    assert store.get_device("OPENMV_N6:cc") is not None
    # no datalake configured: forget as before, data fields None
    app.state.datalake = _FakeLake(configured=False)
    out = c.delete("/api/v1/admin/devices/OPENMV_N6:cc", headers=auth).json()
    assert out["forgotten"] is True and out["data_deleted"] is None


def test_a_token_limited_to_a_product_erases_only_that_product_s_data(tmp_path):
    """A camera moved from product 5 to 7 keeps its id. Forgotten by a token limited to 7,
    the datalake erased everything it held for the camera in the account -- what it stored
    under 5 too, which that token cannot read. A token for the whole account erases it all."""
    lake = _FakeLake()
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    store.add_token(hash_token("p7"), "p7", ["manage", "observe"], account_id="a1", products=[7])
    store.add_token(hash_token("all"), "all", ["manage", "observe"], account_id="a1")
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t"),
                     metastore=store, storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     verifier=_Verifier(), datalake=lake)
    c = TestClient(app)
    store.upsert_device(device_id="OPENMV_N6:moved", product_id=7, board="OPENMV_N6",
                        account_id="a1")
    store.upsert_device(device_id="OPENMV_N6:other", product_id=7, board="OPENMV_N6",
                        account_id="a1")
    assert c.delete("/api/v1/admin/devices/OPENMV_N6:moved",
                    headers={"Authorization": "Bearer p7"}).status_code == 200
    assert c.delete("/api/v1/admin/devices/OPENMV_N6:other",
                    headers={"Authorization": "Bearer all"}).status_code == 200
    assert lake.calls == [("a1", 7, "OPENMV_N6:moved"), ("a1", "*", "OPENMV_N6:other")]


def test_the_datalake_admin_client_speaks_to_the_purge_route(tmp_path):
    """The one write the update server makes to the datalake, against a fake transport."""
    import httpx
    from openmv_ota.server.datalake import DatalakeAdmin, DatalakeError
    seen = []
    def handler(request):
        seen.append((request.method, str(request.url), request.headers.get("authorization")))
        if "boom" in str(request.url):
            return httpx.Response(503, json={"detail": "down"})
        if "explode" in str(request.url):
            raise httpx.ConnectError("no route")
        return httpx.Response(200, json={"account": "a1", "device": "d", "deleted": 2, "bytes": 10})
    lake = DatalakeAdmin(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                        swd_ids_verify_token="t", datalake_url="https://lake.test/",
                                        datalake_admin_token="lake-admin"),
                         http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert lake.configured
    assert lake.purge_device("a1", 7, "d") == {"deleted": 2, "bytes": 10}
    assert seen[-1] == ("DELETE", "https://lake.test/api/v1/admin/accounts/a1/products/7/devices/d",
                        "Bearer lake-admin")
    lake.purge_device("", "*", "d")                # the server's own account, as the lake files it
    assert seen[-1][1] == "https://lake.test/api/v1/admin/accounts/default/products/*/devices/d"
    import pytest
    with pytest.raises(DatalakeError, match="HTTP 503"):
        lake.purge_device("a1", "*", "boom")
    with pytest.raises(DatalakeError, match="no route"):
        lake.purge_device("a1", "*", "explode")
    assert not DatalakeAdmin(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                            swd_ids_verify_token="t")).configured


def test_an_account_reads_its_own_data_usage(tmp_path):
    """Past the daily quota the datalake refuses every upload until midnight UTC, and this read
    is where a tenant sees it -- its OWN account only, the server's root filed as "default"."""
    lake = _FakeLake()
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    store.add_token(hash_token("acct"), "ci", ["observe"], account_id="a1")
    store.add_token(hash_token("root"), "root", ["observe"])
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t"),
                     metastore=store, storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     verifier=_Verifier(), datalake=lake)
    c = TestClient(app)
    r = c.get("/api/v1/admin/data/usage", headers={"Authorization": "Bearer acct"})
    assert r.status_code == 200 and r.json()["rejected_today"] == 3021
    assert c.get("/api/v1/admin/data/usage", headers={"Authorization": "Bearer root"}).status_code == 200
    assert lake.calls == [("usage", "a1"), ("usage", "default")]
    lake.fail = True
    r = c.get("/api/v1/admin/data/usage", headers={"Authorization": "Bearer acct"})
    assert r.status_code == 502 and "HTTP 503" in r.json()["detail"]
    app.state.datalake = _FakeLake(configured=False)
    assert c.get("/api/v1/admin/data/usage", headers={"Authorization": "Bearer acct"}).status_code == 404


def test_the_datalake_admin_client_reads_an_account_s_usage():
    """Usage and limits in one reading; a limit the account doesn't override is the default."""
    import httpx
    from openmv_ota.server.datalake import DatalakeAdmin, DatalakeError
    limits = {"account": "a1", "bytes_per_day": None, "retention_days": 90,
              "defaults": {"bytes_per_day": 52428800, "retention_days": 30}}

    def handler(request):
        if request.url.path.endswith("/usage"):
            if "down" in request.url.path:
                return httpx.Response(503)
            return httpx.Response(200, json={"account": "a1", "bytes": 7, "rejected_today": 2,
                                             "ingested_today": 99})
        return httpx.Response(200, json=limits)
    lake = DatalakeAdmin(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                        swd_ids_verify_token="t", datalake_url="https://lake.test",
                                        datalake_admin_token="lake-admin"),
                         http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert lake.account_usage("a1") == {"stored_bytes": 7, "ingested_today": 99,
                                        "quota_bytes_per_day": 52428800, "rejected_today": 2,
                                        "retention_days": 90}
    import pytest
    with pytest.raises(DatalakeError, match="HTTP 503"):
        lake.account_usage("down")


@pytest.mark.parametrize("answer, said, purge_too", [
    (b"[1, 2]", "not a JSON object", True),
    (b"<html>maintenance</html>", "not JSON", True),
    (b'{"bytes": "lots"}', "bytes is not a number", True),
    (b'{"bytes": 7, "defaults": []}', "default limits are not a JSON object", False),
    (b'{"bytes": 7, "retention_days": 1.5}', "not a whole number", False),
])
def test_a_datalake_answer_of_another_shape_is_a_datalake_error(answer, said, purge_too):
    """An answer that was not a JSON object (a proxy's HTML page, a list) or held a field of
    another kind was this server's 500; it is a DatalakeError, which the caller answers 502."""
    import httpx
    from openmv_ota.server.datalake import DatalakeAdmin, DatalakeError
    lake = DatalakeAdmin(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                        swd_ids_verify_token="t", datalake_url="https://lake.test",
                                        datalake_admin_token="lake-admin"),
                         http=httpx.Client(transport=httpx.MockTransport(
                             lambda request: httpx.Response(200, content=answer))))
    with pytest.raises(DatalakeError, match=said):
        lake.account_usage("a1")
    if purge_too:
        with pytest.raises(DatalakeError, match=said):
            lake.purge_device("a1", 7, "dev")


def test_an_operator_cannot_make_itself_or_anyone_an_operator(tmp_path):
    """`accounts` provisions customers. It used to be able to issue `accounts.all` into an
    account it created, which is the whole server, or an `accounts` token named after
    another operator, which is that operator: accounts are filed under the token's name."""
    c, _ = _app(tmp_path)
    mine = c.post("/api/v1/admin/accounts", headers=RF, json={"name": "Acme"}).json()
    theirs = c.post("/api/v1/admin/accounts", headers=OTHER, json={"name": "Globex"}).json()
    url = "/api/v1/admin/accounts/%s/tokens" % mine["account_id"]
    for name, scopes in (("x", ["accounts.all"]), ("someone-else", ["accounts"]),
                         ("y", ["publish", "accounts"])):
        r = c.post(url, headers=RF, json={"name": name, "scopes": scopes})
        assert r.status_code == 403 and "accounts.all can grant" in r.json()["detail"]
    # what an operator is for still works: a fleet token for its customer
    r = c.post(url, headers=RF, json={"name": "ci", "scopes": ["publish"]})
    assert r.status_code == 200 and r.json()["scopes"] == ["publish", "manage", "observe"]
    # ...and the server's root can still make an operator
    r = c.post(url, headers=ROOT, json={"name": "ops", "scopes": ["accounts"]})
    assert r.status_code == 200
    assert c.get("/api/v1/admin/accounts/%s" % theirs["account_id"], headers=RF).status_code == 404


def test_rotate_does_not_revive_a_revoked_token_or_remake_an_operator(tmp_path):
    """Rotation re-mints a token's scopes. For a revoked token that handed back a live one;
    for a token with an operator scope it was the grant only the root may make."""
    c, store = _app(tmp_path)
    mine = c.post("/api/v1/admin/accounts", headers=RF, json={"name": "Acme"}).json()
    url = "/api/v1/admin/accounts/%s/tokens" % mine["account_id"]
    ops = c.post(url, headers=ROOT, json={"name": "ops", "scopes": ["accounts.all"]}).json()
    ci = c.post(url, headers=RF, json={"name": "ci", "scopes": ["publish"]}).json()
    assert c.post("/api/v1/admin/tokens/%s/rotate" % ops["token_hash"], headers=RF).status_code == 403
    assert c.post("/api/v1/admin/tokens/%s/revoke" % ci["token_hash"], headers=RF).status_code == 200
    r = c.post("/api/v1/admin/tokens/%s/rotate" % ci["token_hash"], headers=RF)
    assert r.status_code == 409 and "revoked" in r.json()["detail"]
    live = c.post(url, headers=RF, json={"name": "ci2", "scopes": ["publish"]}).json()
    assert c.post("/api/v1/admin/tokens/%s/rotate" % live["token_hash"], headers=RF).status_code == 200
    assert c.post("/api/v1/admin/tokens/%s/rotate" % ops["token_hash"], headers=ROOT).status_code == 200
