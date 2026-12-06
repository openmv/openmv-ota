# The device API

*[← 21 · Self-hosting](21-self-hosting.md) · [Index](00-introduction.md) · [23 · The admin API →](23-admin-api.md)*

---

What a camera actually speaks to the server: four endpoints, and no account credential
— a camera proves which camera it is with a signature from its own key, never a token.
Device calls are rate-limited per IP and gated by device registration, and downloads are
authorized by expiring capability tokens — nothing here can be used to write anything.


**`POST /api/v1/check`** — the check-in. The device runtime sends its identity and state:

| field | meaning |
|---|---|
| `device_id`, `board` | the registration pair — the MCU's unique id + the board name |
| `product_id`, `account_id` | which product/tenant this camera belongs to (baked into its firmware) |
| `app_version`, `payload_version` | the running release, twice: the human string ("1.2.0") and its packed numeric form, which is what the machines compare (the offer gate, anti-rollback). You never set or interpret the number — read the string |
| `publish_seq`, `orders_by_seq` | the running image's account publish counter, and whether this camera orders images by it (its firmware's `product_id` is 0, so it can be moved between products and a per-product version cannot order what it may run). The server cannot work this out: `product_id` above is the running *image's*, so a stock-lineage camera running a customer's image looks like any other. An ordinary camera sends `0` and `false` |
| `slot`, `representation`, `confirmed`, `fallback_reason` | trial state: which slot booted, how it was installed, whether it confirmed, why the other slot was rejected (if it was) |
| `slots` | the device's own account of both flash slots, newest first |
| `stub` | on a board whose firmware is installed by the boot stub: `{version, reason}` — the stub that chose the running firmware and why it installed (`0` normal, `1` trial, `2` reverted, `3` reinstalled, `4` repaired). Stored on the device row as `stub_version` and `stub_reason` (the reason decoded to a word). A stub never updates itself, so the fleet carries mixed versions forever, and a release reaches only cameras whose stub meets its `min_stub`: the server does not offer it to the others, and a camera offered one anyway refuses the manifest (`stub`) before downloading. Absent or `null` from a board with no stub |
| `streams` | the live image stream names this camera publishes (a multi-camera board, or virtual streams an app defines). Names are sanitized and capped; empty means the single default stream `"0"`. Stored on the device row and used to build the Live grant's per-stream URLs |

Each `slots` entry is
`{slot, running, payload_version, counter, pending, confirmed, body_sha256}` — the
trial state of one flash slot. The server reads three things from the list: whether the
device is **settled** (a running slot still `pending` and not `confirmed` is mid-trial,
so offers are deferred — its fallback is worth more than a download), what it would
**fall back to** (the newest non-running slot — the fleet summary's `by_fallback`), and
the running body's **exact bytes** (`body_sha256`, the delta-base identity that
`release bases --fleet` plans against). A single-image device sends no `slots`; every
reader treats the empty list as *unknown*, never as "no fallback".

A camera with keys signs its check-in, once its clock is set, in one header:

```
X-OMV-Signature: v=1;ts=1791720000;sig=3045...
```

`sig` is a DER ECDSA P-256 signature, by the camera's identity key, over
SHA-256(`omv-checkin-v1\n` + `ts` + `\n` + the exact body bytes), with `ts` the camera's Unix
time. The server checks it against the identity key in the camera's registration and takes
it only within five minutes of its own clock, and only in order: a request signed at or before
the time of the last one it took from that camera counts as stale. A
camera that has just booted cold has no clock yet and sends its first check-in unsigned; the
answer's `Date` header sets the clock for the next one (on a board that does not verify the
server's certificate it only moves the clock forward). Only a signed check-in gets the full
treatment (a fleet row, telemetry, Live and ingest); an unsigned one, or one signed at a stale
time, gets update offers only, and one whose signature doesn't verify gets nothing.

The answer is `{"update": false, "poll_after_s": 3600}` in the common case (the server spreads
`poll_after_s` by ±15% so a fleet does not poll in step). On an offer:

```json
{
  "update": true,
  "manifest_url": "https://ota.cloud.openmv.io/d/<token>/manifest.bin",
  "release_id": "rel_4f9c2a81d06b73ee",
  "poll_after_s": 3600
}
```

An offer of a release encrypted for each camera also carries `lockbox`: the release's key,
wrapped for this camera's exchange key alone (145 bytes, hex). A camera that can't have one
— not registered to the account — isn't offered that release.

Deployments wired for OpenMV's live-viewing or data-ingest services add `live` / `ingest`
grants to the same answer. Over the rate limit, the reply is `429` with a `Retry-After`
header and the usual body, `{"update": false, "poll_after_s": n}`, where `n` is a random
60-300 s: a crowd throttled together (a site powering on) spreads itself out instead of
returning in step. The device library treats it as an answer, not a network fault. The limit
is per client IP, plus a higher ceiling on each IPv6 /64 as a whole.

How the device library uses `poll_after_s`: an app that names its own interval
(`openmv_ota.run(..., poll_after_s=CHECK_IN_S)`, as the generated `main.py` does) checks in on
that cadence, jittered ±15%, whatever the ordinary answer says; only a throttled (`429`)
answer that asks for **longer** is honoured, so an overloaded server can always slow a device
down but never speed it up. An app that names none waits the `poll_after_s` the server
answers with. A check-in that fails outright is retried after 10, 20, 40 … s, capped at the
interval.

How the device library takes an offer: it installs in place only on the **boot** check-in,
before the app has filled the heap. An offer that arrives on a later check-in is vetted where
it stands first: the manifest fetched and its signature, version and lockbox checked, all short
of the erase (logged as `install: vetted`). Only then does the camera reboot (logged as
`run: fresh-heap reboot`), and the boot check-in installs it. An offer that fails the vet costs
no reboot, so whoever answers the check-in can't restart a camera by naming a new release each
poll. If the boot install fails, or the vet keeps failing for one release (a heap too broken up
to fetch it), the camera retries on later check-ins and reboots for that release at most once an
hour.

**`GET /d/{token}/{filename}`** — the capability gateway. The token is a signed, expiring
credential minted only when a device is offered a release, and **one token
authorizes the whole bundle**: the manifest and every image/delta beside it resolve under
the same `/d/{token}/` prefix, which is why the signed manifest's artifact URLs are
relative filenames. A filename must match something the signed manifest declares —
the token can't be used to fish for other stored objects.

On s3 storage the response is a `302` to a short-lived **presigned URL**: the private
object's address plus a signature the server computes with its own bucket credentials —
a grant for one GET, on one object, for a few minutes, that storage verifies itself.
The bucket is otherwise private (a plain GET on any object is refused), so the only
path to the bytes runs through both capability layers: a valid gateway token buys a
presigned URL, and nothing else does. Bandwidth offloads to object storage; no storage
credential ever reaches a device. On local storage the bytes stream from the server
directly instead, honouring single-range `Range` requests so a device on a poor link
resumes an interrupted download instead of restarting it.

**`POST /api/v1/feedback`** — the explicit terminal outcome of an offered update:
`device_id`, `board`, `product_id`, `release_id`, and `status` (`installed` or `failed`,
optionally a `reason`, kept to 200 characters). It carries an `X-OMV-Signature` header as a
check-in does, signed over `omv-feedback-v1` where a check-in signs `omv-checkin-v1`, so one
is never taken for the other. It is recorded only with a signature that verifies, under the
camera's own account and for a release of that account; anything else is answered
`{"ok": false}`. The stock
device library does not send it: the server reads the outcome of an offer from the camera's
next check-in. Both count as `reported` in a rollout's status.

A body over 64 KiB on either route is a `413`. A `board` that is not a firmware board name
in capitals, or a `device_id` or `account_id` that is not letters, digits, `_`, `.` and `-`
(64 at most), is answered as an unregistered camera is: no update, nothing kept.

**`GET /healthz`** — liveness: `{"ok": true, "commit": "8b12ee7"}` (the commit the server was built from; empty
when it was not recorded).

## See also

- [Device keys](../reference/device-keys.md) — the camera's keys, its registration, what
  the server answers each kind of check-in, and the lockbox format.
- [Integrating as a platform](25-platform-integration.md) — cameras that order images by the publish counter.

---

*[← 21 · Self-hosting](21-self-hosting.md) · [Index](00-introduction.md) · [23 · The admin API →](23-admin-api.md)*
