# Cohorts and rollouts

*[← 15 · The client](15-the-client.md) · [Index](00-introduction.md) · [17 · Watching the fleet →](17-watching-the-fleet.md)*

---

A published release is inert until something offers it. This page is what decides who
gets what: **cohorts** — how you group devices — **rollouts** — how a release reaches
a growing share of one group — and **pins**, the exceptions that override them.

## Cohorts

Before staging an update, decide who gets it first. **Cohorts** exist so a release
can go to less than everyone — a `beta` bench, a canary site, a customer. How they fit
the rest of your account, top to bottom:

- Your **account** holds everything — devices, releases, rollouts, cohorts, audit.
- **Each board you build for is its own product**: `project new` derives one product id
  per board and stamps it into `openmv-ota.toml`; a release
  is built and published per board (`publish -b`) — which is what keeps an `OPENMV_N6`
  image from ever being offered to an `OPENMV_RT1060`.
- **Cohort names are free-form labels on devices** — every device is in exactly one,
  starting in `__default__` until you move it, and the same name can span products.
- **Update targeting is always (product, cohort)**: a release fits one product, so a
  rollout reaches the `beta` devices *of its release's product*. Shipping one app
  version for a two-board product to `beta` is two publishes and two rollouts sharing
  the cohort name.

Use as many or as few names as you like — a fleet can live its whole life in
`__default__`; cohorts only exist to stage updates to a subset:

```
$ openmv-ota client cohort assign --cohort beta --device-id OPENMV_N6:30003d000851303436313832
assigned 1/1 device(s) to cohort beta

$ openmv-ota client cohort list
{
  "cohorts": [
    { "cohort": "__default__", "devices": 404, "by_product": { "5553380507785669254": 404 }, "pins": {} },
    { "cohort": "beta", "devices": 8, "by_product": { "5553380507785669254": 8 }, "pins": {} }
  ],
  "total": 2
}

$ openmv-ota client cohort assign --cohort beta --product-id 5553380507785669254
assigned 412 device(s) (product 5553380507785669254) to cohort beta

$ openmv-ota client cohort show --cohort beta
{ "cohort": "beta", "devices": 420, "by_product": { "5553380507785669254": 420 }, "pins": {} }
```

`assign` takes exactly one selector: `--device-id` (repeatable) moves those exact
devices; `--product-id` moves every device of the product. And the devices behind any
count are one filter away — `client device list --cohort beta [--product-id N]` prints
the per-device rows. Assignment is also removal — a device moved to `beta` leaves
`__default__` — and it counts only the devices that exist and are yours: the `1/1` in
the summary is what makes a typo'd id visible.

The rest of a label's lifecycle — a name springs into being on first `assign`, or
can be declared empty ahead of that with `create` (so it exists to assign into,
and shows in `list` with 0 devices); `rename` relabels it everywhere at once
(devices, rollouts, pins — a mid-flight rollout keeps its audience under the new
name), and `delete` retires it:

```
$ openmv-ota client cohort create --cohort pilot
cohort pilot created (no devices yet)

$ openmv-ota client cohort rename --cohort beta --name early-access
cohort beta renamed to early-access (412 device(s), 1 rollout(s), 1 pin(s))

$ openmv-ota client cohort delete --cohort early-access
cohort early-access deleted (412 device(s) back to __default__, 1 pin(s) dropped)
```

Creating or renaming onto a name already in use is refused (merging is `assign`),
delete is refused while an active rollout still targets the cohort, and
`__default__` can be neither created, renamed nor deleted — it always exists.

## Staging a rollout

The server never pushes anything: cameras poll, and each check-in is answered by
policy. A **rollout** is that policy's unit — an object of its own on the server,
separate from the release it carries. It binds together:

- **one release** — the thing to distribute;
- **one cohort** — the group of devices to distribute it to (`__default__` when you
  don't pass `--cohort`);
- **a percentage** — how much of that cohort is currently offered it;
- **a state** — `active`, `paused`, or `stopped` — and, while paused, a `pause_reason`: `operator`, `superseded` (a newer rollout took its cohort) or `failure_limit` (auto-paused). `rollout list --pause-reason failure_limit` is the list that needs attention;
- **counters** — how many devices it was offered to (`attempted`), how many now run it
  (`updated`), how many fell back off it (`failures`).

When a device in the cohort checks in, it is offered the rollout's release only if all
three gates pass: the release is an **upgrade** over what the device reports running,
the device is **settled** (not mid-trial — a camera that hasn't confirmed its current
image is left alone, because the slot an install would overwrite is its only proven
fallback), and the device falls inside the current **percentage**.

Within one cohort, only one rollout offers at a time. Staging a new release to a cohort
mid-rollout — v1.3 while v1.2 is still going out — automatically pauses the v1.2
rollout (nothing is deleted: its counters stay readable, and the audit log records that
it was superseded). The cohort's check-ins are answered by the new rollout from then
on: devices that already took v1.2 are offered the upgrade, and devices the old rollout
never reached skip straight to v1.3.

Create one at publish time or stage an already-published release later — the same
`--cohort`/`--percent` flags either way, and the rollout's id comes back in the output:

```
$ openmv-ota client release publish . -b OPENMV_N6 --cohort beta --percent 5
published rel_4f9c2a81d06b73ee  version 1.2.0  (full, ocdl; reaches app + firmware)
rollout ro_1c3f88ba90d2e644  5.0%  cohort=beta

$ openmv-ota client rollout create --release-id rel_4f9c2a81d06b73ee --cohort beta --percent 5
rollout ro_1c3f88ba90d2e644  5.0%  cohort=beta
```

(`--percent` alone stages to `__default__`; on `publish`, `--percent` is what triggers
staging at all — without it the release is published and left inert.)

Which devices make up that percentage isn't a choice you make or a list the server
keeps. Think of it as a lottery: for this rollout, every device holds a fixed ticket
number between 0 and 999,999, computed by hashing the rollout id together with the
device id —

```
ticket = sha256(rollout_id + ":" + device_id)[:4] % 1000000   # first 4 bytes as an int; 0–999999
staged = ticket < percent * 10000                         # 5%  -> tickets below  50,000
                                                          # 50% -> tickets below 500,000
```

— and the rollout simply admits every ticket below the bar its percent sets. That one
idea buys three properties:

- **Stable**: the hash gives the same ticket on every poll, so a device never flips in
  and out of the rollout — with nothing stored per device to make it so.
- **Monotonic**: raising the percent only lowers the bar, so it only ever **adds**
  devices; everyone already offered stays offered. This is the "raise it as confidence
  grows" model.
- **Reshuffled per rollout**: the rollout id is part of the hash, so every rollout
  deals fresh tickets — the same camera isn't the canary every time.

The percent is a **fraction of the cohort, at any fleet size**: 15,000 devices at 5%
stages about 750 of them. The draw is random, so the count wobbles slightly around the
dial — `rollout status` shows the real numbers.

By default nothing promotes a rollout for you. The only automation in the base loop
points the other way — the server **pauses** a rollout whose failure rate crosses its
threshold (judged over at least five attempts, or over every camera the rollout can
reach where that is fewer), but it never widens one: software may stop a rollout on evidence, while
widening exposure stays a human reading the score and deciding. A rollout left at 5%
therefore never finishes on its own; raising to 100 is how one completes (it then stays
active, satisfying stragglers and newly assigned devices), and the alternative ending is
the next release's rollout superseding it.

**Ramps** let you declare that widening up front instead of babysitting it. A rollout
created with `--stage` carries an ordered list of stages — each a percent plus optional
`min_soak` seconds, `min_attempted` devices, and `max_failure_rate` — and raises itself
to the next stage once the current one has both soaked long enough and reached enough
devices without its failure rate crossing the ceiling. Pause still beats raise: a stage
over its ceiling pauses rather than advancing, and every auto-raise is audited. Each
stage is judged on its own window, so an early rocky stage doesn't poison a later one.

```
openmv-ota client rollout create --release-id rel_4f9c2a81d06b73ee \
    --stage 1:86400:50 --stage 10:86400:500 --stage 100
```

That starts at 1%, holds a day and at least 50 devices, then 10% under the same soak and
500 devices, then 100% — each `--stage` is `PERCENT[:SOAK[:ATTEMPTED[:MAXFAIL]]]`. A
manual rollout (no stages) behaves exactly as before.

Two ramps have names, so you need not spell them out: `--ramp cautious` (5, 25, 50, then
100%, soaking a day at each) and `--ramp quick` (10, 50, then 100%, an hour at each).
`client rollout presets` prints their stages exactly; a dashboard's create form offers the
same two, from the same definitions.

`rollout create` in full:

| Flag | Effect |
|---|---|
| `--release-id RELEASE_ID` | The release to stage (ids come from `client release list`). |
| `--cohort COHORT` | The cohort to stage it to (default `__default__`, the unassigned devices). |
| `--percent PERCENT` | The share of the cohort to offer it to, 0-100. Omit with `--stage` or `--ramp`. |
| `--stage PCT[:SOAK[:ATTEMPTED[:MAXFAIL]]]` | A ramp stage, repeatable: the percent, then optionally the soak in seconds, the devices that must have been offered it, and the failure rate (0-1) it must stay under. |
| `--ramp {cautious,quick}` | A named ramp instead of `--stage`. |
| `--failure-threshold RATE` | The fallback rate among offered devices that auto-pauses the rollout (default 0.05). It is judged over at least five attempts, or over every camera the rollout can reach where that is fewer, so one camera does not pause a rollout by itself. |
| `--name NAME` | A display name for the rollout: a label, renamed any time. |
| `--json` | Print the server's response as JSON instead of the summary. |

You can still act on a ramp by hand. `raise N` jumps ahead to the furthest stage N
reaches, and that stage's soak and failure window start over; a raise that stays inside
the current stage only widens it. `resume` also starts the current stage's window over, so
a ramp paused at its ceiling isn't paused again at once by the failures that stopped it.
`rollout status` reports the ramp: which stage, the next one, and the current stage's
`progress` toward each gate (`soak_left_s`, `attempted_left`, and its failure rate against
the stage's ceiling).

From there the lifecycle is five actions:

```
openmv-ota client rollout raise 50 --rollout-id ro_1c3f88ba90d2e644
openmv-ota client rollout pause  --rollout-id ro_1c3f88ba90d2e644
openmv-ota client rollout resume --rollout-id ro_1c3f88ba90d2e644
openmv-ota client rollout stop --rollout-id ro_1c3f88ba90d2e644
```

| action | what happens |
|---|---|
| `raise N` | widen the staged slice to N percent. Percent is **monotonic** — lowering it is refused, because devices already offered the release can't be un-offered |
| `pause` | stop offering; resumable. The server also **auto-pauses** a rollout whose fallback rate among offered devices crosses its failure threshold (5% by default) and records an audit event |
| `resume` | start offering again. Refused for a rollout a newer one superseded: going back to that release is a new rollout for it |
| `limit N` | set the auto-pause failure limit to N percent of offered devices (5 by default, or `--failure-threshold` at create). Raise it after diagnosing spurious fallbacks, tighten it for a risky build. It is only the limit: a rollout the old limit paused stays paused until you `resume` |
| `stop` | stop offering **permanently** (a stopped rollout can't be resumed — create a new one). Devices that already took the release keep it — the server never downgrades a camera; the device's own anti-rollback wouldn't accept one anyway |

Two reads split the work. **`rollout list` is pure enumeration** — just enough to find
and recognize a rollout (filter with `--state active|paused|stopped`, `--product-id`) —
and **`rollout status` is everything about one**: identity, policy, counters, and the
derived score:

```
$ openmv-ota client rollout list
{
  "rollouts": [
    {
      "rollout_id": "ro_1c3f88ba90d2e644",
      "release_id": "rel_4f9c2a81d06b73ee",
      "product_id": 5553380507785669254,
      "product_id_str": "5553380507785669254",
      "cohort": "beta",
      "percent": 5.0,
      "state": "active",
      "cohort_devices": 412,
      "up_to_date": 21,
      "pause_reason": null,
      "display_name": "",
      "ramp": null
    }
  ],
  "total": 1
}

$ openmv-ota client rollout status --rollout-id ro_1c3f88ba90d2e644
{
  "rollout_id": "ro_1c3f88ba90d2e644",
  "release_id": "rel_4f9c2a81d06b73ee",
  "product_id": 5553380507785669254,
  "cohort": "beta",
  "percent": 5.0,
  "state": "active",
  "failure_threshold": 0.05,
  "attempted": 21,
  "updated": 19,
  "failures": 0,
  "created_at": "2026-08-31T18:12:04.281937+00:00",
  "updated_at": "2026-08-31T19:40:11.905122+00:00",
  "account_id": "acct_7bd21c50e83a94f1",
  "display_name": "",
  "pause_reason": null,
  "stage_index": 0,
  "stage_entered_at": null,
  "product_id_str": "5553380507785669254",
  "stages": [],
  "ramp": null,
  "cohort_devices": 412,
  "staged_devices": 21,
  "rates": { "attempted": 1.0, "updated": 0.9047619047619048, "failures": 0.0 },
  "reported": { "installed": 19, "failed": 0 },
  "on_release": 19,
  "superseded_by": null
}
```

`--cohort beta` narrows the list to the rollouts targeting one label across
products, and `--state active` (or `paused`, `stopped`) to one state — together
they answer "what is live on `beta` right now" versus its history.

`staged_devices` is the current target — `percent` of the audience (an estimate:
membership is a hash, not a list) — and `rates` reads each counter against it, so
"how far through this stage is the fleet, and how is it going" is one glance:
everyone staged was offered it, 90% already run it, nobody fell back. Time to raise.
`on_release` counts the audience running this release or newer — progress that cannot
pass 100%, since a device already past the release is done as far as this rollout goes —
and a rollout paused as `superseded` names the one that took its cohort in
`superseded_by`.

`rollout devices` is the audience one camera at a time, each with where it stands against
the release (`rollout_state`, by payload version): `failed` (its last boot fell back),
`updated`, `ahead` (it runs something newer, so it never takes this one), `offered`
(staged by the percent and told so) or `unoffered` (outside the current offer). `states`
counts each across the whole audience, so "why hasn't this camera updated?" and "how many
are still waiting" are one read:

```
openmv-ota client rollout devices --rollout-id ro_1c3f88ba90d2e644 --state unoffered --sort device
```

`--q` finds one camera by name or id, and the list contract's `--limit`/`--offset`/`--sort`
apply.

## Pins

A pin overrides rollouts for one device or one whole cohort — "this camera runs exactly
this release":

```
openmv-ota client device pin --device-id OPENMV_N6:30003d000851303436313832 --release-id rel_4f9c2a81d06b73ee
openmv-ota client device pin --device-id OPENMV_N6:30003d000851303436313832 --clear
openmv-ota client cohort pin --product-id 5553380507785669254 --cohort beta --release-id rel_4f9c2a81d06b73ee
```

A device pin beats a cohort pin, and either beats the rollout. A pin only ever produces
an **offer** when it's an upgrade for a settled device; pinning to the version a camera
already runs (or older) simply holds it — no rollout reaches it, nothing downgrades.

`cohort pin` names the product because a cohort can hold devices of **several
products** — your `OPENMV_N6`s and `OPENMV_RT1060`s can all carry the label `beta` —
while the pin carries a release, and a release only fits one product. So pinning
`--product-id 5553380507785669254 --cohort beta` freezes only beta's N6 devices; beta's RT1060s
keep following their own rollouts until you pin them too, with the RT release. (Rollouts
work the same way — targeting is always the `(product, cohort)` pair.) A device pin
needs no product: the device id alone is unique.

A device pin also needs no *device*. It is recorded against the id, so you can pin one
that has never checked in — hardware that has shipped but not been powered on — and the
pin is waiting on its first check-in rather than on the one after the fleet row appears.

## Naming devices

A device's identity is its hardware id, but a fleet of 40 hex strings is unreadable on a
dashboard. `device rename` sets an operator-facing **display name** — a pure label
(`display_name` in every device row; it never affects lookups, offers, or identity):

```
$ openmv-ota client device rename --device-id OPENMV_N6:30003d000851303436313832 --name "Loading dock east"
device OPENMV_N6:30003d000851303436313832 named 'Loading dock east'
$ openmv-ota client device rename --device-id OPENMV_N6:30003d000851303436313832 --clear
device OPENMV_N6:30003d000851303436313832 name cleared
```

## Naming releases and rollouts

Releases and rollouts carry the same kind of display name — a label beside the
`rel_`/`ro_` id, never a key, and it need not be unique. Set it at creation
(`release publish --name`, `rollout create --name`) or any time after with
`rename`; `--clear` removes it:

```
$ openmv-ota client release rename --release-id rel_4f9c2a81d06b73ee --name "Night vision tuning"
release rel_4f9c2a81d06b73ee named 'Night vision tuning'
$ openmv-ota client rollout rename --rollout-id ro_7209dc3c597caec0 --name "Beta wave 1"
rollout ro_7209dc3c597caec0 named 'Beta wave 1'
```

The name rides along in `release list` / `rollout list` rows as `display_name`.

## Storage, and deleting a release

Every release keeps its manifest, image, deltas and SBOM in the server's storage until it is
deleted, and an account may carry a limit on how much it keeps. `client storage` says what
the account's releases keep, and the limit:

```
$ openmv-ota client storage
releases keep 2.4 MiB (no limit)
```

A publish that would take the account past its limit is refused (a 403 that says what is
kept, what the limit is, and what the release needs), and nothing of it is stored. Deleting
a release the fleet no longer needs makes room (by now this account has been given a 1 GiB
limit):

```
$ openmv-ota client release delete --release-id rel_2c71e9a05db34f88
release rel_2c71e9a05db34f88 deleted: 1.1 MiB freed
$ openmv-ota client storage
releases keep 1.3 MiB of 1024.0 MiB
```

Delete is refused (a 409 naming them) while a rollout offers the release or could again
(active, or paused other than by being superseded), or a camera's or a cohort's pin names it.
It removes the artifacts and keeps the release's row: its rollouts and installs still read,
and its version is still the product's anti-rollback floor, so the same version is not
published again. To offers, pins and downloads a deleted release is gone.

| Command | Flag | Effect |
|---|---|---|
| `release delete` | `--release-id ID` | The release whose artifacts to delete. |
| `storage` | | No flags of its own: the account the token belongs to. |

## See also

- [Watching the fleet](17-watching-the-fleet.md) — the per-device rows in full.
- [2 · Projects](02-projects.md) — how `project new` derives each board's product id.
- [19 · Accounts and tokens](19-accounts-and-tokens.md#storage-limits) — who sets an account's
  storage limit.

---

*[← 15 · The client](15-the-client.md) · [Index](00-introduction.md) · [17 · Watching the fleet →](17-watching-the-fleet.md)*
