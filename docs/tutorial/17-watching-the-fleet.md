# Watching the fleet

*[← 16 · Cohorts and rollouts](16-cohorts-and-rollouts.md) · [Index](00-introduction.md) · [18 · Building deltas →](18-building-deltas.md)*

---

You can't steer what you can't see. Four reads cover the whole picture — each prints
the server's JSON verbatim, so what you see is exactly what your scripts consume.


## The fleet summary

`client fleet` is the dashboard read: the account-wide alarms on top, and under
`products`, one complete breakdown per product — because version strings, fallbacks,
and cohort composition only mean anything *within* a product:

```
$ openmv-ota client fleet
{
  "total": 950,
  "fell_back": 2,
  "unconfirmed": 9,
  "up_to_date": 899,
  "measured": 950,
  "products": {
    "5553380507785669254": {
      "total": 412,
      "up_to_date": 361,
      "measured": 412,
      "by_version": { "1.2.0": 361, "1.1.0": 51 },
      "by_fallback": { "1.1.0": 358, "unknown": 54 },
      "by_cohort": { "__default__": 404, "beta": 8 },
      "releases": { "1.2.0": { "release_id": "rel_1f9c…", "display_name": "Night vision tuning" },
                    "1.1.0": { "release_id": "rel_0a41…", "display_name": "" } },
      "fell_back": 2,
      "unconfirmed": 7
    },
    "646934278": {
      "total": 538,
      "up_to_date": 538,
      "measured": 538,
      "by_version": { "3.0.1": 538 },
      "by_fallback": { "3.0.0": 538 },
      "by_cohort": { "__default__": 530, "beta": 8 },
      "releases": { "3.0.1": { "release_id": "rel_77b0…", "display_name": "" } },
      "fell_back": 0,
      "unconfirmed": 2
    }
  }
}
```

| per-product field | what it answers |
|---|---|
| `up_to_date` | devices at or past this product's **newest release** — adoption in one number. The server counts it because you cannot: `by_version` is keyed by version *string*, and `"2.0.0"` against `"10.0.0"` is not a comparison |
| `measured` | the devices that count toward `up_to_date` — `total`, or 0 while the product has published nothing. A product with no release has nothing to be behind of, so its devices sit outside the ratio rather than at 0% of it. Account-wide, this is adoption's denominator |
| `by_version` | what this product's devices are running |
| `by_fallback` | what they would fall back **to**. A fleet whose devices all have the previous release behind them is in a very different position from one where half report `unknown` — and that is invisible in `by_version` |
| `by_cohort` | how the product's devices are grouped |
| `releases` | each published version's release id and display name, so a version in `by_version` links to its release (the newest when a version was republished) |
| `fell_back` | devices whose last boot rejected a slot — the direct rollout alarm |
| `unconfirmed` | devices mid-trial. They are also the devices deferring further updates until they settle |

`unknown` in `by_fallback` is a device that did not say — a single-image board, which
has no fallback by design. `--product-id` narrows `products` to one entry, and
`--cohort` scopes every number to that cohort — `client fleet --cohort beta` is the
dashboard for exactly the audiences your `beta` rollouts reach.

`--totals` returns the five account-wide counters alone, with `products` empty. An
overview that draws "950 devices, 94% on the newest release" needs those five numbers,
not every product's version and cohort breakdown; on an account with thousands of
products, that is the difference between a small response and a large one.

## Is the fleet moving?

`client fleet` is the fleet as it STANDS. Two reads say what it has been doing.

`client installs --days 14` counts installs and failures per UTC day, oldest first,
with every day in the window present (a quiet day is a zero, not a gap):

```
$ openmv-ota client installs --days 3
{
  "days": [ { "day": "2026-09-14", "installed": 0,  "failed": 0 },
            { "day": "2026-09-15", "installed": 18, "failed": 1 },
            { "day": "2026-09-16", "installed": 42, "failed": 0 } ],
  "installed": 60,
  "failed": 1
}
```

`client device list --installed-on 2026-09-16` (and `--failed-on`) turns any one of
those days back into the devices behind it.

`client activity` is what has been happening, grouped: the newest event of each
(action, actor), with how many times that pair appears. Grouping is the point --
onboarding four hundred devices writes four hundred consecutive audit rows, so the
newest N of *anything* is that one act repeated, and paging deeper only buys more of
it. `--not-action advisory.scan` drops the periodic scan, which is a timer rather than
the fleet doing something. For the log itself, in order, use `client audit`.

## Listing conventions

Every `list` verb (`device`, `release`, `rollout`, `cohort`, `product`, `advisories`,
and `audit`) follows one contract: `--sort COL --dir asc|desc` orders the rows,
`--limit N --offset N` pages them, and each verb's own filters narrow them. The
JSON always carries a `total` that counts what the filters matched, not the whole
table, so a full page is never mistaken for a complete list. `--help` names the
sortable columns for each verb; the API reference documents the same query
parameters. `client product list` is the directory those filters key on — every
product id the account has seen, with its friendly name, newest version and
device/release counts, and `client product show --product-id ID` is one of those rows
on its own. The name comes from the newest release's manifest unless
`client product rename --product-id ID --name "..."` sets one (`--clear` goes back).

## The per-device rows

`client device list` is the same picture one camera at a time: everything the device
reported at its last check-in, plus what the server decided about it. Its filters
include the ones a dashboard's attention list is made of — `--fell-back` (the last
boot rejected a slot), `--unconfirmed` (mid-trial), `--not-seen-since WHEN` (no
check-in since then) and its exact complement `--seen-since WHEN` (checked in since
then, which is how you count a day's live fleet in one read). A `WHEN` is epoch seconds,
a time ago (`30m`, `2h`, `1d`, `1w`) or an ISO date or time in UTC (`2026-10-15`,
`2026-10-15T03:00`), here and on every other option that takes a moment. `--behind` and
`--up-to-date` are the two halves of the adoption above, each device measured against
its own product's newest release, so the fleet summary's numbers are lists you can
open:

```
$ openmv-ota client device list --cohort beta --limit 1
{
  "devices": [
    {
      "device_id": "OPENMV_N6:30003d000851303436313832",
      "product_id": 5553380507785669254,
      "product_id_str": "5553380507785669254",
      "board": "OPENMV_N6",
      "display_name": "Loading dock east",
      "cohort": "beta",
      "current_version": "1.2.0",
      "current_payload_version": 16908288,
      "slot": "A",
      "representation": "ocdl",
      "fallback_reason": null,
      "confirmed": 1,
      "last_offered_release_id": "rel_4f9c2a81d06b73ee",
      "registrar_ref": null,
      "first_seen": "2026-07-02T09:14:55.310221+00:00",
      "last_seen": "2026-08-31T19:38:47.104563+00:00",
      "pinned_release_id": null,
      "account_id": "acct_7bd21c50e83a94f1",
      "streams": "",
      "fallback_payload_version": 16842752,
      "body_sha256": "9c2ff6a1c4f0f9be55b9e9c25e1e6cf1d5f4f34eaa1f5f5f4b2c9c25e1e6cf1d",
      "publish_seq": 0,
      "orders_by_seq": 0,
      "stub_version": 1,
      "stub_reason": "normal",
      "fallback_version": "1.1.0",
      "firmware_updates": true
    }
  ],
  "total": 412
}
```

Versions appear twice on purpose: the packed number is what the device reports and what
comparisons use; the decoded form (`current_version`, `fallback_version`) is for you.
`stub_version` and `stub_reason` describe the boot stub on a board that has one: the stub
that installed the running firmware, and why it installed (`normal`, `trial`, `reverted`,
`reinstalled`, `repaired`). Both are `null` on a board without a stub. `firmware_updates` is the board
table's answer to whether a firmware release will ever reach this camera: `true` on a board
with a boot stub, `false` on the discontinued M4, M7 and H7 (their releases carry the app
alone; the firmware is flashed over USB), `null` for a board the table does not know.
Filters: `--product-id`, `--cohort`; pages with `--limit`/`--offset`, and `total` always
counts the whole scoped fleet so a full page is distinguishable from a complete list.
One camera by id, same row shape:

```
openmv-ota client device show --device-id OPENMV_N6:30003d000851303436313832
```

A device that is *not* yours answers 404 to that, like everything else. The one
credential that can find a camera without knowing whose it is, is the server's own root: `client device lookup --q 3d0008` searches every
account by a fragment of the id or the display name, and each row names its
`account_id`.

`device list` in full:

| Flag | Effect |
|---|---|
| `--product-id ID` | Only this product. |
| `--cohort COHORT`, `--not-cohort COHORT` | Only devices in this cohort, or every device outside it. |
| `--q TEXT` | A fragment of the name or id, case-insensitive. |
| `--version VERSION` | Only devices running this version. |
| `--fell-back` | Only devices whose last boot rejected a slot. |
| `--unconfirmed` | Only devices mid-trial (an install not yet confirmed). |
| `--seen-since WHEN`, `--not-seen-since WHEN` | Only devices that have, or have not, checked in since WHEN: epoch seconds, `30m`/`2h`/`1d`/`1w` ago, or an ISO date (UTC). |
| `--behind`, `--up-to-date` | Only devices with a newer release published for their product, or at or past its newest. |
| `--installed-on DAY`, `--failed-on DAY` | Only devices whose install, or failure, was reported on this UTC day (`YYYY-MM-DD`). |
| `--older-than-release RELEASE_ID` | Only devices running something older than this release. |
| `--sort COL`, `--dir {asc,desc}` | Sort by `seen`, `device`, `product`, `version`, `cohort` or `first_seen`. |
| `--limit N`, `--offset N` | Page size and page start. |

## Every count at once

`client dashboard` is every number an overview page shows, in one read: the size and
adoption of the fleet, how many devices checked in within `--quiet-hours` (default 2) and
how many have gone quiet, fell back or are mid-trial, the products, the active rollouts
and those paused for failures, active advisories, and `refused`, the devices the plan's
device limit turned away:

```
$ openmv-ota client dashboard --quiet-hours 24
{
  "devices": 8,
  "up_to_date": 7,
  "measured": 7,
  "checked_in": 8,
  "quiet": 0,
  "fell_back": 1,
  "unconfirmed": 1,
  "products": 11,
  "rollouts_active": 10,
  "rollouts_paused_failure": 5,
  "advisories": 14,
  "refused": 0,
  "quiet_hours": 24.0
}
```

Each number is the count the matching list answers, so one that looks wrong is a
`device list` away: `fell_back` is `--fell-back`, `quiet` is `--not-seen-since 24h`
with the same window.

## The publish history

`client release list` lists what has been published, newest first — the release rows every
rollout and pin points into:

```
$ openmv-ota client release list --limit 1
{
  "releases": [
    {
      "release_id": "rel_4f9c2a81d06b73ee",
      "product_id": 5553380507785669254,
      "product_id_str": "5553380507785669254",
      "product": "my-product",
      "display_name": "Night vision tuning",
      "version": "1.2.0",
      "payload_version": 16908288,
      "publish_seq": 0,
      "min_platform_version": 84017152,
      "min_stub": 0,
      "firmware": false,
      "image_sha256": "5d41402abc4b2a76b9719d911017c592a9c25e1e6cf1d5f4f34eaa1f5f5f4b2c",
      "image_size": 1467392,
      "representations": [
        { "format": "full", "url": "OPENMV_N6-ota.img.gz", "size": 734208 },
        { "format": "ocdl", "url": "OPENMV_N6-ota.delta-1.1.0.gz", "size": 51712,
          "base_payload_version": 16842752 }
      ],
      "manifest_key": "manifests/rel_4f9c2a81d06b73ee/manifest.bin",
      "image_key": "artifacts/rel_4f9c2a81d06b73ee/OPENMV_N6-ota.img.gz",
      "delta_key": null,
      "key_id": 256,
      "uploaded_by": "ci",
      "uploaded_at": "2026-08-31T18:11:59.771402+00:00",
      "account_id": "acct_7bd21c50e83a94f1",
      "dev": 0,
      "sbom_key": "sbom/rel_4f9c2a81d06b73ee/sbom.cdx.json"
    }
  ],
  "total": 9
}
```

Worth knowing in there: `dev` marks a release signed with a throwaway `--dev` key
(provenance, visible forever), `publish_seq` is the account's publish counter when the
project uses one (`0` otherwise), `product_id_str` is the id as a string for JSON
parsers that cannot hold a 64-bit integer, and `representations` is the signed
manifest's own list — the deltas a device can choose from, each naming the base it
patches. `firmware` says whether the image carries the firmware too (a component the
board's boot stub installs) or the app alone; it is spelled out from `min_stub`, which
is set only when a firmware component rides along.

One release by id, and the evidence that shipped with it:

```
$ openmv-ota client release show --release-id rel_4f9c2a81d06b73ee     # the same row, singly

$ openmv-ota client release sbom --release-id rel_4f9c2a81d06b73ee -o sbom.cdx.json
saved sbom.cdx.json (48213 bytes)

$ openmv-ota client release manifest --release-id rel_4f9c2a81d06b73ee -o manifest.bin
```

`release manifest` hands back the signed manifest the server serves to devices for that
release, byte for byte — what to `build inspect`, diff against a build, or hand to
`install()` from a file on a device you are debugging.

`release sbom` hands back the CycloneDX SBOM exactly as publish uploaded it — pipe it
to a scanner (no `-o` writes it to stdout) to answer "does the release the fleet runs
carry this CVE?".

`release artifact` downloads any single artifact by the filename the manifest
declares (the full image or one delta), so you can inspect or re-verify exactly what
devices receive:

```
$ openmv-ota client release artifact --release-id rel_4f9c2a81d06b73ee --filename OPENMV_N6-ota.delta-1.3.0.gz
saved OPENMV_N6-ota.delta-1.3.0.gz (183214 bytes)
```

## Vulnerability monitoring

The server scans the SBOMs of every release the fleet still runs against [OSV.dev](https://osv.dev), daily by default
(`OPENMV_OTA_ADVISORY_SCAN_INTERVAL_S`; `0` disables the loop). Findings land in
the advisories table — new ones appear with a `first_seen`, and a finding a later
scan no longer reports is cleared, never deleted, so the history shows monitoring
ran. A new release is scanned by the scheduled pass once a camera runs it;
`advisories scan` asks now:

```
$ openmv-ota client advisories scan
scanned 3 release(s): 1 finding(s), 1 new
  NEW CVE-2026-21437  high  mbedtls 3.5.1

$ openmv-ota client advisories list
```

`advisories list --all` includes cleared findings; `advisories scan --release-id`
scans one release. Every scan is audited as `advisory.scan`, each new finding as
`advisory.found` and each finding that stops applying as `advisory.cleared`. OSV
matches components by exact commit (MicroPython also by its upstream release tag) or
package URL, so treat a clean scan as "no known issues in one good database", not a
guarantee.

## The audit log

`client audit` is the append-only record of every admin action — publish, rollout
changes (auto-pauses included), pins, assignments, renames, binds, account and token
events — each with its actor, and each entry hash-chained to the one before (over
every field, its account and product included), so tampering with history is detectable:

```
$ openmv-ota client audit --since 41
{
  "events": [
    {
      "seq": 42,
      "ts": "2026-11-28T23:05:15.844241+00:00",
      "actor": "system",
      "action": "rollout.autopause",
      "entity_type": "rollout",
      "entity_id": "ro_1c3f88ba90d2e644",
      "data": {
        "attempted": 41,
        "failures": 3
      },
      "prev_hash": "569a2e6aee5632c131ef52852e98f76f395d7c9071a3a9d99ddc346b1e2436eb",
      "entry_hash": "e1cea208dd622779728d11d643b5cb179192ada2add32c258b813cf8bba5a96f",
      "account_id": "acct_7bd21c50e83a94f1",
      "product_id": 2937722637,
      "product_id_str": "2937722637"
    }
  ],
  "total": 1
}
```

It pages by `--since SEQ` — a sequence **cursor**, not an offset — so a poller resumes
exactly where it left off and never skips or repeats entries when new ones land
mid-page. `--action ACTION` narrows it to one kind (`--not-action` hides one), and the
`total` counts what matched — so "how many devices has the plan's limit turned away"
is `client audit --action device.refused --limit 1`.

## Scripting: `--json`

Every verb takes `--json`, which prints the server's response verbatim instead of the
summary line — so nothing has to be scripted by parsing English:

```bash
rel=$(openmv-ota client release publish ./p -b OPENMV_N6 --json | jq -r .release_id)
tok=$(openmv-ota client token issue --account-id "$acct" --name ci --json | jq -r .token)
```

Verbatim matters most for the one-time secrets (`account create`, `token issue`,
`token rotate`): the token exists in exactly that one response, and a script that can't
capture it has to mint another. A script that creates accounts should also pass
`--client-ref` with its own id for the account, so a retry after a timeout gets the
account it already made back rather than making a second one. `publish --percent` is two API calls, so its JSON nests
the rollout under `rollout` and leaves the release fields where a plain `publish` puts
them — no special case for parsers.

## See also

- [The admin API](23-admin-api.md) — the server's root, and what only it can read.

---

*[← 16 · Cohorts and rollouts](16-cohorts-and-rollouts.md) · [Index](00-introduction.md) · [18 · Building deltas →](18-building-deltas.md)*
