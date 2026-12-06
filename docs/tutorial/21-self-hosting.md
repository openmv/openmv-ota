# Self-hosting

*[← 20 · The update server](20-update-server.md) · [Index](00-introduction.md) · [22 · The device API →](22-device-api.md)*

---

On the OpenMV-hosted service there is nothing to deploy. This page is the other route:
running the same server yourself — installing it, configuring each feature, and the
turnkey deploy artifacts.

## Running your own

The base `pip install openmv-ota` stays lean — it carries the whole CLI, `client` verbs included; only running the server needs extras:

```
pip install "openmv-ota[server]"                            # fastapi/uvicorn + local disk + sqlite
pip install "openmv-ota[server,server-s3,server-postgres]"  # + R2/S3 + Postgres (prod)
```

The lifecycle is four verbs:

```
openmv-ota server check      # validate the resolved settings (deploy preflight)
openmv-ota server init       # migrate the schema + one-time bootstrap (idempotent)
openmv-ota server run        # start the ASGI app (uvicorn), binds $PORT / 0.0.0.0
openmv-ota server migrate    # apply pending schema migrations (upgrades)
```

- **`check`** prints every resolved setting as `key = value` lines (secrets redacted to
  `***`) and lists anything required that's missing — run it before every deploy.
- **`init`** migrates the database, persists the server's HMAC secret (generated if you
  didn't set one), and seeds the **admin token** named `bootstrap`: from
  `OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN` if set, otherwise freshly generated and printed
  **once** — only its hash is stored, so it is not recoverable. The variable stays in
  charge afterwards: change it and the next `init` rotates the `bootstrap` token to the
  new value (the old one revoked), so a restored database or a redeployed platform that
  regenerated the value never leaves you with a root the server refuses. A `bootstrap`
  token you revoked by hand stays revoked. It's idempotent, which is why the container
  entrypoint just runs `init` then `run`.
- **`run`** also migrates + seeds on the way up, so a plain `server run` on a fresh
  database works.

The server is **stateless** — artifacts live in object storage, metadata in Postgres — so
it scales horizontally. Local disk + SQLite is for dev and evaluation only.

## Configuration, feature by feature

Settings come from `OPENMV_OTA_*` environment variables (the bare `PORT` and
`DATABASE_URL` that PaaS platforms inject are also honored). Grouped by the feature each
serves:

**Identity & HTTP**

| env var | what it does |
|---|---|
| `OPENMV_OTA_BASE_URL` | the public https origin — used to build the download URLs handed to devices |
| `PORT` / `OPENMV_OTA_PORT` | bind port (default 8080). One app, one port: `/docs`, the device endpoints, and the admin API all share it — in production your platform's edge terminates TLS on 443 and forwards here |

**Storage (the artifact bytes)**

| env var | what it does |
|---|---|
| `OPENMV_OTA_STORAGE_BACKEND` | `local` (disk, dev) or `s3` (R2/S3/MinIO, prod) |
| `OPENMV_OTA_STORAGE_LOCATION` | the local backend's directory (default `./ota-storage`) |
| `OPENMV_OTA_S3_BUCKET`, `…_S3_ENDPOINT_URL`, `…_S3_REGION`, `…_S3_ACCESS_KEY_ID`, `…_S3_SECRET_ACCESS_KEY` | the s3 backend's bucket + credentials. With s3, artifact downloads 302-redirect to presigned URLs, so bandwidth offloads to object storage |

**Database (the metadata)**

| env var | what it does |
|---|---|
| `DATABASE_URL` / `OPENMV_OTA_DATABASE_URL` | `postgresql://…` (prod) or `sqlite:///./ota.db` (dev). Holds devices, releases, rollouts, accounts, tokens, audit |
| `OPENMV_OTA_DB_POOL_SIZE` | Postgres connections per server instance (default 10). Each request borrows one, so requests don't queue behind each other; keep `instances × pool size` under your database plan's connection limit |

**Registration (recommended)**

| env var | what it does |
|---|---|
| `OPENMV_OTA_SWD_IDS_VERIFY_URL`, `OPENMV_OTA_SWD_IDS_VERIFY_TOKEN` | the registration verify endpoint + its OpenMV-issued token. **Leave both unset and the server still works, read-only**: updates are served to every device, but nothing is logged — no device registry, telemetry, or grants (`server run` says so at startup). Attach registration to get the fleet-tracking half of the product |

**Device check-in behavior**

| env var | what it does |
|---|---|
| `OPENMV_OTA_CHECKIN_RATE_PER_MIN` | per-IP device rate limit (default 60; 0 disables) |
| `OPENMV_OTA_CHECKIN_RATE_PER_PREFIX_PER_MIN` | ceiling on one IPv6 /64 as a whole (default 600; 0 disables): stops rotating through a /64 from defeating the per-IP limit, while each IPv6 device keeps its own per-IP budget |
| `OPENMV_OTA_CHECKIN_RATE_BACKEND` | where those limits are counted: `auto` (default: in the database on Postgres, in memory on SQLite), `shared` (the database, so every server instance enforces one limit together) or `memory` (per instance: with N instances, N times the rate). A database error falls back to an in-memory count rather than refusing devices |
| `OPENMV_OTA_POLL_JITTER` | how far each answer's `poll_after_s` is spread around `OPENMV_OTA_POLL_AFTER_S`, so a fleet does not poll in step (default 0.15 = ±15%; `0` disables) |
| `OPENMV_OTA_POLL_AFTER_S` | the backoff devices are told before polling again (default 3600). A device whose app sets its own check-in interval (the generated `main.py`'s `CHECK_IN_S`) keeps that instead; only a throttled answer can lengthen it |
| `OPENMV_OTA_CAPABILITY_TTL` | lifetime of a download token (default 3600 s) |
| `OPENMV_OTA_CAPABILITY_SECRET` | the HMAC secret that signs download (capability) tokens. It's what lets the capability gateway verify a download with no database lookup — so it must be the same for every worker (a token is usually verified by a different worker than minted it) and survive restarts (or a deploy would kill every in-flight download). `init` generates and persists one in the database if unset |

**Admin auth**

| env var | what it does |
|---|---|
| `OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN` | the `bootstrap` admin token: seeded at the first `server init` (else one is generated and printed once), and rotated to a changed value by any later `init` |

**Browser dashboards (only when a UI calls the API cross-origin)**

| env var | what it does |
|---|---|
| `OPENMV_OTA_CORS_ALLOW_ORIGINS` | comma-separated origins allowed to call the API from a browser, e.g. `https://dashboard.example.com`. Empty (the default) sends no CORS headers; `*` is **refused at startup** — a wildcard would let any page on the internet read admin responses with a token it obtained some other way |
| `OPENMV_OTA_TRUSTED_PROXY_IPS` | which upstream peers may set `X-Forwarded-For`, so the per-IP rate limiter sees the real client and not the proxy. Name the proxy's addresses where you can. `*` trusts the header from anyone, which is only sound when the server is reachable through the proxy alone **and** the proxy replaces the header a client sent (one that appends to it lets every client pick the address it is limited as; set `OPENMV_OTA_TRUSTED_PROXY_HOPS` for that) |
| `OPENMV_OTA_TRUSTED_PROXY_HOPS` | how many proxies stand in front of the server, for a platform whose proxy addresses cannot be named. Each proxy appends the address it heard from to `X-Forwarded-For`, and the client is the entry that many from the right: what the outermost proxy saw, whatever a client put to the left of it. Use it with `OPENMV_OTA_TRUSTED_PROXY_IPS=*`. A request with fewer entries did not come through them all, and all such requests share one rate limit. Unset (`0`), the choice is `OPENMV_OTA_TRUSTED_PROXY_IPS` alone |
| `OPENMV_OTA_CLIENT_IP_HEADER` | a header the proxy in front **sets** and a client cannot, such as Cloudflare's `cf-connecting-ip` (Cloudflare refuses a request that brings its own). Set, the client is that header's address and nothing else is read; a request without it did not come through the proxy, and all such requests share one rate limit. It wins over `OPENMV_OTA_TRUSTED_PROXY_HOPS` |

**OpenMV service grants (optional integrations)**

| env var | what it does |
|---|---|
| `OPENMV_LIVE_RELAY_URL` + `OPENMV_LIVE_TOKEN_SECRET` | when both are set, every registered device's check-in answer carries a `live` grant: ready-made per-stream URLs (WebSocket push + a deep-sleep wake poll) under one expiring device token, renewed each check-in |
| `OPENMV_OTA_LIVE_TOKEN_TTL` | Live grant lifetime (default 24 h) |
| `OPENMV_DATALAKE_URL` + `OPENMV_DATALAKE_TOKEN_SECRET` | when both are set, check-ins also carry an `ingest` grant: an ingest URL + token whose subject binds the *account* and the *product*, so a grant cannot be used for another tenant, or for a product other than the one the check-in was filed under (the product is what lets the datalake answer for a whole product's devices at once). Deliberately its **own** secret — the two integrations rotate and fail independently |
| `OPENMV_OTA_DATALAKE_TOKEN_TTL` | ingest grant lifetime (default 24 h) |
| `OPENMV_OTA_WEBHOOK_INTERVAL_S` | how often the in-process worker sends queued webhook deliveries (default 0: no worker, nothing is sent; OpenMV's deployment uses 15). Deliveries are leased per attempt, so several processes are safe |
| `OPENMV_OTA_WEBHOOK_TIMEOUT_S` | how long a receiver has to answer 2xx (default 10) |
| `OPENMV_OTA_WEBHOOK_ALLOW_PRIVATE` | let endpoints resolve to private, loopback or `http://` addresses (default off: the server will not POST into its own network on a customer's say-so) |
| `OPENMV_OTA_DATALAKE_ADMIN_TOKEN` | the datalake's operator token, for the one write the server makes there: erasing a forgotten device's data (`device forget`). Unset, forget leaves data to the datalake's retention |
| `OPENMV_OTA_VIEWER_TOKEN_TTL` | lifetime of a dashboard's viewer grant, both its relay and datalake tokens (default 5 min; it leaves the server, so keep it short) |

Unregistered and read-only-bypassed boards never receive a grant, and neither does an
unsigned check-in.

**Board types the registry never registers**

Some board types — today the Arduino boards — are never in the registry. An account
**claims** one by registering it from one of its desks (`flash factory`, or `flash register`
for a camera that is already flashed). A
claimed board checking in under the account that claimed it is a registered device. Until
then the server serves it read-only: updates published under the account it names are
offered, and nothing else happens (no device row, no feedback, no grants, no device-limit
counting). The account sees it in its unclaimed list (`client device unclaimed`).

| env var | what it does |
|---|---|
| `OPENMV_OTA_REGISTRATION_RATE_PER_MIN` | registrations (claims) allowed per minute, per account, per address and per IPv6 /64 (default 30; 0 disables) |

**Signed check-ins and per-camera encryption**

Only a check-in signed by the identity key in the camera's registration gets the full
treatment: a device row, telemetry, Live and ingest grants. An unsigned one, or one signed at
a stale time, gets update offers only; one whose signature doesn't verify, or that comes from
a camera with no registration on this server, gets nothing. A desk registers a camera to the
server it names (`flash factory`, or `flash register` for one already flashed).

| env var | what it does |
|---|---|
| `OPENMV_OTA_KEYKEEPER_URL`, `OPENMV_OTA_KEYKEEPER_TOKEN` | where keykeeper runs, on a private network, and the secret it expects. Needed only to offer releases encrypted for each camera; without it such a release is never offered |

Keykeeper is a second, small process from the same package. It holds the only key that
opens a release's sealed content key, and answers the update server with a lockbox for one
registered camera. Keep it off the internet: localhost, a private network, or a private
service on your platform.

```bash
export OPENMV_KEYKEEPER_DIR=/var/lib/keykeeper        # its keys and audit log
export OPENMV_KEYKEEPER_PASSPHRASE=...                # encrypts its private keys at rest
export OPENMV_KEYKEEPER_TOKEN=...                     # the same as OPENMV_OTA_KEYKEEPER_TOKEN
export OPENMV_KEYKEEPER_BACKUP_TOKEN=...              # optional: lets a backup job fetch its keys
openmv-ota keykeeper init                             # once: prints the pin publishers start from
openmv-ota keykeeper serve --host 10.0.0.5 --port 8090
```

On a platform whose start command runs one program, with no shell to chain two, use
`openmv-ota keykeeper serve --init`: it makes the keys on the first start against an empty
directory and prints the pin to the log, and it never replaces keys that exist.

It rotates its own keys on a schedule (`OPENMV_KEYKEEPER_PERIOD_DAYS`, default 365),
always announcing the next generation ahead of time, and signs each new generation with
the one before it, so publishers follow rotations without being told. `openmv-ota
keykeeper rotate --now` rotates at once. Every lockbox request is appended to
`audit.jsonl` in its directory.

**Backing up keykeeper.** Without its keys, no camera can open a release sealed to them,
so keep a copy somewhere else. With `OPENMV_KEYKEEPER_BACKUP_TOKEN` set, keykeeper serves
`GET /v1/backup`: a tar.gz of `chain.json` and `private/*.pem` exactly as they are on its
disk, the keys still encrypted with the passphrase, and the archive's SHA-256 in the
`X-Keykeeper-Backup-SHA256` header. The same keys always give the same bytes. The audit
log is not in it.

The backup token is a second secret, for your backup job alone, and each token opens only
its own routes:

| token | `/v1/chain`, `/v1/lockbox` | `/v1/backup` |
|---|---|---|
| `OPENMV_KEYKEEPER_TOKEN` (the update server) | yes | no (401) |
| `OPENMV_KEYKEEPER_BACKUP_TOKEN` (the backup job) | no (401) | yes |

With no backup token set, `/v1/backup` answers 404, and keykeeper refuses to start with
the two set to the same value. Before it answers, keykeeper checks its keys the way a
restore will: a private key on disk that is not encrypted, a chain that doesn't verify, or
a key that doesn't open with the passphrase is a 500 saying which, logged and audited,
never an archive. A plaintext key never leaves the box.

```bash
curl -fsS -H "Authorization: Bearer $OPENMV_KEYKEEPER_BACKUP_TOKEN" \
    -o keykeeper.tar.gz http://10.0.0.5:8090/v1/backup
tar -tzf keykeeper.tar.gz
```

```
chain.json
private/kk-0001-seal.pem
private/kk-0001-sign.pem
private/kk-0002-seal.pem
private/kk-0002-sign.pem
```

The archive opens nothing without the passphrase, so store the two apart: the archive
with your other backups, the passphrase offline.

**Restoring keykeeper.** `openmv-ota keykeeper restore <archive>` puts a backup back into
`OPENMV_KEYKEEPER_DIR` (or `--dir`), with the passphrase from `OPENMV_KEYKEEPER_PASSPHRASE`
(or `--passphrase-file`). It writes only into an empty directory (a freshly formatted
disk's `lost+found` aside), never over keys, and nothing at all until the whole archive
checks out: it opens, its chain verifies from its own first generation, and every key
opens with the passphrase and is the key the chain announced.

```console
$ openmv-ota keykeeper restore keykeeper.tar.gz
Keykeeper keys restored into keykeeper: generations 1 to 2, every key opened and checked against the chain.
It verifies from this pin; publishers must already hold it:
  1:049161b893ed57328456d95340c70b8c8f743675e10c36c3891652fdbdf30c6d949257a772da383b7d7ee6076074366d7b556d3bb1ed22ba8c5bdfdfce450ae4f6
```

Compare that pin with the `keykeeper_pin` your projects hold. Restore before keykeeper
first starts on the new disk: `serve --init` against an empty directory makes new keys,
which no publisher's pin follows.

**Keys from before 2026-11.** Keykeeper encrypts each private key under the passphrase with
PBKDF2-HMAC-SHA256 at 600 000 rounds. A ring made before 2026-11 holds its keys at the
library's 2048, which a GPU tries millions of times a second, so a stolen backup of it is far
cheaper to guess. `openmv-ota keykeeper rewrap` (same `--dir` and passphrase as `restore`)
writes each such key again at 600 000: the same key under the same passphrase, so the chain,
the pin and every seal stay as they are. It opens every key before it writes any. It is safe
while keykeeper serves: the keys don't change, and each file is replaced whole, never written
in place. Then take a new backup and replace the old ones, which hold the keys at the old
rounds.

One more setting exists — `OPENMV_OTA_TEST_OFFER_DOWNGRADES` — and it is **test-only**:
it makes the server willing to *offer* a release at or below a device's current version,
which a correct server never does, and which is the only way to exercise the device's own
anti-rollback rejection on real hardware. Devices still refuse the downgrade themselves.
`server check` flags it and the app logs a loud warning when it's on; never set it in
production.

## Accounts on a self-host

A self-host adds the **local** spelling of the account and token operations: the `server`
verbs act directly on the database, no API round-trip, so they work before the server
is even running:

```
openmv-ota server account create --name "DroneCo"    # an account_id + its first working token
openmv-ota server account list | rename | deactivate | activate
openmv-ota server account delete --account-id acct_7bd21c50e83a94f1 --yes   # a deactivated account, for good
openmv-ota server token issue --name ci --scope publish --account-id acct_7bd21c50e83a94f1
openmv-ota server token list | revoke <hash> | rotate <hash>
```

`<hash>` is the start of the token's hash: the sixteen characters `list` prints, or any
eight or more of them that name one token.

`account delete` is the one hard delete the server has, and it takes the server's root
(here, or `client account delete` with the root token): it
refuses an active account (deactivate first), removes everything the account owned --
tokens, products, releases and their artifacts, rollouts, cohorts, devices, webhooks --
and keeps the account's audit history, since the log is one hash chain for the whole
server. Without `--yes` it only says what it would delete.

`--scope accounts` mints an operator credential that provisions accounts and manages
only the ones it creates — what you hand a partner. `--scope accounts.all` is the
server's root, which the bootstrap token already is; mint another only to replace it.

## Deploying (self-hosted only)

The [deploy/](../../src/openmv_ota/server/deploy/) directory ships turnkey artifacts:

- **`Dockerfile`** — multi-stage build; the entrypoint runs `server init` (idempotent)
  then `server run`. This is the whole deployment story: any platform that runs a
  container image can host the server — bring a Postgres, an S3-compatible bucket, and
  the settings above. On Postgres, a schema change first ends any connection of the
  database left idle in a transaction (a stale share lock would block the migration, and
  the deploy, silently) and waits at most 30 s for its lock, so a blocked migration fails
  in the log instead of hanging.
- **`docker-compose.yml`** — a full local stack (server + Postgres + MinIO) for
  evaluation: `SWD_IDS_VERIFY_URL=… SWD_IDS_VERIFY_TOKEN=… docker compose up --build`.

## See also

- [Device keys](../reference/device-keys.md) — registration, claiming, signed check-ins and
  lockboxes.
- [19 · Accounts and tokens](19-accounts-and-tokens.md) — the account model — the implicit `''` single account, the bootstrap token, scopes, and why only the operator can manage accounts.

---

*[← 20 · The update server](20-update-server.md) · [Index](00-introduction.md) · [22 · The device API →](22-device-api.md)*
