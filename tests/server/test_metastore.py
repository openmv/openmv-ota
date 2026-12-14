"""The SQL metadata store: migrations, the meta kv, sqlite/postgres dispatch + param style."""

from __future__ import annotations

import sqlite3
import sys

import pytest

from openmv_ota.server import metastore as ms
from openmv_ota.server.errors import ServerError
from openmv_ota.server.metastore import (
    PostgresMetadataStore,
    SqliteMetadataStore,
    _sqlite_path,
    build_metastore,
)
from openmv_ota.server.settings import ServerSettings


def _mem() -> SqliteMetadataStore:
    return SqliteMetadataStore(":memory:")


def _settings(**kw):
    kw.setdefault("swd_ids_verify_url", "u")
    kw.setdefault("swd_ids_verify_token", "t")
    return ServerSettings(**kw)


def test_migrate_creates_meta_and_records_version():
    s = _mem()
    v = s.migrate()
    assert v == len(ms._MIGRATIONS)
    assert s.get_meta("schema_version") == str(v)
    assert s.migrate() == v                         # idempotent


def test_v30_adds_account_leading_read_indexes():
    """The collection reads and the check-in's active_rollout lookup filter by account_id first;
    v30 adds account-leading composites so they don't scan every account that shares a product_id.
    Additive -- the product_id-leading indexes stay."""
    s = _mem()
    s.migrate()
    idx = {r["name"] for r in s.query_all(
        "SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"idx_rollouts_account", "idx_devices_account", "idx_releases_account"} <= idx
    assert {"idx_rollouts_board_cohort", "idx_devices_board", "idx_releases_board"} <= idx  # kept


def test_meta_upsert():
    s = _mem()
    s.migrate()
    assert s.get_meta("k") is None
    s.set_meta("k", "v1")
    assert s.get_meta("k") == "v1"
    s.set_meta("k", "v2")
    assert s.get_meta("k") == "v2"


def test_migrate_applies_pending_migrations(monkeypatch):
    monkeypatch.setattr(ms, "_MIGRATIONS", [["CREATE TABLE t1 (id INTEGER)"]])
    s = _mem()
    assert s.migrate() == 1
    s.execute("INSERT INTO t1 (id) VALUES (?)", (5,))
    assert s.query_one("SELECT id FROM t1")["id"] == 5
    assert s.query_all("SELECT id FROM t1")[0]["id"] == 5
    assert s.migrate() == 1                          # re-run doesn't re-apply (no CREATE error)


def test_param_style_translation():
    assert _mem()._sql("SELECT ? , ?") == "SELECT ? , ?"          # sqlite: unchanged
    pg = PostgresMetadataStore("postgresql://x", connect=lambda: _mem()._conn)
    assert pg.paramstyle == "%s" and pg._sql("SELECT ? , ?") == "SELECT %s , %s"


def test_postgres_missing_psycopg_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(ServerError, match="server-postgres"):
        PostgresMetadataStore("postgresql://x")


def test_sqlite_path_parsing():
    assert _sqlite_path("sqlite:///:memory:") == ":memory:"
    assert _sqlite_path("sqlite:///./ota.db") == "./ota.db"
    assert _sqlite_path("sqlite:////abs/ota.db") == "/abs/ota.db"


def test_build_metastore_sqlite(tmp_path):
    s = build_metastore(_settings(database_url="sqlite:///" + str(tmp_path / "ota.db")))
    assert isinstance(s, SqliteMetadataStore)
    s.migrate()
    s.close()


def test_build_metastore_postgres_dispatches(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(ServerError, match="server-postgres"):
        build_metastore(_settings(database_url="postgresql://x"))


def test_build_metastore_unsupported_url():
    with pytest.raises(ServerError, match="unsupported database_url"):
        build_metastore(_settings(database_url="mysql://x"))


class _Recorder:
    """A DBAPI-shaped connection that records every statement and commit, answering the
    Postgres-only lock-hygiene query with a canned count."""

    def __init__(self, idle=0):
        self.sql, self.commits, self.idle = [], 0, idle

    def cursor(self):
        rec = self

        class Cur:
            rowcount = 0

            def execute(self, sql, params=()):
                rec.sql.append(sql)

            def fetchone(self):
                if "pg_stat_activity" in rec.sql[-1]:
                    return {"n": rec.idle}
                return {"value": None} if "FROM meta" in rec.sql[-1] else None

            def fetchall(self):
                return []
        return Cur()

    def commit(self):
        self.commits += 1

    def close(self):
        pass


def test_reads_end_their_transaction():
    """A SELECT must not leave the connection idle-in-transaction (on Postgres that holds
    a share lock forever and blocks the next deploy's schema change)."""
    conn = _Recorder()
    s = PostgresMetadataStore("postgresql://x", connect=lambda: conn)
    s.query_one("SELECT 1")
    s.query_all("SELECT 1")
    assert conn.commits == 2


def test_postgres_migrate_clears_blockers_and_caps_the_lock_wait(monkeypatch, capsys):
    monkeypatch.setattr(ms, "_MIGRATIONS", [["CREATE TABLE t1 (id INTEGER)"]])
    conn = _Recorder(idle=2)
    s = PostgresMetadataStore("postgresql://x", connect=lambda: conn)
    assert s.migrate() == 1
    joined = "\n".join(conn.sql)
    i_kill, i_cap, i_ddl, i_reset = (joined.index("pg_terminate_backend"),
                                     joined.index("SET lock_timeout = '30s'"),
                                     joined.index("CREATE TABLE t1"),
                                     joined.index("RESET lock_timeout"))
    assert i_kill < i_cap < i_ddl < i_reset                  # hygiene, cap, DDL, restore
    assert "idle in transaction" in joined and "pid <> pg_backend_pid()" in joined
    assert "ended 2 idle-in-transaction" in capsys.readouterr().err
    # nothing pending: no hygiene, no lock games -- token ops call migrate() routinely
    conn2 = _Recorder(idle=5)
    s2 = PostgresMetadataStore("postgresql://x", connect=lambda: conn2)
    monkeypatch.setattr(ms, "_MIGRATIONS", [])
    s2.migrate()
    assert not any("pg_terminate_backend" in q or "lock_timeout" in q for q in conn2.sql)
    assert "ended" not in capsys.readouterr().err


def test_migrations_are_append_only_and_v23_rekeys_a_real_database(tmp_path):
    """Two things this pins, both learned the hard way.

    **Order is identity.** A migration's version IS its position in the list, and a
    deployed server records the last one it ran. Inserting a new migration ABOVE an old
    one renumbers history: the server's next deploy skips the new work and re-applies
    something it already did -- here, adding a column twice, which fails the migration
    and takes the boot down with it. New migrations append.

    **Dependants are rewritten before the thing they point at.** v23 board-qualifies
    device ids; the binding and the install history join on the OLD key, so they move
    first. Rekeying devices first would strand both against an id that no longer exists.
    """
    from openmv_ota.server import metastore as M

    assert "pause_reason" in M._MIGRATIONS[19][0]          # v20, as production recorded it
    assert "product_id TYPE BIGINT" in M._MIGRATIONS[20][0]
    assert "admin_tokens ADD COLUMN products" in M._MIGRATIONS[21][0]
    assert "device_accounts" in M._MIGRATIONS[22][0]       # dependants first
    assert "UPDATE devices SET device_id" in M._MIGRATIONS[22][-1]

    db = str(tmp_path / "prod.db")
    full = M._MIGRATIONS
    try:                                                   # a server last deployed at v20
        M._MIGRATIONS = full[:20]
        old = M.SqliteMetadataStore(db)
        assert old.migrate() == 20
        # Seeded with the v20 table's own columns, not through upsert_device: the live
        # writer names every column the CURRENT schema has, and this database is old
        # on purpose.
        for did, board in (("3c0021000c51", "OPENMV_N6"), ("noboard", None)):
            old.execute("INSERT INTO devices (device_id, product_id, board, first_seen, "
                        "last_seen) VALUES (?,?,?,?,?)",
                        (did, 7, board, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
        old.bind_device_account("3c0021000c51", "acct", source="learned")
        old.record_deployment(device_id="3c0021000c51", release_id="rel_1", product_id=7,
                              status="installed", reason=None)
    finally:
        M._MIGRATIONS = full

    store = M.SqliteMetadataStore(db)
    assert store.migrate() == 50                           # the deploy applies 21 onward
    assert sorted(d["device_id"] for d in store.list_devices()) == [
        "OPENMV_N6:3c0021000c51", "noboard"]               # board-less rows are left alone
    assert store.device_account("OPENMV_N6:3c0021000c51")["account_id"] == "acct"
    assert store.query_all("SELECT device_id FROM deployments")[0]["device_id"] == \
        "OPENMV_N6:3c0021000c51"
    store.add_token("h", "t", ["observe"], account_id="acct", products=[7])
    assert store.get_token("h")["products"] == [7]
    assert M.SqliteMetadataStore(db).migrate() == 50        # idempotent


def test_parameterless_sql_is_executed_without_a_parameter_sequence():
    """psycopg reads an empty parameter sequence as "interpolate me", so a literal `%`
    in the SQL raises before the statement reaches the server -- and migration v23
    carries one, in `LIKE '%:%'`. sqlite3 ignores paramstyle entirely, so the failure
    exists ONLY in production, on the one code path that must never fail: the migration
    that runs at boot. Pin the contract here, where it can be seen."""
    from openmv_ota.server.metastore import SqlMetadataStore

    class _Cursor:
        def __init__(self):
            self.calls = []

        def execute(self, *args):
            self.calls.append(args)

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class _Conn:
        def __init__(self):
            self.cur = _Cursor()

        def cursor(self):
            return self.cur

        def commit(self):
            pass

        def rollback(self):
            pass

    conn = _Conn()
    store = SqlMetadataStore(conn)
    store.execute("UPDATE devices SET x = 1 WHERE device_id NOT LIKE '%:%'")
    store.execute("UPDATE devices SET cohort = ? WHERE device_id = ?", ("beta", "d1"))
    store.query_one("SELECT 1 AS x")
    store.query_all("SELECT 1 AS x")

    noparams = [c for c in conn.cur.calls if len(c) == 1]
    withparams = [c for c in conn.cur.calls if len(c) == 2]
    assert len(noparams) == 3, "parameterless SQL must not be handed an empty sequence"
    assert len(withparams) == 1 and withparams[0][1] == ("beta", "d1")
    assert "'%:%'" in noparams[0][0]              # the literal survives untouched


def test_a_migration_retries_while_the_lock_is_held_and_raises_on_anything_else(monkeypatch):
    """A type change needs an ACCESS EXCLUSIVE lock, and a zero-downtime deploy runs it
    while the PREVIOUS instance still serves traffic -- whose ordinary reads keep the
    lock away until the bounded lock_timeout fails the statement. A failed migration
    exits the container, the platform keeps the old instance, and the deploy silently
    never happened. So lock refusals retry; everything else is loud immediately."""
    from openmv_ota.server.metastore import SqlMetadataStore

    class _Lock(Exception):
        sqlstate = "55P03"

    class _Store(SqlMetadataStore):
        def __init__(self):
            self.ran, self.fail_times = [], 0

        def execute(self, sql, params=()):      # type: ignore[override]
            self.ran.append(sql)
            if self.fail_times > 0:
                self.fail_times -= 1
                raise _Lock("canceling statement due to lock timeout")

    slept = []
    monkeypatch.setattr("openmv_ota.server.metastore.time.sleep", slept.append)

    store = _Store()
    store.fail_times = 2                         # busy twice, then the lock frees
    store._migrate_stmt("ALTER TABLE releases ALTER COLUMN product_id TYPE BIGINT")
    assert len(store.ran) == 3 and slept == [store._LOCK_BACKOFF_S] * 2

    store = _Store()
    store.fail_times = 999                       # never frees: give up rather than hang
    with pytest.raises(_Lock):
        store._migrate_stmt("ALTER TABLE releases ALTER COLUMN product_id TYPE BIGINT")
    assert len(store.ran) == store._LOCK_RETRIES

    class _Broken(_Store):
        def execute(self, sql, params=()):       # type: ignore[override]
            self.ran.append(sql)
            raise ValueError("syntax error at or near")

    broken = _Broken()
    with pytest.raises(ValueError):              # not a lock problem: no retries at all
        broken._migrate_stmt("ALTER TABLE nope")
    assert len(broken.ran) == 1


def test_a_migration_that_fails_partway_records_what_it_finished(tmp_path):
    """Each statement commits as it runs, but schema_version used to be written only
    after the WHOLE pending list. A failure partway therefore left real changes behind a
    version that denied them, and the next deploy replayed an ADD COLUMN that could only
    fail: production sat on an old build for a day over exactly that.

    Two defences, both pinned here: progress is recorded per version, and a statement
    whose object already exists is treated as done rather than fatal."""
    from openmv_ota.server import metastore as M

    db = str(tmp_path / "part.db")
    full = M._MIGRATIONS
    boom = "SELECT this is not valid sql"
    try:
        M._MIGRATIONS = [*full[:20], ["ALTER TABLE rollouts ADD COLUMN extra_a TEXT"],
                         ["ALTER TABLE rollouts ADD COLUMN extra_b TEXT", boom]]
        store = M.SqliteMetadataStore(db)
        with pytest.raises(sqlite3.OperationalError):
            store.migrate()
        # the version that DID finish is recorded, so the next run resumes after it
        assert store.get_meta("schema_version") == "21"
        cols = [r["name"] for r in store.query_all("PRAGMA table_info(rollouts)")]
        assert "extra_b" in cols          # the statement that ran is committed

        # the next deploy replays version 22, whose first statement is already applied
        M._MIGRATIONS = [*full[:20], ["ALTER TABLE rollouts ADD COLUMN extra_a TEXT"],
                         ["ALTER TABLE rollouts ADD COLUMN extra_b TEXT"]]
        assert M.SqliteMetadataStore(db).migrate() == 22
    finally:
        M._MIGRATIONS = full


def test_a_genuinely_broken_migration_is_still_loud(tmp_path):
    """The tolerance is narrow on purpose: only "already exists" on a create or add. A
    half-applied schema hiding behind a green deploy is worse than a failed deploy."""
    from openmv_ota.server import metastore as M

    full = M._MIGRATIONS
    try:
        M._MIGRATIONS = [*full[:20], ["ALTER TABLE rollouts ADD COLUMN x TEXT",
                                      "ALTER TABLE nonexistent_table ADD COLUMN y TEXT"]]
        store = M.SqliteMetadataStore(str(tmp_path / "loud.db"))
        with pytest.raises(Exception, match="no such table"):
            store.migrate()
    finally:
        M._MIGRATIONS = full


def test_already_applied_is_recognised_by_sqlstate_as_well_as_by_words():
    """Production speaks SQLSTATE: psycopg raises DuplicateColumn with 42701, and the
    message wording is the driver's to change. sqlite only says it in words. Both have
    to be understood, and sqlite alone can never exercise the first."""
    from openmv_ota.server.metastore import SqlMetadataStore as S

    class _Pg(Exception):
        sqlstate = "42701"                    # duplicate_column, as psycopg raises it

    class _Diag(Exception):
        class diag:                           # psycopg2 hangs it off .diag instead
            sqlstate = "42P07"                # duplicate_table

    assert S._is_already_applied(_Pg("column \"products\" ... already exists"))
    assert S._is_already_applied(_Diag("relation ... already exists"))
    assert S._is_already_applied(Exception("duplicate column name: products"))  # sqlite
    assert not S._is_already_applied(Exception("no such table: nope"))
    assert not S._is_already_applied(_Lock_like())


class _Lock_like(Exception):
    sqlstate = "55P03"                        # a lock problem is not "already applied"


def test_a_tolerated_or_retried_statement_rolls_the_transaction_back(monkeypatch):
    """Postgres aborts the WHOLE transaction when a statement fails: every later command
    raises InFailedSqlTransaction until a rollback. Skipping an already-applied
    statement without rolling back therefore just moves the crash one line down -- which
    is precisely what the first version of this tolerance did in production, turning a
    DuplicateColumn into an aborted-transaction failure on the very next write."""
    from openmv_ota.server.metastore import SqlMetadataStore

    class _Dup(Exception):
        sqlstate = "42701"

    class _Lock(Exception):
        sqlstate = "55P03"

    class _Store(SqlMetadataStore):
        def __init__(self, exc, times):
            self.exc, self.times, self.rollbacks, self.ran = exc, times, 0, 0

        def execute(self, sql, params=()):       # type: ignore[override]
            self.ran += 1
            if self.times > 0:
                self.times -= 1
                raise self.exc("boom")

        def _rollback(self):                     # type: ignore[override]
            self.rollbacks += 1

    monkeypatch.setattr("openmv_ota.server.metastore.time.sleep", lambda _s: None)

    dup = _Store(_Dup, 1)
    dup._migrate_stmt("ALTER TABLE admin_tokens ADD COLUMN products TEXT")
    assert (dup.ran, dup.rollbacks) == (1, 1)    # skipped, and the connection is usable

    lock = _Store(_Lock, 2)
    lock._migrate_stmt("ALTER TABLE releases ALTER COLUMN product_id TYPE BIGINT")
    assert (lock.ran, lock.rollbacks) == (3, 2)  # every failed attempt rolled back


class _PostgresManners(SqliteMetadataStore):
    """sqlite that enforces Postgres' transaction rule.

    The suite runs on sqlite, and sqlite forgives things Postgres does not -- which is
    how three Postgres-only failures reached production in a row: an empty parameter
    sequence turning a literal `%` into a format string, a duplicate column ending a
    migration, and then a failed statement poisoning the transaction so that the NEXT
    command failed instead. Only the last is about semantics rather than syntax, and
    this is the smallest thing that reproduces it: after a failed statement, every
    command raises until a rollback.
    """

    aborted = False

    def _run(self, cur, sql, params):
        if self.aborted:
            raise RuntimeError("current transaction is aborted, commands ignored")
        try:
            return super()._run(cur, sql, params)
        except Exception:
            self.aborted = True
            raise

    def _rollback(self):
        self.aborted = False
        super()._rollback()


def test_migrations_survive_postgres_transaction_semantics(tmp_path):
    """Production's exact state, with Postgres' manners: schema_version says 21 while
    v22's column is already there, and any failed statement aborts the transaction. This
    is the test that would have caught the aborted-transaction crash before the deploy
    rather than after it."""
    from openmv_ota.server import metastore as M

    db = str(tmp_path / "prod.db")
    full = M._MIGRATIONS
    try:
        M._MIGRATIONS = full[:21]
        seeded = _PostgresManners(db)
        assert seeded.migrate() == 21
        seeded.execute("ALTER TABLE admin_tokens ADD COLUMN products TEXT")
    finally:
        M._MIGRATIONS = full

    store = _PostgresManners(db)
    assert store.migrate() == 50             # walks past the orphaned column
    store.add_token("h", "t", ["observe"], account_id="a", products=[7])
    assert store.get_token("h")["products"] == [7]
    assert _PostgresManners(db).migrate() == 50        # and is idempotent


def test_two_first_checkins_of_one_new_device_do_not_collide(tmp_path):
    """upsert_device is one statement: the store's lock covers a statement, not a handler, so
    a select-then-insert let two first check-ins of the same new device (a retry racing what
    it retried) both see no row -- the second INSERT then died on the primary key, a 500 to
    the camera. Hammered from threads, the atomic form never raises and ends with one row."""
    import threading

    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    errors = []

    def hit(n):
        try:
            for _ in range(50):
                store.upsert_device(device_id="OPENMV_N6:new", product_id=7, board="OPENMV_N6",
                                    current_version="1.0.0", streams=["console"] if n else None,
                                    body_sha256="ab" * 32 if n else None)
        except Exception as e:                     # pragma: no cover - the failure being guarded
            errors.append(e)

    threads = [threading.Thread(target=hit, args=(i,)) for i in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert errors == []
    rows = store.list_devices(product_id=7)
    assert len(rows) == 1
    dev = store.get_device("OPENMV_N6:new")
    assert dev["streams"] == "console"                 # COALESCE kept the last real value
    assert dev["body_sha256"] == "ab" * 32
    assert dev["first_seen"] <= dev["last_seen"]


# --- the connection pool seam (real Postgres coverage: tests/server/test_metastore_postgres.py) ---
class _FakePool:
    """psycopg_pool's shape over real sqlite connections to one file: every borrow is a
    separate connection, as on Postgres."""

    def __init__(self, path):
        import contextlib
        import sqlite3

        self.path, self.borrows, self.closed = path, 0, False

        @contextlib.contextmanager
        def connection():
            self.borrows += 1
            c = sqlite3.connect(self.path, check_same_thread=False)
            c.row_factory = sqlite3.Row
            try:
                yield c
                c.commit()
            finally:
                c.close()
        self.connection = connection

    def close(self):
        self.closed = True


def test_a_pooled_store_borrows_per_call_but_pins_migrate_and_nested_sessions(tmp_path):
    from openmv_ota.server.metastore import _MIGRATIONS, SqlMetadataStore

    pool = _FakePool(str(tmp_path / "p.db"))
    store = SqlMetadataStore(pool=pool)
    assert store.migrate() == len(_MIGRATIONS)
    assert pool.borrows == 1, "migrate must run on ONE connection (session settings)"
    store.set_meta("k", "v")
    assert store.get_meta("k") == "v" and pool.borrows == 3        # one borrow per call
    with store._session() as outer:
        with store._session() as inner:                            # re-entrant: same conn
            assert inner is outer
        store.execute("SELECT 1")                                  # reuses the pinned one
    assert pool.borrows == 4
    store.close()
    assert pool.closed


def test_only_a_pooled_postgres_store_takes_the_audit_advisory_lock():
    class _Cur:
        def __init__(self):
            self.sql = []

        def execute(self, sql, params=None):
            self.sql.append((sql, params))

    pooled = PostgresMetadataStore("postgresql://x", pool=_FakePool(":memory:"))
    cur = _Cur()
    pooled._serialize_audit(cur)
    assert cur.sql == [("SELECT pg_advisory_xact_lock(%s)", (pooled._AUDIT_LOCK,))]
    single = PostgresMetadataStore("postgresql://x", connect=lambda: _mem()._conn)
    cur = _Cur()
    single._serialize_audit(cur)             # one locked connection already serializes it
    assert cur.sql == []


class _LockConn:
    """The migration lock's own connection: answers pg_try_advisory_lock from ``answers``."""

    def __init__(self, answers):
        self.answers, self.closed, self.sql = list(answers), False, []

    def execute(self, sql, params):
        import types
        self.sql.append((sql, params))
        got = self.answers.pop(0)
        return types.SimpleNamespace(fetchone=lambda: (got,))

    def close(self):
        self.closed = True


def test_a_pooled_postgres_store_migrates_one_instance_at_a_time(monkeypatch, capsys):
    """Two instances starting together both ran the pending migrations. The lock is a session
    lock on a connection of its own, closed after -- so it goes whatever the migration did."""
    ran = []
    monkeypatch.setattr(ms.SqlMetadataStore, "migrate", lambda self: ran.append(1) or 7)
    lock = _LockConn([False, False, True])                      # another instance, then ours
    s = PostgresMetadataStore("postgresql://x", pool=_FakePool(":memory:"),
                              lock_connect=lambda: lock)
    s._MIGRATE_POLL_S = 0
    assert s.migrate() == 7 and ran == [1] and lock.closed
    assert lock.sql == [("SELECT pg_try_advisory_lock(%s)", (s._MIGRATE_LOCK,))] * 3
    assert capsys.readouterr().err.count("another instance is migrating") == 2

    def boom(self):
        raise RuntimeError("a migration step failed")
    monkeypatch.setattr(ms.SqlMetadataStore, "migrate", boom)
    lock = _LockConn([True])
    s = PostgresMetadataStore("postgresql://x", pool=_FakePool(":memory:"),
                              lock_connect=lambda: lock)
    with pytest.raises(RuntimeError, match="step failed"):
        s.migrate()
    assert lock.closed                                         # the lock went with it

    clock = iter([0, 0, 601])
    with pytest.raises(ServerError, match="held the migration lock for 600 s"):
        s._wait_for_migrate_lock(_LockConn([False] * 3), sleep=lambda _s: None,
                                 clock=lambda: next(clock))


def test_postgres_missing_pool_hint(monkeypatch):
    import types

    monkeypatch.setitem(sys.modules, "psycopg", types.ModuleType("psycopg"))
    monkeypatch.setitem(sys.modules, "psycopg_pool", None)
    with pytest.raises(ServerError, match="psycopg_pool"):
        PostgresMetadataStore("postgresql://x")


def test_a_release_reports_the_size_it_downloads(tmp_path):
    """image_size is the image unpacked into its slot (12 MiB on an AE3); what a device
    downloads is the full representation as stored -- encrypted size when encrypted. v33
    adds download_size, backfills it for releases already published, and the size sort
    orders by it."""
    import json
    from openmv_ota.server import metastore as M

    db = str(tmp_path / "m.db")
    full = M._MIGRATIONS
    try:                                                   # a release published before v33
        M._MIGRATIONS = full[:32]
        old = M.SqliteMetadataStore(db)
        old.migrate()
        old.execute(
            "INSERT INTO releases (release_id, product_id, product, version, payload_version, "
            "min_platform_version, image_sha256, image_size, representations, manifest_key, "
            "image_key, uploaded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("rel_old", 7, "p", "1.0.0", 1, 0, "ab", 12582912,
             json.dumps([{"format": "full", "size": 44912, "enc": {"size": 44905}},
                         {"format": "ocdl", "size": 12848}]), "m", "i", "2026-01-01T00:00:00+00:00"))
    finally:
        M._MIGRATIONS = full
    store = M.SqliteMetadataStore(db)
    store.migrate()
    assert store.get_release("rel_old")["download_size"] == 44905          # backfilled
    store.add_release(release_id="rel_new", product_id=7, product="p", version="1.1.0",
                      payload_version=2, min_platform_version=0, image_sha256="cd",
                      image_size=12582912, representations=[{"format": "full", "size": 9000}],
                      manifest_key="m2", image_key="i2")
    assert store.get_release("rel_new")["download_size"] == 9000           # set at publish
    assert [r["release_id"] for r in store.list_releases(sort="size", direction="asc")] == [
        "rel_new", "rel_old"]
    assert M._download_size([{"format": "ocdl", "size": 5}]) == 0          # no full image
    for junk in ([{"format": "full", "size": [1]}], [{"format": "full", "enc": "x"}], ["x"],
                 [{"format": "full", "size": True}]):
        assert M._download_size(junk) == 0                                  # never raises
    assert M._download_size([{"format": "full", "enc": {"size": "9"}, "size": 7}]) == 7


def test_a_sqlite_only_migration_step_is_skipped_on_postgres():
    from openmv_ota.server.metastore import PostgresMetadataStore, SqlMetadataStore
    pg = PostgresMetadataStore.__new__(PostgresMetadataStore)
    lite = SqlMetadataStore.__new__(SqlMetadataStore)
    assert pg._dialect("-- sqlite: UPDATE x") == "SELECT 1"
    assert lite._dialect("-- sqlite: UPDATE x") == "UPDATE x"
    assert pg._dialect("-- postgres: UPDATE y") == "UPDATE y"


def test_an_offset_without_a_limit_is_a_page_both_databases_read():
    """SQLite reads LIMIT -1 as no cap; Postgres refuses a negative limit."""
    assert ms._limit("q", (1,), None, 5) == ("q LIMIT ? OFFSET ?", (1, (1 << 63) - 1, 5))
    assert ms._limit("q", (1,), None, 0) == ("q", (1,))


def test_a_failed_operation_leaves_nothing_pending_for_the_next_commit(tmp_path):
    """SQLite's one connection opens a transaction on the first write. An operation that
    raised part-way left its statements in it, and the next unrelated statement's commit
    wrote them."""
    store = ms.SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    with pytest.raises(RuntimeError):
        with store._session() as conn:
            conn.execute("INSERT INTO meta (key, value) VALUES ('half', 'done')")
            raise RuntimeError("part-way")
    store.set_meta("other", "1")
    assert store.get_meta("half") is None and store.get_meta("other") == "1"


def test_deleting_an_account_takes_its_roots_its_unclaimed_boards_and_its_revoked_issuers(
        tmp_path):
    store = ms.SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    for acct in ("gone", "kept"):
        store.add_account(acct, acct)
        store.execute("INSERT INTO account_roots (account_id, root_id, pubkey, set_at) "
                      "VALUES (?, 0, '04aa', 'now')", (acct,))
        store.execute("INSERT INTO unclaimed_devices (device_id, account_id, board, first_seen, "
                      "last_seen) VALUES ('d', ?, 'B', 'now', 'now')", (acct,))
        assert store.revoke_issuer(acct, "04bb") and not store.revoke_issuer(acct, "04bb")
    store.set_account_active("gone", False)
    store.delete_account("gone")
    assert store.revoked_issuers("gone") == set() and store.revoked_issuers("kept") == {"04bb"}
    for table in ("account_roots", "unclaimed_devices", "revoked_issuers"):
        assert [r["account_id"] for r in store.query_all(
            "SELECT account_id FROM %s" % table)] == ["kept"]


def test_device_ids_pages_through_every_device(tmp_path):
    store = ms.SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    for n in range(5):
        store.upsert_device(device_id="d%d" % n, product_id=7, current_payload_version=n,
                            account_id="a")
    assert list(store.device_ids(product_id=7, account_id="a", page=2)) == \
        ["d0", "d1", "d2", "d3", "d4"]
    assert list(store.device_ids(product_id=7, account_id="a", reachable_by=(2, 0, 0), page=2)) == \
        ["d0", "d1"]
    assert list(store.device_ids(product_id=8, account_id="a")) == []


def test_behind_a_release_is_in_the_order_each_camera_is_offered_it(tmp_path):
    """A camera built with PRODUCT_ID 0 is offered a release by the account's publish counter,
    and its payload version says nothing about whether the release is an upgrade for it."""
    store = ms.SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    for dev, pv, seq, by_seq in (("v_behind", 1, 9, False), ("v_on", 2, 0, False),
                                 ("v_unknown", None, 0, False), ("s_behind", 7, 4, True),
                                 ("s_on", 1, 5, True)):
        store.upsert_device(device_id=dev, product_id=0, current_payload_version=pv,
                            publish_seq=seq, orders_by_seq=by_seq)
    want = ["s_behind", "v_behind", "v_unknown"]
    assert list(store.device_ids(product_id=0, reachable_by=(2, 5, 0))) == want
    assert store.count_devices(product_id=0, reachable_by=(2, 5, 0)) == len(want)


def test_every_view_of_a_camera_against_a_release_orders_it_as_the_offer_does(tmp_path):
    """The offer orders a camera built with PRODUCT_ID 0 by the account's publish counter.
    Everywhere the dashboard says where a camera stands against a release -- not yet on it, the
    fleet's behind and up to date, the rollout list's progress, each camera's rollout state --
    has to be that same order, or a camera the offer still waits on reads as done."""
    store = ms.SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.add_release(release_id="rel", product_id=0, product="p", version="2.0.0",
                      payload_version=2, publish_seq=5, min_platform_version=0,
                      image_sha256="ab", image_size=1,
                      representations=[{"format": "full", "size": 9}],
                      manifest_key="m", image_key="i")
    store.add_rollout(rollout_id="ro", release_id="rel", product_id=0, cohort="__default__",
                      percent=10)
    # each s_ camera's payload version points the other way from its publish counter,
    # which is the one that orders it
    for dev, pv, seq, by_seq in (("v_behind", 1, 9, False), ("v_unknown", None, 0, False),
                                 ("v_on", 2, 0, False), ("v_ahead", 3, 0, False),
                                 ("s_behind", 7, 4, True), ("s_on", 1, 5, True),
                                 ("s_ahead", 1, 6, True)):
        store.upsert_device(device_id=dev, product_id=0, current_payload_version=pv,
                            publish_seq=seq, orders_by_seq=by_seq)
    behind = ["s_behind", "v_behind", "v_unknown"]
    on_or_newer = ["s_ahead", "s_on", "v_ahead", "v_on"]

    def ids(**filters):
        return sorted(d["device_id"] for d in store.list_devices(product_id=0, **filters))

    assert sorted(store.device_ids(product_id=0, reachable_by=(2, 5, 0))) == behind  # the offer
    assert ids(older_than=(2, 5)) == behind                 # on_release, older_than_release
    assert store.count_devices(product_id=0, older_than=(2, 5)) == len(behind)
    assert ids(behind=True) == behind                       # the fleet's behind / up to date
    assert ids(up_to_date=True) == on_or_newer
    assert store.list_rollouts(product_id=0)[0]["up_to_date"] == len(on_or_newer)
    rows, total, states = store.rollout_devices(store.get_rollout("ro"), (2, 5))
    assert {r["device_id"]: r["rollout_state"] for r in rows} == {
        "v_behind": "unoffered", "v_unknown": "unoffered", "s_behind": "unoffered",
        "v_on": "updated", "s_on": "updated", "v_ahead": "ahead", "s_ahead": "ahead"}
    assert total == 7
    assert states == {"failed": 0, "updated": 2, "ahead": 2, "offered": 0, "unoffered": 3}


def test_a_rollout_reaches_no_camera_a_pin_holds_or_its_stub_cannot_take(tmp_path):
    """The offer takes a pinned camera (its own pin, or its cohort's) out of every rollout,
    and offers no camera an image its boot stub cannot install; the reach counted them."""
    store = ms.SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    for dev, cohort, stub in (("free", "c", (3, None)), ("pinned", "c", (3, None)),
                              ("old_stub", "c", (2, None)), ("no_stub", "c", (None, None)),
                              ("in_pinned_cohort", "held", (3, None))):
        store.upsert_device(device_id=dev, product_id=7, current_payload_version=1,
                            cohort=cohort, stub=stub, account_id="a")
    store.set_device_pin("pinned", "rel_x", account_id="a")
    store.set_device_pin("free", "rel_x", account_id="other")      # another account's pin: none
    store.set_cohort_pin(7, "held", "rel_x", account_id="a")
    reach = dict(product_id=7, account_id="a", reachable_by=(2, 0, 3))
    assert list(store.device_ids(**reach)) == ["free"]
    assert store.count_devices(**reach) == 1
    assert sorted(store.device_ids(product_id=7, account_id="a", reachable_by=(2, 0, 0))) == \
        ["free", "no_stub", "old_stub"]


def test_v46_keeps_the_newest_active_rollout_of_each_cohort_and_supersedes_the_rest(
        tmp_path, monkeypatch):
    """The unique index on active rollouts must build on a database a race already left
    with two active for one cohort: the newest is kept, the others superseded, as a create
    supersedes."""
    full = ms._MIGRATIONS
    monkeypatch.setattr(ms, "_MIGRATIONS", full[:45])
    store = ms.SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    for rid, cohort, when, state in (("ro_a", "c", "2026-01-01", "active"),
                                     ("ro_b", "c", "2026-01-03", "active"),
                                     ("ro_c", "c", "2026-01-02", "active"),
                                     ("ro_d", "c", "2026-01-03", "active"),    # ties: by id
                                     ("ro_e", "c", "2026-01-04", "stopped"),
                                     ("ro_f", "d", "2026-01-01", "active")):
        store.add_rollout(rollout_id=rid, release_id="r", product_id=7, cohort=cohort,
                          percent=5, state=state)
        store.execute("UPDATE rollouts SET created_at = ? WHERE rollout_id = ?", (when, rid))
    monkeypatch.setattr(ms, "_MIGRATIONS", full)
    assert store.migrate() == len(full)
    got = {r["rollout_id"]: (r["state"], r["pause_reason"]) for r in store.list_rollouts()}
    assert got == {"ro_a": ("paused", "superseded"), "ro_b": ("paused", "superseded"),
                   "ro_c": ("paused", "superseded"), "ro_d": ("active", None),
                   "ro_e": ("stopped", None), "ro_f": ("active", None)}
    assert store.add_rollout(rollout_id="ro_g", release_id="r", product_id=7, cohort="c",
                             percent=5) is False


def test_v49_names_each_camera_once_as_the_registrar_does(tmp_path, monkeypatch):
    """The unique index on a registration's unit must build on a database that already holds one
    camera under two sibling names: the unit goes to its OPENMV4 registration, or else to the
    first registered, and each other one keeps its own name."""
    full = ms._MIGRATIONS
    monkeypatch.setattr(ms, "_MIGRATIONS", full[:48])
    store = ms.SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    for dev, when in (("OPENMV4P:01", "2026-01-02"),
                      ("OPENMV4:02", "2026-01-03"), ("OPENMV4P:02", "2026-01-01"),
                      ("OPENMVPT:03", "2026-01-01"), ("OPENMV4P:03", "2026-01-02"),
                      ("OPENMV4P:04", "2026-01-01"), ("OPENMVPT:04", "2026-01-01"),
                      ("OPENMV_N6:05", "2026-01-01"), ("OPENMV2:05", "2026-01-01")):
        store.execute("INSERT INTO device_registrations (device_id, account_id, record, "
                      "signature, identity, exchange, desk_key_id, issued, registered_at, "
                      "registered_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (dev, "a", "r", "s", "04", "04", 1, when, when, "d"))
    monkeypatch.setattr(ms, "_MIGRATIONS", full)
    assert store.migrate() == len(full)
    got = {r["device_id"]: r["unit"]
           for r in store.query_all("SELECT device_id, unit FROM device_registrations")}
    assert got == {"OPENMV4P:01": "OPENMV4:01",
                   "OPENMV4:02": "OPENMV4:02", "OPENMV4P:02": "OPENMV4P:02",
                   "OPENMVPT:03": "OPENMV4:03", "OPENMV4P:03": "OPENMV4P:03",
                   "OPENMV4P:04": "OPENMV4:04", "OPENMVPT:04": "OPENMVPT:04",   # ties: by id
                   "OPENMV_N6:05": "OPENMV_N6:05", "OPENMV2:05": "OPENMV2:05"}
    kw = dict(record=b"r", signature="s", identity="04", exchange="04", desk_key_id=1,
              issued="2026-01-01T00:00:00Z", registered_by="d")
    assert store.put_registration("OPENMVPT:01", "b", unit="OPENMV4:01", **kw) == "taken"
    assert store.put_registration("OPENMVPT:01", "a", unit="OPENMV4:01", **kw) == "taken"
    assert store.put_registration("OPENMV4:06", "b", unit="OPENMV4:06", **kw) is None
    assert store.put_registration("OPENMV2:07", "a", **kw) is None    # unit: its own id
    assert store.get_registration("OPENMV2:07")["unit"] == "OPENMV2:07"


def test_a_registration_s_other_failures_are_raised(tmp_path, monkeypatch):
    store = SqliteMetadataStore(str(tmp_path / "m.db"))
    store.migrate()
    monkeypatch.setattr(store, "_run", lambda cur, sql, params: (_ for _ in ()).throw(
        RuntimeError("disk on fire")))
    with pytest.raises(RuntimeError, match="disk on fire"):
        store.put_registration("OPENMV4:01", "a", record=b"r", signature="s", identity="04",
                               exchange="04", desk_key_id=1, issued="i", registered_by="d")


def test_a_search_for_a_percent_or_underscore_matches_only_itself(tmp_path):
    """``%`` and ``_`` are LIKE's wildcards: a search for ``a_b`` found ``axb`` too, and one
    for ``%`` every camera of the account."""
    store = SqliteMetadataStore(str(tmp_path / "m.db"))
    store.migrate()
    for dev in ("a_b", "axb", "50%", "a\\b", "a!b"):
        store.upsert_device(device_id=dev, product_id=1)
    assert store.count_devices(q="a_b") == 1 and store.count_devices(q="%") == 1
    assert store.count_devices(q="a\\b") == 1 and store.count_devices(q="a!b") == 1
    assert store.count_devices(q="!") == 1 and store.count_devices(q="a") == 4
    store.add_account(created_by="ci", account_id="acct_1", name="Under_Score")
    store.add_account(created_by="ci", account_id="acctx1", name="Underxscore")
    assert [a["account_id"] for a in store.list_accounts(q="r_s")] == ["acct_1"]
