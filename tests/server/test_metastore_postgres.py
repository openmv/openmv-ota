"""The metadata store against a REAL Postgres, with the REAL connection pool.

Opt-in (like the SoftHSM signer test): set ``OPENMV_OTA_PG_DSN`` to a disposable database and
these run; otherwise they skip. The rest of the suite runs on SQLite, which cannot see two
classes of production bug -- SQL that only one dialect accepts (``INSERT OR REPLACE`` was one,
and failed every new advisory on the production store), and races between pooled connections,
which the old single locked connection hid. Each test gets a fresh schema.

A local server with no install: ``pip install pgserver`` and
``pgserver.get_server(dir).get_uri()``.
"""
import os
import threading
import time
import uuid

import pytest

DSN = os.environ.get("OPENMV_OTA_PG_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="set OPENMV_OTA_PG_DSN to run against Postgres")


@pytest.fixture
def pg():
    import psycopg

    from openmv_ota.server.metastore import PostgresMetadataStore

    schema = "t_" + uuid.uuid4().hex[:12]
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("CREATE SCHEMA %s" % schema)
    sep = "&" if "?" in DSN else "?"
    store = PostgresMetadataStore(DSN + sep + "options=-csearch_path%3D" + schema, pool_size=8)
    store.migrate()
    try:
        yield store
    finally:
        store.close()
        with psycopg.connect(DSN, autocommit=True) as c:
            c.execute("DROP SCHEMA %s CASCADE" % schema)


def test_instances_starting_together_migrate_one_at_a_time():
    """Each a store of its own (its own pool), on one fresh schema, all migrating at once."""
    import psycopg

    from openmv_ota.server.metastore import _MIGRATIONS, PostgresMetadataStore
    schema = "t_" + uuid.uuid4().hex[:12]
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute('CREATE SCHEMA "%s"' % schema)
    sep = "&" if "?" in DSN else "?"
    dsn = DSN + sep + "options=-csearch_path%3D" + schema
    stores = [PostgresMetadataStore(dsn, pool_size=2) for _ in range(3)]
    got, errors = [], []

    def start(st):
        try:
            got.append(st.migrate())
        except Exception as e:                       # noqa: BLE001 - collected, asserted below
            errors.append(e)
    try:
        threads = [threading.Thread(target=start, args=(st,)) for st in stores]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
        assert errors == [] and got == [len(_MIGRATIONS)] * 3
    finally:
        for st in stores:
            st.close()
        with psycopg.connect(DSN, autocommit=True) as c:
            c.execute('DROP SCHEMA "%s" CASCADE' % schema)


def _hammer(n_threads, fn):
    errors, results = [], []
    lock = threading.Lock()

    def run(i):
        try:
            r = fn(i)
            with lock:
                results.append(r)
        except Exception as e:                       # noqa: BLE001 - collected and asserted
            with lock:
                errors.append(repr(e))

    ts = [threading.Thread(target=run, args=(i,)) for i in range(n_threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return results, errors


def test_migrates_a_fresh_database_on_one_pinned_connection(pg):
    from openmv_ota.server.metastore import _MIGRATIONS

    assert int(pg.get_meta("schema_version")) == len(_MIGRATIONS)
    assert pg.migrate() == len(_MIGRATIONS)                     # idempotent


def test_the_audit_chain_survives_concurrent_appenders(pg):
    """The race 7a801a9 fixed with the process lock -- which no longer spans pooled
    connections. The advisory lock has to hold it now."""
    results, errors = _hammer(16, lambda i: [pg.append_audit(actor="t%d" % i, action="x.y")
                                             for _ in range(10)])
    assert errors == []
    seqs = sorted(s for r in results for s in r)
    assert seqs == list(range(1, 161))
    assert pg.audit_chain_ok()


def test_publish_counters_never_repeat_under_concurrency(pg):
    pg.add_account("acct", "A")
    results, errors = _hammer(16, lambda i: [pg.next_publish_seq("acct") for _ in range(10)])
    assert errors == []
    got = sorted(n for r in results for n in r)
    assert got == list(range(1, 161))
    assert pg.next_publish_seq("nobody") is None


def test_declaring_one_cohort_concurrently_is_not_an_error(pg):
    _, errors = _hammer(16, lambda i: pg.declare_cohort("beta", "acct"))
    assert errors == []
    n = pg.query_one("SELECT COUNT(*) AS n FROM cohorts WHERE account_id = ? AND cohort = ?",
                     ("acct", "beta"))["n"]
    assert n == 1


def test_a_new_advisory_inserts_on_postgres(pg):
    finding = {"vuln_id": "CVE-1", "component": "mbedtls", "version": "3.0",
               "severity": "high", "summary": "s"}
    out = pg.upsert_advisories("rel-1", [finding], "acct")
    assert [a["vuln_id"] for a in out["new"]] == ["CVE-1"]
    again = pg.upsert_advisories("rel-1", [finding], "acct")          # a repeat refreshes
    assert again["new"] == []
    assert pg.upsert_advisories("rel-1", [], "acct")["cleared"] == 1   # and a drop clears


def test_concurrent_reconciles_announce_a_finding_once(pg):
    """Overlapping scans (the scheduler and an API call, or two instances) used to both
    read "not active" and both report the same finding as new -- duplicate audit events."""
    finding = {"vuln_id": "CVE-2", "component": "lwip", "version": "2.1",
               "severity": "low", "summary": ""}
    results, errors = _hammer(8, lambda i: pg.upsert_advisories("rel-2", [finding], "acct"))
    assert errors == []
    assert sum(len(r["new"]) for r in results) == 1
    results, errors = _hammer(8, lambda i: pg.upsert_advisories("rel-2", [], "acct"))
    assert errors == []
    assert sum(r["cleared"] for r in results) == 1


def test_two_webhook_workers_never_claim_the_same_delivery(pg):
    hook = pg.add_webhook(account_id="acct", url="https://example.invalid/h", events=["*"],
                          secret="s")
    for i in range(40):
        pg.enqueue_delivery(hook["webhook_id"], i + 1, "x.y")
    now = time.time() + 1
    results, errors = _hammer(8, lambda i: [d["delivery_id"]
                                            for d in pg.claim_due_deliveries(now, limit=40)])
    assert errors == []
    claimed = [d for r in results for d in r]
    assert len(claimed) == len(set(claimed)) == 40


def test_rate_counters_are_exact_under_concurrency(pg):
    """One atomic upsert per hit: concurrent instances can never under-count each other."""
    results, errors = _hammer(16, lambda i: [pg.rate_hit("10.0.0.1", 600) for _ in range(10)])
    assert errors == []
    assert sorted(n for r in results for n in r) == list(range(1, 161))
    assert pg.rate_sweep(660) == 1


def test_every_list_sort_runs_on_postgres(pg):
    """Each sortable list, by every sort key and both directions. `COLLATE NOCASE` is
    SQLite-only: on Postgres it failed the device, release, rollout and advisory lists
    sorted by name (a 500 on the rollout and cohort pages) while every SQLite test passed."""
    pg.add_release(release_id="rel_1", product_id=7, product="p", version="1.0.0",
                   payload_version=1, min_platform_version=0, image_sha256="ab", image_size=1,
                   representations=[{"format": "full", "size": 9}], manifest_key="m",
                   image_key="i", account_id="acct", display_name="Beta")
    pg.add_rollout(rollout_id="ro_1", release_id="rel_1", product_id=7, cohort="__default__",
                   percent=10, account_id="acct", display_name="alpha")
    pg.upsert_device(device_id="d1", product_id=7, current_version="1.0.0", account_id="acct")
    pg.upsert_advisories("rel_1", [{"vuln_id": "CVE-1", "component": "c", "version": "1",
                                    "severity": "low", "summary": ""}], "acct")
    pg.append_audit(actor="t", action="x.y", account_id="acct")
    for d in ("asc", "desc"):
        for key in pg.RELEASE_SORTS:
            assert pg.list_releases(account_id="acct", sort=key, direction=d)
        for key in pg.ROLLOUT_SORTS:
            assert pg.list_rollouts(account_id="acct", sort=key, direction=d)
        for key in pg.DEVICE_SORTS:
            assert pg.list_devices(account_id="acct", product_id=7, cohort="__default__",
                                   sort=key, direction=d)
        for key in pg.ADVISORY_SORTS:
            assert pg.list_advisories(account_id="acct", sort=key, direction=d)
        for key in pg.AUDIT_SORTS:
            assert pg.read_audit(account_id="acct", sort=key, direction=d)
    assert pg.get_release("rel_1")["download_size"] == 9              # v33 on Postgres too


def test_unclaimed_boards_and_claims_on_postgres(pg):
    pg.add_account("acct", "acct")
    for dev in ("a", "b", "a"):                                        # a repeat refreshes
        pg.note_unclaimed(dev, "acct", "ARDUINO_GIGA", 7)
    rows, total = pg.unclaimed("acct", 50, 0)
    assert total == 2 and {r["device_id"] for r in rows} == {"a", "b"}
    assert pg.unclaimed(None, 1, 1)[1] == 2
    pg.drop_unclaimed("a")
    pg.upsert_device(device_id="OPENMV4:1", product_id=7, account_id="acct")
    pg.put_registration("OPENMV4:1", "acct", record=b"r", signature="s", identity="04",
                        exchange="04", desk_key_id=1, issued="2026-01-01T00:00:00Z",
                        registered_by="d")
    pg.put_registration("OPENMV4:2", "acct", record=b"r", signature="s", identity="04",
                        exchange="04", desk_key_id=1, issued="2026-01-01T00:00:00Z",
                        registered_by="d")
    assert pg.claimed_count("acct") == 2                               # one seat per camera
    assert pg.delete_registration("OPENMV4:1")["account_id"] == "acct"
    assert pg.get_device("OPENMV4:1") is None and pg.claimed_count("acct") == 1



def test_a_new_camera_waits_for_the_seat_another_is_taking(pg):
    """The limit is counted under a lock on the account's row: a registration that starts while
    another holds the row waits for it, then counts the camera it added, and is refused."""
    import psycopg
    kw = dict(record=b"r", signature="s", identity="04", exchange="04", desk_key_id=1,
              issued="2026-01-01T00:00:00Z", registered_by="d")
    pg.add_account("acct", "acct")
    pg.set_device_limit("acct", 1)
    schema = pg.query_one("SELECT current_schema() AS s")["s"]
    got = []
    with psycopg.connect(DSN) as other:                 # the request already taking the seat
        other.execute("SET search_path TO %s" % schema)
        other.execute("SELECT device_limit FROM accounts WHERE account_id = 'acct' FOR UPDATE")
        racer = threading.Thread(
            target=lambda: got.append(pg.put_registration("OPENMV4:2", "acct", new=True, **kw)))
        racer.start()
        time.sleep(1.0)
        assert got == []                                # held at the account's row
        other.execute("INSERT INTO device_registrations (device_id, account_id, record, "
                      "signature, identity, exchange, desk_key_id, issued, registered_at, "
                      "registered_by) VALUES ('OPENMV4:1', 'acct', 'r', 's', '04', '04', 1, "
                      "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'd')")
        other.commit()
        racer.join(10)
    assert got == ["full"] and pg.get_registration("OPENMV4:2") is None
    assert pg.put_registration("OPENMV4:1", "other", **kw) == "taken"

def test_a_camera_under_a_sibling_name_is_taken_on_postgres(pg):
    """The unit's unique index refuses a second name for one camera (SQLSTATE 23505), which the
    store reads as "taken" and rolls back: the connection goes on working."""
    kw = dict(record=b"r", signature="s", identity="04", exchange="04", desk_key_id=1,
              issued="2026-01-01T00:00:00Z", registered_by="d")
    assert pg.put_registration("OPENMV4P:1", "a", unit="OPENMV4:1", **kw) is None
    assert pg.put_registration("OPENMVPT:1", "b", unit="OPENMV4:1", **kw) == "taken"
    assert pg.get_registration("OPENMVPT:1") is None
    assert pg.put_registration("OPENMV4:2", "b", unit="OPENMV4:2", **kw) is None


def test_rollout_device_states_and_successor_on_postgres(pg):
    """The state CASE carries parameters in the SELECT, the GROUP BY and the WHERE at once --
    each placeholder must land in order on Postgres as it does on SQLite."""
    pg.add_release(release_id="rel_1", product_id=7, product="p", version="1.0.0",
                   payload_version=10, min_platform_version=0, image_sha256="ab", image_size=1,
                   representations=[{"format": "full", "size": 9}], manifest_key="m",
                   image_key="i", account_id="acct")
    pg.add_rollout(rollout_id="ro_1", release_id="rel_1", product_id=7, cohort="__default__",
                   percent=10, account_id="acct")
    pg.add_rollout(rollout_id="ro_2", release_id="rel_1", product_id=7, cohort="__default__",
                   percent=10, account_id="acct", display_name="next", state="paused")
    pg.upsert_device(device_id="d1", product_id=7, current_payload_version=10, account_id="acct")
    pg.upsert_device(device_id="d2", product_id=7, current_payload_version=9, account_id="acct",
                     last_offered_release_id="rel_1")
    ro = pg.get_rollout("ro_1")
    rows, total, states = pg.rollout_devices(ro, (10, 0), sort="device", state="offered", q="d")
    assert [r["device_id"] for r in rows] == ["d2"] and total == 1
    assert states == {"failed": 0, "updated": 1, "ahead": 0, "offered": 1, "unoffered": 0}
    assert pg.rollout_successor(ro)["rollout_id"] == "ro_2"
    assert pg.rollout_successor(pg.get_rollout("ro_2")) is None


def test_a_conditional_rollout_write_and_the_reach_filter_on_postgres(pg):
    """The auto-pause's write is conditional on the state it read (its rowcount says whether
    it landed), and the reach's filter orders each camera as the offer does."""
    pg.add_rollout(rollout_id="ro_1", release_id="rel_1", product_id=7, cohort="__default__",
                   percent=10, account_id="acct")
    pg.update_rollout("ro_1", state="paused", pause_reason="failure_limit")
    assert pg.update_rollout("ro_1", if_state="active", pause_reason="operator") is False
    assert pg.get_rollout("ro_1")["pause_reason"] == "failure_limit"
    assert pg.update_rollout("ro_1", if_state="paused", percent=20) is True
    pg.update_rollout("ro_1", pause_reason="superseded")
    assert pg.update_rollout("ro_1", if_state="paused", percent=30) is False
    pg.upsert_device(device_id="v", product_id=0, current_payload_version=1, account_id="acct")
    pg.upsert_device(device_id="s", product_id=0, current_payload_version=9, publish_seq=4,
                     orders_by_seq=True, account_id="acct")
    pg.upsert_device(device_id="s_on", product_id=0, current_payload_version=1, publish_seq=5,
                     orders_by_seq=True, account_id="acct")
    assert list(pg.device_ids(product_id=0, account_id="acct", reachable_by=(2, 5, 0))) == \
        ["s", "v"]
    assert pg.count_devices(product_id=0, account_id="acct", reachable_by=(2, 5, 0)) == 2
    # a pin on the device or on its cohort holds it from every rollout; so does a boot stub
    # older than the release needs
    pg.set_device_pin("v", "rel_x", account_id="acct")
    assert list(pg.device_ids(product_id=0, account_id="acct", reachable_by=(2, 5, 0))) == ["s"]
    assert pg.count_devices(product_id=0, account_id="acct", reachable_by=(2, 5, 3)) == 0
    pg.set_cohort_pin(0, "__default__", "rel_x", account_id="acct")
    assert pg.count_devices(product_id=0, account_id="acct", reachable_by=(2, 5, 0)) == 0


def test_one_active_rollout_per_cohort_on_postgres(pg):
    """The partial unique index, its ON CONFLICT and the refused resume, on Postgres; the
    percent kept by CASE; a deactivated account's token through the LEFT JOIN."""
    assert pg.add_rollout(rollout_id="ro_a", release_id="r", product_id=7, cohort="c",
                          percent=10, account_id="acct") is True
    assert pg.add_rollout(rollout_id="ro_b", release_id="r", product_id=7, cohort="c",
                          percent=10, account_id="acct") is False
    assert pg.add_rollout(rollout_id="ro_b", release_id="r", product_id=7, cohort="c",
                          percent=10, account_id="acct", state="paused") is True
    assert pg.update_rollout("ro_b", if_state="paused", state="active") is False
    assert pg.update_rollout("ro_a", percent=5) is True
    assert pg.get_rollout("ro_a")["percent"] == 10
    pg.add_account("acct", "A")
    pg.add_token("h", "t", ["observe"], account_id="acct")
    assert pg.get_token("h")["account_active"] == 1
    pg.set_account_active("acct", False)
    assert pg.get_token("h")["account_active"] == 0


def test_every_view_of_a_camera_against_a_release_orders_it_as_the_offer_does_on_postgres(pg):
    """The not-yet-on filter, the fleet's behind / up to date, the rollout list's progress and
    the rollout state each order a camera built with PRODUCT_ID 0 by the publish counter, as
    the offer does -- on Postgres as on SQLite."""
    pg.add_release(release_id="rel", product_id=0, product="p", version="2.0.0",
                   payload_version=2, publish_seq=5, min_platform_version=0, image_sha256="ab",
                   image_size=1, representations=[{"format": "full", "size": 9}],
                   manifest_key="m", image_key="i", account_id="acct")
    pg.add_rollout(rollout_id="ro", release_id="rel", product_id=0, cohort="__default__",
                   percent=10, account_id="acct")
    for dev, pv, seq, by_seq in (("v_behind", 1, 9, False), ("v_on", 2, 0, False),
                                 ("s_behind", 7, 4, True), ("s_on", 1, 5, True),
                                 ("s_ahead", 1, 6, True)):
        pg.upsert_device(device_id=dev, product_id=0, current_payload_version=pv,
                         publish_seq=seq, orders_by_seq=by_seq, account_id="acct")

    def ids(**filters):
        return sorted(d["device_id"] for d in pg.list_devices(product_id=0, account_id="acct",
                                                              **filters))

    assert ids(older_than=(2, 5)) == ["s_behind", "v_behind"]
    assert ids(behind=True) == ["s_behind", "v_behind"]
    assert ids(up_to_date=True) == ["s_ahead", "s_on", "v_on"]
    assert pg.list_rollouts(product_id=0, account_id="acct")[0]["up_to_date"] == 3
    rows, total, states = pg.rollout_devices(pg.get_rollout("ro"), (2, 5))
    assert {r["device_id"]: r["rollout_state"] for r in rows} == {
        "v_behind": "unoffered", "s_behind": "unoffered", "v_on": "updated",
        "s_on": "updated", "s_ahead": "ahead"}
    assert states == {"failed": 0, "updated": 2, "ahead": 1, "offered": 0, "unoffered": 2}
