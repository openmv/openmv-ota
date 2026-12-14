"""Metadata store -- releases, rollouts, the device registry, admin tokens, the audit log.

One SQL implementation over a DBAPI connection, subclassed for **sqlite** (dev/test) and
**postgres** (prod); they differ only in how they connect and the ``?`` vs ``%s`` parameter
style. The schema is created by **versioned migrations** tracked in a ``meta`` table; feature
tables are added by later migrations as each feature lands. Rows come back keyed by column name
(``sqlite3.Row`` / psycopg ``dict_row``). A lock serializes access to the single connection --
fine for the MVP; a pool is a scale-time concern.

The store is duck-typed (no strict ABC) so OpenMV's website can inject a custom implementation
via ``create_app(metastore=...)``.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sys
import time
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from .errors import ServerError


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _d(row) -> dict | None:
    """A store row as a dict, with ``product_id_str`` beside any ``product_id``.

    A product id is 63 bits, and JSON numbers are IEEE doubles in JavaScript: anything
    above 2**53 loses precision the moment a JS or TS client calls ``JSON.parse``, and
    it loses it SILENTLY -- the id comes back rounded and every lookup with it misses.
    Python and MicroPython are fine, so nothing in this stack notices; an integrator's
    Node service would. The string is the exact value, always safe to read.

    Added here rather than in each handler so it cannot be added to nine responses and
    forgotten on the tenth."""
    if row is None:
        return None
    d = dict(row)
    if "product_id" in d and d["product_id"] is not None:
        d["product_id_str"] = str(d["product_id"])
    return d


def _order(sort, direction, allowed: dict, default: str, tiebreak: str) -> str:
    """An ``ORDER BY`` from a whitelisted sort key. ``allowed`` maps public keys to SQL
    expressions; an unknown key falls back to ``default`` (the list's natural order),
    so user input never reaches the SQL. ``tiebreak`` keeps pages stable."""
    if sort in allowed:
        d = "DESC" if str(direction).lower() == "desc" else "ASC"
        return " ORDER BY %s %s, %s" % (allowed[sort], d, tiebreak)
    return " ORDER BY " + default


_EPOCH_MAX = 253402300799.0        # 9999-12-31T23:59:59Z, the last instant an ISO string holds


def _iso_at(epoch: float) -> str:
    """An epoch as the ISO-8601 UTC string the store keeps timestamps in (so string
    comparison in SQL orders by time). A filter's epoch comes off the query string, so it is
    clamped to what a timestamp can hold -- 1970 to 9999, NaN as 1970 -- rather than taking
    the request down: a "seen since" past 9999 still means none, one before 1970 all."""
    from datetime import datetime, timezone
    epoch = float(epoch)
    epoch = 0.0 if epoch != epoch else min(max(epoch, 0.0), _EPOCH_MAX)
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


_NO_LIMIT = (1 << 63) - 1


def _limit(sql: str, params: tuple, limit, offset: int) -> tuple[str, tuple]:
    """Append the page clause. A limit pages; an offset alone still skips rows
    (under a limit no table reaches: Postgres refuses the ``LIMIT -1`` SQLite reads as no
    cap); neither leaves the query whole."""
    if limit is not None:
        return sql + " LIMIT ? OFFSET ?", (*params, limit, offset)
    if offset:
        return sql + " LIMIT ? OFFSET ?", (*params, _NO_LIMIT, offset)
    return sql, params


def _like(text: str) -> str:
    """``text`` as a LIKE pattern that matches only itself (with ``ESCAPE '!'``): a ``%`` or
    ``_`` in a search box matched everything, and every row was compared against it. Not a
    backslash: in Postgres that literal reads differently with standard_conforming_strings
    off."""
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _and(where: str, clause: str) -> str:
    return (where + " AND " + clause) if where else "WHERE " + clause


def _live(where: str, params: tuple) -> tuple[str, tuple]:
    """``where`` (from :func:`_scope`) narrowed to releases not deleted."""
    return (where + " AND " if where else "WHERE ") + "deleted_at IS NULL", params


def _scope(account_id=None, product_id=None, products=None) -> tuple[str, tuple]:
    """A ``WHERE`` clause + params for the optional (account_id, product_id) filters -- the
    building block for account-scoped admin reads. Either/both may be None (no filter).

    ``products`` is a credential's product allow-list, and it is a different thing from
    ``product_id``: that is a caller ASKING for one product, this is a token being
    ALLOWED only some. ``None`` is an ordinary token (the whole account); a list narrows
    every read to those ids. An empty list is a token scoped to nothing and must see
    nothing -- written out because ``IN ()`` is a syntax error, and the tempting shortcut
    of skipping the clause turns "allowed nothing" into "allowed everything"."""
    conds, params = [], []
    if account_id is not None:
        conds.append("account_id = ?")
        params.append(account_id)
    if product_id is not None:
        conds.append("product_id = ?")
        params.append(product_id)
    if products is not None:
        if products:
            conds.append("product_id IN (%s)" % ",".join(["?"] * len(products)))
            params.extend(products)
        else:
            conds.append("1 = 0")
    return (("WHERE " + " AND ".join(conds)) if conds else ""), tuple(params)


def _audit_hash(prev: str, ts: str, actor: str, action: str, etype: str, eid: str,
                payload: str, account_id, product_id) -> str:
    """An audit entry's link in the chain: SHA-256 over its fields as one JSON array. The
    fields were joined with an unescaped ``|``, so a ``|`` inside one made two different
    entries hash alike, and the account and product were left out -- an entry could be moved
    to another account without the chain noticing. JSON keeps each field whole and says
    which is which."""
    return hashlib.sha256(json.dumps(
        [prev, ts, actor or "", action, etype or "", eid or "", payload, account_id or "",
         product_id], separators=(",", ":")).encode()).hexdigest()


# Each entry is a list of DDL statements; its 1-based index is the schema version it defines.
_MIGRATIONS: list[list[str]] = [
    [   # v1 -- the MVP feature tables. Everything groups by product_id (int): the manifest carries
        # product_id (not a camera-model string), and the device check-in sends the same value, so
        # it's the reliable release<->device join. product/board are display-only.
        """CREATE TABLE releases (
            release_id TEXT PRIMARY KEY, product_id BIGINT NOT NULL, product TEXT,
            version TEXT NOT NULL, payload_version INTEGER NOT NULL,
            min_platform_version INTEGER NOT NULL DEFAULT 0,
            image_sha256 TEXT NOT NULL, image_size INTEGER NOT NULL, representations TEXT NOT NULL,
            manifest_key TEXT NOT NULL, image_key TEXT NOT NULL, delta_key TEXT,  -- delta_key: unused since a release carries N deltas, keyed by name
            key_id INTEGER, uploaded_by TEXT, uploaded_at TEXT NOT NULL)""",
        """CREATE TABLE rollouts (
            rollout_id TEXT PRIMARY KEY, release_id TEXT NOT NULL, product_id BIGINT NOT NULL,
            cohort TEXT NOT NULL, percent REAL NOT NULL, state TEXT NOT NULL,
            failure_threshold REAL NOT NULL DEFAULT 0.05, attempted INTEGER NOT NULL DEFAULT 0,
            updated INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
        """CREATE TABLE devices (
            device_id TEXT PRIMARY KEY, product_id BIGINT NOT NULL, board TEXT,
            cohort TEXT NOT NULL DEFAULT '__default__', current_version TEXT,
            current_payload_version INTEGER, slot TEXT, representation TEXT, fallback_reason TEXT,
            confirmed INTEGER, last_offered_release_id TEXT, owner_ref TEXT,
            first_seen TEXT NOT NULL, last_seen TEXT NOT NULL)""",
        """CREATE TABLE admin_tokens (
            token_hash TEXT PRIMARY KEY, name TEXT NOT NULL, scopes TEXT NOT NULL,
            created_at TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)""",
        """CREATE TABLE audit (
            seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, action TEXT NOT NULL,
            entity_type TEXT, entity_id TEXT, data TEXT NOT NULL, prev_hash TEXT NOT NULL,
            entry_hash TEXT NOT NULL)""",
        "CREATE INDEX idx_rollouts_board_cohort ON rollouts (product_id, cohort, state)",
        "CREATE INDEX idx_devices_board ON devices (product_id)",
        "CREATE INDEX idx_releases_board ON releases (product_id, payload_version)",
    ],
    [   # v2 -- explicit device->server outcome reports (POST /feedback). One authoritative row per
        # (device_id, release_id); bounded by the registered fleet x releases, so still zero-footprint.
        """CREATE TABLE deployments (
            device_id TEXT NOT NULL, release_id TEXT NOT NULL, product_id BIGINT NOT NULL,
            status TEXT NOT NULL, reason TEXT, reported_at TEXT NOT NULL,
            PRIMARY KEY (device_id, release_id))""",
        "CREATE INDEX idx_deployments_release ON deployments (release_id, status)",
    ],
    [   # v3 -- version pins: force a specific device or cohort onto a release, overriding rollouts.
        "ALTER TABLE devices ADD COLUMN pinned_release_id TEXT",
        """CREATE TABLE cohort_pins (
            product_id BIGINT NOT NULL, cohort TEXT NOT NULL, release_id TEXT NOT NULL,
            PRIMARY KEY (product_id, cohort))""",
    ],
    [   # v4 -- account scoping: a product_id is unique only *within* a maker's account, so
        # (account_id, product_id) is the real identity. account_id rides in the manifest JSON +
        # the check-in; '' is the implicit single account (self-host / pre-account devices). The
        # device path scopes every release/rollout/pin lookup by it, so two accounts that happen
        # to share a product_id never see each other's firmware. cohort_pins is rebuilt to put
        # account_id in the key.
        "ALTER TABLE releases ADD COLUMN account_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE rollouts ADD COLUMN account_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE devices ADD COLUMN account_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE deployments ADD COLUMN account_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE cohort_pins RENAME TO cohort_pins_v3",
        """CREATE TABLE cohort_pins (
            account_id TEXT NOT NULL DEFAULT '', product_id BIGINT NOT NULL, cohort TEXT NOT NULL,
            release_id TEXT NOT NULL, PRIMARY KEY (account_id, product_id, cohort))""",
        "INSERT INTO cohort_pins (product_id, cohort, release_id) "
        "SELECT product_id, cohort, release_id FROM cohort_pins_v3",
        "DROP TABLE cohort_pins_v3",
    ],
    [   # v5 -- rename devices.owner_ref -> registrar_ref: it holds sha256(form_key), i.e. the
        # party that *registered* the unit (a factory / form-key holder), not who owns it. Both
        # sqlite (>=3.25) and postgres support RENAME COLUMN.
        "ALTER TABLE devices RENAME COLUMN owner_ref TO registrar_ref",
    ],
    [   # v6 -- accounts (multi-tenancy): an admin credential belongs to an account, and every
        # admin read is scoped to it. '' is the implicit single account (self-host bootstrap
        # token + pre-account data), so an un-migrated self-host keeps seeing everything.
        """CREATE TABLE accounts (
            account_id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL)""",
        "ALTER TABLE admin_tokens ADD COLUMN account_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE audit ADD COLUMN account_id TEXT NOT NULL DEFAULT ''",
    ],
    [   # v7 -- sticky device->account binding: the authoritative account for a device, so a golden
        # fallback (which reports the golden's baked account, maybe '') can't strand a device that
        # was healthy under a real account. 'learned' from the first valid check-in (sticky -- never
        # downgraded), or 'admin' (an operator override). Only registered devices ever reach the
        # bind path, so this table is bounded by the registered fleet.
        """CREATE TABLE device_accounts (
            device_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, source TEXT NOT NULL,
            bound_at TEXT NOT NULL)""",
    ],
    [   # v8 -- account deactivation: a soft on/off flag. Deactivate = revoke all the account's
        # tokens + set active=0 (admin access dies; fielded devices keep being served, so a billing
        # lapse never bricks a fleet). No new token can be issued/rotated for an inactive account.
        "ALTER TABLE accounts ADD COLUMN active INTEGER NOT NULL DEFAULT 1",
    ],
    [   # v9 -- dev-signed provenance: a release built with a throwaway --dev key carries dev=1 (read
        # from the signed manifest). Visibility only -- never a gate -- so operators can spot a dev
        # image published to a real fleet.
        "ALTER TABLE releases ADD COLUMN dev INTEGER NOT NULL DEFAULT 0",
    ],
    [   # v10 -- the live image streams a device reported at its last check-in, comma-separated.
        # The camera grant already uses them; persisting lets a *viewer* grant enumerate a device's
        # panes without waiting for the device to be online, which is what a dashboard needs.
        "ALTER TABLE devices ADD COLUMN streams TEXT NOT NULL DEFAULT ''",
    ],
    [   # v11 -- what the device would fall back to (A/B). The columns above describe the image
        # that is RUNNING; an operator watching a rollout needs the other half: a fleet where every
        # device's fallback is the previous release is in a very different position from one where
        # half the devices have no second image at all. NULL means the device did not say --
        # a single-image board, or a payload from before the slots field existed -- which is
        # deliberately distinct from "reported no fallback".
        "ALTER TABLE devices ADD COLUMN fallback_payload_version INTEGER",
    ],
    [   # v12 -- the RUNNING slot's exact bytes, named: the trailer's body_sha256 as reported in
        # the check-in slots list. A version stopped being a byte identity when --allow-republish
        # arrived, and a delta base matches by version AND sha -- so "which delta bases must this
        # release cover?" (GET /fleet/bases, `client release bases --fleet`) needs the sha, not
        # just the version. NULL means the device did not say (a pre-sha payload).
        "ALTER TABLE devices ADD COLUMN body_sha256 TEXT",
    ],
    [   # v13 -- the release's SBOM (CycloneDX JSON), uploaded at publish beside the artifacts:
        # the dependency evidence for the exact bytes a fleet runs, served per release
        # (GET /releases/{id}/sbom) instead of living only on the build machine. NULL = the
        # release was published without one (an older client).
        "ALTER TABLE releases ADD COLUMN sbom_key TEXT",
    ],
    [   # v14 -- a human-facing display name for a device, set by the operator (the website's
        # rename button / `client device rename`). Pure label: never used for lookups, offers,
        # or identity -- the device_id remains the only key a device ever reports.
        "ALTER TABLE devices ADD COLUMN display_name TEXT NOT NULL DEFAULT ''",
    ],
    [   # v15 -- the same operator-facing display name for releases and rollouts (set at
        # publish/create time or renamed later). Labels only, need not be unique; the
        # rel_/ro_ ids remain the identity everywhere.
        "ALTER TABLE releases ADD COLUMN display_name TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE rollouts ADD COLUMN display_name TEXT NOT NULL DEFAULT ''",
    ],
    [   # v16 -- CVE monitoring: findings from scanning stored SBOMs against a vulnerability
        # database (OSV). One row per (release, advisory, component); a row whose advisory a
        # later scan no longer reports is CLEARED, never deleted -- the history is the
        # CRA-facing evidence that monitoring ran and what it found.
        """CREATE TABLE advisories (
            release_id TEXT NOT NULL,
            vuln_id TEXT NOT NULL,
            component TEXT NOT NULL,
            version TEXT NOT NULL DEFAULT '',
            severity TEXT NOT NULL DEFAULT 'unknown',
            summary TEXT NOT NULL DEFAULT '',
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            cleared_at TEXT,
            account_id TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (release_id, vuln_id, component)
        )""",
        "CREATE INDEX idx_advisories_account ON advisories (account_id, cleared_at)",
    ],
    [   # v17 -- cohorts become first-class: a declared label can exist with NO devices in it
        # (created ahead of its first assign). The list is the union of declared labels and
        # the labels found on device rows, so `assign` still springs a cohort into being
        # implicitly (it auto-declares) and a declaration is never required to use one.
        """CREATE TABLE cohorts (
            account_id TEXT NOT NULL DEFAULT '',
            cohort TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (account_id, cohort)
        )""",
    ],
    [   # v18 -- per-account device limit (entitlement). NULL = unlimited. Enforced at
        # check-in for NEW devices only: a fleet that has grown past its plan keeps every
        # device it already has (they keep checking in and updating); the (limit+1)th device
        # is simply not registered -- zero footprint, same as an unregistered id -- and the
        # refusal is audited once per device id so the operator can see it.
        "ALTER TABLE accounts ADD COLUMN device_limit INTEGER",
    ],
    [   # v19 -- a product's own display name. Products are not entities of their own
        # (an id seen on devices and releases); this is the one thing an operator SETS
        # about one, so it gets a row. Empty/no row = the newest release's manifest name.
        "CREATE TABLE IF NOT EXISTS products ("
        "account_id TEXT NOT NULL DEFAULT '', product_id BIGINT NOT NULL, "
        "display_name TEXT NOT NULL DEFAULT '', PRIMARY KEY (account_id, product_id))",
    ],
    [   # v20 -- why a rollout is paused: 'operator' (PATCH state=paused), 'superseded' (a
        # newer rollout took its (product, cohort)), or 'failure_limit' (auto-pause). NULL
        # while active/stopped. A dashboard's "needs attention" is the failure_limit ones.
        "ALTER TABLE rollouts ADD COLUMN pause_reason TEXT",
    ],
    [   # v21 -- product_id widens to 64 bits. It was a crc32, and 32 bits collide at a
        # few thousand products (birthday bound) -- fatal for a platform minting one per
        # end customer, because the id IS the device's cross-flash guard: a collision
        # offers one product line's firmware to another's devices. sqlite's INTEGER is
        # already 64-bit and it cannot ALTER a column type, so these run on Postgres only
        # (see _widen_statements).
        "-- postgres: ALTER TABLE releases ALTER COLUMN product_id TYPE BIGINT",
        "-- postgres: ALTER TABLE rollouts ALTER COLUMN product_id TYPE BIGINT",
        "-- postgres: ALTER TABLE devices ALTER COLUMN product_id TYPE BIGINT",
        "-- postgres: ALTER TABLE deployments ALTER COLUMN product_id TYPE BIGINT",
        "-- postgres: ALTER TABLE cohort_pins ALTER COLUMN product_id TYPE BIGINT",
        "-- postgres: ALTER TABLE products ALTER COLUMN product_id TYPE BIGINT",
    ],
    [   # v22 -- a token may be limited to some of its account's products. Empty/NULL is
        # the ordinary case: the whole account. Stored as a comma-separated id list beside
        # the scopes, which say what a token may DO; this says what it may do it TO.
        "ALTER TABLE admin_tokens ADD COLUMN products TEXT",
    ],
    [   # v23 -- device ids become board-qualified. The reported unit id is unique among
        # boards of one TYPE (it is the MCU die id) and not across types, so two cameras
        # could share a row: the sticky account binding would hand the second one the
        # first's account, and its live view and telemetry would open onto the first's.
        # Existing rows carry their board, so they are rekeyed in place.
        #
        # ORDER MATTERS. The tables that REFER to a device are rewritten first, while
        # devices still holds the old key to join on; rekeying devices first would strand
        # every binding and every install record against an id that no longer exists.
        "UPDATE device_accounts SET device_id = ("
        "  SELECT d.board || ':' || d.device_id FROM devices d "
        "  WHERE d.device_id = device_accounts.device_id) "
        "WHERE EXISTS (SELECT 1 FROM devices d WHERE d.device_id = device_accounts.device_id "
        "              AND d.board IS NOT NULL AND d.board != '')",
        "UPDATE deployments SET device_id = ("
        "  SELECT d.board || ':' || d.device_id FROM devices d "
        "  WHERE d.device_id = deployments.device_id) "
        "WHERE EXISTS (SELECT 1 FROM devices d WHERE d.device_id = deployments.device_id "
        "              AND d.board IS NOT NULL AND d.board != '')",
        "UPDATE devices SET device_id = board || ':' || device_id "
        "WHERE board IS NOT NULL AND board != '' AND device_id NOT LIKE '%:%'",
    ],
    [   # v24 -- an account remembers which operator credential created it, and the
        # caller's own reference for it. A server can carry more than one operator: our
        # own website, and a platform that resells the service to ITS customers. Without
        # this, `GET /accounts` hands every operator the whole tenant directory, and
        # account names have to be unique across all of them -- so two platforms cannot
        # both have a customer called "Acme", and the 409 that says so is a way to
        # enumerate the other platform's customers.
        #
        # `client_ref` is the creator's own id for the account -- a workspace or tenant
        # id in the platform provisioning it. It makes creation idempotent: a retry
        # after a timeout returns the account that already exists instead of a second
        # one, or an ambiguous 409.
        "ALTER TABLE accounts ADD COLUMN created_by TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE accounts ADD COLUMN client_ref TEXT NOT NULL DEFAULT ''",
        "CREATE UNIQUE INDEX IF NOT EXISTS accounts_client_ref "
        "ON accounts (created_by, client_ref) WHERE client_ref != ''",
        # Existing accounts already know who made them: `account.create` records the
        # calling credential's name as its actor. Without this backfill every account on
        # a running server would be owned by nobody, and the website that created them
        # would get a 404 the next time it set a device limit -- a filter added for a
        # partner who is not onboarded yet, breaking the operator who is.
        "UPDATE accounts SET created_by = COALESCE(("
        "  SELECT a.actor FROM audit a WHERE a.action = 'account.create' "
        "  AND a.entity_id = accounts.account_id ORDER BY a.seq LIMIT 1), '')",
        # ...and an existing `accounts` token keeps the authority it already had. It
        # could manage every account on this server a moment ago; a migration is not the
        # place to take that away silently. New tokens get the narrower scope, which is
        # what a partner is issued.
        "UPDATE admin_tokens SET scopes = scopes || ',accounts.all' "
        "WHERE scopes LIKE '%accounts%' AND scopes NOT LIKE '%accounts.all%'",
    ],
    [   # v25 -- an audit row remembers the product it happened to, where there is one.
        # A product-limited token could not read the log AT ALL (an audit row records an
        # action, not a product, so there was nothing to filter it by) -- which is the
        # wrong answer for a platform that hands each of its customers a credential for
        # one product: they got a fleet they could drive and no history of it.
        #
        # It is deliberately NOT part of the hash chain. The chain covers what the entry
        # ASSERTS -- who did what, to which entity, when. This column is an index onto
        # the same act, added so a read can be filtered; folding it into the hash would
        # invalidate every entry already written.
        "ALTER TABLE audit ADD COLUMN product_id BIGINT",
    ],
    [   # v26 -- the account's publish counter, and the counter each release carries.
        # A camera built with product_id 0 can be moved between product lines, so its
        # images cannot be ordered by a per-product version; they are ordered by this,
        # which spans the account. The server allocates it because a counter is the one
        # piece of a build that cannot be replicated the way a signing key can -- two
        # concurrent builds must not take the same number.
        "ALTER TABLE accounts ADD COLUMN publish_seq BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE releases ADD COLUMN publish_seq BIGINT NOT NULL DEFAULT 0",
    ],
    [   # v27 -- a device pin becomes an INTENT rather than a field on the fleet row.
        # It was a column on `devices`, set by an UPDATE that matched nothing when the
        # camera had never checked in -- so pinning one before it was first powered on
        # silently did nothing, and a claim had to wait for a check-in to create the row
        # and then land on the one after that, with a customer watching. The account
        # binding has always worked this way (see device_accounts) for exactly this
        # reason; the pin was the odd one out.
        "CREATE TABLE IF NOT EXISTS device_pins ("
        "device_id TEXT PRIMARY KEY, release_id TEXT NOT NULL, "
        "account_id TEXT NOT NULL DEFAULT '', pinned_at TEXT)",
        "INSERT INTO device_pins (device_id, release_id, account_id) "
        "SELECT device_id, pinned_release_id, COALESCE(account_id, '') FROM devices "
        "WHERE pinned_release_id IS NOT NULL AND pinned_release_id != ''",
        # No longer written -- device_pins is the authority, and a reader that still
        # selects the column gets NULL rather than a value that has quietly stopped moving.
        "UPDATE devices SET pinned_release_id = NULL",
    ],
    [   # v28 -- the fleet row records the counter a camera is on, and whether it orders
        # by it. The offer decision already reads both off the check-in; without them on
        # the row an operator could not see, from `device show`, the one number that
        # decides whether a platform's camera will take what it is offered.
        "ALTER TABLE devices ADD COLUMN publish_seq BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE devices ADD COLUMN orders_by_seq INTEGER NOT NULL DEFAULT 0",
    ],
    [   # v29 -- webhooks. The audit log was always the event stream; this is its push
        # side: an account's endpoints, and one delivery row per (endpoint, audit entry)
        # that matched, carrying the retry state. Deliveries reference the audit seq
        # rather than copying the entry, so what is sent is exactly what the log says.
        "CREATE TABLE IF NOT EXISTS webhooks ("
        "webhook_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, url TEXT NOT NULL, "
        "secret TEXT NOT NULL, events TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, "
        "description TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, "
        "created_by TEXT NOT NULL DEFAULT '', failures INTEGER NOT NULL DEFAULT 0, "
        "disabled_reason TEXT NOT NULL DEFAULT '', last_delivery_at TEXT, last_status INTEGER)",
        "CREATE INDEX IF NOT EXISTS idx_webhooks_account ON webhooks (account_id)",
        "CREATE TABLE IF NOT EXISTS webhook_deliveries ("
        "delivery_id TEXT PRIMARY KEY, webhook_id TEXT NOT NULL, audit_seq INTEGER NOT NULL, "
        "event TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', attempt INTEGER NOT NULL DEFAULT 0, "
        "next_at DOUBLE PRECISION NOT NULL, claimed_until DOUBLE PRECISION NOT NULL DEFAULT 0, "
        "last_code INTEGER, last_error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, "
        "delivered_at TEXT)",
        "CREATE INDEX IF NOT EXISTS idx_deliveries_due ON webhook_deliveries (status, next_at)",
        "CREATE INDEX IF NOT EXISTS idx_deliveries_hook ON webhook_deliveries (webhook_id, audit_seq)",
    ],
    [   # v30 -- account-leading read indexes. Every collection read (_scope leads its WHERE with
        # account_id) and the check-in's active_rollout lookup filter by account_id FIRST, but the
        # original indexes (idx_devices_board / idx_releases_board / idx_rollouts_board_cohort) lead
        # with product_id -- so at scale a query walks every account that shares a product_id before
        # the account_id filter applies. These lead with account_id to match how the rows are read.
        # ADDITIVE: the product_id-leading indexes stay, for the device-path lookups that carry no
        # account (an unregistered board is served read-only with account_id = ''). Index-only,
        # no data change, so it applies online. active_rollout (hottest, one per check-in) is the
        # one this most helps: (account_id, product_id, cohort, state) makes it a direct hit.
        "CREATE INDEX IF NOT EXISTS idx_rollouts_account "
        "ON rollouts (account_id, product_id, cohort, state)",
        "CREATE INDEX IF NOT EXISTS idx_devices_account ON devices (account_id, product_id, cohort)",
        "CREATE INDEX IF NOT EXISTS idx_releases_account "
        "ON releases (account_id, product_id, payload_version)",
    ],
    [   # v31 -- rollout ramps. A rollout may carry a declared ordered list of STAGES (JSON:
        # {percent, min_soak, min_attempted, max_failure_rate?}) it raises itself through, lazily,
        # on check-ins -- so an operator declares "1% for a day, then 10%, then 100%" once instead
        # of babysitting PATCH calls. NULL stages = a manual rollout, unchanged. Each stage is judged
        # on its OWN window, so the baselines record the attempted/failures totals when the current
        # stage began; stage_entered_at is when, for the soak clock.
        "ALTER TABLE rollouts ADD COLUMN stages TEXT",
        "ALTER TABLE rollouts ADD COLUMN stage_index INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE rollouts ADD COLUMN stage_entered_at TEXT",
        "ALTER TABLE rollouts ADD COLUMN stage_attempted_base INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE rollouts ADD COLUMN stage_failures_base INTEGER NOT NULL DEFAULT 0",
    ],
    [   # v32 -- shared rate-limit counters. The check-in limiter kept its fixed-window counts in
        # each server process, so N instances allowed N times the configured rate. One row per
        # (key, minute), bumped by a single atomic upsert; swept to the last two windows.
        "CREATE TABLE IF NOT EXISTS rate_hits ("
        "key TEXT NOT NULL, window_start BIGINT NOT NULL, hits INTEGER NOT NULL, "
        "PRIMARY KEY (key, window_start))",
    ],
    [   # v33 -- the size a release actually downloads. image_size is the image unpacked into its
        # slot (12 MiB on an AE3), which the dashboards showed as "the size" of a 44 KB release.
        # download_size is the full representation as stored (encrypted, compressed). Backfilled
        # per dialect: the representations are JSON text, read with each backend's JSON functions.
        "ALTER TABLE releases ADD COLUMN download_size BIGINT NOT NULL DEFAULT 0",
        "-- sqlite: UPDATE releases SET download_size = COALESCE((SELECT COALESCE("
        "json_extract(j.value, '$.enc.size'), json_extract(j.value, '$.size')) "
        "FROM json_each(releases.representations) j "
        "WHERE json_extract(j.value, '$.format') = 'full' LIMIT 1), 0)",
        "-- postgres: UPDATE releases SET download_size = COALESCE((SELECT COALESCE("
        "(j -> 'enc' ->> 'size')::bigint, (j ->> 'size')::bigint) "
        "FROM jsonb_array_elements(representations::jsonb) j "
        "WHERE j ->> 'format' = 'full' LIMIT 1), 0)",
    ],
    [   # v34 -- signed identity. desk_keys: the public halves of an account's desk keys (what
        # registers a camera); a key's public half never changes and revoking is one-way.
        # device_registrations: a camera's registration record (its identity and exchange keys,
        # signed by a desk key), stored VERBATIM -- the signature covers those exact bytes.
        # Keyed by device id with no fleet row needed: a camera is registered at the desk,
        # before its first check-in, and forgetting the fleet row doesn't unregister it. Its
        # signed check-ins are noted here too: when the last one was, and how many were refused.
        "CREATE TABLE IF NOT EXISTS desk_keys ("
        "account_id TEXT NOT NULL, key_id INTEGER NOT NULL, label TEXT NOT NULL, "
        "pubkey TEXT NOT NULL, expires TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0, "
        "updated_at TEXT NOT NULL, PRIMARY KEY (account_id, key_id))",
        "CREATE TABLE IF NOT EXISTS device_registrations ("
        "device_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, record TEXT NOT NULL, "
        "signature TEXT NOT NULL, identity TEXT NOT NULL, exchange TEXT NOT NULL, "
        "desk_key_id INTEGER NOT NULL, issued TEXT NOT NULL, registered_at TEXT NOT NULL, "
        "registered_by TEXT NOT NULL, last_signed_at TEXT, "
        "refused_checkins INTEGER NOT NULL DEFAULT 0, last_refused_at TEXT, last_refusal TEXT)",
        "CREATE INDEX IF NOT EXISTS device_registrations_account "
        "ON device_registrations (account_id)",
    ],
    [   # v35 -- board claiming. unclaimed_devices: boards of a type the registrar never
        # registers (the Arduino ones) that checked in under an account with no registration
        # there -- what the account can claim, by registering the board at a desk. Capped per
        # account (the stalest sighting goes), so ids a check-in reports can't grow it unbounded.
        "CREATE TABLE IF NOT EXISTS unclaimed_devices ("
        "device_id TEXT NOT NULL, account_id TEXT NOT NULL, board TEXT NOT NULL, "
        "product_id BIGINT, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, "
        "PRIMARY KEY (device_id, account_id))",
        "CREATE INDEX IF NOT EXISTS unclaimed_devices_account "
        "ON unclaimed_devices (account_id, last_seen)",
    ],
    [   # v36 -- the boot stub. On a board whose firmware is installed by a stub, the camera
        # reports the stub that chose its running firmware (version + why it installed). The
        # fleet carries mixed stub versions forever, and a release's min_stub decides which
        # cameras can take it, so the version is fleet data, not telemetry. NULL = no stub, or
        # the camera did not say.
        "ALTER TABLE devices ADD COLUMN stub_version INTEGER",
        "ALTER TABLE devices ADD COLUMN stub_reason TEXT",
    ],
    [   # v37 -- the oldest boot stub a release's image needs (its manifest's min_stub, 0 = none).
        # The offer gate reads it against the camera's stub_version: a release is never offered
        # to a camera whose stub cannot install it.
        "ALTER TABLE releases ADD COLUMN min_stub INTEGER NOT NULL DEFAULT 0",
    ],
    [   # v38 -- desk keys trusted through a chain, not through the token that pushed them. An
        # account PINS its project's roots (set once; replaced only by a statement a current root
        # signed), and a desk key is recorded only with a certificate chaining to them: the desk's
        # (by the project's issuer) and the issuer's (by a root). Both ride on the row so the chain
        # can be shown and re-checked.
        "CREATE TABLE IF NOT EXISTS account_roots ("
        "account_id TEXT NOT NULL, root_id INTEGER NOT NULL, pubkey TEXT NOT NULL, "
        "set_at TEXT NOT NULL, PRIMARY KEY (account_id, root_id))",
        "ALTER TABLE desk_keys ADD COLUMN cert TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE desk_keys ADD COLUMN issuer_cert TEXT NOT NULL DEFAULT ''",
    ],
    [   # v39 -- the boot stub's journal. A camera sends the newest entries with every check-in;
        # this is the sequence number of the last one the server has written to the audit
        # trail, which is all the deduplication there is. NULL = none seen.
        "ALTER TABLE devices ADD COLUMN journal_seq INTEGER",
    ],
    [   # v40 -- what a rollout has already counted for a camera. Its counters decide a pause and
        # a ramp's next stage, and they are fed by what cameras report: counted per transition,
        # one camera alternating its reports could count as many as it liked. One row per
        # (rollout, camera) makes each counter a count of cameras.
        "CREATE TABLE IF NOT EXISTS rollout_devices ("
        "rollout_id TEXT NOT NULL, device_id TEXT NOT NULL, "
        "attempted INTEGER NOT NULL DEFAULT 0, updated INTEGER NOT NULL DEFAULT 0, "
        "failures INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (rollout_id, device_id))",
        # No longer read: a product change is audited on the camera's daily budget.
        "ALTER TABLE devices ADD COLUMN product_mismatch_at TEXT",
    ],
    [   # v41 -- the product a registered camera is in the fleet under, on its registration, so
        # it outlives the fleet row (a row can be forgotten by a token limited to one product,
        # and the camera's next check-in must not then choose its own). And the camera's daily
        # budget of audit rows it can cause by what it reports (audit_budget).
        "ALTER TABLE device_registrations ADD COLUMN product_id BIGINT",
        "UPDATE device_registrations SET product_id = (SELECT d.product_id FROM devices d "
        "WHERE d.device_id = device_registrations.device_id)",
        "ALTER TABLE devices ADD COLUMN audit_day TEXT",
        "ALTER TABLE devices ADD COLUMN audit_count INTEGER NOT NULL DEFAULT 0",
    ],
    [   # v42 -- a payload version is 32 bits unsigned (major << 24, major up to 255): Postgres'
        # INTEGER holds 31. prev_product_id is no longer read (the product a camera had left,
        # from when a check-in naming another product was refused); product_mismatch_at is
        # when a camera's change of product was last audited (note_product_mismatch).
        "ALTER TABLE device_registrations ADD COLUMN prev_product_id BIGINT",
        "ALTER TABLE device_registrations ADD COLUMN product_mismatch_at TEXT",
        "-- postgres: ALTER TABLE devices ALTER COLUMN current_payload_version TYPE BIGINT",
        "-- postgres: ALTER TABLE devices ALTER COLUMN fallback_payload_version TYPE BIGINT",
        "-- postgres: ALTER TABLE releases ALTER COLUMN payload_version TYPE BIGINT",
        "-- postgres: ALTER TABLE releases ALTER COLUMN min_platform_version TYPE BIGINT",
    ],
    [   # v43 -- no longer read (when a camera last moved product, for the same refusal).
        "ALTER TABLE device_registrations ADD COLUMN product_moved_at TEXT",
    ],
    [   # v44 -- the audit log read by account. It had its sequence number's index and no
        # other, while every account's page of it, its recent activity and the "was this
        # refusal seen" check on the check-in path filter by account: each read the whole
        # server's log, so one account's page cost grew with every other account's history.
        "CREATE INDEX IF NOT EXISTS idx_audit_account ON audit (account_id, seq)",
        "CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit (account_id, action, entity_id)",
    ],
    [   # v45 -- the product an account last SENT a registered camera to (a pin to a release
        # of another product), kept past the pin: a flow that unpins before the camera's next
        # signed check-in used to leave its arrival there reading as a move of its own.
        "ALTER TABLE device_registrations ADD COLUMN sent_product_id BIGINT",
    ],
    [   # v46 -- one active rollout per (account, product, cohort), held by the database. A create
        # superseded the active one by reading and then writing, so two creates at once, or a
        # resume landing beside a create, left two active. A database that already holds two
        # keeps the newest of each and has the rest superseded, as a create supersedes, before
        # the index is built. (cohort is NOT NULL, so no row can stand outside the index.)
        "UPDATE rollouts SET state = 'paused', pause_reason = 'superseded' "
        "WHERE state = 'active' AND EXISTS (SELECT 1 FROM rollouts n "
        "WHERE n.account_id = rollouts.account_id AND n.product_id = rollouts.product_id "
        "AND n.cohort = rollouts.cohort AND n.state = 'active' "
        "AND (n.created_at > rollouts.created_at "
        "OR (n.created_at = rollouts.created_at AND n.rollout_id > rollouts.rollout_id)))",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_rollouts_one_active "
        "ON rollouts (account_id, product_id, cohort) WHERE state = 'active'",
    ],
    [   # v47 -- what an account keeps in storage, bounded. A release records the bytes it put
        # there; a deleted one keeps its row (the history, the anti-rollback floor) but not its
        # artifacts, and counts no more. An account's storage_limit is NULL for no limit.
        "ALTER TABLE releases ADD COLUMN stored_bytes BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE releases ADD COLUMN deleted_at TEXT",
        "ALTER TABLE accounts ADD COLUMN storage_limit BIGINT",
    ],
    [   # v48 -- when a camera's refused check-in was last audited: the day's slot, apart from
        # when it was last refused (which a stale signature moves and an operator reads)
        "ALTER TABLE device_registrations ADD COLUMN refusal_audited_at TEXT",
        # the newest time the camera signed a check-in / a feedback report (note_signed_time)
        "ALTER TABLE device_registrations ADD COLUMN checkin_signed_ts BIGINT",
        "ALTER TABLE device_registrations ADD COLUMN feedback_signed_ts BIGINT",
    ],
    [   # v49 -- one registration per camera as the registrar counts cameras. It files the H7,
        # the H7 Plus and the Pure Thermal (one die-id space, the STM32H743's) as one row, so
        # OPENMV4:X, OPENMV4P:X and OPENMVPT:X are one camera, which an account could register
        # under a sibling name while another account held it (boards.json `registers_as`).
        # `unit` names the camera as the registrar does, and is unique. A database that already
        # holds one camera under two names gives the unit to its OPENMV4 registration, or else
        # to the first registered, and leaves each other one under its own name.
        "ALTER TABLE device_registrations ADD COLUMN unit TEXT",
        "UPDATE device_registrations SET unit = device_id",
        "UPDATE device_registrations SET unit = 'OPENMV4:' || substr(device_id, 10) "
        "WHERE (device_id LIKE 'OPENMV4P:%' OR device_id LIKE 'OPENMVPT:%') "
        "AND NOT EXISTS (SELECT 1 FROM device_registrations o "
        "WHERE o.device_id = 'OPENMV4:' || substr(device_registrations.device_id, 10) "
        "OR ((o.device_id LIKE 'OPENMV4P:%' OR o.device_id LIKE 'OPENMVPT:%') "
        "AND o.device_id <> device_registrations.device_id "
        "AND substr(o.device_id, 10) = substr(device_registrations.device_id, 10) "
        "AND (o.registered_at < device_registrations.registered_at "
        "OR (o.registered_at = device_registrations.registered_at "
        "AND o.device_id < device_registrations.device_id))))",
        "CREATE UNIQUE INDEX IF NOT EXISTS device_registrations_unit "
        "ON device_registrations (unit)",
    ],
    [   # v50 -- issuers an account stopped trusting (an issuer key certifies desk keys, and may
        # leak): a desk key one certified registers no camera, and none is taken from then on
        "CREATE TABLE IF NOT EXISTS revoked_issuers (account_id TEXT NOT NULL, "
        "pubkey TEXT NOT NULL, revoked_at TEXT NOT NULL, PRIMARY KEY (account_id, pubkey))",
    ],
]

# How long after one refused check-in is audited the next one from the same camera is (see
# note_refused_checkin); a camera changing product by itself likewise.
REFUSAL_AUDIT_EVERY_S = 24 * 3600
# Audit rows one camera's own reports can cause in a UTC day (audit_budget): its fallbacks, its
# boot stub's journal entries, its failed installs. Generous for a camera having a bad day
# (a journal carries 8 entries), and a ceiling for one that is making them up.
DEVICE_AUDIT_PER_DAY = 48


# The most unclaimed boards remembered per account (see migration v35).
UNCLAIMED_CAP = 50


def _download_size(representations) -> int:
    """Bytes a device downloads for a release's full image: the full representation as stored
    (its encrypted size when encrypted), 0 when the release has none."""
    for rep in representations or ():
        if isinstance(rep, dict) and rep.get("format") == "full":
            enc = rep.get("enc") if isinstance(rep.get("enc"), dict) else {}
            for size in (enc.get("size"), rep.get("size")):
                # only a whole number counts: this is display metadata, and a malformed
                # value must never fail a publish (found by the publish fuzzer)
                if isinstance(size, int) and not isinstance(size, bool) and size > 0:
                    return size
    return 0


class SqlMetadataStore:
    """SQL metadata store over an open DBAPI ``connection``. ``paramstyle`` is ``?`` (sqlite) or
    ``%s`` (postgres); SQL is authored with ``?`` and translated on the way out."""

    paramstyle = "?"
    # What a row lock is written as where the backend takes one (Postgres); SQLite serializes
    # its writers on the store's lock, so it needs none.
    _FOR_UPDATE = ""
    # The cameras an account holds: its fleet rows and its registrations.
    _CLAIMED = ("SELECT COUNT(*) AS n FROM (SELECT device_id FROM devices WHERE account_id = ? "
                "UNION SELECT device_id FROM device_registrations WHERE account_id = ?) held")

    def __init__(self, connection=None, pool=None):
        self._conn = connection
        self._pool = pool
        self._lock = threading.Lock()
        self._tls = threading.local()

    @contextmanager
    def _session(self):
        """The connection this thread's statements run on.

        With a POOL (Postgres in production) each session borrows its own connection, so
        requests no longer queue behind one another; the pool commits on a clean exit and
        rolls back on an exception. Without one (SQLite, or a test's injected connection) it is
        the single connection under the store lock -- SQLite serializes writers anyway.

        RE-ENTRANT per thread: a session opened while this thread already holds one reuses that
        connection. That is what lets a multi-statement operation (and `migrate`, whose session
        settings must stay on ONE connection) call the ordinary helpers, and it is why nothing
        here can deadlock on the non-reentrant lock by nesting."""
        held = getattr(self._tls, "conn", None)
        if held is not None:
            yield held
            return
        if self._pool is not None:
            with self._pool.connection() as conn:
                self._tls.conn = conn
                try:
                    yield conn
                finally:
                    self._tls.conn = None
        else:
            with self._lock:
                self._tls.conn = self._conn
                try:
                    yield self._conn
                except BaseException:
                    # what a failed operation had pending is dropped here: left open, the
                    # next statement's commit would have written half of it
                    self._conn.rollback()
                    raise
                finally:
                    self._tls.conn = None

    def _sql(self, sql: str) -> str:
        return sql if self.paramstyle == "?" else sql.replace("?", "%s")

    def _run(self, cur, sql: str, params: tuple):
        """Execute, passing NO parameter sequence when there are none.

        psycopg treats an empty sequence as "interpolate this", so a literal ``%`` in
        the SQL -- ``LIKE '%:%'`` in a migration, say -- raises before the statement
        ever reaches the server. sqlite3 ignores the distinction, so the failure exists
        only in production, which is exactly where a migration must not fail."""
        if params:
            cur.execute(self._sql(sql), params)
        else:
            cur.execute(self._sql(sql))
        return cur

    def execute(self, sql: str, params: tuple = ()):
        with self._session() as conn:
            cur = conn.cursor()
            self._run(cur, sql, params)
            conn.commit()
            return cur

    def query_one(self, sql: str, params: tuple = ()):
        with self._session() as conn:
            cur = conn.cursor()
            self._run(cur, sql, params)
            row = cur.fetchone()
            conn.commit()                # a read ends its transaction: no lock outlives it
            return row

    def query_all(self, sql: str, params: tuple = ()) -> list:
        with self._session() as conn:
            cur = conn.cursor()
            self._run(cur, sql, params)
            rows = list(cur.fetchall())
            conn.commit()                # (a DBAPI connection opens one on the first statement)
            return rows

    _LOCK_RETRIES = 10
    _LOCK_BACKOFF_S = 6

    def _migrate_stmt(self, stmt: str) -> None:
        """Run one migration statement, retrying while the lock is held elsewhere.

        A type change takes an ACCESS EXCLUSIVE lock, and a zero-downtime deploy runs
        this while the PREVIOUS instance is still serving: its ordinary short reads are
        enough to keep the lock away, and the bounded ``lock_timeout`` then fails the
        statement rather than queue behind them forever. Failing means the container
        exits, the platform keeps the old instance, and the deploy silently never
        happens -- the failure mode this whole migration path already cost us once.

        So a lock refusal is retried, not fatal: each attempt is still bounded, and a
        minute of retries crosses the gap between one instance's requests. Anything that
        is not a lock problem raises immediately, because a broken migration must be
        loud."""
        for attempt in range(1, self._LOCK_RETRIES + 1):
            try:
                self.execute(self._dialect(stmt))
                return
            except Exception as e:                                   # noqa: BLE001
                # A failed statement ABORTS the transaction in Postgres: every later
                # command raises InFailedSqlTransaction until a rollback. So tolerating
                # or retrying is only half the job -- without this the next statement
                # fails for a different reason, which is exactly how the first version
                # of this tolerance turned a DuplicateColumn into an aborted-transaction
                # crash one line later.
                self._rollback()
                if self._is_already_applied(e):
                    # The object this statement creates is already there, so the
                    # statement's work is done. That state is reachable: each statement
                    # commits as it runs, but schema_version is only written after the
                    # WHOLE pending list succeeds -- so a migration that fails partway
                    # leaves real changes behind a version number that denies them, and
                    # every deploy after it re-runs an ADD COLUMN that cannot succeed.
                    # Production sat on an old build for a day over exactly this.
                    print("migrate: already applied, skipping -- %s" % stmt[:70],
                          file=sys.stderr, flush=True)
                    return
                if not self._is_lock_error(e) or attempt == self._LOCK_RETRIES:
                    raise
                print("migrate: lock busy (attempt %d/%d), retrying in %ds -- %s"
                      % (attempt, self._LOCK_RETRIES, self._LOCK_BACKOFF_S, stmt[:60]),
                      file=sys.stderr, flush=True)
                time.sleep(self._LOCK_BACKOFF_S)

    def _rollback(self) -> None:
        """Make the connection usable again after a failed statement -- the one this thread is
        pinned to (a pooled one outside a session was already rolled back by the pool)."""
        try:
            (getattr(self._tls, "conn", None) or self._conn).rollback()
        except Exception:  # noqa: S110  # pragma: no cover - driver without rollback
            pass

    # Postgres SQLSTATEs for "the thing you are creating already exists": duplicate
    # column, table, object, index. sqlite says it in words instead.
    _ALREADY = ("42701", "42P07", "42710", "42P16")

    @classmethod
    def _is_already_applied(cls, exc: Exception) -> bool:
        """Whether a failed migration statement failed because its work is already done.

        Narrow on purpose: only "already exists" on a create/add. A migration that is
        wrong in any other way must still be loud, because a silently half-applied
        schema is worse than a failed deploy."""
        state = getattr(exc, "sqlstate", None) or getattr(
            getattr(exc, "diag", None), "sqlstate", None)
        if state in cls._ALREADY:
            return True
        text = str(exc).lower()
        return ("already exists" in text or "duplicate column" in text)

    @staticmethod
    def _is_lock_error(exc: Exception) -> bool:
        """Whether an exception is "someone else holds the lock", not "this SQL is wrong".
        Matched on SQLSTATE 55P03 (lock_not_available) with a message fallback, so it
        works whichever driver raised it."""
        if getattr(exc, "sqlstate", None) == "55P03" or getattr(
                getattr(exc, "diag", None), "sqlstate", None) == "55P03":
            return True
        text = str(exc).lower()
        return "lock timeout" in text or "lock_not_available" in text

    def migrate(self) -> int:
        """Create the ``meta`` table and apply any migrations past the recorded ``schema_version``.
        Returns the resulting schema version. Idempotent.

        Runs on ONE connection (a single session, which every helper call inside reuses): the
        Postgres lock hygiene is session state -- ``SET lock_timeout`` -- and on a pool the next
        statement could otherwise land on a connection that never had it set."""
        with self._session():
            return self._migrate()

    def _migrate(self) -> int:
        self.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        current = int(self.get_meta("schema_version") or 0)
        pending = [(v, s) for v, s in enumerate(_MIGRATIONS, start=1) if v > current]
        if pending:
            self._before_migrations()
            for version, statements in pending:
                for stmt in statements:
                    self._migrate_stmt(stmt)
                current = version
                # Record progress per VERSION, not once at the end. Each statement
                # commits as it runs, so a failure partway through the list used to
                # leave real schema changes behind a version number that still denied
                # them -- and the next deploy would replay an ADD COLUMN that could only
                # fail. Recording here means a half-finished migration resumes from
                # where it stopped instead of from the beginning.
                self.set_meta("schema_version", str(current))
            self._after_migrations()
        self.set_meta("schema_version", str(current))
        return current

    _SQLITE_ONLY = "-- sqlite: "

    def _dialect(self, stmt: str) -> str:
        """A migration step written for one backend only.

        ``-- postgres: <sql>`` runs as ``<sql>`` on Postgres and stays a comment (a
        no-op) on sqlite, which is how a column-type widening ships: sqlite's INTEGER is
        already 64-bit and sqlite has no ALTER COLUMN TYPE at all. ``-- sqlite: <sql>`` is
        the mirror image, for a step whose SQL differs per backend (JSON functions)."""
        return stmt[len(self._SQLITE_ONLY):] if stmt.startswith(self._SQLITE_ONLY) else stmt

    def _before_migrations(self) -> None:
        """Backend hook run once before pending migrations apply (Postgres: lock hygiene)."""

    def _after_migrations(self) -> None:
        """Backend hook run once after pending migrations applied."""

    def get_meta(self, key: str) -> str | None:
        row = self.query_one("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                     "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))

    # --- releases ---------------------------------------------------------------------------

    def add_release(self, *, release_id, product_id, product, version, payload_version,
                    min_platform_version, image_sha256, image_size, representations,
                    manifest_key, image_key, delta_key=None, key_id=None, uploaded_by=None,
                    account_id="", dev=0, sbom_key=None, publish_seq=0,
                    display_name="", min_stub=0, stored_bytes=0) -> None:
        self.execute(
            "INSERT INTO releases (release_id, product_id, product, version, payload_version, "
            "publish_seq, "
            "min_platform_version, image_sha256, image_size, representations, manifest_key, "
            "image_key, delta_key, key_id, uploaded_by, uploaded_at, account_id, dev, sbom_key, "
            "display_name, download_size, min_stub, stored_bytes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (release_id, product_id, product, version, payload_version, publish_seq,
             min_platform_version,
             image_sha256, image_size, json.dumps(representations), manifest_key, image_key,
             delta_key, key_id, uploaded_by, _now_iso(), account_id, dev, sbom_key,
             display_name, _download_size(representations), int(min_stub or 0),
             int(stored_bytes or 0)))

    def get_release(self, release_id: str, include_deleted: bool = False) -> dict | None:
        """The release, or None -- for a deleted one too, unless ``include_deleted``: its
        artifacts are gone, so to everything that offers, pins or serves it, it is not there.
        A view of history (a rollout's devices) asks for it all the same."""
        r = _d(self.query_one("SELECT * FROM releases WHERE release_id = ?", (release_id,)))
        if r is not None and r.get("deleted_at") and not include_deleted:
            return None
        if r is not None:
            r["representations"] = json.loads(r["representations"])
        return r

    def delete_release(self, release_id: str) -> None:
        """Mark a release deleted (its artifacts are the caller's to remove): its row stays,
        for the history and the anti-rollback floor, and its bytes stop counting."""
        self.execute("UPDATE releases SET deleted_at = ? WHERE release_id = ?",
                     (_now_iso(), release_id))

    def storage_used(self, account_id: str) -> int:
        """The bytes an account's releases keep in storage (deleted ones keep none)."""
        return int(self.query_one(
            "SELECT COALESCE(SUM(stored_bytes), 0) AS n FROM releases "
            "WHERE account_id = ? AND deleted_at IS NULL", (account_id,))["n"])

    def storage_limit(self, account_id: str) -> int | None:
        row = self.query_one("SELECT storage_limit FROM accounts WHERE account_id = ?",
                             (account_id,))
        return None if row is None or row["storage_limit"] is None else int(row["storage_limit"])

    def set_storage_limit(self, account_id: str, limit: int | None) -> None:
        self.execute("UPDATE accounts SET storage_limit = ? WHERE account_id = ?",
                     (limit, account_id))

    def release_holds(self, release_id: str) -> list[str]:
        """What keeps a release from being deleted: a rollout that offers it now or can again
        (active, or paused for any reason but being superseded), or a pin -- a camera's or a
        cohort's -- that names it. Empty: nothing does."""
        held = ["rollout %s (%s)" % (r["rollout_id"], r["state"]) for r in self.query_all(
            "SELECT rollout_id, state FROM rollouts WHERE release_id = ? AND (state = 'active' "
            "OR (state = 'paused' AND COALESCE(pause_reason, '') <> 'superseded')) "
            "ORDER BY rollout_id", (release_id,))]
        held += ["the pin of camera %s" % r["device_id"] for r in self.query_all(
            "SELECT device_id FROM device_pins WHERE release_id = ? ORDER BY device_id",
            (release_id,))]
        held += ["the pin of cohort %s" % r["cohort"] for r in self.query_all(
            "SELECT cohort FROM cohort_pins WHERE release_id = ? ORDER BY cohort", (release_id,))]
        return held

    RELEASE_SORTS = {"version": "payload_version", "product": "product", "size": "download_size",
                     "uploaded": "uploaded_at", "name": "LOWER(display_name)", "release": "release_id"}

    def count_releases(self, product_id=None, account_id=None, products=None) -> int:
        where, params = _live(*_scope(account_id, product_id, products))
        return self.query_one("SELECT COUNT(*) AS n FROM releases " + where, params)["n"]

    def list_releases(self, product_id=None, account_id=None, limit=None, offset=0,
                      sort=None, direction=None, products=None) -> list[dict]:
        where, params = _live(*_scope(account_id, product_id, products))
        sql = ("SELECT * FROM releases " + where
               + _order(sort, direction, self.RELEASE_SORTS, "payload_version DESC", "release_id"))
        sql, params = _limit(sql, params, limit, offset)
        rows = [_d(r) for r in self.query_all(sql, params)]
        for r in rows:
            r["representations"] = json.loads(r["representations"])
        return rows

    def latest_release_payload_version(self, product_id: int, account_id=None) -> int | None:
        where, params = _scope(account_id, product_id)
        return self.query_one(
            "SELECT MAX(payload_version) AS m FROM releases " + where, params)["m"]

    # --- rollouts ---------------------------------------------------------------------------

    def add_rollout(self, *, rollout_id, release_id, product_id, cohort, percent, state="active",
                    failure_threshold=0.05, account_id="", display_name="", stages=None) -> bool:
        """Insert the rollout; False when it was not, because another rollout is active for
        its product and cohort (the unique index allows one) and this one would be too."""
        now = _now_iso()
        # ``stages`` (a validated list) is stored as JSON; a ramp starts at stage 0, entered now,
        # with zero baselines (the rollout's own attempted/failures also start at 0). NULL = no ramp.
        stages_json = json.dumps(stages) if stages else None
        entered = now if stages else None
        return self.execute(
            "INSERT INTO rollouts (rollout_id, release_id, product_id, cohort, percent, state, "
            "failure_threshold, created_at, updated_at, account_id, display_name, stages, "
            "stage_entered_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            (rollout_id, release_id, product_id, cohort, percent, state, failure_threshold, now,
             now, account_id, display_name, stages_json, entered)).rowcount == 1

    def get_rollout(self, rollout_id: str) -> dict | None:
        return _d(self.query_one("SELECT * FROM rollouts WHERE rollout_id = ?", (rollout_id,)))

    def active_rollout(self, product_id: int, cohort: str, account_id: str = "") -> dict | None:
        return _d(self.query_one(
            "SELECT * FROM rollouts WHERE account_id = ? AND product_id = ? AND cohort = ? "
            "AND state = 'active' ORDER BY created_at DESC LIMIT 1", (account_id, product_id, cohort)))

    def live_rollouts(self, product_id: int, cohort: str, account_id: str = "") -> list[dict]:
        """The cohort's rollouts that could offer their release: the active one, and any paused
        but not superseded (a resume puts it back)."""
        return [_d(r) for r in self.query_all(
            "SELECT * FROM rollouts WHERE account_id = ? AND product_id = ? AND cohort = ? "
            "AND (state = 'active' OR (state = 'paused' "
            "AND COALESCE(pause_reason, '') != 'superseded'))",
            (account_id, product_id, cohort))]

    ROLLOUT_SORTS = {"created": "r.created_at", "percent": "r.percent", "state": "r.state",
                     "cohort": "r.cohort", "product": "r.product_id", "name": "LOWER(r.display_name)",
                     "devices": "cohort_devices", "rollout": "r.rollout_id"}

    @staticmethod
    def _rollouts_where(account_id, product_id, state, cohort, release_id=None,
                        pause_reason=None, products=None) -> tuple[str, tuple]:
        where, params = _scope(account_id, product_id, products)
        where = where.replace("account_id", "r.account_id").replace("product_id", "r.product_id")
        if state is not None:
            where, params = _and(where, "r.state = ?"), (*params, state)
        if pause_reason is not None:                 # "paused by the failure limit" etc.
            where, params = _and(where, "r.pause_reason = ?"), (*params, pause_reason)
        if cohort is not None:                       # "what targets this cohort"
            where, params = _and(where, "r.cohort = ?"), (*params, cohort)
        if release_id is not None:                   # "what ships this release"
            where, params = _and(where, "r.release_id = ?"), (*params, release_id)
        return where, params

    def count_rollouts(self, product_id=None, account_id=None, state=None, cohort=None,
                       release_id=None, pause_reason=None, products=None) -> int:
        where, params = self._rollouts_where(account_id, product_id, state, cohort, release_id,
                                             pause_reason, products)
        return self.query_one("SELECT COUNT(*) AS n FROM rollouts r " + where, params)["n"]

    def list_rollouts(self, product_id: int | None = None, account_id=None, limit=None,
                      offset=0, state: str | None = None, cohort: str | None = None,
                      sort=None, direction=None, release_id: str | None = None,
                      pause_reason: str | None = None, products=None) -> list[dict]:
        # cohort_devices: how many devices sit in each rollout's (product, cohort) RIGHT NOW --
        # the audience its percent applies to. Computed live rather than stored, because cohort
        # membership shifts under the rollout (assignments, first check-ins).
        # up_to_date: how many of those devices run the rollout's release or something
        # newer -- the progress a list can show honestly (the offer percent is a dial, and
        # the counters count transitions, not devices).
        where, params = self._rollouts_where(account_id, product_id, state, cohort, release_id,
                                             pause_reason, products)
        sql = ("SELECT r.*, (SELECT COUNT(*) FROM devices d WHERE d.product_id = r.product_id "
               "AND d.cohort = r.cohort AND d.account_id = r.account_id) AS cohort_devices, "
               "(SELECT COUNT(*) FROM devices d JOIN releases rel ON rel.release_id = r.release_id "
               "WHERE d.product_id = r.product_id AND d.cohort = r.cohort "
               "AND d.account_id = r.account_id "
               "AND ((d.orders_by_seq = 0 AND d.current_payload_version >= rel.payload_version) "
               "OR (d.orders_by_seq != 0 AND d.publish_seq >= rel.publish_seq))) AS up_to_date "
               "FROM rollouts r " + where
               + _order(sort, direction, self.ROLLOUT_SORTS, "r.created_at DESC", "r.rollout_id"))
        sql, params = _limit(sql, params, limit, offset)
        return [_d(r) for r in self.query_all(sql, params)]

    def cohort_in_use(self, cohort: str, account_id: str = "") -> bool:
        """Whether any device, rollout, or pin in the account uses ``cohort``."""
        for table in ("devices", "rollouts", "cohort_pins", "cohorts"):
            if self.query_one("SELECT 1 AS x FROM %s WHERE account_id = ? AND cohort = ? "
                              "LIMIT 1" % table, (account_id, cohort)):
                return True
        return False

    def create_cohort(self, cohort: str, account_id: str = "") -> None:
        """Declare a label so it exists with no devices yet. Validation (non-empty, not
        __default__, not already in use) is the caller's."""
        self.execute("INSERT INTO cohorts (account_id, cohort, created_at) VALUES (?, ?, ?)",
                     (account_id, cohort, _now_iso()))

    def declare_cohort(self, cohort: str, account_id: str = "") -> None:
        """Idempotent declaration -- what `assign` does implicitly so a label that sprang
        into being on a device row is also on the books. __default__ is never declared."""
        if cohort == "__default__" or account_id is None:
            return
        # ONE statement: a SELECT-then-INSERT raced a concurrent declaration of the same label
        # into a duplicate-key 500 once requests stopped queueing on one connection.
        self.execute("INSERT INTO cohorts (account_id, cohort, created_at) VALUES (?, ?, ?) "
                     "ON CONFLICT (account_id, cohort) DO NOTHING",
                     (account_id, cohort, _now_iso()))

    def rename_cohort(self, old: str, new: str, account_id: str = "") -> dict:
        """Relabel a cohort everywhere it is referenced -- device rows, rollouts, pins --
        in ONE commit, so a crash can't leave the name half-changed and a rollout keeps
        reaching exactly the devices it did (its staged set hashes on rollout_id +
        device_id, never the name). Returns the per-table counts. Validation (refusing
        __default__ and an in-use target) is the caller's."""
        counts = {}
        with self._session() as conn:
            cur = conn.cursor()
            for key, table in (("devices", "devices"), ("rollouts", "rollouts"),
                               ("pins", "cohort_pins")):
                cur.execute(self._sql(
                    "UPDATE %s SET cohort = ? WHERE account_id = ? AND cohort = ?" % table),
                    (new, account_id, old))
                counts[key] = cur.rowcount
            # the declaration follows the label (the target was verified unused)
            cur.execute(self._sql("DELETE FROM cohorts WHERE account_id = ? AND cohort = ?"),
                        (account_id, old))
            cur.execute(self._sql("INSERT INTO cohorts (account_id, cohort, created_at) "
                                  "VALUES (?, ?, ?)"), (account_id, new, _now_iso()))
            conn.commit()
        return counts

    def cohort_has_active_rollout(self, cohort: str, account_id: str = "") -> bool:
        return bool(self.query_one(
            "SELECT 1 AS x FROM rollouts WHERE account_id = ? AND cohort = ? "
            "AND state = 'active' LIMIT 1", (account_id, cohort)))

    def delete_cohort(self, cohort: str, account_id: str = "") -> dict:
        """Retire a label: its devices return to __default__ and its pins drop, in one
        commit. Rollout rows keep the name -- they are history. Validation (refusing
        __default__ and a cohort an active rollout still targets) is the caller's."""
        counts = {}
        with self._session() as conn:
            cur = conn.cursor()
            cur.execute(self._sql("UPDATE devices SET cohort = '__default__' "
                                  "WHERE account_id = ? AND cohort = ?"), (account_id, cohort))
            counts["devices"] = cur.rowcount
            cur.execute(self._sql("DELETE FROM cohort_pins WHERE account_id = ? AND cohort = ?"),
                        (account_id, cohort))
            counts["pins"] = cur.rowcount
            cur.execute(self._sql("DELETE FROM cohorts WHERE account_id = ? AND cohort = ?"),
                        (account_id, cohort))
            conn.commit()
        return counts

    def cohort_device_count(self, product_id: int, cohort: str, account_id: str = "") -> int:
        """How many devices are in ``(product, cohort)`` right now -- a rollout's audience."""
        return self.query_one(
            "SELECT COUNT(*) AS n FROM devices WHERE account_id = ? AND product_id = ? "
            "AND cohort = ?", (account_id, product_id, cohort))["n"]

    _ROLLOUT_UPDATABLE = frozenset((
        "percent", "failure_threshold", "state", "pause_reason", "stage_index",
        "stage_entered_at", "stage_attempted_base", "stage_failures_base"))
    _WEBHOOK_UPDATABLE = frozenset(("url", "events", "active", "description", "secret"))

    @staticmethod
    def _updatable(fields, allowed) -> None:
        """The keys below become column names in the SQL text, so they must never come from a
        request: every caller passes literals today, and this keeps a future one honest."""
        bad = set(fields) - allowed
        if bad:
            raise ValueError("not an updatable column: %s" % ", ".join(sorted(bad)))

    def update_rollout(self, rollout_id: str, *, if_state: str | None = None,
                       if_stage: int | None = None, **fields) -> bool:
        """Write ``fields`` to the rollout; True when a row was written.

        With ``if_state``, only while the rollout is still in that state and not superseded:
        a decision made on a read of it must not land on a rollout that changed since (an
        auto-pause written over a superseded rollout made it resumable, and a pause by hand
        rewrote why it was paused). With ``if_stage``, only while its ramp is at that stage.

        ``percent`` is never lowered: the larger of the stored and the written value is kept,
        so a raise decided on a stale read cannot undo a higher one written since. False, too,
        when the write would make a second active rollout for the product and cohort: the
        unique index refuses it, and only a resume can meet it."""
        self._updatable(fields, self._ROLLOUT_UPDATABLE)
        fields = {**fields, "updated_at": _now_iso()}
        assigns, values = [], []
        for k, v in fields.items():
            if k == "percent":
                assigns.append("percent = CASE WHEN percent > ? THEN percent ELSE ? END")
                values += [v, v]
            else:
                assigns.append(k + " = ?")
                values.append(v)
        where = " WHERE rollout_id = ?"
        values.append(rollout_id)
        if if_state is not None:
            where += " AND state = ? AND COALESCE(pause_reason, '') != 'superseded'"
            values.append(if_state)
        if if_stage is not None:
            where += " AND stage_index = ?"
            values.append(if_stage)
        try:
            return self.execute("UPDATE rollouts SET " + ", ".join(assigns) + where,
                                tuple(values)).rowcount == 1
        except Exception as e:
            # (the session that ran it has rolled the failed statement back)
            if not self._is_unique_violation(e):
                raise
            return False

    @staticmethod
    def _is_unique_violation(exc: Exception) -> bool:
        """Whether a statement failed on a unique index: SQLSTATE 23505, or sqlite's words."""
        state = getattr(exc, "sqlstate", None) or getattr(
            getattr(exc, "diag", None), "sqlstate", None)
        return state == "23505" or "unique constraint failed" in str(exc).lower()

    def count_once(self, rollout_id: str, device_id: str, what: str) -> bool:
        """Count ``what`` (``attempted``, ``updated`` or ``failures``) for this camera in this
        rollout, the first time only. True when it counted. The counters pause a rollout and
        advance a ramp, and a camera's own reports feed them: this is what keeps one camera
        from being more than one of each."""
        if what not in ("attempted", "updated", "failures"):
            raise ValueError("no rollout counter %r" % (what,))
        self.execute("INSERT INTO rollout_devices (rollout_id, device_id) VALUES (?, ?) "
                     "ON CONFLICT (rollout_id, device_id) DO NOTHING", (rollout_id, device_id))
        first = self.execute(
            "UPDATE rollout_devices SET %s = 1 WHERE rollout_id = ? AND device_id = ? "
            "AND %s = 0" % (what, what), (rollout_id, device_id)).rowcount == 1
        if first:
            self.bump_rollout(rollout_id, **{what: 1})
        return first

    def bump_rollout(self, rollout_id: str, *, attempted=0, updated=0, failures=0) -> None:
        self.execute(
            "UPDATE rollouts SET attempted = attempted + ?, updated = updated + ?, "
            "failures = failures + ?, updated_at = ? WHERE rollout_id = ?",
            (attempted, updated, failures, _now_iso(), rollout_id))

    # --- the device registry (registered devices only) --------------------------------------

    def upsert_device(self, *, device_id, product_id, board=None, cohort="__default__",
                      current_version=None, current_payload_version=None, slot=None,
                      representation=None, fallback_reason=None, confirmed=None,
                      last_offered_release_id=None, registrar_ref=None, account_id="",
                      streams=None, fallback_payload_version=None, body_sha256=None,
                      publish_seq=0, orders_by_seq=False, stub=(None, None),
                      journal_seq=None) -> None:
        # One statement, not select-then-insert: the store's lock covers a statement, not a
        # handler, so two first check-ins of the same new device (a retry racing the request it
        # retried) both saw no row and the second INSERT died on the primary key -- a 500 to the
        # camera. ON CONFLICT makes the second one the UPDATE it was always meant to be.
        # cohort is admin-controlled, so a check-in never changes it. COALESCE on the update
        # side: a device that stops reporting slots (or never did) keeps whatever it last told
        # us, rather than having its fallback silently blanked. The stub columns are NOT
        # coalesced: a camera reflashed with stock firmware stops reporting a stub, and the
        # row must say so, or an operator plans a stub-gated release around a stub that is gone.
        # journal_seq IS coalesced: a check-in with no journal has seen nothing new.
        now = _now_iso()
        stub_version, stub_reason = stub
        self.execute(
            "INSERT INTO devices (device_id, product_id, board, cohort, current_version, "
            "current_payload_version, slot, representation, fallback_reason, confirmed, "
            "last_offered_release_id, registrar_ref, account_id, streams, "
            "fallback_payload_version, body_sha256, publish_seq, orders_by_seq, "
            "stub_version, stub_reason, journal_seq, first_seen, last_seen) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (device_id) DO UPDATE SET "
            "product_id = excluded.product_id, board = excluded.board, "
            "current_version = excluded.current_version, "
            "current_payload_version = excluded.current_payload_version, "
            "slot = excluded.slot, representation = excluded.representation, "
            "fallback_reason = excluded.fallback_reason, confirmed = excluded.confirmed, "
            "last_offered_release_id = COALESCE(excluded.last_offered_release_id, "
            "devices.last_offered_release_id), "
            "registrar_ref = COALESCE(excluded.registrar_ref, devices.registrar_ref), "
            "account_id = excluded.account_id, "
            "streams = COALESCE(?, devices.streams), "
            "fallback_payload_version = COALESCE(excluded.fallback_payload_version, "
            "devices.fallback_payload_version), "
            "body_sha256 = COALESCE(excluded.body_sha256, devices.body_sha256), "
            "publish_seq = excluded.publish_seq, orders_by_seq = excluded.orders_by_seq, "
            "stub_version = excluded.stub_version, stub_reason = excluded.stub_reason, "
            "journal_seq = COALESCE(excluded.journal_seq, devices.journal_seq), "
            "last_seen = excluded.last_seen",
            (device_id, product_id, board, cohort, current_version, current_payload_version,
             slot, representation, fallback_reason, confirmed, last_offered_release_id,
             registrar_ref, account_id, ",".join(streams or ()), fallback_payload_version,
             body_sha256, int(publish_seq or 0), 1 if orders_by_seq else 0,
             stub_version, stub_reason, journal_seq, now, now,
             ",".join(streams) if streams else None))

    def count_on_payload(self, account_id: str, product_id: int, payload_version: int) -> int:
        """Devices of the account's product running exactly this payload version."""
        return self.query_one("SELECT COUNT(*) AS n FROM devices WHERE account_id = ? "
                              "AND product_id = ? AND current_payload_version = ?",
                              (account_id, product_id, payload_version))["n"]

    def release_pinned_cohorts(self, release: dict) -> list[str]:
        """The cohorts of the release's account and product pinned to it, by name."""
        return [r["cohort"] for r in self.query_all(
            "SELECT cohort FROM cohort_pins WHERE account_id = ? AND product_id = ? "
            "AND release_id = ? ORDER BY cohort",
            (release.get("account_id", ""), release["product_id"], release["release_id"]))]

    def fleet_bases(self, product_id=None, account_id=None, products=None) -> list[dict]:
        """The distinct (payload_version, body_sha256) bases the fleet is RUNNING, with device
        counts -- the answer to "which delta bases must this release cover?". Grouped by exact
        bytes, not just version: two groups for one version means a republish split the fleet,
        and only the group matching the store's bytes can take a delta."""
        where, args = ["current_payload_version IS NOT NULL"], []
        if product_id is not None:
            where.append("product_id = ?")
            args.append(product_id)
        if account_id is not None:               # '' is an account too (the root's)
            where.append("account_id = ?")
            args.append(account_id)
        if products is not None:                 # a product-limited credential
            if products:
                where.append("product_id IN (%s)" % ",".join(["?"] * len(products)))
                args.extend(products)
            else:
                where.append("1 = 0")
        rows = self.query_all(
            "SELECT current_payload_version AS payload_version, "
            "COALESCE(body_sha256, '') AS body_sha256, COUNT(*) AS devices "
            "FROM devices WHERE " + " AND ".join(where) + " "
            "GROUP BY current_payload_version, COALESCE(body_sha256, '') "
            "ORDER BY devices DESC, payload_version DESC", tuple(args))
        return [_d(r) for r in rows]

    def get_device(self, device_id: str) -> dict | None:
        row = _d(self.query_one("SELECT * FROM devices WHERE device_id = ?", (device_id,)))
        if row is not None:
            row["pinned_release_id"] = self.get_device_pin(device_id, row.get("account_id") or "")
        return row

    def forget_device(self, device_id: str) -> None:
        """Remove a device from the fleet: its row and its account binding.

        What is NOT removed is its install history. A deployment row says what happened
        on a day that has already passed, and rollout counters and `/fleet/installs` are
        built from those rows -- deleting them would quietly restate history to say the
        installs never happened. The device is gone; what it did is not.

        Nor is the audit touched: it is append-only and hash-chained, and the removal is
        itself an entry in it.

        A camera that checks in again after this is simply a device the server has not
        seen before -- it enrols from scratch, with a `learned` binding."""
        self.execute("DELETE FROM device_accounts WHERE device_id = ?", (device_id,))
        self.execute("DELETE FROM device_pins WHERE device_id = ?", (device_id,))
        self.execute("DELETE FROM devices WHERE device_id = ?", (device_id,))

    # --- sticky device -> account binding (the authoritative account for the device path) ----

    def bind_device_account(self, device_id: str, account_id: str, *, source: str) -> None:
        """Bind a device to an account. ``source='learned'`` is **sticky** -- it only takes if the
        device is unbound, so a later (or downgraded '') report never changes it. ``source='admin'``
        is an operator override and always wins."""
        now = _now_iso()
        if source == "admin":
            self.execute(
                "INSERT INTO device_accounts (device_id, account_id, source, bound_at) VALUES (?,?,?,?) "
                "ON CONFLICT (device_id) DO UPDATE SET account_id = excluded.account_id, "
                "source = excluded.source, bound_at = excluded.bound_at",
                (device_id, account_id, source, now))
        else:
            self.execute(
                "INSERT INTO device_accounts (device_id, account_id, source, bound_at) VALUES (?,?,?,?) "
                "ON CONFLICT (device_id) DO NOTHING", (device_id, account_id, source, now))

    def device_account(self, device_id: str) -> dict | None:
        """The device's binding row ``{account_id, source}`` or None (unbound)."""
        return _d(self.query_one(
            "SELECT account_id, source FROM device_accounts WHERE device_id = ?", (device_id,)))

    def set_device_account(self, device_id: str, account_id: str) -> None:
        """Set the ``devices`` row's account (no-op if the row doesn't exist yet). Used by an admin
        rebind so the fleet views reflect the new account immediately, not on the next check-in."""
        self.execute("UPDATE devices SET account_id = ? WHERE device_id = ?", (account_id, device_id))

    DEVICE_SORTS = {"seen": "last_seen", "device": "LOWER(COALESCE(NULLIF(display_name, ''), device_id))",
                    "product": "product_id", "version": "current_version", "cohort": "cohort",
                    "first_seen": "first_seen"}

    @staticmethod
    def _devices_where(account_id, product_id, cohort, q, cohort_not,
                       version=None, older_than=None, fell_back=None, unconfirmed=None,
                       not_seen_since=None, products=None, seen_since=None,
                       behind=None, up_to_date=None, installed_on=None,
                       failed_on=None, reachable_by=None) -> tuple[str, tuple]:
        where, params = _scope(account_id, product_id, products)
        if cohort is not None:
            where, params = _and(where, "cohort = ?"), (*params, cohort)
        if fell_back:                                # last boot rejected a slot
            where = _and(where, "fallback_reason IS NOT NULL")
        if unconfirmed:                              # mid-trial: deferring further updates
            where = _and(where, "confirmed = 0")
        if not_seen_since is not None:               # quiet: no check-in since this instant
            where = _and(where, "(last_seen IS NULL OR last_seen < ?)")
            params = (*params, _iso_at(not_seen_since))
        if seen_since is not None:                   # the exact complement: alive since then
            where = _and(where, "last_seen >= ?")
            params = (*params, _iso_at(seen_since))
        # behind / up_to_date: measured against the device's OWN product's newest release,
        # which `older_than_release` cannot express (it takes one release id, and a fleet
        # spans products with separate version histories). "Behind" is "a newer release
        # exists for my product"; "up to date" is its complement AMONG devices whose
        # product has published something -- a product with no release leaves its devices
        # in neither set, exactly as the fleet summary's `measured` counts them.
        # A deleted release is not one a device can be behind: nothing offers it.
        # "Newer" in the order the offer takes (see reachable_by): by the account's publish
        # counter for a camera built with PRODUCT_ID 0, by payload version for every other.
        _NEWER = ("EXISTS (SELECT 1 FROM releases r WHERE r.product_id = devices.product_id "
                  "AND r.account_id = devices.account_id AND r.deleted_at IS NULL "
                  "AND ((devices.orders_by_seq = 0 "
                  "AND r.payload_version > COALESCE(devices.current_payload_version, -1)) "
                  "OR (devices.orders_by_seq != 0 AND r.publish_seq > devices.publish_seq)))")
        _ANY_REL = ("EXISTS (SELECT 1 FROM releases r WHERE r.product_id = devices.product_id "
                    "AND r.account_id = devices.account_id AND r.deleted_at IS NULL)")
        if behind:
            where = _and(where, _NEWER)
        if up_to_date:
            where = _and(where, _ANY_REL + " AND NOT " + _NEWER)
        # the install series' columns as lists: the devices whose deployment for some
        # release was last reported installed (or failed) on that UTC day
        for day, status in ((installed_on, "installed"), (failed_on, "failed")):
            if day is not None:
                where = _and(where, "EXISTS (SELECT 1 FROM deployments dp "
                                    "WHERE dp.device_id = devices.device_id "
                                    "AND dp.account_id = devices.account_id "
                                    "AND dp.status = ? AND substr(dp.reported_at, 1, 10) = ?)")
                params = (*params, status, day)
        if version is not None:                      # "running exactly this version"
            where, params = _and(where, "current_version = ?"), (*params, version)
        if older_than is not None:                   # "not yet on (or past) this release"
            # older_than = the release's (payload_version, publish_seq), compared in the order
            # the offer takes (see reachable_by)
            where = _and(where, "((orders_by_seq = 0 AND (current_payload_version IS NULL "
                                "OR current_payload_version < ?)) "
                                "OR (orders_by_seq != 0 AND publish_seq < ?))")
            params = (*params, *older_than)
        if reachable_by is not None:
            # (payload_version, publish_seq, min_stub) of a release: the cameras a rollout of it
            # can offer it to, as the offer decides. Behind it, each compared in the order the
            # offer compares it -- a camera built with PRODUCT_ID 0 by the account's publish
            # counter, which its payload version says nothing about. Not held by a pin: a pin
            # on the device, or on its cohort, takes it out of every rollout (counted, two
            # pinned cameras held a rollout whose every other camera failed from pausing). And
            # with a boot stub that can install the image, which no stub updates by itself.
            where = _and(where, "((orders_by_seq = 0 AND (current_payload_version IS NULL "
                                "OR current_payload_version < ?)) "
                                "OR (orders_by_seq != 0 AND publish_seq < ?))")
            where = _and(where, "NOT EXISTS (SELECT 1 FROM device_pins p "
                                "WHERE p.device_id = devices.device_id "
                                "AND p.account_id = devices.account_id)")
            where = _and(where, "NOT EXISTS (SELECT 1 FROM cohort_pins cp "
                                "WHERE cp.account_id = devices.account_id "
                                "AND cp.product_id = devices.product_id "
                                "AND cp.cohort = devices.cohort)")
            where = _and(where, "(? = 0 OR stub_version >= ?)")
            pv, seq, min_stub = reachable_by
            params = (*params, pv, seq, min_stub, min_stub)
        if cohort_not is not None:                   # a picker: everything NOT yet in it
            where, params = _and(where, "cohort != ?"), (*params, cohort_not)
        if q:                                        # name-or-id substring, case-insensitive
            like = "%" + _like(q.lower()) + "%"
            where = _and(where, "(LOWER(device_id) LIKE ? ESCAPE '!' "
                                "OR LOWER(display_name) LIKE ? ESCAPE '!')")
            params = (*params, like, like)
        return where, params

    def count_devices(self, product_id=None, account_id=None, cohort=None, q=None,
                      cohort_not=None, version=None, older_than=None, fell_back=None,
                      unconfirmed=None, not_seen_since=None, products=None,
                      seen_since=None, behind=None, up_to_date=None,
                      installed_on=None, failed_on=None, reachable_by=None) -> int:
        where, params = self._devices_where(account_id, product_id, cohort, q, cohort_not,
                                            version, older_than, fell_back, unconfirmed,
                                            not_seen_since, products, seen_since,
                                            behind, up_to_date, installed_on, failed_on,
                                            reachable_by)
        return self.query_one("SELECT COUNT(*) AS n FROM devices " + where, params)["n"]

    def device_ids(self, product_id=None, account_id=None, cohort=None, reachable_by=None,
                   page=500):
        """The ids of the devices the filters select, ``page`` at a time (an iterator)."""
        where, params = self._devices_where(account_id, product_id, cohort, None, None,
                                            reachable_by=reachable_by)
        after = ""
        while True:
            rows = self.query_all("SELECT device_id FROM devices " + _and(where, "device_id > ?")
                                  + " ORDER BY device_id LIMIT ?", (*params, after, page))
            for r in rows:
                yield r["device_id"]
            if len(rows) < page:
                return
            after = rows[-1]["device_id"]

    def list_devices(self, product_id: int | None = None, limit: int = 100, account_id=None,
                     cohort=None, offset: int = 0, sort=None, direction=None, q=None,
                     cohort_not=None, version=None, older_than=None,
                     fell_back=None, unconfirmed=None, not_seen_since=None,
                     products=None, seen_since=None, behind=None,
                     up_to_date=None, installed_on=None, failed_on=None) -> list[dict]:
        where, params = self._devices_where(account_id, product_id, cohort, q, cohort_not,
                                            version, older_than, fell_back, unconfirmed,
                                            not_seen_since, products, seen_since,
                                            behind, up_to_date, installed_on, failed_on)
        rows = self.query_all("SELECT * FROM devices " + where
                              + _order(sort, direction, self.DEVICE_SORTS, "last_seen DESC", "device_id")
                              + " LIMIT ? OFFSET ?", (*params, limit, offset))
        out = [_d(r) for r in rows]
        pins = self.device_pins_for(out)
        for r in out:
            r["pinned_release_id"] = pins.get(r["device_id"])
        return out

    # Where a device stands against ONE rollout's release, the first that holds: it fell back
    # (its last boot rejected a slot), it runs the release, it runs something newer (it never
    # takes this one -- anti-rollback -- so it waits on nothing), it was offered it (staged by the
    # percent and told so), or it sits outside the current offer. In the order the offer takes
    # (see reachable_by): by payload version, or by the account's publish counter for a camera
    # built with PRODUCT_ID 0, whose payload version says nothing about order. Its placeholders,
    # in order: the release's payload_version, publish_seq, payload_version, publish_seq, id.
    ROLLOUT_STATES = ("failed", "updated", "ahead", "offered", "unoffered")
    _ROLLOUT_STATE = ("CASE WHEN fallback_reason IS NOT NULL THEN 'failed' "
                      "WHEN (orders_by_seq = 0 AND current_payload_version = ?) "
                      "OR (orders_by_seq != 0 AND publish_seq = ?) THEN 'updated' "
                      "WHEN (orders_by_seq = 0 AND current_payload_version > ?) "
                      "OR (orders_by_seq != 0 AND publish_seq > ?) THEN 'ahead' "
                      "WHEN last_offered_release_id = ? THEN 'offered' "
                      "ELSE 'unoffered' END")

    def rollout_devices(self, rollout: dict, release: tuple, limit: int = 100, offset: int = 0,
                        sort=None, direction=None, q=None, state=None) -> tuple:
        """``(rows, total, states)`` for a rollout's audience -- the devices of its (account,
        product, cohort) -- each row with its ``rollout_state``. ``states`` counts every state
        across the WHOLE audience; ``q`` (name-or-id) and ``state`` narrow the rows and
        ``total`` only."""
        pv, seq = release                            # the release's (payload_version, publish_seq)
        case = (pv, seq, pv, seq, rollout["release_id"])
        where, params = self._devices_where(rollout.get("account_id", ""), rollout["product_id"],
                                            rollout["cohort"], None, None)
        states = dict.fromkeys(self.ROLLOUT_STATES, 0)
        for r in self.query_all("SELECT " + self._ROLLOUT_STATE + " AS s, COUNT(*) AS n "
                                "FROM devices " + where + " GROUP BY 1", (*case, *params)):
            states[r["s"]] = r["n"]
        where, params = self._devices_where(rollout.get("account_id", ""), rollout["product_id"],
                                            rollout["cohort"], q, None)
        if state is not None:
            where, params = _and(where, self._ROLLOUT_STATE + " = ?"), (*params, *case, state)
        total = self.query_one("SELECT COUNT(*) AS n FROM devices " + where, params)["n"]
        rows = self.query_all("SELECT *, " + self._ROLLOUT_STATE + " AS rollout_state FROM devices "
                              + where
                              + _order(sort, direction, self.DEVICE_SORTS, "last_seen DESC", "device_id")
                              + " LIMIT ? OFFSET ?", (*case, *params, limit, offset))
        out = [_d(r) for r in rows]
        pins = self.device_pins_for(out)
        for r in out:
            r["pinned_release_id"] = pins.get(r["device_id"])
        return out, total, states

    def rollout_successor(self, rollout: dict) -> dict | None:
        """The rollout created next for the same (account, product, cohort) -- for a rollout
        paused as ``superseded``, the one that took its cohort -- or None."""
        row = self.query_one(
            "SELECT rollout_id, display_name FROM rollouts WHERE account_id = ? AND product_id = ? "
            "AND cohort = ? AND (created_at > ? OR (created_at = ? AND rollout_id > ?)) "
            "ORDER BY created_at, rollout_id LIMIT 1",
            (rollout.get("account_id", ""), rollout["product_id"], rollout["cohort"],
             rollout["created_at"], rollout["created_at"], rollout["rollout_id"]))
        return dict(row) if row else None

    def device_neighbors(self, device_id: str, account_id: str) -> dict:
        """The devices either side of ``device_id`` in its product, in the product's device
        order (``DEVICE_SORTS["device"]``: name, then id -- the order the product's device
        list and camera wall use), with its 1-based position and the product's count. What a
        device page needs to step through a product without paging the whole list."""
        key = self.DEVICE_SORTS["device"]
        me = self.query_one("SELECT product_id, " + key + " AS k FROM devices WHERE device_id = ?",
                            (device_id,))
        pid, k = me["product_id"], me["k"]
        where = "WHERE account_id = ? AND product_id = ?"
        scope = (account_id, pid)
        before = "(" + key + " < ? OR (" + key + " = ? AND device_id < ?))"
        after = "(" + key + " > ? OR (" + key + " = ? AND device_id > ?))"
        at = (*scope, k, k, device_id)
        cols = "SELECT device_id, display_name FROM devices "
        prev = self.query_one(cols + where + " AND " + before
                              + " ORDER BY " + key + " DESC, device_id DESC LIMIT 1", at)
        nxt = self.query_one(cols + where + " AND " + after
                             + " ORDER BY " + key + " ASC, device_id ASC LIMIT 1", at)
        position = self.query_one("SELECT COUNT(*) AS n FROM devices " + where + " AND " + before,
                                  at)["n"] + 1
        total = self.query_one("SELECT COUNT(*) AS n FROM devices " + where, scope)["n"]

        def side(r):
            return None if r is None else {"device_id": r["device_id"],
                                           "display_name": r["display_name"] or ""}
        return {"product_id": pid, "prev": side(prev), "next": side(nxt),
                "position": position, "total": total}

    def list_products(self, account_id=None, products=None) -> list[dict]:
        """The account's products: every product id seen on a device or a release, with
        the friendly name from its newest release (None until one is published) and
        device / release counts. The dashboard's product directory.

        The counts and the newest release are of the releases still there; a product whose
        releases were all deleted is listed all the same (it was published, and its id is
        still the one its cameras report)."""
        where, params = _scope(account_id, products=products)
        live, live_params = _live(where, params)
        devs = {r["product_id"]: r["n"] for r in self.query_all(
            "SELECT product_id, COUNT(*) AS n FROM devices " + where + " GROUP BY product_id",
            params)}
        published = {r["product_id"] for r in self.query_all(
            "SELECT DISTINCT product_id FROM releases " + where, params)}
        rels = {r["product_id"]: r["n"] for r in self.query_all(
            "SELECT product_id, COUNT(*) AS n FROM releases " + live + " GROUP BY product_id",
            live_params)}
        newest = {}                       # product_id -> its newest release's (name, version, pv)
        for r in self.query_all("SELECT product_id, product, version, payload_version FROM releases "
                                + live + " ORDER BY payload_version DESC", live_params):
            newest.setdefault(r["product_id"], _d(r))
        labels = self.product_names(account_id)
        # devices at or past the newest release: adoption in one figure per product
        by_pv: dict = {}
        for r in self.query_all("SELECT product_id, current_payload_version AS pv, COUNT(*) AS n "
                                "FROM devices " + where + " GROUP BY product_id, pv", params):
            by_pv.setdefault(r["product_id"], []).append((r["pv"], r["n"]))
        rows = []
        # The DECLARED products (POST /products) join the ones seen on a device or a
        # release, so a project appears in the directory the moment it is created --
        # before it has either, which is when a platform wants to name it and bind its
        # first cameras. Declared ids go through the same allow-list as the rest.
        for pid in {*devs, *published, *self.declared_products(account_id, products=products)}:
            manifest = (newest.get(pid) or {}).get("product")
            npv = (newest.get(pid) or {}).get("payload_version")
            up = (sum(n for pv, n in by_pv.get(pid, []) if pv is not None and pv >= npv)
                  if npv is not None else 0)
            # built by hand rather than from a row, so the JS-safe string is explicit
            rows.append({"product_id": pid, "product_id_str": str(pid),
                         "product": labels.get(pid) or manifest,
                         "display_name": labels.get(pid, ""), "manifest_name": manifest,
                         "devices": devs.get(pid, 0), "releases": rels.get(pid, 0),
                         "newest_version": (newest.get(pid) or {}).get("version"),
                         "newest_payload_version": npv, "up_to_date": up})
        rows.sort(key=lambda p: ((p["product"] or "").lower(), p["product_id"]))
        return rows

    def has_product(self, product_id: int, account_id=None) -> bool:
        """Whether :meth:`list_products` lists ``product_id`` for this account -- seen on a
        device or a release, or declared -- without counting the whole account to say so."""
        where, params = _scope(account_id, product_id)
        return any(self.query_one("SELECT 1 AS x FROM %s %s LIMIT 1" % (table, where), params)
                   is not None for table in ("devices", "releases", "products"))

    def product_manifest_name(self, product_id: int, account_id=None) -> str | None:
        """The manifest product name already recorded against this product id, or None.

        A product id is **64 bits of sha256("<product>:<board>")**, so two names landing
        on one id is remote rather than likely (it was a 32-bit crc32, where a few
        thousand products made it a coin flip). Publishing under a colliding id would
        silently merge two product lines: one line's devices would be offered the
        other's firmware. This is what publish compares against to refuse that."""
        where, params = _scope(account_id, product_id)
        row = self.query_one("SELECT product FROM releases " + where
                             + " AND product IS NOT NULL AND product != '' "
                             "ORDER BY payload_version DESC LIMIT 1", params)
        return row["product"] if row else None

    def product_names(self, account_id=None) -> dict:
        """product_id -> the operator's display name (only products with one set)."""
        where, params = _scope(account_id)
        return {r["product_id"]: r["display_name"] for r in self.query_all(
            "SELECT product_id, display_name FROM products " + where, params)
            if r["display_name"]}

    def declared_products(self, account_id=None, products=None) -> set:
        """The product ids this account has DECLARED, named or not.

        ``product_names`` cannot answer this: it drops rows with no display name, and a
        product declared before it has a release often has no name yet -- declaring it is
        how a platform reserves the id and starts binding cameras to it."""
        where, params = _scope(account_id, products=products)
        return {r["product_id"] for r in
                self.query_all("SELECT product_id FROM products " + where, params)}

    def set_product_name(self, product_id: int, name: str, account_id: str = "") -> None:
        """Set a product's display name (empty = clear). A label only: the product id
        stays the identity, and the manifest name shows again when cleared."""
        self.execute(
            "INSERT INTO products (account_id, product_id, display_name) VALUES (?, ?, ?) "
            "ON CONFLICT (account_id, product_id) DO UPDATE SET display_name = excluded.display_name",
            (account_id, product_id, name))

    PRODUCT_SORTS = {"product": lambda p: ((p["product"] or "").lower(), p["product_id"]),
                     "devices": lambda p: p["devices"], "releases": lambda p: p["releases"],
                     "newest": lambda p: p["newest_payload_version"] or -1,
                     "up_to_date": lambda p: p["up_to_date"],
                     "share": lambda p: (p["up_to_date"] / p["devices"]) if p["devices"] else -1.0}

    def page_products(self, account_id=None, sort=None, direction=None, limit=None,
                      products=None,
                      offset=0) -> tuple[list[dict], int]:
        """``list_products`` on the list contract: (page, total). Small and aggregated,
        so sorted here with the same whitelist idea as the SQL lists."""
        rows = self.list_products(account_id=account_id, products=products)
        key = self.PRODUCT_SORTS.get(sort or "product", self.PRODUCT_SORTS["product"])
        rows.sort(key=key, reverse=(str(direction).lower() == "desc"))
        total = len(rows)
        rows = rows[offset: offset + limit] if limit is not None else rows[offset:]
        return rows, total

    def fleet_summary(self, product_id: int | None = None, account_id=None, products=None,
                      cohort: str | None = None, totals: bool = False) -> dict:
        """The fleet, structured PER PRODUCT -- a dashboard's shape, not a flat rollup.

        Version strings, fallbacks, and cohort compositions only mean anything within
        one product (an account's five products have five version histories), so every
        breakdown nests under ``products``; the top level keeps only the account-wide
        alarms. Fields per product:

          by_version   -- what that product's devices are running
          by_fallback  -- what they would fall back TO (packed versions; the API layer
                          decodes). A fleet with the previous release behind it is in a
                          very different position from one reporting nothing.
          by_cohort    -- how the product's devices are grouped
          fell_back    -- devices whose last boot REJECTED a slot. The direct alarm.
          unconfirmed  -- devices mid-trial (also the devices deferring updates).
          up_to_date   -- devices at or past the product's newest release. Summed at the
                          top level too, so a dashboard reads fleet adoption without
                          paging every product and adding it up itself.
          measured     -- the devices that COUNT toward that: a product with nothing
                          published yet has no newest release to be behind of, so its
                          devices are outside the ratio rather than 0% of it. Summed at
                          the top level too; that sum is adoption's denominator.

        ``totals`` returns the account-wide counters ALONE (``products`` empty). An
        overview reads four numbers; an account with thousands of products would ship it
        a per-product breakdown, with every version and cohort in it, to get them."""
        where, params = _scope(account_id, product_id, products)
        if cohort is not None:                       # scope to one rollout's audience
            where = (where + " AND cohort = ?") if where else "WHERE cohort = ?"
            params = (*params, cohort)

        def _grouped(col):
            out: dict[int, dict] = {}
            for r in self.query_all(
                    "SELECT product_id, %s AS k, COUNT(*) AS n FROM devices " % col
                    + where + " GROUP BY product_id, %s" % col, params):
                out.setdefault(r["product_id"], {})[r["k"]] = r["n"]
            return out

        by_version = {} if totals else _grouped("current_version")
        by_fallback = {} if totals else _grouped("fallback_payload_version")
        by_cohort = {} if totals else _grouped("cohort")
        # version string -> the release behind it (newest when a version was republished),
        # so a dashboard can link a running version to its release without a second read
        releases: dict[int, dict] = {}
        newest_pv: dict[int, int] = {}           # product_id -> its newest release's payload version
        # releases have no cohort; a deleted one is neither linked to nor measured against
        rel_where, rel_params = _live(*_scope(account_id, product_id))
        if totals:                               # adoption needs the newest payload version alone
            for r in self.query_all("SELECT product_id, MAX(payload_version) AS pv FROM releases "
                                    + rel_where + " GROUP BY product_id", rel_params):
                newest_pv[r["product_id"]] = r["pv"]
        else:
            for r in self.query_all("SELECT product_id, version, release_id, display_name, "
                                    "payload_version FROM releases " + rel_where
                                    + " ORDER BY payload_version DESC", rel_params):
                releases.setdefault(r["product_id"], {}).setdefault(
                    r["version"],
                    {"release_id": r["release_id"], "display_name": r["display_name"] or ""})
                newest_pv.setdefault(r["product_id"], r["payload_version"])
        # adoption: devices at or past that newest release. Counted here rather than left
        # to the caller -- by_version is keyed by version STRING, which cannot be compared.
        by_pv: dict[int, list] = {}
        for r in self.query_all("SELECT product_id, current_payload_version AS pv, COUNT(*) AS n "
                                "FROM devices " + where + " GROUP BY product_id, pv", params):
            by_pv.setdefault(r["product_id"], []).append((r["pv"], r["n"]))
        products: dict[str, dict] = {}
        total = fell_back = unconfirmed = up_to_date = measured = 0
        for r in self.query_all(
                "SELECT product_id, COUNT(*) AS n, "
                "SUM(CASE WHEN fallback_reason IS NOT NULL THEN 1 ELSE 0 END) AS fb, "
                "SUM(CASE WHEN confirmed = 0 THEN 1 ELSE 0 END) AS uc "
                "FROM devices " + where + " GROUP BY product_id", params):
            pid = r["product_id"]
            npv = newest_pv.get(pid)
            up = (sum(n for pv, n in by_pv.get(pid, []) if pv is not None and pv >= npv)
                  if npv is not None else 0)
            if not totals:
                products[str(pid)] = {
                    "total": r["n"], "by_version": by_version.get(pid, {}),
                    "by_fallback": by_fallback.get(pid, {}),
                    "by_cohort": by_cohort.get(pid, {}),
                    "releases": releases.get(pid, {}),
                    "fell_back": r["fb"], "unconfirmed": r["uc"], "up_to_date": up,
                    "measured": r["n"] if npv is not None else 0}
            total += r["n"]
            fell_back += r["fb"]
            unconfirmed += r["uc"]
            up_to_date += up
            measured += r["n"] if npv is not None else 0
        return {"total": total, "fell_back": fell_back, "unconfirmed": unconfirmed,
                "up_to_date": up_to_date, "measured": measured, "products": products}

    def list_cohorts(self, product_id: int | None = None, account_id=None,
                     products=None) -> list[dict]:
        """The cohorts in use, each with its device count AND its per-product breakdown --
        a cohort name spans products (it is a label on devices), so the flat count alone
        hides composition a `(product, cohort)`-targeted rollout or pin cares about."""
        where, params = _scope(account_id, product_id, products)
        rows = self.query_all(
            "SELECT cohort, product_id, COUNT(*) AS devices FROM devices " + where
            + " GROUP BY cohort, product_id ORDER BY cohort, product_id", params)
        out: dict[str, dict] = {}
        for r in rows:
            c = out.setdefault(r["cohort"], {"cohort": r["cohort"], "devices": 0,
                                             "by_product": {}})
            c["devices"] += r["devices"]
            c["by_product"][str(r["product_id"])] = r["devices"]
        # declared-but-empty labels (created ahead of their first device) show with 0 -- to
        # a whole-account credential only. A declared label has no product column, so it
        # cannot be scoped: on a platform that models each customer as a product, every
        # customer's token listed every other customer's labels (a site name, a customer
        # name). A product-limited token sees the labels its products' devices and pins use.
        if products is None:
            dwhere, dparams = _scope(account_id)
            for r in self.query_all("SELECT cohort FROM cohorts " + dwhere + " ORDER BY cohort",
                                    dparams):
                out.setdefault(r["cohort"], {"cohort": r["cohort"], "devices": 0,
                                             "by_product": {}})
        # pins, per (product, cohort): the holdback half of what a cohort is for
        for c in out.values():
            c["pins"] = {}
        for r in self.query_all("SELECT product_id, cohort, release_id FROM cohort_pins "
                                + where, params):
            c = out.setdefault(r["cohort"], {"cohort": r["cohort"], "devices": 0,
                                             "by_product": {}, "pins": {}})
            c["pins"][str(r["product_id"])] = r["release_id"]
        return sorted(out.values(), key=lambda c: c["cohort"])

    COHORT_SORTS = {"cohort": lambda c: (c["cohort"] == "__default__", c["cohort"].lower()),
                    "devices": lambda c: c["devices"],
                    "products": lambda c: len(c["by_product"]),
                    "pins": lambda c: len(c["pins"])}

    def page_cohorts(self, product_id=None, account_id=None, sort=None, direction=None,
                     products=None,
                     limit=None, offset=0) -> tuple[list[dict], int]:
        """``list_cohorts`` on the list contract: (page, total). The set is small and
        aggregated, so it is sorted here, with the same whitelist idea as the SQL lists."""
        rows = self.list_cohorts(product_id, account_id=account_id, products=products)
        key = self.COHORT_SORTS.get(sort or "cohort", self.COHORT_SORTS["cohort"])
        rows.sort(key=key, reverse=(str(direction).lower() == "desc"))
        total = len(rows)
        rows = rows[offset: offset + limit] if limit is not None else rows[offset:]
        return rows, total

    def assign_cohort(self, device_ids: list, cohort: str, account_id=None) -> int:
        """Move the given (already-registered) devices into ``cohort``; returns how many existed.
        Scoped to ``account_id`` when given, so an admin can't reassign another account's device."""
        if not device_ids:
            return 0
        placeholders = ",".join("?" for _ in device_ids)
        sql = "UPDATE devices SET cohort = ? WHERE device_id IN (" + placeholders + ")"
        params = [cohort, *device_ids]
        if account_id is not None:
            sql += " AND account_id = ?"
            params.append(account_id)
        self.declare_cohort(cohort, account_id)
        return self.execute(sql, tuple(params)).rowcount

    def assign_cohort_product(self, product_id: int, cohort: str, account_id=None) -> int:
        """Move EVERY device of ``product_id`` into ``cohort``; returns how many moved.
        The bulk selector beside per-id ``assign_cohort`` -- a cohort stays a per-device
        label, this just sets it fleet-wide in one statement. Same account scoping."""
        sql = "UPDATE devices SET cohort = ? WHERE product_id = ?"
        params = [cohort, product_id]
        if account_id is not None:
            sql += " AND account_id = ?"
            params.append(account_id)
        self.declare_cohort(cohort, account_id)
        return self.execute(sql, tuple(params)).rowcount

    # --- version pins (device / cohort, override rollouts) ----------------------------------

    def set_device_name(self, device_id: str, name: str) -> None:
        """Set the operator-facing display name (empty = clear). A label only."""
        self.execute("UPDATE devices SET display_name = ? WHERE device_id = ?",
                     (name, device_id))

    def set_release_name(self, release_id: str, name: str) -> None:
        """Set a release's display name (empty = clear). A label only."""
        self.execute("UPDATE releases SET display_name = ? WHERE release_id = ?",
                     (name, release_id))

    def set_rollout_name(self, rollout_id: str, name: str) -> None:
        """Set a rollout's display name (empty = clear). A label only."""
        self.execute("UPDATE rollouts SET display_name = ? WHERE rollout_id = ?",
                     (name, rollout_id))

    # --- advisories (CVE monitoring) --------------------------------------------------------

    def releases_with_devices(self, account_id: str = "") -> list[dict]:
        """The releases the scanner covers: every release some device is RUNNING. A release
        no device runs -- one just published, one being offered, one everybody moved off --
        is out of scope, and its findings are cleared, so the list is what the fleet is
        actually exposed to."""
        rows = self.query_all(
            "SELECT DISTINCT r.* FROM releases r JOIN devices d "
            "ON d.product_id = r.product_id AND d.current_version = r.version "
            "AND d.account_id = r.account_id WHERE r.account_id = ?", (account_id,))
        out = [_d(r) for r in rows]
        for r in out:
            r["representations"] = json.loads(r["representations"])
        return out

    def upsert_advisories(self, release_id: str, findings: list[dict],
                          account_id: str = "") -> dict:
        """Reconcile one release's scan result: new findings inserted (first_seen=now),
        repeats refreshed (last_seen), and active rows the scan no longer reports
        cleared. Returns {new: [...], cleared: n, cleared_findings: [...]} -- `new` and
        `cleared_findings` are what the audit events edge on.

        Every transition is decided by the WRITE, never by the read before it: two scans of
        one release can overlap (the scheduler's pass and an API scan; two server
        instances), and a read-then-write lets both see "not active yet" and both announce
        the same finding. A row counts as new only if THIS statement turned it active
        (inserted, or revived from cleared), and as cleared only if this statement set its
        cleared_at -- so each transition is reported exactly once however scans interleave."""
        now = _now_iso()
        current = {(a["vuln_id"], a["component"]): a
                   for a in self.query_all(
                       "SELECT * FROM advisories WHERE release_id = ? "
                       "AND cleared_at IS NULL", (release_id,))}
        new = []
        seen = set()
        for f in findings:
            key = (f["vuln_id"], f["component"])
            if key in seen:                       # one row per (component, vuln) per scan
                continue
            seen.add(key)
            sev, text = f.get("severity", "unknown"), f.get("summary", "")
            if self.execute(
                    # a scan that could not read the advisory's detail (severity unknown,
                    # no summary) keeps what an earlier one read
                    "UPDATE advisories SET last_seen = ?, "
                    "severity = CASE WHEN ? = 'unknown' THEN severity ELSE ? END, "
                    "summary = CASE WHEN ? = '' THEN summary ELSE ? END "
                    "WHERE release_id = ? AND vuln_id = ? AND component = ? "
                    "AND cleared_at IS NULL",
                    (now, sev, sev, text, text,
                     release_id, f["vuln_id"], f["component"])).rowcount:
                continue                          # a repeat: still active, refreshed
            # Absent or cleared: insert or revive it -- unless another scan made it active
            # since the UPDATE above (the conflict's WHERE then matches nothing: rowcount 0).
            # ON CONFLICT, not INSERT OR REPLACE: the latter is SQLite-only syntax.
            if self.execute(
                    "INSERT INTO advisories (release_id, vuln_id, component, "
                    "version, severity, summary, first_seen, last_seen, cleared_at, "
                    "account_id) VALUES (?,?,?,?,?,?,?,?,NULL,?) "
                    "ON CONFLICT (release_id, vuln_id, component) DO UPDATE SET "
                    "version = excluded.version, severity = excluded.severity, "
                    "summary = excluded.summary, first_seen = excluded.first_seen, "
                    "last_seen = excluded.last_seen, cleared_at = NULL, "
                    "account_id = excluded.account_id "
                    "WHERE advisories.cleared_at IS NOT NULL",
                    (release_id, f["vuln_id"], f["component"], f.get("version", ""),
                     f.get("severity", "unknown"), f.get("summary", ""), now, now,
                     account_id)).rowcount:
                new.append(dict(f, release_id=release_id))
        cleared = []
        for key, row in current.items():
            if key not in seen and self.execute(
                    "UPDATE advisories SET cleared_at = ? WHERE release_id = ? "
                    "AND vuln_id = ? AND component = ? AND cleared_at IS NULL",
                    (now, release_id, key[0], key[1])).rowcount:
                cleared.append({"release_id": release_id, "vuln_id": key[0],
                                "component": key[1], "version": row["version"]})
        return {"new": new, "cleared": len(cleared), "cleared_findings": cleared}

    def releases_with_active_advisories(self, account_id: str = "") -> list[str]:
        """Release ids still carrying active findings -- the reconciliation set:
        a release that left rotation must have its findings cleared, not linger."""
        return [r["release_id"] for r in self.query_all(
            "SELECT DISTINCT release_id FROM advisories WHERE account_id = ? "
            "AND cleared_at IS NULL", (account_id,))]

    ADVISORY_SORTS = {
        "severity": ("CASE a.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' "
                     "THEN 2 WHEN 'low' THEN 3 ELSE 4 END"),
        "advisory": "a.vuln_id", "component": "a.component",
        "release": "LOWER(COALESCE(NULLIF(r.display_name, ''), a.release_id))",
        "first_seen": "a.first_seen", "last_seen": "a.last_seen"}

    @staticmethod
    def _advisories_where(account_id, release_id, active_only) -> tuple[str, tuple]:
        sql = "WHERE a.account_id = ?"
        params: tuple = (account_id,)
        if release_id is not None:
            sql, params = sql + " AND a.release_id = ?", (*params, release_id)
        if active_only:
            sql += " AND a.cleared_at IS NULL"
        return sql, params

    def count_advisories(self, account_id: str = "", release_id=None, active_only=True) -> int:
        where, params = self._advisories_where(account_id, release_id, active_only)
        return self.query_one("SELECT COUNT(*) AS n FROM advisories a " + where, params)["n"]

    def list_advisories(self, account_id: str = "", release_id: str | None = None,
                        active_only: bool = True, sort=None, direction=None, limit=None,
                        offset: int = 0) -> list[dict]:
        """Each row carries ``release_name`` (the release's display name, '' if none) so
        a finding can be labelled without a second lookup."""
        where, params = self._advisories_where(account_id, release_id, active_only)
        sql = ("SELECT a.*, COALESCE(r.display_name, '') AS release_name FROM advisories a "
               "LEFT JOIN releases r ON r.release_id = a.release_id " + where
               + _order(sort, direction, self.ADVISORY_SORTS, "a.first_seen DESC, a.vuln_id",
                        "a.vuln_id"))
        sql, params = _limit(sql, params, limit, offset)
        return [_d(r) for r in self.query_all(sql, params)]

    def set_device_pin(self, device_id: str, release_id: str | None,
                       account_id: str = "") -> None:
        """Pin (or, with None, unpin) a device to a release.

        An intent about a device id, not a field on a fleet row -- so it can be recorded
        for a camera the server has never seen and is waiting when that camera first checks
        in. A platform claims hardware at the moment it ships, which is before anything has
        been powered on; as an UPDATE on `devices` this matched no rows and did nothing, so
        the claim had to wait for one check-in to create the row and then land on the next.
        """
        if release_id is None:
            self.execute("DELETE FROM device_pins WHERE device_id = ?", (device_id,))
            return
        self.execute(
            "INSERT INTO device_pins (device_id, release_id, account_id, pinned_at) "
            "VALUES (?,?,?,?) ON CONFLICT (device_id) DO UPDATE SET "
            "release_id = excluded.release_id, account_id = excluded.account_id, "
            "pinned_at = excluded.pinned_at",
            (device_id, release_id, account_id, _now_iso()))

    # --- signed identity: desk keys and camera registrations ------------------------------

    def account_roots(self, account_id: str) -> list[dict]:
        """The roots an account is pinned to (``root_id``, ``pubkey``, ``set_at``), by id;
        empty until the project pushed them."""
        return [_d(r) for r in self.query_all(
            "SELECT root_id, pubkey, set_at FROM account_roots WHERE account_id = ? "
            "ORDER BY root_id", (account_id,))]

    def set_account_roots(self, account_id: str, roots: list[dict]) -> None:
        """Pin (or, after a verified statement, replace) an account's roots, as one write."""
        now = _now_iso()
        with self._session() as conn:
            cur = conn.cursor()
            cur.execute(self._sql("DELETE FROM account_roots WHERE account_id = ?"), (account_id,))
            for r in roots:
                cur.execute(self._sql("INSERT INTO account_roots (account_id, root_id, pubkey, "
                                      "set_at) VALUES (?,?,?,?)"),
                            (account_id, int(r["root_id"]), r["pubkey"], now))
            conn.commit()

    def put_desk_key(self, account_id: str, key_id: int, *, label: str, pubkey: str,
                     expires: str, revoked: bool, cert: str = "", issuer_cert: str = "") -> None:
        """Record (or update) one of an account's desk keys. Its public half is fixed once
        recorded -- a different key under the same id is a ValueError -- and revoking is one-way:
        a key revoked here stays revoked whatever a later upload says. The certificates are the
        chain the caller verified (the API does, against :meth:`account_roots`)."""
        # Both rules are in the one statement that writes: checked by a read first, a renewal
        # that read "not revoked" could land after a revoke and undo it, and two first uploads
        # of one id could both pass.
        done = self.execute(
            "INSERT INTO desk_keys (account_id, key_id, label, pubkey, expires, revoked, "
            "updated_at, cert, issuer_cert) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (account_id, key_id) DO UPDATE SET "
            "label = excluded.label, expires = excluded.expires, "
            "revoked = CASE WHEN desk_keys.revoked = 1 THEN 1 ELSE excluded.revoked END, "
            "updated_at = excluded.updated_at, cert = excluded.cert, "
            "issuer_cert = excluded.issuer_cert WHERE desk_keys.pubkey = excluded.pubkey",
            (account_id, key_id, label, pubkey, expires, int(bool(revoked)), _now_iso(), cert,
             issuer_cert)).rowcount
        if not done:
            raise ValueError("desk key %d already has a different public key" % key_id)

    def revoke_issuer(self, account_id: str, pubkey: str) -> bool:
        """Stop trusting one of an account's issuers (its public key, hex), for good. True when
        this revoked it, False when it already was."""
        return self.execute(
            "INSERT INTO revoked_issuers (account_id, pubkey, revoked_at) VALUES (?,?,?) "
            "ON CONFLICT (account_id, pubkey) DO NOTHING",
            (account_id, pubkey, _now_iso())).rowcount == 1

    def revoked_issuers(self, account_id: str) -> set[str]:
        """The public keys (hex) of the issuers an account revoked."""
        return {r["pubkey"] for r in self.query_all(
            "SELECT pubkey FROM revoked_issuers WHERE account_id = ?", (account_id,))}

    def desk_keys(self, account_id: str) -> list[dict]:
        """An account's desk keys, by id."""
        return [_d(r) | {"revoked": bool(r["revoked"])} for r in self.query_all(
            "SELECT key_id, label, pubkey, expires, revoked, updated_at, cert, issuer_cert "
            "FROM desk_keys WHERE account_id = ? ORDER BY key_id", (account_id,))]

    def put_registration(self, device_id: str, account_id: str, *, record: bytes,
                         signature: str, identity: str, exchange: str, desk_key_id: int,
                         issued: str, registered_by: str, new: bool = False,
                         unit: str | None = None) -> str | None:
        """Store a camera's verified registration record (verbatim) for ``account_id``,
        replacing that account's earlier one. ONE write that another request cannot cut into:
        read first and written after, two accounts registering one camera at once were both
        told it was free (the last write won it), and two new cameras registered at once each
        found the account one seat short of its limit. Returns None when it is stored,
        ``"taken"`` when another account holds the camera's registration, or ``"full"`` when
        the camera is ``new`` to the account and the account is at its device limit (the
        account's row is held while its cameras are counted). ``unit`` is the camera as the
        registrar names it (``registry_unit``; the device id when None): a registration of it
        under another name, any account's, is ``"taken"`` too, refused by its unique index."""
        with self._session() as conn:
            cur = conn.cursor()
            if new:
                self._run(cur, "SELECT device_limit FROM accounts WHERE account_id = ?"
                          + self._FOR_UPDATE, (account_id,))
                row = cur.fetchone()
                limit = row["device_limit"] if row is not None else None
                if limit is not None:
                    self._run(cur, self._CLAIMED, (account_id, account_id))
                    if cur.fetchone()["n"] >= limit:
                        conn.rollback()
                        return "full"
            try:
                self._run(cur,
                          "INSERT INTO device_registrations (device_id, account_id, record, signature, "
                          "identity, exchange, desk_key_id, issued, registered_at, registered_by, "
                          "unit) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (device_id) DO UPDATE SET "
                          "record = excluded.record, "
                          "signature = excluded.signature, identity = excluded.identity, "
                          "exchange = excluded.exchange, desk_key_id = excluded.desk_key_id, "
                          "issued = excluded.issued, registered_at = excluded.registered_at, "
                          "registered_by = excluded.registered_by, "
                          # Registered again at a desk (reflashed, perhaps as another product of the
                          # account): what it enrols under next is what it now is.
                          "product_id = NULL "
                          "WHERE device_registrations.account_id = excluded.account_id",
                          (device_id, account_id, record.decode("utf-8"), signature, identity,
                           exchange, desk_key_id, issued, _now_iso(), registered_by,
                           unit or device_id))
            except Exception as e:
                conn.rollback()
                if not self._is_unique_violation(e):
                    raise
                return "taken"                  # the camera, registered under a sibling name
            if cur.rowcount != 1:
                conn.rollback()
                return "taken"
            conn.commit()
        return None

    def get_registration(self, device_id: str) -> dict | None:
        """A camera's registration (``record`` as the exact bytes it was signed as), or None."""
        row = self.query_one("SELECT * FROM device_registrations WHERE device_id = ?",
                             (device_id,))
        if row is None:
            return None
        out = _d(row)
        out["record"] = out["record"].encode("utf-8")
        return out

    _SIGNED_TS = {"checkin": "checkin_signed_ts", "feedback": "feedback_signed_ts"}

    def note_signed_time(self, device_id: str, kind: str, ts: int) -> bool:
        """Whether a request the camera signed at ``ts`` is new -- signed LATER than every one of
        this ``kind`` ("checkin", "feedback") it signed before -- and, when it is, kept as the
        newest. The time, and not the header's text: one signed request has many spellings that
        verify (field order, hex case, a second valid ``s``), and a camera signs once a poll.
        One statement on the registration, so every worker and every restart reads the same
        newest time, and two of one request at once are one new and one replay: kept in each
        process, a capture replayed to another worker, or after a restart, was new there."""
        col = self._SIGNED_TS[kind]
        return self.execute(
            "UPDATE device_registrations SET %s = ? WHERE device_id = ? AND (%s IS NULL OR %s < ?)"
            % (col, col, col), (int(ts), device_id, int(ts))).rowcount == 1

    def note_signed_checkin(self, device_id: str) -> None:
        """A registered camera's check-in carried a good signature: note when."""
        self.execute("UPDATE device_registrations SET last_signed_at = ? WHERE device_id = ?",
                     (_now_iso(), device_id))

    def note_refused_checkin(self, device_id: str, reason: str) -> bool:
        """A registered camera's check-in carried a signature that didn't verify: count it.
        Returns True when it is news -- the first refusal, or the first a day after the last
        one audited -- so the caller audits that a camera is failing, not every poll of one
        that keeps failing.

        Not "a different reason than the last": a refusal needs no key (anyone can name a
        registered camera and send a header that doesn't parse), so two alternating reasons
        made every request news, each one a row in the account's audit trail and a delivery
        to each of its webhooks. The count and the last reason are still kept on every one.

        A ``stale`` signature (signed at a time too far from ours: a clock that drifted, or a
        capture replayed) is counted and is never news. It is served as an unsigned check-in,
        proving no more than none, and taking the day's slot let one replayed capture keep a
        day of forged signatures out of the audit. The slot is taken in the statement that
        reads it: two refusals at once take it between them, not each."""
        now = datetime.now(timezone.utc)
        self.execute("UPDATE device_registrations SET refused_checkins = refused_checkins + 1, "
                     "last_refused_at = ?, last_refusal = ? WHERE device_id = ?",
                     (now.isoformat(), reason, device_id))
        if reason == "stale":
            return False
        before = (now - timedelta(seconds=REFUSAL_AUDIT_EVERY_S)).isoformat()
        return self.execute(
            "UPDATE device_registrations SET refusal_audited_at = ? WHERE device_id = ? "
            "AND (refusal_audited_at IS NULL OR refusal_audited_at <= ?)",
            (now.isoformat(), device_id, before)).rowcount == 1

    def set_registration_product(self, device_id: str, product_id) -> None:
        """Remember (or, with None, forget) the product a registered camera is in the fleet
        under. Nothing to do for a camera with no registration."""
        self.execute("UPDATE device_registrations SET product_id = ?, sent_product_id = CASE "
                     "WHEN sent_product_id = ? THEN NULL ELSE sent_product_id END "
                     "WHERE device_id = ?", (product_id, product_id, device_id))   # it arrived

    def note_sent(self, account_id: str, product_id: int, device_id: str | None = None,
                  cohort: tuple | None = None) -> None:
        """The account sent cameras to ``product_id`` (pinned them to a release of it): one
        camera, or those of a ``(product, cohort)``. Remembered on each one's registration
        until it checks in from there, whether or not the pin is still in place by then."""
        if device_id is not None:
            where, params = "device_id = ?", (device_id,)
        else:
            where, params = ("product_id = ? AND device_id IN (SELECT device_id FROM devices "
                             "WHERE cohort = ? AND account_id = ?)", (*cohort, account_id))
        self.execute("UPDATE device_registrations SET sent_product_id = ? WHERE account_id = ? "
                     "AND (product_id IS NULL OR product_id <> ?) AND " + where,
                     (product_id, account_id, product_id, *params))

    def sent_product(self, device_id: str):
        """The product this camera's account last sent it to and it has not arrived at."""
        row = self.query_one("SELECT sent_product_id FROM device_registrations "
                             "WHERE device_id = ?", (device_id,))
        return None if row is None else _d(row)["sent_product_id"]

    def registration_product(self, device_id: str):
        """The product a registered camera is in the fleet under; None for a camera with no
        registration, or none noted."""
        row = self.query_one("SELECT product_id FROM device_registrations WHERE device_id = ?",
                             (device_id,))
        return None if row is None else _d(row)["product_id"]

    def audit_budget(self, device_id: str) -> bool:
        """Take one of this camera's audit rows for today (``DEVICE_AUDIT_PER_DAY``). False
        when today's are spent, or it has no fleet row to count them on."""
        today = _now_iso()[:10]
        return self.execute(
            "UPDATE devices SET audit_count = CASE WHEN audit_day = ? THEN audit_count + 1 "
            "ELSE 1 END, audit_day = ? WHERE device_id = ? AND "
            "(audit_day IS NULL OR audit_day <> ? OR audit_count < ?)",
            (today, today, device_id, today, DEVICE_AUDIT_PER_DAY)).rowcount == 1

    def note_product_mismatch(self, device_id: str) -> bool:
        """A registered camera changed product without being sent. True when it is news (the
        first, or the first in a day), and noted as audited from now."""
        now = datetime.now(timezone.utc)
        before = (now - timedelta(seconds=REFUSAL_AUDIT_EVERY_S)).isoformat()
        # one statement: two check-ins at once take the day's event between them, not each
        return self.execute(
            "UPDATE device_registrations SET product_mismatch_at = ? WHERE device_id = ? "
            "AND (product_mismatch_at IS NULL OR product_mismatch_at <= ?)",
            (now.isoformat(), device_id, before)).rowcount == 1

    def forget_offer(self, device_id: str) -> None:
        """Drop the release a camera was last offered (its row keeps one until the next)."""
        self.execute("UPDATE devices SET last_offered_release_id = NULL WHERE device_id = ?",
                     (device_id,))

    def delete_registration(self, device_id: str) -> dict | None:
        """Release a camera: drop its registration, the account binding registering made, and its
        fleet row, so another account can register it. Its data stays where it is. Returns the
        registration it dropped, or None."""
        prev = self.get_registration(device_id)
        if prev is not None:
            self.execute("DELETE FROM device_registrations WHERE device_id = ?", (device_id,))
            self.forget_device(device_id)
        return prev

    def note_unclaimed(self, device_id: str, account_id: str, board: str,
                       product_id: int | None) -> None:
        """An unregistered board of a claimable type checked in under ``account_id``: remember
        it (last seen now), keeping the account's :data:`UNCLAIMED_CAP` most recent."""
        now = _now_iso()
        self.execute(
            "INSERT INTO unclaimed_devices (device_id, account_id, board, product_id, first_seen, "
            "last_seen) VALUES (?,?,?,?,?,?) ON CONFLICT (device_id, account_id) DO UPDATE SET "
            "board = excluded.board, product_id = excluded.product_id, "
            "last_seen = excluded.last_seen",
            (device_id, account_id, board, product_id, now, now))
        self.execute(
            "DELETE FROM unclaimed_devices WHERE account_id = ? AND device_id NOT IN ("
            "SELECT device_id FROM unclaimed_devices WHERE account_id = ? "
            "ORDER BY last_seen DESC, device_id LIMIT ?)", (account_id, account_id, UNCLAIMED_CAP))

    def drop_unclaimed(self, device_id: str) -> None:
        """A board was claimed (registered): it is no longer unclaimed anywhere."""
        self.execute("DELETE FROM unclaimed_devices WHERE device_id = ?", (device_id,))

    def unclaimed(self, account_id: str | None, limit: int, offset: int) -> tuple[list, int]:
        """``(page, total)`` of unclaimed boards, most recently seen first: one account's, or
        every account's for ``None``."""
        where, params = ("WHERE account_id = ?", (account_id,)) if account_id is not None \
            else ("", ())
        total = self.query_one("SELECT COUNT(*) AS n FROM unclaimed_devices " + where,
                               params)["n"]
        rows = self.query_all("SELECT * FROM unclaimed_devices " + where +
                              " ORDER BY last_seen DESC, device_id LIMIT ? OFFSET ?",
                              params + (limit, offset))
        return [_d(r) for r in rows], total

    def registrations_for(self, device_ids) -> dict:
        """``{device_id: registration}`` for a page of devices, in one query."""
        ids = list(device_ids)
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        out = {}
        for r in self.query_all("SELECT * FROM device_registrations WHERE device_id IN (%s)"
                                % marks, tuple(ids)):
            d = _d(r)
            d["record"] = d["record"].encode("utf-8")
            out[d["device_id"]] = d
        return out

    def get_device_pin(self, device_id: str, account_id: str | None = None) -> str | None:
        """The release this device is pinned to, whether or not it has ever checked in.
        With ``account_id``, only a pin that account set: the table is keyed by device id
        alone, and a pin another account wrote on an id it does not hold must not hold the
        camera back or show in its owner's fleet."""
        row = self.query_one("SELECT release_id, account_id FROM device_pins WHERE device_id = ?",
                             (device_id,))
        if row is None or (account_id is not None and (row["account_id"] or "") != account_id):
            return None
        return row["release_id"]

    def device_pin_account(self, device_id: str) -> str | None:
        """The account whose pin is on ``device_id``, or None when it has no pin."""
        row = self.query_one("SELECT account_id FROM device_pins WHERE device_id = ?",
                             (device_id,))
        return (row["account_id"] or "") if row else None

    def device_pins_for(self, devices) -> dict:
        """``{device_id: release_id}`` for a page of device rows -- one query per listing
        rather than one per row, bounded by the page the caller already read. Only a pin
        the device's own account set (see :meth:`get_device_pin`)."""
        accounts = {r["device_id"]: r.get("account_id") or "" for r in devices}
        if not accounts:
            return {}
        marks = ",".join("?" * len(accounts))
        return {r["device_id"]: r["release_id"] for r in self.query_all(
            "SELECT device_id, release_id, account_id FROM device_pins WHERE device_id IN (%s)"
            % marks, tuple(accounts))
            if (r["account_id"] or "") == accounts[r["device_id"]]}

    def set_cohort_pin(self, product_id: int, cohort: str, release_id: str | None,
                       account_id: str = "") -> None:
        if release_id is None:
            self.execute("DELETE FROM cohort_pins WHERE account_id = ? AND product_id = ? "
                         "AND cohort = ?", (account_id, product_id, cohort))
        else:
            self.execute(
                "INSERT INTO cohort_pins (account_id, product_id, cohort, release_id) VALUES (?,?,?,?) "
                "ON CONFLICT (account_id, product_id, cohort) DO UPDATE SET release_id = excluded.release_id",
                (account_id, product_id, cohort, release_id))

    def get_cohort_pin(self, product_id: int, cohort: str, account_id: str = "") -> str | None:
        row = self.query_one("SELECT release_id FROM cohort_pins WHERE account_id = ? "
                             "AND product_id = ? AND cohort = ?", (account_id, product_id, cohort))
        return row["release_id"] if row else None

    # --- deployments (explicit terminal outcome reports) ------------------------------------

    def record_deployment(self, *, device_id, release_id, product_id, status, reason=None,
                          account_id="") -> None:
        """Upsert the authoritative outcome for (device_id, release_id) -- one row per pair."""
        self.execute(
            "INSERT INTO deployments (device_id, release_id, product_id, status, reason, "
            "account_id, reported_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT (device_id, release_id) "
            "DO UPDATE SET status = excluded.status, reason = excluded.reason, "
            "account_id = excluded.account_id, reported_at = excluded.reported_at",
            (device_id, release_id, product_id, status, reason, account_id, _now_iso()))

    def installs_by_day(self, days: int = 14, product_id=None, account_id=None,
                        products=None) -> dict:
        """Installs and failures per UTC day, oldest first, over the last ``days``.

        Every day in the window is present, zero-filled: the caller draws the series
        without inventing the gaps, and a quiet Sunday is a zero column rather than a
        missing one that silently shortens the chart.

        It counts DEPLOYMENT ROWS -- one per (device, release) pair -- on the day they
        were last reported. A device reporting the same release twice moves its own row
        instead of adding one, so this is outcomes as they landed, which is what a fleet
        chart wants and all the table can honestly answer."""
        where, params = _scope(account_id, product_id, products)
        start = datetime.now(timezone.utc).date() - timedelta(days=days - 1)
        where = _and(where, "reported_at >= ?")     # ISO text: a date prefix compares
        params = (*params, start.isoformat())
        by: dict[str, dict] = {}
        for r in self.query_all("SELECT substr(reported_at, 1, 10) AS day, status, "
                                "COUNT(*) AS n FROM deployments " + where
                                + " GROUP BY substr(reported_at, 1, 10), status", params):
            by.setdefault(r["day"], {})[r["status"]] = r["n"]
        out, installed, failed = [], 0, 0
        for i in range(days):
            day = (start + timedelta(days=i)).isoformat()
            got = by.get(day) or {}
            ins, fail = int(got.get("installed") or 0), int(got.get("failed") or 0)
            out.append({"day": day, "installed": ins, "failed": fail})
            installed += ins
            failed += fail
        return {"days": out, "installed": installed, "failed": failed}

    def deployment_counts(self, release_id: str) -> dict:
        """Reported {installed, failed} counts for a release (from explicit /feedback)."""
        rows = self.query_all(
            "SELECT status, COUNT(*) AS n FROM deployments WHERE release_id = ? GROUP BY status",
            (release_id,))
        by = {r["status"]: r["n"] for r in rows}
        return {"installed": by.get("installed", 0), "failed": by.get("failed", 0)}

    # --- accounts (tenants) -----------------------------------------------------------------

    def add_account(self, account_id: str, name: str, *, created_by: str = "",
                    client_ref: str = "") -> None:
        self.execute("INSERT INTO accounts (account_id, name, created_at, created_by, client_ref) "
                     "VALUES (?,?,?,?,?)",
                     (account_id, name, _now_iso(), created_by, client_ref))

    # --- shared rate-limit counters (see ratelimit.SharedRateLimiter) -------------------------

    def rate_hit(self, key: str, window_start: int) -> int:
        """Count one hit for ``key`` in the minute starting at ``window_start``; return the total.
        One statement, so concurrent server instances can never under-count each other."""
        row = self.query_one(
            "INSERT INTO rate_hits (key, window_start, hits) VALUES (?, ?, 1) "
            "ON CONFLICT (key, window_start) DO UPDATE SET hits = rate_hits.hits + 1 "
            "RETURNING hits", (key, int(window_start)))
        return int(row["hits"])

    def rate_sweep(self, before: int) -> int:
        """Drop counters for windows that started before ``before``. Returns how many."""
        return max(0, self.execute("DELETE FROM rate_hits WHERE window_start < ?",
                                   (int(before),)).rowcount)

    def next_publish_seq(self, account_id: str) -> int | None:
        """Allocate the account's next publish counter -- increment and return. None when
        there is no such account (a self-host's implicit ``''`` has no row to count in).

        Gaps are fine and expected: a build that fails after taking a number simply burns
        it. What must never happen is two builds taking the SAME number, which is why the
        increment is a single statement rather than a read followed by a write."""
        # RETURNING, not an UPDATE then a SELECT: two builds interleaving between those
        # statements would both read the second number -- the duplicate this must never make.
        row = self.query_one(
            "UPDATE accounts SET publish_seq = publish_seq + 1 WHERE account_id = ? "
            "RETURNING publish_seq", (account_id,))
        return None if row is None else int(row["publish_seq"])

    def newest_publish_seq(self, product_id: int, account_id: str = "") -> int:
        """The highest publish counter already published for this product (0 if none)."""
        where, params = _scope(account_id, product_id)
        row = self.query_one("SELECT MAX(publish_seq) AS n FROM releases " + where, params)
        return int((row["n"] if row else None) or 0)

    def account_by_client_ref(self, created_by: str, client_ref: str) -> dict | None:
        """The account this operator already created under its own reference, or None.

        What makes creation safe to retry: the caller asks again with the same
        ``client_ref`` and gets the same account back rather than a duplicate."""
        return _d(self.query_one(
            "SELECT * FROM accounts WHERE created_by = ? AND client_ref = ? AND client_ref != ''",
            (created_by, client_ref)))

    def get_account(self, account_id: str) -> dict | None:
        return _d(self.query_one("SELECT * FROM accounts WHERE account_id = ?", (account_id,)))

    def delete_account(self, account_id: str, *, actor: str = "cli", via: dict | None = None) -> dict:
        """Remove a DEACTIVATED account and every row it owned -- tokens, products,
        releases, rollouts, cohorts and pins, deployments, devices and their bindings,
        advisories, webhooks and their deliveries -- in one transaction. The audit log
        is the exception: it is one hash chain for the whole server, so its rows are
        never deleted; the account's history stays readable and the deletion itself is
        appended. Returns the per-table counts and the artifact keys the caller removes
        from storage afterwards (rows first, so a storage hiccup can only ever leave an
        orphaned object, never a release row pointing at nothing)."""
        acct = self.get_account(account_id)
        if acct is None:
            raise ServerError("no such account", exit_code=1)
        if acct.get("active"):
            raise ServerError("%s is active; deactivate it first" % account_id, exit_code=1)
        keys: list[str] = []
        for r in self.query_all("SELECT release_id, manifest_key, image_key, sbom_key, "
                                "representations FROM releases WHERE account_id = ?",
                                (account_id,)):
            r = _d(r)
            keys += [k for k in (r["manifest_key"], r["image_key"], r.get("sbom_key")) if k]
            try:
                reps = json.loads(r.get("representations") or "[]")
            except ValueError:
                reps = []
            keys += ["artifacts/%s/%s" % (r["release_id"], rep["url"])
                     for rep in reps if isinstance(rep, dict) and rep.get("url")]
        stmts = (
            ("webhook_deliveries", "DELETE FROM webhook_deliveries WHERE webhook_id IN "
                                   "(SELECT webhook_id FROM webhooks WHERE account_id = ?)"),
            ("webhooks", "DELETE FROM webhooks WHERE account_id = ?"),
            ("account_roots", "DELETE FROM account_roots WHERE account_id = ?"),
            ("unclaimed_devices", "DELETE FROM unclaimed_devices WHERE account_id = ?"),
            ("advisories", "DELETE FROM advisories WHERE account_id = ?"),
            ("device_pins", "DELETE FROM device_pins WHERE account_id = ?"),
            ("device_registrations", "DELETE FROM device_registrations WHERE account_id = ?"),
            ("desk_keys", "DELETE FROM desk_keys WHERE account_id = ?"),
            ("revoked_issuers", "DELETE FROM revoked_issuers WHERE account_id = ?"),
            ("cohort_pins", "DELETE FROM cohort_pins WHERE account_id = ?"),
            ("cohorts", "DELETE FROM cohorts WHERE account_id = ?"),
            ("deployments", "DELETE FROM deployments WHERE account_id = ?"),
            ("rollout_devices", "DELETE FROM rollout_devices WHERE rollout_id IN "
                                "(SELECT rollout_id FROM rollouts WHERE account_id = ?)"),
            ("rollouts", "DELETE FROM rollouts WHERE account_id = ?"),
            ("releases", "DELETE FROM releases WHERE account_id = ?"),
            ("device_accounts", "DELETE FROM device_accounts WHERE account_id = ?"),
            ("devices", "DELETE FROM devices WHERE account_id = ?"),
            ("products", "DELETE FROM products WHERE account_id = ?"),
            ("admin_tokens", "DELETE FROM admin_tokens WHERE account_id = ?"),
            ("accounts", "DELETE FROM accounts WHERE account_id = ?"),
        )
        rows: dict[str, int] = {}
        with self._session() as conn:
            cur = conn.cursor()
            for table, sql in stmts:
                self._run(cur, sql, (account_id,))
                rows[table] = max(0, cur.rowcount)
            conn.commit()
        keys = list(dict.fromkeys(keys))
        self.append_audit(actor=actor, action="account.delete", entity_type="account",
                          entity_id=account_id,
                          data={"name": acct.get("name", ""), "rows": rows,
                                "artifacts": len(keys), **(via or {})},
                          account_id=account_id)
        return {"rows": rows, "keys": keys}

    @staticmethod
    def _accounts_where(created_by, q, active=None) -> tuple[str, list]:
        conds, params = [], []
        if created_by is not None:
            conds.append("created_by = ?")
            params.append(created_by)
        if q:
            conds.append("(LOWER(name) LIKE ? ESCAPE '!' OR account_id LIKE ? ESCAPE '!' "
                         "OR client_ref LIKE ? ESCAPE '!')")
            params += ["%" + _like(q.lower()) + "%", "%" + _like(q) + "%", "%" + _like(q) + "%"]
        if active is not None:
            conds.append("active = ?")
            params.append(1 if active else 0)
        return (" WHERE " + " AND ".join(conds)) if conds else "", params

    def list_accounts(self, created_by: str | None = None, q: str | None = None,
                      limit: int | None = None, offset: int = 0,
                      active: bool | None = None) -> list[dict]:
        """Every account, or only the ones ``created_by`` this operator credential.

        None is the server operator's view. A string is a tenant-of-a-tenant view: a
        platform reselling this service sees the customers it provisioned and not that
        anyone else exists. ``q`` matches the name, the id or the client reference;
        ``limit``/``offset`` page (no limit = all of them, the CLI's whole listing)."""
        where, params = self._accounts_where(created_by, q, active)
        sql = "SELECT * FROM accounts" + where + " ORDER BY created_at, account_id"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params += [limit, offset]
        return [_d(r) for r in self.query_all(sql, tuple(params))]

    def count_accounts(self, created_by: str | None = None, q: str | None = None,
                       active: bool | None = None) -> int:
        where, params = self._accounts_where(created_by, q, active)
        return self.query_one("SELECT COUNT(*) AS n FROM accounts" + where, tuple(params))["n"]

    def account_counts(self, account_ids) -> dict:
        """``{account_id: {devices, releases, active_rollouts, last_seen}}`` -- the numbers
        an operator's directory shows beside each account, in four grouped reads rather
        than four per row."""
        ids = [a for a in account_ids]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        out = {a: {"devices": 0, "releases": 0, "active_rollouts": 0, "last_seen": None}
               for a in ids}
        for r in self.query_all("SELECT account_id, COUNT(*) AS n, MAX(last_seen) AS seen "
                                "FROM devices WHERE account_id IN (%s) GROUP BY account_id"
                                % marks, tuple(ids)):
            out[r["account_id"]].update(devices=r["n"], last_seen=r["seen"])
        for r in self.query_all("SELECT account_id, COUNT(*) AS n FROM releases "
                                "WHERE deleted_at IS NULL AND account_id IN (%s) "
                                "GROUP BY account_id" % marks,
                                tuple(ids)):
            out[r["account_id"]]["releases"] = r["n"]
        for r in self.query_all("SELECT account_id, COUNT(*) AS n FROM rollouts WHERE "
                                "state = 'active' AND account_id IN (%s) GROUP BY account_id"
                                % marks, tuple(ids)):
            out[r["account_id"]]["active_rollouts"] = r["n"]
        return out

    def account_name_exists(self, name: str, except_id: str | None = None,
                            created_by: str | None = None) -> bool:
        """Whether another account already uses ``name`` (case-insensitive). ``except_id``
        excludes one account (so a rename to the same name is fine).

        ``created_by`` narrows the question to one operator's own accounts, which is the
        only scope in which it is a real answer: two platforms reselling this server have
        no reason to share a namespace, and a 409 that crosses between them both blocks a
        legitimate name and reveals that the other platform has a customer by that name."""
        sql = "SELECT 1 FROM accounts WHERE LOWER(name) = LOWER(?) AND account_id <> ?"
        params: list = [name, except_id or ""]
        if created_by is not None:
            sql += " AND created_by = ?"
            params.append(created_by)
        return self.query_one(sql, tuple(params)) is not None

    def rename_account(self, account_id: str, name: str) -> None:
        self.execute("UPDATE accounts SET name = ? WHERE account_id = ?", (name, account_id))

    def set_device_limit(self, account_id: str, limit: int | None) -> None:
        self.execute("UPDATE accounts SET device_limit = ? WHERE account_id = ?",
                     (limit, account_id))

    def device_count(self, account_id: str) -> int:
        return self.query_one("SELECT COUNT(*) AS n FROM devices WHERE account_id = ?",
                              (account_id,))["n"]

    def limit_refusal_seen(self, account_id: str, device_id: str) -> bool:
        """Whether this device's limit refusal is already in the audit (one row per id)."""
        return self.query_one(
            "SELECT 1 AS x FROM audit WHERE account_id = ? AND action = 'device.refused' "
            "AND entity_id = ? LIMIT 1", (account_id, device_id)) is not None

    def claimed_count(self, account_id: str) -> int:
        """The devices an account holds against its limit: its fleet, and the cameras registered
        to it that haven't checked in yet -- a claim takes a seat before the first check-in."""
        return self.query_one(self._CLAIMED, (account_id, account_id))["n"]

    def over_device_limit(self, account_id: str) -> bool:
        """Whether registering ONE MORE device would exceed the account's limit."""
        acct = self.get_account(account_id) if account_id else None
        limit = (acct or {}).get("device_limit")
        return limit is not None and self.claimed_count(account_id) >= limit

    def set_account_active(self, account_id: str, active: bool) -> None:
        self.execute("UPDATE accounts SET active = ? WHERE account_id = ?",
                     (1 if active else 0, account_id))

    # --- admin tokens (stored hashed) -------------------------------------------------------

    def add_token(self, token_hash: str, name: str, scopes: list[str], account_id: str = "",
                  products=()) -> None:
        """Store a token. ``products`` limits it to those product ids; empty is the whole
        account, which is what an unscoped token gets."""
        self.execute("INSERT INTO admin_tokens (token_hash, name, scopes, created_at, account_id, "
                     "products) VALUES (?,?,?,?,?,?)",
                     (token_hash, name, ",".join(scopes), _now_iso(), account_id,
                      ",".join(str(int(p)) for p in products)))

    def get_token(self, token_hash: str) -> dict | None:
        """The token, with ``account_active``: 0 when its account is deactivated, 1 when it is
        active or has no account row (the self-host's implicit account)."""
        r = _d(self.query_one(
            "SELECT t.*, COALESCE(a.active, 1) AS account_active FROM admin_tokens t "
            "LEFT JOIN accounts a ON a.account_id = t.account_id WHERE t.token_hash = ?",
            (token_hash,)))
        if r is not None:
            r["scopes"] = r["scopes"].split(",") if r["scopes"] else []
            raw = r.get("products") or ""
            r["products"] = [int(p) for p in raw.split(",") if p]
        return r

    def token_name_in_use(self, account_id: str, name: str) -> bool:
        """Whether an account already has a LIVE token called ``name`` (revoked ones free the
        name). Names are what the audit log records as the actor, so two live tokens with
        one name would be indistinguishable there."""
        return self.query_one("SELECT 1 FROM admin_tokens WHERE account_id = ? AND name = ? "
                              "AND revoked = 0", (account_id, name)) is not None

    def revoke_token(self, token_hash: str) -> bool:
        """Revoke a token by its whole hash. False when there is no such live token: of two
        callers at once, one revokes it."""
        return self.execute("UPDATE admin_tokens SET revoked = 1 WHERE token_hash = ? "
                            "AND revoked = 0", (token_hash,)).rowcount == 1

    def restore_token(self, token_hash: str) -> None:
        """Undo a revoke made on the way to a replacement that was never handed over, unless
        the token's account is deactivated: a rotate that met a deactivate on its way put the
        leaked token it was replacing back, and a reactivation then let it in. Deactivate
        clears the flag before it revokes, so a restore that lands after its revoke sees it."""
        self.execute("UPDATE admin_tokens SET revoked = 0 WHERE token_hash = ? AND NOT EXISTS "
                     "(SELECT 1 FROM accounts a WHERE a.account_id = admin_tokens.account_id "
                     "AND a.active = 0)", (token_hash,))

    def token_hashes(self, prefix: str) -> list[str]:
        """The hashes of the tokens whose hash starts with ``prefix``, eight characters of
        it or more (what `token list` prints is the first sixteen)."""
        return [t["token_hash"] for t in self.list_tokens()
                if len(prefix) >= 8 and t["token_hash"].startswith(prefix)]

    def list_tokens(self, account_id=None) -> list[dict]:
        where, params = ("WHERE account_id = ?", (account_id,)) if account_id is not None else ("", ())
        rows = [_d(r) for r in self.query_all(
            "SELECT token_hash, name, scopes, products, account_id, created_at, revoked "
            "FROM admin_tokens " + where + " ORDER BY created_at", params)]
        for r in rows:
            r["scopes"] = r["scopes"].split(",") if r["scopes"] else []
            # the allow-list belongs in a listing: `scopes` alone cannot tell you whether
            # a credential is the whole account or one customer's product
            r["products"] = [int(p) for p in (r.get("products") or "").split(",") if p]
        return rows

    def revoke_account_tokens(self, account_id: str) -> int:
        """Revoke every live token for an account (the token half of deactivation). Returns count."""
        return self.execute("UPDATE admin_tokens SET revoked = 1 WHERE account_id = ? AND revoked = 0",
                            (account_id,)).rowcount

    def count_tokens(self) -> int:
        return self.query_one("SELECT COUNT(*) AS n FROM admin_tokens")["n"]

    # --- the hash-chained audit log ---------------------------------------------------------

    def append_audit(self, *, actor, action, entity_type=None, entity_id=None, data=None,
                     account_id="", product_id=None, fan_out=True) -> int:
        """Append one entry. ``product_id`` is the product the act happened to, where the
        caller knows one -- it is what lets a product-limited credential read its own
        history, and it is stored beside the chain rather than inside it (see the v25
        migration). ``fan_out=False`` keeps the entry from the account's webhooks: a test ping
        is the account's, and goes to the one endpoint it names.

        The read of the last entry and the insert of the next are ONE critical section under
        the store lock. The sequence is ``MAX(seq)+1`` and the entry hash chains onto the
        previous ``entry_hash``, so two appenders that each read the same last row would insert
        the same seq (which is UNIQUE -> IntegrityError -> a 500) and fork the chain. The server
        appends concurrently in practice -- a publish on the event-loop thread while a periodic
        `advisory.scan` runs in a worker thread (`asyncio.to_thread`) -- and that race surfaced as
        `UNIQUE constraint failed: audit.seq`. `query_one`/`execute` each take and release the lock
        on their own, leaving a gap between the read and the insert; holding the lock across both
        closes it. `_fan_out` re-acquires the lock, so it stays OUTSIDE this block."""
        ts = _now_iso()
        payload = json.dumps(data or {}, separators=(",", ":"), sort_keys=True)
        pid = None if product_id is None else int(product_id)
        with self._session() as conn:
            cur = conn.cursor()
            self._serialize_audit(cur)
            self._run(cur, "SELECT seq, entry_hash FROM audit ORDER BY seq DESC LIMIT 1", ())
            last = cur.fetchone()
            seq = (last["seq"] + 1) if last else 1
            prev = last["entry_hash"] if last else ""
            entry = _audit_hash(prev, ts, actor, action, entity_type, entity_id, payload,
                                account_id, pid)
            self._run(cur,
                      "INSERT INTO audit (seq, ts, actor, action, entity_type, entity_id, data, "
                      "prev_hash, entry_hash, account_id, product_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (seq, ts, actor, action, entity_type, entity_id, payload, prev, entry,
                       account_id, pid))
            conn.commit()
        if account_id and fan_out:
            self._fan_out(seq, action, account_id, ts)
        return seq

    def _serialize_audit(self, cur) -> None:
        """Make the read-last-entry + insert-next pair of `append_audit` a critical section.
        Without a pool the session already holds the store lock; a pooled store overrides this
        (the lock no longer spans connections)."""

    # --- webhooks: the audit log's push side ------------------------------------------------

    @staticmethod
    def event_matches(patterns, action: str) -> bool:
        """``["*"]`` takes everything; ``"rollout.*"`` a family; ``"rollout.stop"`` one."""
        for pat in patterns:
            if pat == "*" or pat == action:
                return True
            if pat.endswith(".*") and action.startswith(pat[:-1]):
                return True
        return False

    def _fan_out(self, seq: int, action: str, account_id: str, ts: str) -> None:
        """One pending delivery per active endpoint of the account that subscribes to
        this action. Cheap (an insert each) so the audit write stays fast; the worker does
        the network."""
        for hook in self.list_webhooks(account_id, active_only=True):
            if self.event_matches(hook["events"], action):
                self.execute(
                    "INSERT INTO webhook_deliveries (delivery_id, webhook_id, audit_seq, event, "
                    "status, attempt, next_at, created_at) VALUES (?,?,?,?,'pending',0,?,?)",
                    ("dl_" + secrets.token_hex(8), hook["webhook_id"], seq, action, time.time(), ts))

    def _hook_row(self, row) -> dict | None:
        row = _d(row)
        if row is not None:
            row["events"] = json.loads(row["events"])
            row["active"] = int(row["active"])
        return row

    def add_webhook(self, *, account_id: str, url: str, events: list, secret: str,
                    description: str = "", created_by: str = "") -> dict:
        wid = "wh_" + secrets.token_hex(8)
        self.execute(
            "INSERT INTO webhooks (webhook_id, account_id, url, secret, events, active, description, "
            "created_at, created_by) VALUES (?,?,?,?,?,1,?,?,?)",
            (wid, account_id, url, secret, json.dumps(list(events)), description, _now_iso(), created_by))
        return self.get_webhook(wid, account_id)

    def get_webhook(self, webhook_id: str, account_id: str | None = None) -> dict | None:
        if account_id is None:
            return self._hook_row(self.query_one("SELECT * FROM webhooks WHERE webhook_id = ?", (webhook_id,)))
        return self._hook_row(self.query_one(
            "SELECT * FROM webhooks WHERE webhook_id = ? AND account_id = ?", (webhook_id, account_id)))

    def list_webhooks(self, account_id: str, active_only: bool = False) -> list:
        sql = "SELECT * FROM webhooks WHERE account_id = ?"
        if active_only:
            sql += " AND active = 1"
        return [self._hook_row(r) for r in self.query_all(sql + " ORDER BY created_at, webhook_id",
                                                          (account_id,))]

    def count_webhooks(self, account_id: str) -> int:
        return self.query_one("SELECT COUNT(*) AS n FROM webhooks WHERE account_id = ?",
                              (account_id,))["n"]

    def update_webhook(self, webhook_id: str, **fields) -> None:
        """url / events / active / description / secret; enabling clears the failure count
        and the disabled reason, so a repaired endpoint starts clean."""
        self._updatable(fields, self._WEBHOOK_UPDATABLE)
        sets, params = [], []
        for k, v in fields.items():
            if k == "events":
                v = json.dumps(list(v))
            sets.append(f"{k} = ?")
            params.append(v)
        if fields.get("active") == 1:
            sets += ["failures = 0", "disabled_reason = ''"]
        self.execute(f"UPDATE webhooks SET {', '.join(sets)} WHERE webhook_id = ?",
                     (*params, webhook_id))

    def delete_webhook(self, webhook_id: str) -> None:
        self.execute("DELETE FROM webhook_deliveries WHERE webhook_id = ?", (webhook_id,))
        self.execute("DELETE FROM webhooks WHERE webhook_id = ?", (webhook_id,))

    def enqueue_delivery(self, webhook_id: str, audit_seq: int, event: str) -> str:
        """A delivery by hand -- the endpoint's test ping, or an operator's retry of an
        entry the worker gave up on."""
        did = "dl_" + secrets.token_hex(8)
        self.execute(
            "INSERT INTO webhook_deliveries (delivery_id, webhook_id, audit_seq, event, status, "
            "attempt, next_at, created_at) VALUES (?,?,?,?,'pending',0,?,?)",
            (did, webhook_id, audit_seq, event, time.time(), _now_iso()))
        return did

    def claim_due_deliveries(self, now: float, limit: int = 50, lease_s: float = 60.0) -> list:
        """Pending deliveries whose time has come, leased to this worker for ``lease_s``
        so a second process (or a slow attempt) never sends the same one twice."""
        rows = self.query_all(
            "SELECT * FROM webhook_deliveries WHERE status = 'pending' AND next_at <= ? "
            "AND claimed_until <= ? ORDER BY next_at, audit_seq LIMIT ?", (now, now, limit))
        out = []
        for r in rows:
            r = _d(r)
            won = self.execute(
                "UPDATE webhook_deliveries SET claimed_until = ? WHERE delivery_id = ? "
                "AND claimed_until <= ?", (now + lease_s, r["delivery_id"], now)).rowcount
            if won == 1:                 # another worker claimed it between our read and here
                out.append(r)
        return out

    def prune_deliveries(self, before: str) -> int:
        """Drop the finished deliveries (sent, or given up on) recorded before ``before``.
        One row is written per audit event per endpoint, and nothing else removed them while
        the endpoint lived."""
        return self.execute("DELETE FROM webhook_deliveries WHERE status <> 'pending' "
                            "AND created_at < ?", (before,)).rowcount

    def finish_delivery(self, delivery_id: str, *, status: str, attempt: int, code, error: str,
                        next_at: float) -> None:
        self.execute(
            "UPDATE webhook_deliveries SET status = ?, attempt = ?, last_code = ?, last_error = ?, "
            "next_at = ?, claimed_until = 0, delivered_at = ? WHERE delivery_id = ?",
            (status, attempt, code, error[:200], next_at,
             _now_iso() if status == "delivered" else None, delivery_id))

    def note_webhook_result(self, webhook_id: str, *, ok: bool, code) -> int:
        """Bump or reset the consecutive-failure count; returns the count after."""
        if ok:
            self.execute("UPDATE webhooks SET failures = 0, last_delivery_at = ?, last_status = ? "
                         "WHERE webhook_id = ?", (_now_iso(), code, webhook_id))
            return 0
        self.execute("UPDATE webhooks SET failures = failures + 1, last_delivery_at = ?, "
                     "last_status = ? WHERE webhook_id = ?", (_now_iso(), code, webhook_id))
        return self.query_one("SELECT failures FROM webhooks WHERE webhook_id = ?",
                              (webhook_id,))["failures"]

    def disable_webhook(self, webhook_id: str, reason: str) -> None:
        self.execute("UPDATE webhooks SET active = 0, disabled_reason = ? WHERE webhook_id = ?",
                     (reason, webhook_id))
        self.execute("UPDATE webhook_deliveries SET status = 'dead' WHERE webhook_id = ? "
                     "AND status = 'pending'", (webhook_id,))

    def list_deliveries(self, webhook_id: str, limit: int = 50, offset: int = 0,
                        status: str | None = None) -> tuple[list, int]:
        where, params = "WHERE webhook_id = ?", [webhook_id]
        if status:
            where += " AND status = ?"
            params.append(status)
        rows = self.query_all(
            f"SELECT delivery_id, webhook_id, audit_seq, event, status, attempt, next_at, "
            f"last_code, last_error, created_at, delivered_at FROM webhook_deliveries {where} "
            f"ORDER BY created_at DESC, delivery_id DESC LIMIT ? OFFSET ?", (*params, limit, offset))
        total = self.query_one(f"SELECT COUNT(*) AS n FROM webhook_deliveries {where}",
                               tuple(params))["n"]
        return [_d(r) for r in rows], total

    def get_delivery(self, delivery_id: str, webhook_id: str) -> dict | None:
        return _d(self.query_one("SELECT * FROM webhook_deliveries WHERE delivery_id = ? "
                                 "AND webhook_id = ?", (delivery_id, webhook_id)))

    def retry_delivery(self, delivery_id: str) -> None:
        self.execute("UPDATE webhook_deliveries SET status = 'pending', next_at = ?, claimed_until = 0 "
                     "WHERE delivery_id = ?", (time.time(), delivery_id))

    def get_audit_entry(self, seq: int) -> dict | None:
        row = _d(self.query_one("SELECT * FROM audit WHERE seq = ?", (seq,)))
        if row is not None:
            row["data"] = json.loads(row["data"] or "{}")
        return row

    AUDIT_SORTS = {"when": "seq", "action": "action", "actor": "actor", "entity": "entity_id"}

    @staticmethod
    def _audit_where(since_seq, account_id, entity_id, action_not=None,
                     action=None, products=None) -> tuple[str, list]:
        sql = "WHERE seq > ?"
        params = [since_seq]
        if products is not None:
            # A product-limited credential sees its products' history and nothing else --
            # including nothing of the rows that belong to no product (account and token
            # administration), which are the account's business, not its customer's. An
            # empty allow-list is a token scoped to nothing, and `IN ()` is a syntax error.
            if not products:
                sql += " AND 1 = 0"
            else:
                sql += " AND product_id IN (%s)" % ",".join("?" * len(products))
                params.extend(int(pid) for pid in products)
        if account_id is not None:
            sql += " AND account_id = ?"
            params.append(account_id)
        if entity_id is not None:
            sql += " AND entity_id = ?"
            params.append(entity_id)
        if action is not None:                       # e.g. count only device.refused
            sql += " AND action = ?"
            params.append(action)
        if action_not is not None:                   # e.g. hide the daily advisory.scan rows
            sql += " AND action != ?"
            params.append(action_not)
        return sql, params

    def recent_activity(self, limit: int = 6, account_id=None, action_not=None) -> list[dict]:
        """What has been happening, GROUPED: the newest event of each (action, actor),
        carrying how many times that pair appears in the log, newest group first.

        A plain tail of the audit log is not this. Onboarding four hundred devices
        writes four hundred consecutive rows, so the last N of anything is that one act,
        four hundred times, and everything before it is invisible -- the deeper a caller
        pages, the more of the same it gets. Grouping is the only way to answer "what has
        been going on" in a fixed number of rows, and SQL is where it belongs: the group
        is computed over the whole log, not over whatever window a caller happened to
        read."""
        where, params = self._audit_where(0, account_id, None, action_not, None)
        groups = self.query_all(
            "SELECT action, actor, COUNT(*) AS n, MAX(seq) AS newest FROM audit " + where
            + " GROUP BY action, actor ORDER BY MAX(seq) DESC LIMIT ?", (*params, limit))
        if not groups:
            return []
        seqs = [g["newest"] for g in groups]
        marks = ",".join("?" * len(seqs))
        rows = {r["seq"]: _d(r) for r in self.query_all(
            "SELECT * FROM audit WHERE seq IN (%s)" % marks, tuple(seqs))}
        out = []
        for g in groups:                             # the newest row of each group, + count
            row = rows[g["newest"]]
            row["data"] = json.loads(row["data"])
            row["count"] = g["n"]
            out.append(row)
        return out

    def count_audit(self, since_seq: int = 0, account_id=None, entity_id=None,
                    action_not=None, action=None, products=None) -> int:
        where, params = self._audit_where(since_seq, account_id, entity_id, action_not, action,
                                          products)
        return self.query_one("SELECT COUNT(*) AS n FROM audit " + where, tuple(params))["n"]

    def read_audit(self, limit: int = 100, since_seq: int = 0, account_id=None,
                   entity_id: str | None = None, newest: bool = False, sort=None,
                   direction=None, offset: int = 0, action_not=None,
                   action=None, products=None) -> list[dict]:
        """``newest`` flips the window to the most RECENT events (a history view);
        the default keeps append order (a log tail via ``since``). ``sort``/``direction``
        (when/action/actor/entity) generalise both; ``offset`` pages."""
        where, params = self._audit_where(since_seq, account_id, entity_id, action_not, action,
                                          products)
        sql = "SELECT * FROM audit " + where
        if sort in self.AUDIT_SORTS:
            sql += _order(sort, direction, self.AUDIT_SORTS, "seq", "seq DESC")
        else:
            sql += " ORDER BY seq DESC" if newest else " ORDER BY seq"
        rows = [_d(r) for r in self.query_all(sql + " LIMIT ? OFFSET ?", (*params, limit, offset))]
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows

    def audit_chain_ok(self) -> bool:
        """Whether the audit hash-chain is intact (tamper check)."""
        prev = ""
        for r in self.query_all("SELECT * FROM audit ORDER BY seq"):
            expect = _audit_hash(prev, r["ts"], r["actor"], r["action"], r["entity_type"],
                                 r["entity_id"], r["data"], r["account_id"], r["product_id"])
            if r["prev_hash"] != prev or r["entry_hash"] != expect:
                return False
            prev = r["entry_hash"]
        return True

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
        else:
            self._conn.close()


class SqliteMetadataStore(SqlMetadataStore):
    paramstyle = "?"

    def __init__(self, path: str):
        import sqlite3
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        super().__init__(conn)


class PostgresMetadataStore(SqlMetadataStore):
    paramstyle = "%s"
    _FOR_UPDATE = " FOR UPDATE"

    _POSTGRES_ONLY = "-- postgres: "

    def _dialect(self, stmt: str) -> str:
        """Run the Postgres half of a dialect-split migration step (see the base); a
        sqlite-only step is skipped (an empty statement is an error on Postgres)."""
        if stmt.startswith(self._SQLITE_ONLY):
            return "SELECT 1"
        return (stmt[len(self._POSTGRES_ONLY):]
                if stmt.startswith(self._POSTGRES_ONLY) else stmt)

    def __init__(self, dsn: str, connect=None, pool=None, pool_size: int = 10,
                 lock_connect=None):
        # A POOL in production: every request borrows its own connection instead of queueing on
        # one behind a lock (the ceiling this store used to put on the whole server). An injected
        # ``connect`` (tests) or ``pool`` keeps that seam; ``lock_connect`` is the migration
        # lock's own connection (see migrate).
        self._dsn = dsn
        self._lock_connect = lock_connect
        if connect is not None:
            super().__init__(connect())
        else:
            super().__init__(pool=pool if pool is not None
                             else self._default_pool(dsn, pool_size))

    # Any fixed 64-bit number, as long as nothing else in this database takes it.
    _AUDIT_LOCK = 0x6F74615F61756469          # "ota_audi"
    _MIGRATE_LOCK = 0x6F74615F6D696772        # "ota_migr"
    _MIGRATE_WAIT_S = 600                     # another instance's migration, waited out this long
    _MIGRATE_POLL_S = 2

    def migrate(self) -> int:
        """The base's, ONE INSTANCE AT A TIME. Two instances starting together both ran the
        pending migrations: the second's ``ADD COLUMN`` met the first's half-done one, and an
        old instance's write could land between a migration's steps. On a pool the lock is a
        session advisory lock held by a connection of its own, opened for this and closed after
        it, so it goes whenever this does -- error, crash or not. A pooled connection left
        holding one would have stopped every later deploy's migration. A single injected
        connection (tests) is one session already, and takes no lock."""
        if self._pool is None:
            return super().migrate()
        lock = self._lock_connect() if self._lock_connect is not None else self._lock_conn()
        try:
            self._wait_for_migrate_lock(lock)
            return super().migrate()
        finally:
            lock.close()

    def _lock_conn(self):  # pragma: no cover - a real server's own connection
        import psycopg
        return psycopg.connect(self._dsn, autocommit=True)

    def _wait_for_migrate_lock(self, conn, sleep=time.sleep, clock=time.monotonic) -> None:
        """Take the migration lock on ``conn``, waiting out another instance's migration for up
        to ``_MIGRATE_WAIT_S``; a ServerError past that, naming why the start failed."""
        deadline = clock() + self._MIGRATE_WAIT_S
        while not conn.execute("SELECT pg_try_advisory_lock(%s)",
                               (self._MIGRATE_LOCK,)).fetchone()[0]:
            if clock() >= deadline:
                raise ServerError("another instance has held the migration lock for %d s; "
                                  "is one stuck migrating?" % self._MIGRATE_WAIT_S, exit_code=1)
            print("migrate: another instance is migrating; waiting", file=sys.stderr, flush=True)
            sleep(self._MIGRATE_POLL_S)

    def _serialize_audit(self, cur) -> None:
        """The audit chain's read-last + insert-next across POOLED connections: a transaction-
        scoped advisory lock, released by the commit that follows the insert. Two appenders
        would otherwise both read the same last row, insert the same seq (UNIQUE -> a 500) and
        fork the hash chain -- the race the process lock used to close by itself."""
        if self._pool is not None:
            self._run(cur, "SELECT pg_advisory_xact_lock(?)", (self._AUDIT_LOCK,))

    # A schema change takes an exclusive table lock. A connection that read the table
    # and never ended its transaction ("idle in transaction" -- what this store's reads
    # did before 2026-09-13, and what any leaked client transaction does) holds a share
    # lock indefinitely, and the migration -- so the deploy -- waits behind it forever
    # with nothing in the log. Two guards: clear such backends of THIS database first
    # (same role, so permitted; only ones idle for a while, never a transaction in
    # flight), then cap the lock wait so a still-blocked migration fails loudly.
    _STALE_IDLE = "5 seconds"
    _LOCK_TIMEOUT = "30s"

    def _before_migrations(self) -> None:
        n = self.query_one(
            "SELECT COUNT(*) AS n FROM (SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() "
            "AND state = 'idle in transaction' "
            "AND state_change < now() - interval '%s') AS t" % self._STALE_IDLE)["n"]
        if n:
            print("migrate: ended %d idle-in-transaction connection(s) holding locks" % n,
                  file=sys.stderr, flush=True)
        self.execute("SET lock_timeout = '%s'" % self._LOCK_TIMEOUT)

    def _after_migrations(self) -> None:
        self.execute("RESET lock_timeout")

    @staticmethod
    def _default_pool(dsn: str, size: int):
        try:
            import psycopg  # noqa: F401
            from psycopg_pool import ConnectionPool
        except ImportError:
            raise ServerError("the postgres backend needs psycopg + psycopg_pool -- "
                              "pip install openmv-ota[server-postgres]", exit_code=2) from None
        from psycopg.rows import dict_row                          # pragma: no cover
        # check= validates a connection on checkout, so a database restart costs one retry
        # instead of a burst of 500s on dead sockets. min_size = max_size: the whole pool
        # stays open. With one warm connection, a page that fans out ten reads after a
        # quiet spell made the pool open nine more (TLS + password auth to a small
        # Postgres, a few at a time) ON the request path -- single reads of 2-6 s.
        size = max(1, int(size))                                   # pragma: no cover
        return ConnectionPool(dsn, min_size=size, max_size=size,  # pragma: no cover
                              kwargs={"row_factory": dict_row},
                              check=ConnectionPool.check_connection, open=True)


def _sqlite_path(url: str) -> str:
    """The filesystem path (or ``:memory:``) from a ``sqlite:///…`` URL."""
    rest = url[len("sqlite://"):]
    return rest[1:] if rest.startswith("/") else rest


def build_metastore(settings) -> SqlMetadataStore:
    """The metadata store for ``settings.database_url`` (``sqlite:///…`` | ``postgres[ql]://…``)."""
    url = settings.database_url
    if url.startswith("sqlite:"):
        return SqliteMetadataStore(_sqlite_path(url))
    if url.startswith(("postgres://", "postgresql://")):
        return PostgresMetadataStore(url, pool_size=getattr(settings, "db_pool_size", 10))
    raise ServerError("unsupported database_url: %r" % url, exit_code=2)
