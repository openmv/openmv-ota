"""HTTP calls to an update server's admin API.

``Api`` wraps an ``httpx.Client``-like transport (injectable -- tests pass a FastAPI
``TestClient`` for a real client<->server round-trip) and adds the bearer token + error mapping.
A non-2xx becomes a ``ClientError`` carrying the server's ``detail`` -- once a busy server's
503 (with a Retry-After) has been waited out.
"""

from __future__ import annotations

import sys
import time

from .errors import ClientError

# A busy server says so: 503 with a Retry-After (an instance checks only a few publishes at
# once). The CLI waits that out instead of failing the command -- up to _BUSY_WAIT_S in all,
# each wait at most _BUSY_STEP_MAX_S -- and says what it is doing. Any other 503 is an error.
_BUSY_WAIT_S = 300
_BUSY_STEP_MAX_S = 60


def _detail(resp) -> str:
    try:
        return resp.json().get("detail", resp.text)
    except Exception:
        return resp.text


def _busy_for(resp) -> float | None:
    """The seconds a busy server asks us to wait (a 503 with a Retry-After in seconds), or None."""
    if resp.status_code != 503:
        return None
    try:
        return min(max(float(resp.headers.get("Retry-After", "")), 1.0), _BUSY_STEP_MAX_S)
    except ValueError:
        return None


class Api:
    def __init__(self, cfg, *, client=None):
        self._token = cfg.token
        if client is None:
            import httpx                     # a base dependency; imported here to keep CLI start-up quick
            client = httpx.Client(base_url=cfg.server_url, timeout=30.0)
        self._client = client

    def _send(self, method: str, path: str, **kw):
        """One request with the bearer token, sent again while the server says it is busy."""
        headers = kw.pop("headers", {})
        headers["Authorization"] = "Bearer " + self._token
        waited = 0.0
        while True:
            resp = self._client.request(method, path, headers=headers, **kw)
            wait = _busy_for(resp)
            if wait is None or waited + wait > _BUSY_WAIT_S:
                return resp
            print("the server is busy: trying again in %d s (%s)" % (wait, _detail(resp)),
                  file=sys.stderr)
            time.sleep(wait)
            waited += wait

    def _req(self, method: str, path: str, **kw):
        resp = self._send(method, path, **kw)
        if resp.status_code >= 400:
            raise ClientError("%s %s -> %d: %s" % (method, path, resp.status_code, _detail(resp)),
                              exit_code=1)
        return resp.json() if resp.content else {}

    def publish_release(self, manifest: bytes, image: bytes, deltas, allow_republish: bool,
                        sbom: bytes | None = None, display_name: str = ""):
        """Upload a release. ``deltas`` is ``{filename: gzipped patch}`` -- a release carries
        one per base version, and each is uploaded UNDER THE NAME THE MANIFEST DECLARES,
        because that name is how the server matches an artifact to its representation and how
        a device later asks for it. ``sbom`` (CycloneDX JSON, optional) rides beside the
        artifacts and is served back per release."""
        files = [("manifest", ("manifest.bin", manifest, "application/octet-stream")),
                 ("image", ("image.gz", image, "application/gzip"))]
        for filename, patch in sorted((deltas or {}).items()):
            files.append(("delta", (filename, patch, "application/gzip")))
        if sbom is not None:
            files.append(("sbom", ("sbom.cdx.json", sbom, "application/json")))
        params = {"allow_republish": "true"} if allow_republish else {}
        if display_name:
            params["display_name"] = display_name
        return self._req("POST", "/api/v1/admin/releases", files=files, params=params)

    def put_desk_key(self, entry):
        """Record one of the project's desk keys on the server (its public half, label, expiry,
        whether it is revoked, and its chain: the desk's certificate by the project's issuer and
        the issuer's by a root) -- what the server checks camera registrations against. The
        server takes the key only if the chain ends at the account's pinned roots."""
        return self._req("PUT", "/api/v1/admin/desk-keys/%d" % entry.key_id,
                         json={"label": entry.label, "pubkey": entry.pubkey,
                               "expires": entry.expires, "revoked": entry.revoked,
                               "cert": entry.cert, "issuer_cert": entry.issuer_cert})

    def revoke_issuer(self, issuer_cert: str):
        """Stop the server trusting one of the project's issuers (its root-signed certificate,
        hex), for good: the desk keys it certified register no camera from then on, and none it
        certifies is taken. Returns the issuer's id and those desk keys' ids."""
        return self._req("POST", "/api/v1/admin/issuers/revoke", json={"issuer_cert": issuer_cert})

    def put_roots(self, roots, statement=None):
        """Pin the account to the project's roots (``[{"root_id", "pubkey"}, ...]``). Set once;
        replacing a different pinned set needs ``statement``, a current root's signature over the
        new set (:func:`openmv_ota.ota.account_roots.sign_statement`)."""
        body = {"roots": roots}
        if statement is not None:
            body["statement"] = statement
        return self._req("PUT", "/api/v1/admin/roots", json=body)

    def roots(self):
        """The roots the account is pinned to (empty until pushed)."""
        return self._req("GET", "/api/v1/admin/roots")["roots"]

    def keykeeper_chain(self) -> list:
        """The chain of keykeeper's public keys, as the server passes it on (unverified: the
        caller verifies it from its pin)."""
        return self._req("GET", "/api/v1/keykeeper/chain")["chain"]

    def register_device(self, record: bytes, signature: str):
        """Upload a desk-signed registration record (sent as the exact text it was signed as)."""
        return self._req("POST", "/api/v1/admin/registrations",
                         json={"record": record.decode("utf-8"), "signature": signature})

    def viewer_grants(self, device_ids):
        """Viewer grants for a page of devices in one call; ``{device_id: grant | None}``."""
        return self._req("POST", "/api/v1/admin/devices/viewer-grants",
                         json={"device_ids": list(device_ids)})["grants"]

    def next_publish_seq(self):
        """Allocate this account's next publish counter -- the number a platform build
        stamps into the image it is about to sign. See the admin API's ``/publish-seq``."""
        return self._req("POST", "/api/v1/admin/publish-seq")["publish_seq"]

    def fleet_bases(self, product_id=None):
        """The distinct (version, body_sha256) bases the fleet is running, with device
        counts -- what `client release bases --fleet` plans deltas against."""
        params = {} if product_id is None else {"product_id": product_id}
        return self._req("GET", "/api/v1/admin/fleet/bases", params=params)

    def release_manifest(self, release_id: str) -> bytes:
        """The signed manifest, byte-exact as published."""
        resp = self._send("GET", "/api/v1/admin/releases/%s/manifest" % release_id)
        if resp.status_code >= 400:
            raise ClientError("GET release manifest %s -> %d: %s"
                              % (release_id, resp.status_code, _detail(resp)),
                              exit_code=1)
        return resp.content

    def release_artifact(self, release_id: str, filename: str) -> bytes:
        """One artifact by its manifest-declared filename (full image or a delta)."""
        resp = self._send("GET", "/api/v1/admin/releases/%s/artifacts/%s" % (release_id, filename))
        if resp.status_code >= 400:
            raise ClientError("GET release artifact %s/%s -> %d: %s"
                              % (release_id, filename, resp.status_code, _detail(resp)),
                              exit_code=1)
        return resp.content

    def release_image(self, release_id: str) -> bytes:
        """The raw gzipped image of a retained release -- a delta base."""
        resp = self._send("GET", "/api/v1/admin/releases/%s/image" % release_id)
        if resp.status_code >= 400:
            raise ClientError("GET release image %s -> %d: %s"
                              % (release_id, resp.status_code, _detail(resp)), exit_code=1)
        return resp.content

    def release_sbom(self, release_id: str) -> bytes:
        """The release's CycloneDX SBOM, as uploaded at publish."""
        resp = self._send("GET", "/api/v1/admin/releases/%s/sbom" % release_id)
        if resp.status_code >= 400:
            raise ClientError("GET release sbom %s -> %d: %s"
                              % (release_id, resp.status_code, _detail(resp)), exit_code=1)
        return resp.content

    def create_rollout(self, release_id: str, cohort: str, percent: float,
                       failure_threshold: float | None = None, display_name: str = "",
                       stages: list | None = None, ramp: str | None = None):
        body = {"release_id": release_id, "cohort": cohort, "percent": percent}
        if ramp is not None:                            # a named preset (GET /ramp-presets)
            body["ramp"] = ramp
        if failure_threshold is not None:
            body["failure_threshold"] = failure_threshold
        if display_name:
            body["display_name"] = display_name
        if stages is not None:                          # a declared ramp; the server picks the
            body["stages"] = stages                     # starting percent from stage 0
        return self._req("POST", "/api/v1/admin/rollouts", json=body)

    def ramp_presets(self):
        """The named ramps a rollout can start from (``create_rollout(ramp=...)``)."""
        return self._req("GET", "/api/v1/admin/ramp-presets")

    def patch_rollout(self, rollout_id: str, **body):
        return self._req("PATCH", "/api/v1/admin/rollouts/%s" % rollout_id, json=body)

    def stop_rollout(self, rollout_id: str):
        return self._req("POST", "/api/v1/admin/rollouts/%s/stop" % rollout_id)

    @staticmethod
    def _page(params: dict, limit, offset, sort=None, direction=None) -> dict:
        """The list contract's paging/sorting knobs, added only when given."""
        for k, v in (("limit", limit), ("offset", offset), ("sort", sort), ("dir", direction)):
            if v is not None:
                params[k] = v
        return params

    def product(self, product_id: int):
        """One product's directory row; 404 for one the account has never seen."""
        return self._req("GET", f"/api/v1/admin/products/{product_id}")

    def cohort(self, cohort: str):
        """One cohort's row (devices, per-product split, pins); 404 for an unknown one."""
        return self._req("GET", f"/api/v1/admin/cohorts/{cohort}")

    # --- webhooks ---
    def list_webhooks(self):
        return self._req("GET", "/api/v1/admin/webhooks")

    def create_webhook(self, url: str, events: list, description: str = ""):
        """Subscribe an endpoint; the answer carries its signing secret ONCE."""
        return self._req("POST", "/api/v1/admin/webhooks",
                         json={"url": url, "events": events, "description": description})

    def webhook(self, webhook_id: str):
        return self._req("GET", f"/api/v1/admin/webhooks/{webhook_id}")

    def update_webhook(self, webhook_id: str, **fields):
        return self._req("PATCH", f"/api/v1/admin/webhooks/{webhook_id}",
                         json={k: v for k, v in fields.items() if v is not None})

    def delete_webhook(self, webhook_id: str):
        return self._req("DELETE", f"/api/v1/admin/webhooks/{webhook_id}")

    def rotate_webhook(self, webhook_id: str):
        return self._req("POST", f"/api/v1/admin/webhooks/{webhook_id}/rotate")

    def ping_webhook(self, webhook_id: str):
        return self._req("POST", f"/api/v1/admin/webhooks/{webhook_id}/test")

    def webhook_deliveries(self, webhook_id: str, status=None, limit=None, offset=None):
        params = {"status": status} if status else {}
        return self._req("GET", f"/api/v1/admin/webhooks/{webhook_id}/deliveries",
                         params=self._page(params, limit, offset, None, None))

    def retry_delivery(self, webhook_id: str, delivery_id: str):
        return self._req("POST", f"/api/v1/admin/webhooks/{webhook_id}/deliveries/{delivery_id}/retry")

    def products(self, limit=None, offset=None, sort=None, direction=None):
        """The account's product directory (id, friendly name, newest version, device/release
        counts), on the list contract."""
        return self._req("GET", "/api/v1/admin/products",
                         params=self._page({}, limit, offset, sort, direction))

    def list_rollouts(self, product_id=None, limit=None, offset=None, state=None,
                      cohort=None, sort=None, direction=None, release_id=None,
                      pause_reason=None):
        params = self._page({}, None, None, sort, direction)
        if release_id is not None:
            params["release_id"] = release_id
        if pause_reason is not None:
            params["pause_reason"] = pause_reason
        if product_id is not None:
            params["product_id"] = product_id
        if state is not None:
            params["state"] = state
        if cohort is not None:
            params["cohort"] = cohort
        if limit is not None:
            params["limit"] = limit
        if offset is not None:
            params["offset"] = offset
        return self._req("GET", "/api/v1/admin/rollouts", params=params)

    def rollout_status(self, rollout_id: str):
        return self._req("GET", "/api/v1/admin/rollouts/%s/status" % rollout_id)

    def rollout_devices(self, rollout_id: str, state=None, q=None, limit=None, offset=None,
                        sort=None, direction=None):
        """The rollout's audience, each device with its ``rollout_state`` against the release
        (failed / updated / ahead / offered / unoffered), and every state's count."""
        params = {}
        if state is not None:
            params["state"] = state
        if q:
            params["q"] = q
        return self._req("GET", "/api/v1/admin/rollouts/%s/devices" % rollout_id,
                         params=self._page(params, limit, offset, sort, direction))

    def set_account_storage_limit(self, account_id, storage_limit):
        """Operator: the bytes the account's releases may keep in storage (None = no limit)."""
        return self._req("PUT", f"/api/v1/admin/accounts/{account_id}/storage-limit",
                         json={"storage_limit": storage_limit})

    def set_account_limit(self, account_id, device_limit):
        """Operator: the account's device entitlement (None = unlimited)."""
        return self._req("PUT", f"/api/v1/admin/accounts/{account_id}/limit",
                         json={"device_limit": device_limit})

    def list_cohorts(self, product_id=None, limit=None, offset=None, sort=None, direction=None):
        params = {"product_id": product_id} if product_id is not None else {}
        return self._req("GET", "/api/v1/admin/cohorts",
                         params=self._page(params, limit, offset, sort, direction))

    def assign_cohort(self, cohort, device_ids=None, product_id=None):
        body = {"cohort": cohort}
        if device_ids is not None:
            body["device_ids"] = device_ids
        if product_id is not None:
            body["product_id"] = product_id
        return self._req("POST", "/api/v1/admin/cohorts/assign", json=body)

    def create_cohort(self, cohort):
        return self._req("POST", "/api/v1/admin/cohorts/create", json={"cohort": cohort})

    def rename_cohort(self, cohort, name):
        return self._req("POST", "/api/v1/admin/cohorts/rename",
                         json={"cohort": cohort, "name": name})

    def delete_cohort(self, cohort):
        return self._req("POST", "/api/v1/admin/cohorts/delete", json={"cohort": cohort})

    def pin_device(self, device_id, release_id):
        return self._req("PATCH", "/api/v1/admin/devices/%s/pin" % device_id,
                         json={"release_id": release_id})

    def rename_device(self, device_id, name):
        """Set the device's display name ('' clears). A label, never identity."""
        return self._req("PATCH", "/api/v1/admin/devices/%s/name" % device_id,
                         json={"name": name})

    def advisories(self, release_id=None, active_only=True, limit=None, offset=None, sort=None,
                   direction=None):
        """The account's CVE findings from SBOM scans (active by default)."""
        params = {"active_only": "true" if active_only else "false"}
        if release_id is not None:
            params["release_id"] = release_id
        return self._req("GET", "/api/v1/admin/advisories",
                         params=self._page(params, limit, offset, sort, direction))

    def scan_advisories(self, release_id=None):
        """Run a scan now: one release, or every release the fleet still runs."""
        body = {} if release_id is None else {"release_id": release_id}
        return self._req("POST", "/api/v1/admin/advisories/scan", json=body)

    def rename_release(self, release_id, name):
        """Set a release's display name ('' clears). A label, never identity."""
        return self._req("PATCH", "/api/v1/admin/releases/%s/name" % release_id,
                         json={"name": name})

    def delete_release(self, release_id):
        """Delete a release's artifacts, to free the account's storage (409 while in use)."""
        return self._req("DELETE", "/api/v1/admin/releases/%s" % release_id)

    def storage(self):
        """``{used_bytes, limit_bytes}``: what the account's releases keep in storage."""
        return self._req("GET", "/api/v1/admin/storage")

    def rename_product(self, product_id, name):
        """Set a product's display name ('' clears; the manifest name shows again)."""
        return self._req("PATCH", "/api/v1/admin/products/%s/name" % product_id,
                         json={"name": name})

    def rename_rollout(self, rollout_id, name):
        """Set a rollout's display name ('' clears). A label, never identity."""
        return self._req("PATCH", "/api/v1/admin/rollouts/%s/name" % rollout_id,
                         json={"name": name})

    def bind_device(self, device_id):
        return self._req("POST", "/api/v1/admin/devices/%s/account" % device_id)

    def release_device(self, device_id):
        """Release a camera the account holds (unclaim it): its registration, binding and fleet
        row go, so another account can register it. Its data stays."""
        return self._req("DELETE", "/api/v1/admin/devices/%s/registration" % device_id)

    def unclaimed(self, limit: int = 50, offset: int = 0):
        """Boards checking in under the account that it hasn't claimed, most recent first."""
        return self._req("GET", "/api/v1/admin/unclaimed",
                         params={"limit": limit, "offset": offset})

    def forget_device(self, device_id, keep_data: bool = False):
        """Remove a device from the fleet -- the install ended -- and, unless ``keep_data``,
        erase what it stored in the datalake. Its install history and the audit log stay;
        a camera that checks in again enrols as a new device."""
        return self._req("DELETE", "/api/v1/admin/devices/%s" % device_id,
                         params={"keep_data": "true"} if keep_data else None)

    def declare_product(self, product_id, display_name=""):
        """Create a product for this account before anything is published to it, so it can
        be named and have cameras bound to it first. Idempotent."""
        return self._req("POST", "/api/v1/admin/products",
                         json={"product_id": int(product_id), "display_name": display_name})

    def create_account(self, name, client_ref=None):
        """Create a tenant account and its first admin token.

        ``client_ref`` is your own id for the account. Pass it and the call is safe to
        retry: the same reference returns the account you already made (``created:
        false``, no token) rather than a second one."""
        body = {"name": name}
        if client_ref:
            body["client_ref"] = client_ref
        return self._req("POST", "/api/v1/admin/accounts", json=body)

    def list_accounts(self, q: str | None = None, limit=None, offset=None, active=None):
        params = {"q": q} if q else {}
        if active is not None:
            params["active"] = "true" if active else "false"
        return self._req("GET", "/api/v1/admin/accounts",
                         params=self._page(params, limit, offset, None, None))

    def account(self, account_id: str):
        """One account's directory row (counts included), without listing them all."""
        return self._req("GET", f"/api/v1/admin/accounts/{account_id}")

    def lookup_devices(self, q: str, limit=None, offset=None):
        """(server root) a camera anywhere on the server, by a fragment of its id or name."""
        return self._req("GET", "/api/v1/admin/devices/lookup",
                         params=self._page({"q": q}, limit, offset, None, None))

    def rename_account(self, account_id, name):
        return self._req("PATCH", "/api/v1/admin/accounts/%s" % account_id, json={"name": name})

    def deactivate_account(self, account_id):
        return self._req("POST", "/api/v1/admin/accounts/%s/deactivate" % account_id)

    def delete_account(self, account_id):
        """Hard-delete a DEACTIVATED account and everything it owned (server root only; an
        active account is refused with 409)."""
        return self._req("DELETE", "/api/v1/admin/accounts/%s" % account_id)

    def activate_account(self, account_id):
        return self._req("POST", "/api/v1/admin/accounts/%s/activate" % account_id)

    def issue_token(self, account_id, name, scopes=None, actor=None, products=None):
        """``actor``: the person this is done for, recorded as the audit actor (an operator
        acting on someone's behalf); omitted, the token's own name is the actor.

        ``products``: limit the token to these product ids. ``scopes`` says what it may
        do; this says what it may do it to."""
        body = {"name": name}
        if scopes is not None:
            body["scopes"] = scopes
        if products:
            body["products"] = [int(p) for p in products]
        if actor:
            body["actor"] = actor
        return self._req("POST", "/api/v1/admin/accounts/%s/tokens" % account_id, json=body)

    def list_account_tokens(self, account_id):
        return self._req("GET", "/api/v1/admin/accounts/%s/tokens" % account_id)

    def revoke_token(self, token_hash, actor=None):
        return self._req("POST", "/api/v1/admin/tokens/%s/revoke" % token_hash,
                         **({"json": {"actor": actor}} if actor else {}))

    def rotate_token(self, token_hash, actor=None):
        return self._req("POST", "/api/v1/admin/tokens/%s/rotate" % token_hash,
                         **({"json": {"actor": actor}} if actor else {}))

    def pin_cohort(self, product_id, cohort, release_id):
        return self._req("POST", "/api/v1/admin/cohorts/pin",
                         json={"product_id": product_id, "cohort": cohort, "release_id": release_id})

    def activity(self, limit=6, action_not=None):
        params = {"limit": limit}
        if action_not is not None:
            params["action_not"] = action_not
        return self._req("GET", "/api/v1/admin/activity", params=params)

    def installs(self, days=14, product_id=None):
        params = {"days": days}
        if product_id is not None:
            params["product_id"] = product_id
        return self._req("GET", "/api/v1/admin/fleet/installs", params=params)

    def fleet(self, product_id=None, cohort=None, totals=False):
        params = {}
        if product_id is not None:
            params["product_id"] = product_id
        if cohort is not None:
            params["cohort"] = cohort
        if totals:
            params["totals"] = "true"
        return self._req("GET", "/api/v1/admin/fleet", params=params)

    def devices(self, product_id=None, cohort=None, limit=None, offset=None, sort=None,
                direction=None, q=None, cohort_not=None, version=None,
                older_than_release=None, fell_back=False, unconfirmed=False,
                not_seen_since=None, seen_since=None, behind=False, up_to_date=False,
                installed_on=None, failed_on=None):
        params = {}
        if fell_back:
            params["fell_back"] = "true"
        if unconfirmed:
            params["unconfirmed"] = "true"
        if not_seen_since is not None:
            params["not_seen_since"] = not_seen_since
        if seen_since is not None:
            params["seen_since"] = seen_since
        if behind:
            params["behind"] = "true"
        if up_to_date:
            params["up_to_date"] = "true"
        if installed_on is not None:
            params["installed_on"] = installed_on
        if failed_on is not None:
            params["failed_on"] = failed_on
        if version is not None:
            params["version"] = version
        if older_than_release is not None:
            params["older_than_release"] = older_than_release
        if product_id is not None:
            params["product_id"] = product_id
        if cohort is not None:
            params["cohort"] = cohort
        if q:
            params["q"] = q
        if cohort_not is not None:
            params["cohort_not"] = cohort_not
        self._page(params, limit, offset, sort, direction)
        return self._req("GET", "/api/v1/admin/devices", params=params)

    def releases(self, product_id=None, limit=None, offset=None, sort=None, direction=None):
        params = {}
        if product_id is not None:
            params["product_id"] = product_id
        return self._req("GET", "/api/v1/admin/releases",
                         params=self._page(params, limit, offset, sort, direction))

    def viewer_grant(self, device_id: str):
        """A short-lived read credential for one device: the live relay's watch token and,
        when the server has a datalake, the datalake's own viewer token plus the URLs it
        opens (topics, logs, series). The ONLY way to read device data with an admin
        token: the datalake never accepts admin tokens itself."""
        return self._req("POST", "/api/v1/admin/devices/%s/viewer-grant" % device_id)

    def product_grant(self, product_id):
        """A short-lived read credential for a product's data across all its devices: the
        datalake's product viewer token plus the topics/series URLs it opens."""
        return self._req("POST", "/api/v1/admin/products/%s/viewer-grant" % product_id)

    def _lake(self, device_id=None, product_id=None) -> dict:
        grant = (self.product_grant(product_id) if product_id is not None
                 else self.viewer_grant(device_id))
        lake = grant.get("datalake")
        if not lake:
            raise ClientError("the server has no datalake configured: nothing to read", exit_code=1)
        return lake

    def _lake_get(self, url: str, token: str, params=None):
        """A datalake read: an absolute URL from the grant, under the grant's own token."""
        resp = self._client.request("GET", url, headers={"Authorization": "Bearer " + token},
                                    params=params or {})
        if resp.status_code >= 400:
            raise ClientError("GET %s -> %d: %s" % (url, resp.status_code, _detail(resp)),
                              exit_code=1)
        return resp.json()

    def data_topics(self, device_id=None, product_id=None):
        """The device's topics with their fields (typed from the records' JSON) and latest
        values -- or, with ``product_id``, the same across every device of the product
        (``latest`` is the fleet's reading, ``spread`` its min/max/devices)."""
        lake = self._lake(device_id, product_id)
        return self._lake_get(lake["topics_url"], lake["token"])

    def data_logs(self, device_id: str, topic: str = "console", sid=None, before_seq=None,
                  limit: int = 200, until=None):
        """A page of a text topic's records, newest session by default; ``before_seq`` pages
        back within the session (``next_before_seq`` in the answer). ``until`` (epoch seconds,
        without ``sid``) jumps back in time: the page ends at what had arrived by then."""
        lake = self._lake(device_id)
        params = {"limit": limit}
        if sid is not None:
            params["sid"] = sid
        if before_seq is not None:
            params["before_seq"] = before_seq
        if until is not None:
            params["until"] = until
        return self._lake_get("%s/%s" % (lake["logs_url"], topic), lake["token"], params)

    def data_usage(self):
        """The account's datalake reading: stored bytes, today's uploads against the daily
        quota, the uploads it refused today, and the retention window."""
        return self._req("GET", "/api/v1/admin/data/usage")

    def data_window(self, device_id: str, topic: str = "console", since=None, until=None,
                    limit: int = 5000):
        """A text topic's records between two moments, oldest first, across reboots, in one read
        (the datalake defaults ``until`` to now and ``since`` to a day before it); ``truncated``
        when the window held more than ``limit``, which keeps the newest."""
        lake = self._lake(device_id)
        params = {"limit": limit}
        if since is not None:
            params["since"] = since
        if until is not None:
            params["until"] = until
        return self._lake_get("%s/%s/window" % (lake["logs_url"], topic), lake["token"], params)

    def data_series(self, device_id=None, topic: str = "", field: str = "", since=None,
                    until=None, buckets: int = 200, product_id=None):
        """A numeric field downsampled into time buckets (min/avg/max/n each), over the
        topic's whole span or ``since``..``until`` (epoch seconds); with ``product_id``
        the buckets pool every device of the product."""
        lake = self._lake(device_id, product_id)
        params = {"field": field, "buckets": buckets}
        if since is not None:
            params["since"] = since
        if until is not None:
            params["until"] = until
        return self._lake_get("%s/%s" % (lake["series_url"], topic), lake["token"], params)

    def dashboard(self, quiet_hours=None):
        """Every count an overview page shows, in one read: fleet size and adoption, quiet,
        fell-back and mid-trial devices, active and failure-paused rollouts, advisories, and
        devices the plan's limit refused. ``quiet_hours`` (server default 2) sets "quiet"."""
        params = {} if quiet_hours is None else {"quiet_hours": quiet_hours}
        return self._req("GET", "/api/v1/admin/dashboard", params=params)

    def device_registration(self, device_id: str):
        """A claimed camera's registration: its identity key, the desk that registered it, its
        last signed check-in and the check-ins refused since."""
        return self._req("GET", "/api/v1/admin/devices/%s/registration" % device_id)

    def device_neighbors(self, device_id: str):
        """The devices before and after this one in its product's device order, with its
        position and the product's device count."""
        return self._req("GET", "/api/v1/admin/devices/%s/neighbors" % device_id)

    def device(self, device_id: str):
        """One device. The detail read behind a UI's device page -- `devices()` can only page a
        list, which is a lot of requests to answer "show me this one"."""
        return self._req("GET", "/api/v1/admin/devices/%s" % device_id)

    def release_coverage(self, release_id: str):
        """Where a release stands in its product's fleet: adoption, the fleet bases below it no
        delta covers, and the cohorts pinned to it."""
        return self._req("GET", "/api/v1/admin/releases/%s/coverage" % release_id)

    def release(self, release_id: str):
        """One release, same reasoning as `device()`."""
        return self._req("GET", "/api/v1/admin/releases/%s" % release_id)

    def audit(self, since: int = 0, entity_id: str | None = None, limit=None, offset=None,
              sort=None, direction=None, action_not=None, action=None,
              account_id: str | None = None, all_accounts: bool = False):
        params = {"since": since}
        if entity_id is not None:
            params["entity_id"] = entity_id
        if account_id is not None:                 # (server root) one account's log
            params["account_id"] = account_id
        if all_accounts:                            # (server root) every account's log
            params["all"] = "true"
        if action is not None:
            params["action"] = action
        if action_not is not None:
            params["action_not"] = action_not
        return self._req("GET", "/api/v1/admin/audit",
                         params=self._page(params, limit, offset, sort, direction))
