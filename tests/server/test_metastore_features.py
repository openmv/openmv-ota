"""The metastore feature methods: releases, rollouts, the device registry, tokens, audit.

Everything groups by product_id (int) -- the manifest/check-in join key.
"""

from __future__ import annotations

from openmv_ota.server.metastore import SqliteMetadataStore

BID = 7          # a product_id


def _store() -> SqliteMetadataStore:
    s = SqliteMetadataStore(":memory:")
    s.migrate()
    return s


def _add_release(s, **kw):
    base = dict(release_id="rel1", product_id=BID, product="P", version="1.1.0",
                payload_version=0x01010000, min_platform_version=0, image_sha256="ab" * 32,
                image_size=1000, representations=[{"format": "full", "url": "x.img.gz", "size": 900}],
                manifest_key="m/rel1", image_key="i/rel1")
    s.add_release(**{**base, **kw})


# --- releases -------------------------------------------------------------------------------

def test_release_add_get_list_latest():
    s = _store()
    assert s.latest_release_payload_version(BID) is None
    _add_release(s)
    r = s.get_release("rel1")
    assert r["product_id"] == BID and r["representations"][0]["format"] == "full"
    _add_release(s, release_id="rel2", version="1.2.0", payload_version=0x01020000)
    assert [x["release_id"] for x in s.list_releases(BID)] == ["rel2", "rel1"]   # pv desc
    assert s.latest_release_payload_version(BID) == 0x01020000
    assert s.get_release("nope") is None and s.list_releases(999) == []


# --- rollouts -------------------------------------------------------------------------------

def test_rollout_lifecycle():
    s = _store()
    _add_release(s)
    s.add_rollout(rollout_id="ro1", release_id="rel1", product_id=BID, cohort="__default__",
                  percent=5)
    assert s.get_rollout("ro1")["state"] == "active" and s.get_rollout("ro1")["percent"] == 5
    assert s.active_rollout(BID, "__default__")["rollout_id"] == "ro1"
    s.update_rollout("ro1", percent=50)
    assert s.get_rollout("ro1")["percent"] == 50
    assert s.update_rollout("ro1", state="paused") is True
    assert s.active_rollout(BID, "__default__") is None
    # a write decided on a read of an active rollout lands only while it is still active
    assert s.update_rollout("ro1", if_state="active", pause_reason="failure_limit") is False
    assert s.get_rollout("ro1")["pause_reason"] is None
    assert s.update_rollout("ro1", if_state="paused", percent=60) is True
    assert s.update_rollout("ghost", percent=60) is False
    # the keys become SQL column names: anything off the allow-list is refused, not spliced
    import pytest
    with pytest.raises(ValueError, match="not an updatable column"):
        s.update_rollout("ro1", **{"state = 'active' --": 1})
    with pytest.raises(ValueError, match="account_id"):
        s.update_webhook("wh1", account_id="someone-else")
    assert [r["rollout_id"] for r in s.list_rollouts(BID)] == ["ro1"]
    assert [r["rollout_id"] for r in s.list_rollouts()] == ["ro1"]


def test_the_database_holds_one_active_rollout_per_cohort():
    """Superseding was the handler's read then write, which two at once both passed. The
    unique index is the backstop: a second active rollout for one (account, product,
    cohort) is neither inserted nor resumed into being."""
    s = _store()
    add = dict(release_id="rel1", product_id=BID, percent=5)
    assert s.add_rollout(rollout_id="ro1", cohort="c", **add) is True
    assert s.add_rollout(rollout_id="ro2", cohort="c", **add) is False
    assert s.get_rollout("ro2") is None
    assert s.add_rollout(rollout_id="ro2", cohort="c", state="paused", **add) is True
    assert s.update_rollout("ro2", state="active") is False             # ro1 holds the cohort
    assert s.get_rollout("ro2")["state"] == "paused"
    # another cohort, product or account is another key, and a paused or stopped one is none
    assert s.add_rollout(rollout_id="ro3", cohort="d", **add) is True
    assert s.add_rollout(rollout_id="ro4", cohort="c", account_id="a", **add) is True
    assert s.add_rollout(rollout_id="ro5", cohort="c", state="stopped", **add) is True
    s.update_rollout("ro1", state="paused")
    assert s.update_rollout("ro2", state="active") is True


def test_a_rollout_write_refused_for_another_reason_still_raises(monkeypatch):
    import sqlite3

    import pytest
    s = _store()

    def broken(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(s, "execute", broken)
    with pytest.raises(sqlite3.OperationalError):
        s.update_rollout("ro1", percent=5)


def test_a_postgres_unique_violation_is_told_by_its_sqlstate():
    class UniqueViolation(Exception):
        sqlstate = "23505"
    assert SqliteMetadataStore._is_unique_violation(UniqueViolation("duplicate key value"))
    assert not SqliteMetadataStore._is_unique_violation(RuntimeError("deadlock detected"))


def test_a_rollout_write_keeps_the_larger_percent_and_can_wait_on_a_stage():
    """A raise decided on a stale read cannot lower one written since; a write for a stage
    lands only while the ramp is still at it."""
    s = _store()
    s.add_rollout(rollout_id="ro1", release_id="rel1", product_id=BID, cohort="c", percent=50)
    assert s.update_rollout("ro1", percent=30) is True
    assert s.get_rollout("ro1")["percent"] == 50
    assert s.update_rollout("ro1", percent=70) is True
    assert s.get_rollout("ro1")["percent"] == 70
    s.update_rollout("ro1", stage_index=2)
    assert s.update_rollout("ro1", if_stage=1, stage_index=2) is False
    assert s.update_rollout("ro1", if_stage=2, if_state="active", stage_index=3) is True


def test_a_token_carries_whether_its_account_is_active():
    s = _store()
    s.add_account("acct", "A")
    s.add_token("h1", "t", ["observe"], account_id="acct")
    s.add_token("h2", "root", ["accounts.all"])          # the implicit account: no row
    assert s.get_token("h1")["account_active"] == 1 and s.get_token("h2")["account_active"] == 1
    s.set_account_active("acct", False)
    assert s.get_token("h1")["account_active"] == 0


def test_rollout_bump_counters():
    s = _store()
    s.add_rollout(rollout_id="ro1", release_id="rel1", product_id=1, cohort="c", percent=100)
    s.bump_rollout("ro1", attempted=1)
    s.bump_rollout("ro1", attempted=1, updated=1)
    s.bump_rollout("ro1", attempted=1, failures=1)
    r = s.get_rollout("ro1")
    assert (r["attempted"], r["updated"], r["failures"]) == (3, 1, 1)


# --- the device registry --------------------------------------------------------------------

def test_device_upsert_insert_then_update():
    s = _store()
    s.upsert_device(device_id="d1", product_id=BID, board="OPENMV_N6", current_version="1.0.0",
                    current_payload_version=0x01000000, slot="FRONT")
    d = s.get_device("d1")
    assert d["current_version"] == "1.0.0" and d["board"] == "OPENMV_N6"
    assert d["first_seen"] == d["last_seen"]
    first_seen = d["first_seen"]
    s.upsert_device(device_id="d1", product_id=BID, current_version="1.1.0",
                    current_payload_version=0x01010000, slot="FRONT", last_offered_release_id="rel1")
    d2 = s.get_device("d1")
    assert d2["current_version"] == "1.1.0" and d2["first_seen"] == first_seen
    assert d2["last_offered_release_id"] == "rel1"
    s.upsert_device(device_id="d1", product_id=BID, current_version="1.1.0")    # no offer
    assert s.get_device("d1")["last_offered_release_id"] == "rel1"            # COALESCE keeps it
    assert s.get_device("missing") is None


def test_device_stub_is_overwritten_not_coalesced():
    """The stub columns follow the LATEST report: a camera reflashed with stock firmware reports
    no stub, and the row must say so (unlike the slot columns, which keep the last report)."""
    s = _store()
    s.upsert_device(device_id="d1", product_id=BID, stub=(1, "normal"))
    d = s.get_device("d1")
    assert (d["stub_version"], d["stub_reason"]) == (1, "normal")
    s.upsert_device(device_id="d1", product_id=BID)
    d = s.get_device("d1")
    assert (d["stub_version"], d["stub_reason"]) == (None, None)


def test_device_cohort_not_reset_by_checkin():
    s = _store()
    s.upsert_device(device_id="d1", product_id=1, cohort="beta")
    s.upsert_device(device_id="d1", product_id=1, current_version="2.0.0")      # a plain check-in
    assert s.get_device("d1")["cohort"] == "beta"                             # admin cohort preserved


def test_list_devices_and_fleet_summary():
    """The summary answers "how exposed is this rollout", which under A/B is no longer a
    question about slot NAMES -- those just say which half of flash a device is running from."""
    s = _store()
    s.upsert_device(device_id="d1", product_id=1, current_version="1.0.0", slot="A",
                    confirmed=1, fallback_payload_version=0x00FF0000)
    s.upsert_device(device_id="d2", product_id=1, current_version="1.1.0", slot="B",
                    confirmed=0, fallback_payload_version=0x01000000)   # mid-trial
    s.upsert_device(device_id="d3", product_id=1, current_version="1.0.0", slot="A",
                    confirmed=1, fallback_reason="B:body-sha")          # fell back
    s.upsert_device(device_id="e1", product_id=2, current_version="9.0.0", slot="A")
    assert {d["device_id"] for d in s.list_devices(1)} == {"d1", "d2", "d3"}
    assert len(s.list_devices()) == 4 and len(s.list_devices(1, limit=2)) == 2
    fs = s.fleet_summary(1)
    assert fs["total"] == 3
    prod = fs["products"]["1"]
    assert prod["by_version"] == {"1.0.0": 2, "1.1.0": 1}
    assert fs["fell_back"] == 1          # the rollout alarm
    assert fs["unconfirmed"] == 1        # mid-trial, and therefore deferring further updates
    # what the fleet would fall back TO -- None means the device did not say
    assert prod["by_fallback"] == {0x00FF0000: 1, 0x01000000: 1, None: 1}
    assert s.fleet_summary()["total"] == 4


# --- admin tokens ---------------------------------------------------------------------------

def test_tokens():
    s = _store()
    assert s.count_tokens() == 0
    s.add_token("h1", "ci", ["publish", "manage"])
    t = s.get_token("h1")
    assert t["scopes"] == ["publish", "manage"] and t["revoked"] == 0
    s.revoke_token("h1")
    assert s.get_token("h1")["revoked"] == 1 and s.count_tokens() == 1
    s.add_token("h2", "viewer", [])
    assert s.get_token("h2")["scopes"] == []
    assert {t["name"] for t in s.list_tokens()} == {"ci", "viewer"}
    assert s.get_token("nope") is None


def test_tokens_by_account_and_bulk_revoke():
    s = _store()
    s.add_token("a1", "ci", ["publish"], account_id="acctA")
    s.add_token("a2", "laptop", ["manage"], account_id="acctA")
    s.add_token("b1", "ci", ["publish"], account_id="acctB")
    # list_tokens carries account_id and filters by it
    assert {t["token_hash"] for t in s.list_tokens(account_id="acctA")} == {"a1", "a2"}
    assert all(t["account_id"] == "acctA" for t in s.list_tokens(account_id="acctA"))
    # bulk-revoke one account's tokens; the other account is untouched
    assert s.revoke_account_tokens("acctA") == 2
    assert s.get_token("a1")["revoked"] == 1 and s.get_token("a2")["revoked"] == 1
    assert s.get_token("b1")["revoked"] == 0
    assert s.revoke_account_tokens("acctA") == 0                # idempotent: already revoked


def test_account_rename_and_active():
    s = _store()
    s.add_account("acctA", "A")
    assert s.get_account("acctA")["active"] == 1                # active by default
    s.rename_account("acctA", "B")
    assert s.get_account("acctA")["name"] == "B"
    s.set_account_active("acctA", False)
    assert s.get_account("acctA")["active"] == 0
    s.set_account_active("acctA", True)
    assert s.get_account("acctA")["active"] == 1


# --- the hash-chained audit log -------------------------------------------------------------

def test_audit_sort_ties_list_newest_first():
    # a history sorted by actor/action lists equal keys newest first, like the default view
    s = _store()
    for _ in range(3):
        s.append_audit(actor="ci", action="advisory.scan", entity_type="release", entity_id="r")
    for d in ("asc", "desc"):
        assert [x["seq"] for x in s.read_audit(sort="actor", direction=d)] == [3, 2, 1]


def test_audit_chain_and_read():
    s = _store()
    assert s.read_audit() == [] and s.audit_chain_ok() is True
    assert s.append_audit(actor="ci", action="release.publish", entity_type="release",
                          entity_id="rel1", data={"v": "1.1.0"}) == 1
    assert s.append_audit(actor="ci", action="rollout.create", entity_type="rollout",
                          entity_id="ro1") == 2
    e = s.read_audit()
    assert [x["action"] for x in e] == ["release.publish", "rollout.create"]
    assert e[0]["data"] == {"v": "1.1.0"} and e[1]["data"] == {}
    assert e[0]["prev_hash"] == "" and e[1]["prev_hash"] == e[0]["entry_hash"]
    assert s.audit_chain_ok() is True
    assert [x["seq"] for x in s.read_audit(since_seq=1)] == [2]
    assert len(s.read_audit(limit=1)) == 1


def test_audit_tamper_detected():
    s = _store()
    s.append_audit(actor="a", action="x")
    s.append_audit(actor="b", action="y")
    s.execute("UPDATE audit SET action = 'HACKED' WHERE seq = 1")
    assert s.audit_chain_ok() is False


def test_moving_an_audit_entry_to_another_account_or_product_breaks_the_chain():
    """The account and product were left out of the hash: an entry could be refiled under
    another account without the chain noticing."""
    for column, value in (("account_id", "acctB"), ("product_id", 9)):
        s = _store()
        s.append_audit(actor="a", action="x", account_id="acctA", product_id=7)
        s.append_audit(actor="b", action="y", account_id="acctA")
        assert s.audit_chain_ok() is True
        s.execute("UPDATE audit SET %s = ? WHERE seq = 1" % column, (value,))
        assert s.audit_chain_ok() is False, column


def test_a_bar_inside_an_audit_field_does_not_let_two_entries_hash_alike():
    """Joined with an unescaped `|`, actor 'a|b' + action 'c' hashed as actor 'a' + action
    'b|c': one entry could be rewritten as the other with the chain intact."""
    from openmv_ota.server.metastore import _audit_hash
    assert _audit_hash("", "t", "a|b", "c", "", "", "{}", "", None) != \
        _audit_hash("", "t", "a", "b|c", "", "", "{}", "", None)
    s = _store()
    s.append_audit(actor="a|b", action="c")
    s.execute("UPDATE audit SET actor = 'a', action = 'b|c' WHERE seq = 1")
    assert s.audit_chain_ok() is False


def test_fleet_bases_groups_by_version_and_bytes():
    """The release-planning read: distinct (payload_version, body_sha256) with device counts.
    Grouped by exact bytes -- two rows for one version is a republish split, and only the row
    matching the store's bytes can take a delta."""
    s = _store()
    s.upsert_device(device_id="d1", product_id=1, current_payload_version=0x01000000,
                    body_sha256="aa" * 32)
    s.upsert_device(device_id="d2", product_id=1, current_payload_version=0x01000000,
                    body_sha256="aa" * 32)
    s.upsert_device(device_id="d3", product_id=1, current_payload_version=0x01000000,
                    body_sha256="bb" * 32)              # same version, republished bytes
    s.upsert_device(device_id="d4", product_id=1, current_payload_version=0x01000100)
    #                                               ^ no sha reported -> grouped under ""
    s.upsert_device(device_id="e1", product_id=2, current_payload_version=0x02000000,
                    body_sha256="cc" * 32)              # another product -> filtered out
    rows = s.fleet_bases(1)
    assert [(r["payload_version"], r["body_sha256"], r["devices"]) for r in rows] == [
        (0x01000000, "aa" * 32, 2),
        (0x01000100, "", 1),
        (0x01000000, "bb" * 32, 1),
    ]
    assert len(s.fleet_bases()) == 4                    # unfiltered sees every product


def test_fleet_bases_scopes_by_account():
    s = _store()
    s.upsert_device(device_id="d1", product_id=1, current_payload_version=1,
                    body_sha256="aa" * 32, account_id="acctA")
    s.upsert_device(device_id="d2", product_id=1, current_payload_version=1,
                    body_sha256="aa" * 32, account_id="acctB")
    assert [r["devices"] for r in s.fleet_bases(1, account_id="acctA")] == [1]
    # the root's account is '': a falsy id read as "no filter" handed it every tenant's fleet
    assert s.fleet_bases(1, account_id="") == []


def test_upsert_device_keeps_the_last_reported_body_sha():
    """COALESCE like the fallback column: a check-in that says nothing about slots keeps the
    last report rather than blanking it."""
    s = _store()
    s.upsert_device(device_id="d1", product_id=1, body_sha256="aa" * 32)
    s.upsert_device(device_id="d1", product_id=1)                       # says nothing
    assert s.get_device("d1")["body_sha256"] == "aa" * 32
    s.upsert_device(device_id="d1", product_id=1, body_sha256="bb" * 32)  # new install
    assert s.get_device("d1")["body_sha256"] == "bb" * 32


def test_append_audit_is_atomic_under_concurrent_appenders():
    """The seq is MAX(seq)+1 and each entry hashes onto the previous one, so two appenders that
    read the same last row collide on the UNIQUE seq and fork the chain -- the 500 a publish hit
    when it raced the periodic advisory scan. Holding the store lock across the read and the
    insert serializes them: every seq lands, exactly once, and the chain stays intact."""
    import threading

    s = _store()
    n_threads, per_thread = 8, 40
    errors: list = []

    def worker():
        try:
            for _ in range(per_thread):
                s.append_audit(actor="t", action="x")
        except Exception as e:  # noqa: BLE001 -- any raise (IntegrityError included) fails the test
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    total = n_threads * per_thread
    seqs = [r["seq"] for r in s.query_all("SELECT seq FROM audit ORDER BY seq")]
    assert seqs == list(range(1, total + 1))          # every seq present, unique, none lost
    assert s.audit_chain_ok()                          # prev_hash/entry_hash chain unbroken
