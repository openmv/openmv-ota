# Accounts and tokens

*[← 18 · Building deltas](18-building-deltas.md) · [Index](00-introduction.md) · [20 · The update server →](20-update-server.md)*

---

Everything the client does happens inside one **account**: yours. The account
is the tenancy boundary — releases, rollouts, cohorts, devices, and the audit log are
all namespaced by it, and one tenant can never see or touch another's (a cross-account
lookup reads as not-found, so probing reveals nothing). This page is the layer itself:
where credentials come from, the verbs that manage them, and how a device ends up
belonging to an account.

## Where your first token comes from

- **OpenMV-hosted (the default):** your account was created at sign-up, and the
  website issues (and revokes) your working tokens. Logging in with one
  is all a hosted maker ever does — everything on this
  page is the operator machinery behind that button.
- **Self-hosted:** `server init` prints a **bootstrap token** once at first setup — every scope, acting for the implicit
  single account named `''`. A single-tenant self-host can `login` with it and publish,
  manage, and observe forever without ever creating an account: the account and token
  verbs exist for the **multi-tenant** case, carving real accounts out of one server and issuing
  each its own scoped tokens.


## Managing accounts

Every account verb **and** every token verb requires the privileged
`accounts` scope — and only an **operator's** credential carries it: the self-host
bootstrap token, or a token deliberately issued with that scope. An account's own
tokens never have it, so a tenant cannot create accounts or mint tokens, *not even
for itself*. That's deliberate: a stolen working token must not be able to
manufacture a replacement that survives revocation. (On the OpenMV-hosted service
these operations happen through the website, which holds the operator role.)

There are two operator scopes, because a server can have more than one operator:

- **`accounts`** provisions accounts and manages **the ones it created** — sees them in
  `list`, renames, limits, deactivates, mints their tokens — and cannot see that any
  other operator's account exists. This is what a partner reselling the service gets.
- **`accounts.all`** is the server's own root: it sees and manages every account,
  whoever made it, and it reads what an `observe` token reads across all of them
  (the audit log with `all=true` is such a read). The bootstrap token has it. Nobody
  outside the operator of the server should.

Only a token with `accounts.all` can issue a token that carries `accounts` or
`accounts.all`. An `accounts` token issues the fleet scopes (`publish`, `manage`,
`observe`, `register`) into the accounts it created and nothing else.

An account is filed under the credential that created it, and account names are unique
among that operator's accounts rather than across the server — two operators can each
have a customer called "DroneCo".

A brand-new account has no credentials yet, so `create` returns two things: the
account id, and the account's **first working token** (scopes publish, manage,
observe — everything a tenant does day to day, and nothing operator-level). It is
displayed only in this one response — the server stores just its hash — so capture it
now; every later token for the account comes from `token issue`:

```
$ openmv-ota client account create --name "DroneCo"
account acct_7bd21c50e83a94f1 created
working token (store it now -- not recoverable): 5oQ4wLr8kJ2vN9xB1mA3sT6yD0eF7cH_gPzUiRnE2aM
```

A script that creates accounts should pass **`--client-ref`** — its own id for the
account, a customer or workspace id in whatever system is driving this. It makes the
call safe to retry: asking again with the same reference returns the account already
made, with `created: false` and no token, instead of a second account or a 409 you
cannot tell apart from the name being taken by someone else:

```
$ openmv-ota client account create --name "DroneCo" --client-ref cust_8a41f2 --json
{"account_id": "acct_7bd21c50e83a94f1", "name": "DroneCo", "token": "5oQ4wLr8kJ2vN9xB1mA3sT6yD0eF7cH_gPzUiRnE2aM", "created": true, "client_ref": "cust_8a41f2"}
$ openmv-ota client account create --name "DroneCo" --client-ref cust_8a41f2
account acct_7bd21c50e83a94f1 already exists for that --client-ref
```

`list` shows the accounts your credential provisioned (every account, under
`accounts.all`), each with what a directory shows beside a name — registered devices,
releases, active rollouts, the newest check-in. `--q` searches by name, id or client
reference, `--active`/`--inactive` narrow to switched-on or deactivated accounts,
`--limit`/`--offset` page, and `total` counts what the filters matched. `show` is one
account's row by id, counts included, without listing the rest; `rename` changes only
the display name (the id is forever):

```
$ openmv-ota client account list --q drone
{
  "accounts": [
    {
      "account_id": "acct_7bd21c50e83a94f1",
      "name": "DroneCo",
      "created_at": "2026-08-31T20:02:17.481903+00:00",
      "active": 1,
      "device_limit": 10,
      "client_ref": "cust_8a41f2",
      "devices": 7,
      "releases": 3,
      "active_rollouts": 1,
      "last_seen": "2026-09-20T14:02:11.318557+00:00"
    }
  ],
  "total": 1
}

$ openmv-ota client account show --account-id acct_7bd21c50e83a94f1
{
  "account_id": "acct_7bd21c50e83a94f1",
  "name": "DroneCo",
  "created_at": "2026-08-31T20:02:17.481903+00:00",
  "active": 1,
  "device_limit": 10,
  "client_ref": "cust_8a41f2",
  "devices": 7,
  "releases": 3,
  "active_rollouts": 1,
  "last_seen": "2026-09-20T14:02:11.318557+00:00"
}

$ openmv-ota client account rename --account-id acct_7bd21c50e83a94f1 --name "DroneCo GmbH"
account acct_7bd21c50e83a94f1 renamed to DroneCo GmbH
```

`deactivate` is the soft off-switch: it revokes every token and blocks minting new
ones, so admin access dies — but fielded devices keep being served, so a billing
lapse never bricks a fleet. `activate` re-enables the account; the old tokens stay
revoked, so issue fresh ones after:

```
$ openmv-ota client account deactivate --account-id acct_7bd21c50e83a94f1
account acct_7bd21c50e83a94f1 deactivated (3 token(s) revoked)

$ openmv-ota client account activate --account-id acct_7bd21c50e83a94f1
account acct_7bd21c50e83a94f1 activated
```
Deactivation is the off-switch: a fielded fleet keeps being served through a lapse or
a mistake. Removing an account for good, with everything it owned, takes the server's
own root token, `openmv-ota client account delete --account-id ...`, or the server's
shell, `openmv-ota server account delete`. Either
way it takes a deactivated account only; an active one is refused.

| Command | Flag | Effect |
|---|---|---|
| `account create` | `--name NAME` | The account's name. |
| | `--client-ref REF` | Your own id for this account; it makes the call idempotent: the same ref returns the account you already made. |
| `account list` | `--q TEXT` | Only accounts whose name, id or client reference contains TEXT. |
| | `--active`, `--inactive` | Only accounts that are switched on, or only deactivated ones. |
| | `--limit N`, `--offset N` | Page size (default: all) and page start. |


### Device limits

An account can carry a device entitlement — the most devices it may register:

```
$ openmv-ota client account limit --account-id acct_7bd21c50e83a94f1 --devices 10
account acct_7bd21c50e83a94f1 device limit: 10 (7 registered)
$ openmv-ota client account limit --account-id acct_7bd21c50e83a94f1 --unlimited
```

The count is every camera the account holds, once each: its fleet, and the cameras
registered to it that haven't checked in yet — a camera takes its seat when it registers.
The limit is enforced for *new* cameras, where they are claimed: registering one past it is
refused (a 403), and a `device.refused` audit row records it. A camera with no registration in
the account that checks in under it while the account is at its limit is turned away the same
way, recorded once per device id. Cameras the account already
holds are never affected — they keep checking in and updating. This is the hook a hosting
layer uses to map a plan onto an account.

### Storage limits

An account can carry a storage limit too — the bytes its releases may keep:

```
$ openmv-ota client account storage-limit --account-id acct_7bd21c50e83a94f1 --mib 1024
account acct_7bd21c50e83a94f1 storage limit: 1024.0 MiB (2.4 MiB kept)
```

It is what keeps an account's storage, which is paid for by the month whether anything
installs it or not, inside what its plan pays for. A publish that would take the account past
it is refused (a 403), and nothing of it is stored; what is already kept stays. The account
sees its own use and limit with `client storage`, and deletes releases to make room.

| Command | Flag | Effect |
|---|---|---|
| `account limit` | `--account-id ID` | The account. |
| | `--devices N` | The most devices it may hold. |
| | `--unlimited` | Lift the limit. |
| `account storage-limit` | `--account-id ID` | The account. |
| | `--mib N` | The most its releases may keep, in MiB. |
| | `--unlimited` | Lift the limit. |

| Flag | Effect |
|---|---|
| `--account-id ID` | The account. |
| `--devices N` | The most devices it may register. |
| `--unlimited` | Lift the limit. |

## Tokens and scopes

A token acts for one account and carries **scopes**, which form a ladder — each rung
includes the ones below it:

- `observe` — read everything
- `manage` — observe, plus rollouts, cohorts, pins, binds
- `publish` — manage, plus publishing releases

Name the highest rung you need; the server fills in the rest (a `publish` token is
stored, listed, and checked as `publish, manage, observe`). `accounts` is the separate
operator scope. `issue` defaults to the top rung; give a CI machine only what it needs:

```
$ openmv-ota client token issue --account-id acct_7bd21c50e83a94f1 --name ci --scope publish
token 3f2a9c1e77d0b4a8 issued for acct_7bd21c50e83a94f1
token (store it now -- not recoverable): xK9pW2qL5mR8tV1zC4nB7dF0gJ3hS6yA_eU2iO5rT8wQ
```

A token can also be limited to some of the account's **products** when it is issued.
`--scope` says what it may do; `--product-id` (repeatable) says what it may do it to:

```
$ openmv-ota client token issue --account-id acct_7bd21c50e83a94f1 --name partner \
      --scope observe --product-id 5553380507785669254
```

That credential sees those products' releases, devices, rollouts and audit history and
nothing else in the account — not the other products, and not the account-level record
of tokens and limits. It is how you hand a customer a view of their own line without a
view of the fleet.

A limited token gets a 403 on the routes that act on the account as a whole, where there
is no product to hold it to: webhooks, the activity feed, the account's roots and desk
keys, registering or releasing a camera or reading its registration, binding a camera to
the account, the unclaimed list, data usage, the account-wide advisory list and scan (it
passes a `release_id`), and creating, renaming or deleting a cohort. It assigns devices to a
cohort by product, not by id, and pins a device once that device has checked in under one
of its products.

| Flag | Effect |
|---|---|
| `--account-id ID` | The account the token acts for. |
| `--name NAME` | A label for the token, e.g. `ci`. |
| `--scope SCOPE` | The highest rung, implying the ones below: `publish`, `manage` or `observe` (default: all three); or an operator scope, `accounts` or `accounts.all`; or `register`. |
| `--product-id ID` | Limit the token to this product (repeatable; default: the whole account). |

A name is unique among an account's live tokens (it is what the audit log records as
the actor); revoking a token frees its name. The secret is shown **once** — the server
stores only a hash, so `list` shows metadata and hashes, never secrets. The hash is the
id you revoke or rotate by:

```
$ openmv-ota client token list --account-id acct_7bd21c50e83a94f1
{
  "tokens": [
    {
      "token_hash": "3f2a9c1e77d0b4a8c5e2f91d6b038a7c4d1e8f25a9c6b3d07e4f1a852c9b6e03",
      "name": "ci",
      "scopes": ["publish", "manage", "observe"],
      "products": [],
      "account_id": "acct_7bd21c50e83a94f1",
      "created_at": "2026-08-31T20:05:44.190226+00:00",
      "revoked": 0
    }
  ]
}

$ openmv-ota client token revoke <token-hash>
$ openmv-ota client token rotate <token-hash>         # replacement issued, old revoked
```

## How a device knows its account

It's baked in at build: you put your account id in
the project (`account_id` under `[product]` in `openmv-ota.toml`), the build stamps it
into the image's `system.json`, and the device reports it with every check-in. On the
first valid check-in the server **learns** that binding and it's sticky from then on —
a later boot reporting a different or empty account (a factory-state fallback, say)
can't move the device. The operator override — the recovery path when a camera was
first seen under the wrong account — (re)binds it to **yours**:

```
$ openmv-ota client device bind --device-id OPENMV_N6:30003d000851303436313832
device OPENMV_N6:30003d000851303436313832 bound to acct_7bd21c50e83a94f1
```

A bind works **before the camera has ever checked in** — it is recorded against the id,
not on a fleet row — so hardware can be assigned to an account when it ships and its
first check-in lands where you expect.

Knowing a device id is not owning the device: a binding only controls visibility and
offers, never installs — the camera verifies every image against the keys baked into
its own firmware, so another account's releases can't run on it. An admin-bound device
can't be re-bound by another account (their attempt reads as not-found), and your admin
bind always recovers a wrongly learned one.

The other half of binding is ending it. When a unit is retired:

```
$ openmv-ota client device forget --device-id OPENMV_N6:30003d000851303436313832
device OPENMV_N6:30003d000851303436313832 removed from the fleet
```

It leaves the fleet, and everything it
stored in the datalake — telemetry, logs, frames — is erased with it, first: a datalake
that cannot be reached answers 502 and leaves the device in place to retry, rather than
forgetting it with its data orphaned. Pass `--keep-data` to leave the data to the
datalake's retention instead. Its install history stays — a deployment row records what
happened on a day that has already passed, and rollout counters are built from those
rows — and the removal is in the audit log, with what was erased. A camera that checks in
again afterwards is a device the server has not seen before: it enrols from scratch, under
the account it reports. Forgetting doesn't touch its registration: the camera is still
registered to you, and the registration keeps its seat under the device limit.

## Claiming a camera

Ownership itself is proved by **registering** the camera: `flash factory` (or
`flash register`) reads its keys over USB and uploads a record your desk key signed,
so only someone with the camera in hand can register it, and only to their own
account. The desk key is trusted through its certificate chain to the roots your
account is pinned to (`project keys roots push`), not through the token that pushed
it, so the token alone can add no desk. A camera registered to another account can't be registered or bound by yours
(not-found again). Registering is bounded like the claim it is: only a known board
type, a camera new to the account only within its device limit, and a rate limit per
account and per address.

An Arduino board is a device of your account only once registered. Until then, one
checking in under your account gets update offers and nothing else, and is listed so
you can see what to claim:

```
$ openmv-ota client device unclaimed
{
  "devices": [
    {
      "device_id": "ARDUINO_GIGA:3332353730335119004D003A",
      "account_id": "acct_7bd21c50e83a94f1",
      "board": "ARDUINO_GIGA",
      "product_id": 3816051655,
      "first_seen": "2026-10-14T17:02:11.408213+00:00",
      "last_seen": "2026-10-14T17:07:12.511349+00:00",
      "product_id_str": "3816051655"
    }
  ],
  "total": 1
}
```

Most recently seen first, the account's latest 50; `--limit` and `--offset` page it.
Connect the board and `flash register` it to claim it.

To give a camera up — sold, returned, moving to another account — release it:

```
$ openmv-ota client device release --device-id OPENMV_N6:30003d000851303436313832
device OPENMV_N6:30003d000851303436313832 released
```

Its registration, its binding and its fleet row go, and with them its seat under the
device limit; the data it stored stays. Another account can then register it. The server's own root can release any account's camera,
which is how a disputed one is settled: whoever has it in hand registers it again.

`client device registration` shows what a claim recorded: the camera's two public keys
(`identity` signs its check-ins, `exchange` opens its per-camera lockboxes), the desk key
that signed the record and when, and how its check-ins have gone since. `last_signed_at`
is the last check-in its identity key signed; `refused_checkins` counts the ones whose
signature did not verify, with the latest reason:

```
$ openmv-ota client device registration --device-id OPENMV_N6:30003d000851303436313832
{
  "device_id": "OPENMV_N6:30003d000851303436313832",
  "fingerprint": "1e7630ad693f05cffec185454989657a674ce2edae2c8e9238c567f791084f19",
  "identity": "04409b7164de5d56...9e196fa14025c7d",
  "exchange": "04bdc32ecf0e941d...b87f138a5c8d6",
  "desk_key_id": 1,
  "issued": "2026-10-15T20:55:27Z",
  "registered_at": "2026-10-15T20:55:27.325378+00:00",
  "registered_by": "test",
  "record": "{\"account\":\"acct_7bd21c50e83a94f1\",\"board\":\"OPENMV_N6\",\"desk\":1,...}",
  "signature": "547fe5d379527c14...a3820149cc04c51",
  "last_signed_at": "2026-10-15T23:35:01.259132+00:00",
  "refused_checkins": 0,
  "last_refused_at": null,
  "last_refusal": null
}
```

## See also

- [Device keys](../reference/device-keys.md) — the registration record, desk keys and
  signed check-ins.
- [Residual threats](../compliance/residual-threats.md) — what this layer deliberately
  does *not* guarantee.
- [The update server](20-update-server.md) and [Self-hosting](21-self-hosting.md) — `server init`, the bootstrap token, and the server's own shell.
- [15 · The client](15-the-client.md) — `client login`, where a token is used.
- [16 · Cohorts and rollouts](16-cohorts-and-rollouts.md#storage-and-deleting-a-release) —
  `client storage`, and deleting a release to make room.

---

*[← 18 · Building deltas](18-building-deltas.md) · [Index](00-introduction.md) · [20 · The update server →](20-update-server.md)*
