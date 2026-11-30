"""Webhooks: the audit log's push side.

Every audit entry is an event. An account subscribes an HTTPS endpoint to some of them;
the store queues one delivery per matching entry as the entry is written, and this
module sends them: a JSON body signed with the endpoint's secret, retried on a fixed
backoff, dead after the last attempt, and the endpoint disabled after too many dead
deliveries in a row. At-least-once, in audit order per endpoint as far as retries allow;
a consumer dedupes on the event id and can always reconcile from `GET /audit?since=`.

What is deliberately not here: response bodies (only the status code is kept), any
secret or token in a payload, and delivery to private addresses unless a self-host
says so -- an endpoint URL is customer input, and a server that will POST to anything
it is told to is a proxy into its own network.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import socket
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

# The event catalogue: every audit action a subscriber may name, and what it means.
# Actions not listed here still flow (a subscription to "*" or a family gets them) --
# this is the documented, stable set.
#
# A site in front of this server that translates these descriptions holds its own copy of
# the table, compared against this one by a test. A new event here needs its entry there
# before that site takes this server, or its build fails.
EVENTS = {
    "device.enrolled": "a camera checked in for the first time under the account",
    "device.refused": "a new camera was turned away at the account's device limit",
    "device.fallback": "a camera booted its previous image after a failed update",
    "device.boot": "a camera's boot stub recorded a boot that was not an ordinary one: an "
                   "install, a slot refused, a repair from the other slot",
    "device.bind": "a camera was bound to the account by an operator",
    "device.forget": "a camera was removed from the fleet (its data with it)",
    "device.rename": "a camera's display name changed",
    "device.pin": "a camera was pinned to a release, or unpinned",
    "device.registered": "a camera's keys were registered to the account: it was claimed",
    "device.rekeyed": "a registered camera's keys were replaced (it was reflashed and registered again)",
    "device.register_refused": "a registration was refused: why is in the event",
    "device.released": "a camera was released: its registration, binding and fleet row went",
    "device.checkin_refused": "a camera's check-in signature didn't verify (at most once a day)",
    "device.product_mismatch": "a camera reported a product the account had not sent it to: it is filed under that product",
    "desk_key.put": "a desk key was added, renewed or revoked",
    "install.failed": "a camera reported an install that failed",
    "release.publish": "a release was published",
    "release.rename": "a release's display name changed",
    "rollout.create": "a rollout started",
    "rollout.update": "a rollout was raised, paused, resumed or its failure limit changed",
    "rollout.autopause": "a rollout paused itself at its failure limit",
    "rollout.autoraise": "a ramping rollout raised itself to its next stage",
    "rollout.stop": "a rollout was stopped for good",
    "rollout.superseded": "a rollout was replaced by a newer one for the same cohort",
    "rollout.rename": "a rollout's display name changed",
    "cohort.create": "a cohort was declared",
    "cohort.assign": "devices moved into a cohort",
    "cohort.pin": "a cohort was pinned to a release, or unpinned",
    "cohort.rename": "a cohort was renamed",
    "cohort.delete": "a cohort was deleted",
    "product.create": "a product was declared",
    "product.rename": "a product's display name changed",
    "advisory.found": "a security advisory was found for a release the fleet runs",
    "advisory.cleared": "a security advisory stopped applying: a scan no longer reports it, "
                        "or no camera runs the release any more",
    "account.limit": "the account's device limit changed",
    "account.rename": "the account was renamed",
    "account.activate": "the account was re-enabled",
    "account.deactivate": "the account was deactivated",
    "token.revoke": "an API token was revoked",
    "webhook.create": "a webhook endpoint was added",
    "webhook.update": "a webhook endpoint was changed",
    "webhook.delete": "a webhook endpoint was removed",
    "webhook.disabled": "a webhook endpoint was disabled after failing too many times in a row",
    "webhook.ping": "a test event, sent on request",
}

# Attempt n waits BACKOFF[n-1] before the next; after the last, the delivery is dead.
BACKOFF_S = (60, 300, 1800, 7200, 43200, 86400)
MAX_ATTEMPTS = len(BACKOFF_S) + 1
DISABLE_AFTER = 50                 # consecutive failed attempts before the endpoint is switched off
DELIVERY_KEEP_S = 30 * 86400      # a finished delivery's record is kept this long
MAX_ENDPOINTS = 20                 # per account


class WebhookError(Exception):
    """A URL the server will not deliver to; the message says why."""


def sign(secret: str, ts: int, body: bytes) -> str:
    """``t=<ts>,v1=<hex>``: HMAC-SHA256 over ``<ts>.<body>``, the Stripe shape, so a receiver
    can reject replays older than it likes."""
    mac = hmac.new(secret.encode(), b"%d." % ts + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


# IPv6 ranges that are a wrapper around an IPv4 address and that `is_global` calls public:
# NAT64 (a gateway forwards them to the IPv4 inside, private or not) and the old
# IPv4-compatible form.
_V4_WRAPPERS = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("::/96"))


def _public(addr) -> bool:
    """Whether ``addr`` is somewhere on the public internet. `is_global`, and not a list of
    the private kinds: a list missed 100.64.0.0/10, the carrier-grade NAT range overlay
    networks hand out."""
    if addr.version == 6 and any(addr in net for net in _V4_WRAPPERS):
        return False
    return addr.is_global and not addr.is_multicast


def check_url(url: str, *, allow_private: bool = False, resolve=None) -> str:
    """The endpoint URL, or a WebhookError. HTTPS only (HTTP is allowed to loopback for a
    self-host that opted in); the host must resolve, and to no private, loopback,
    link-local or multicast address unless private delivery is allowed."""
    parts = urlsplit(url.strip())
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise WebhookError("the URL must be https://host/path")
    if parts.scheme == "http" and not allow_private:
        raise WebhookError("the URL must use https")
    if parts.username or parts.password:
        raise WebhookError("credentials in the URL are not accepted")
    if len(url) > 2048:
        raise WebhookError("the URL is too long")
    resolve = resolve or socket.getaddrinfo      # looked up at call time, so tests can stub it
    try:
        infos = resolve(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except OSError:
        raise WebhookError("the host does not resolve") from None
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if not allow_private and not _public(addr):
            raise WebhookError("the host resolves to a private address")
    return url.strip()


def pinned(url: str, *, allow_private: bool = False, resolve=None) -> tuple[str, str, str]:
    """``(url, host header, server name)`` to deliver ``url`` with: the same URL with its
    host swapped for ONE address the name resolves to now, checked as :func:`check_url`
    checks it. Connecting to that address, and not to the name, is what closes the gap
    between the check and the connection: a name resolved twice can answer public the first
    time and private the second. The TLS handshake still asks for, and verifies, the name."""
    check_url(url, allow_private=allow_private, resolve=resolve)
    parts = urlsplit(url.strip())
    resolve = resolve or socket.getaddrinfo
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        addrs = [info[4][0] for info in resolve(parts.hostname, port)]
    except OSError:
        raise WebhookError("the host does not resolve") from None
    for a in addrs:                                 # again: this is the lookup that is USED
        if not allow_private and not _public(ipaddress.ip_address(a)):
            raise WebhookError("the host resolves to a private address")
    if not addrs:
        raise WebhookError("the host does not resolve")
    ip = addrs[0]
    literal = "[%s]" % ip if ":" in ip else ip
    netloc = literal if parts.port is None else "%s:%d" % (literal, parts.port)
    host = parts.hostname if parts.port is None else "%s:%d" % (parts.hostname, parts.port)
    return parts._replace(netloc=netloc).geturl(), host, parts.hostname


def payload_for(hook: dict, entry: dict, delivery: dict) -> dict:
    """What a receiver gets: the audit entry, as the log holds it, plus how it got there."""
    return {
        "id": f"evt_{entry['seq']}",
        "type": entry["action"],
        "account_id": entry.get("account_id") or "",
        "time": entry["ts"],
        "actor": entry.get("actor") or "",
        "entity": {"type": entry.get("entity_type"), "id": entry.get("entity_id")},
        "product_id": entry.get("product_id"),
        "data": entry.get("data") or {},
        "seq": entry["seq"],
        "delivery": {"id": delivery["delivery_id"], "attempt": delivery["attempt"] + 1,
                     "webhook_id": hook["webhook_id"]},
    }


class _Deadline:
    """Ends a send still going after ``seconds``. The client's timeout is per read, so an endpoint
    that sends its status line a byte at a time, each inside it, held the one delivery worker for
    hours -- every account's deliveries waiting behind it. At the deadline the socket under the
    send is shut, and the blocked read fails like any transport failure. ``trace`` is the
    httpcore trace extension that hands over the connection as it is made."""

    def __init__(self, seconds: float):
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True
        self._stream = None
        self.expired = False

    def trace(self, event: str, info: dict) -> None:
        if event in ("connection.connect_tcp.complete", "connection.start_tls.complete"):
            self._stream = info.get("return_value")      # TLS wraps (detaches) the plain one
            if self.expired:                             # the deadline passed while connecting
                self._cut()

    def __enter__(self):
        self._timer.start()
        return self

    def __exit__(self, *exc):
        self._timer.cancel()
        return False

    def _expire(self) -> None:
        self.expired = True
        self._cut()

    def _cut(self) -> None:
        """Make the send's next read fail, and wake the one blocked now. Both are needed: the
        shutdown wakes a read with nothing to come, but Linux still delivers data that arrives
        after a SHUT_RD, so against an endpoint that keeps dripping the blocked read returns
        its next byte and the send went on -- the read after it is the one that fails."""
        stream = self._stream
        if stream is None:
            return

        def refuse(*_args, **_kwargs):
            import httpcore
            raise httpcore.ReadError("the send passed its deadline")
        stream.read = refuse
        sock = stream.get_extra_info("socket")
        if sock is not None:
            try:
                # the plain socket's shutdown: an SSLSocket's own drops its TLS state under
                # the thread still reading it
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass                               # already closed: the send has ended


DEADLINE_FACTOR = 2                # a whole send (connect, TLS, request, status) gets this many
#                                    of the per-read timeouts before its socket is shut


class Deliverer:
    """Sends what the store has queued. ``run_once`` is what the worker thread and the
    tests call; ``http`` is any object with ``post(url, content=, headers=, timeout=)``."""

    def __init__(self, metastore, settings, http=None):
        self._ms = metastore
        self._settings = settings
        self._http = http
        self._pruned_at = 0.0

    def _client(self):
        if self._http is None:                     # pragma: no cover - wired in prod only
            import httpx
            # NO CONNECTION REUSE. A delivery goes to an ADDRESS, with the endpoint's name as
            # the TLS server name; the pool keys a connection by the address alone, so a kept
            # connection made (and its certificate checked) for one name would carry the next
            # delivery to another name at the same address.
            self._http = httpx.Client(timeout=self._settings.webhook_timeout_s,
                                      follow_redirects=False, trust_env=False,
                                      limits=httpx.Limits(max_keepalive_connections=0))
        return self._http

    def run_once(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        sent = failed = dead = 0
        if now - self._pruned_at >= 3600:
            self._pruned_at = now
            self._ms.prune_deliveries(datetime.fromtimestamp(
                now - DELIVERY_KEEP_S, timezone.utc).isoformat())
        for d in self._ms.claim_due_deliveries(now):
            hook = self._ms.get_webhook(d["webhook_id"])
            if hook is None or not hook["active"]:
                self._ms.finish_delivery(d["delivery_id"], status="dead", attempt=d["attempt"],
                                         code=None, error="endpoint gone or disabled", next_at=now)
                dead += 1
                continue
            entry = self._ms.get_audit_entry(d["audit_seq"])
            if entry is None:                      # pragma: no cover - the log is append-only
                self._ms.finish_delivery(d["delivery_id"], status="dead", attempt=d["attempt"],
                                         code=None, error="audit entry missing", next_at=now)
                dead += 1
                continue
            body = json.dumps(payload_for(hook, entry, d), separators=(",", ":"), sort_keys=True).encode()
            ts = int(now)
            headers = {"Content-Type": "application/json",
                       "User-Agent": "openmv-ota-webhooks/1",
                       "X-OpenMV-Event": entry["action"],
                       "X-OpenMV-Event-Id": f"evt_{entry['seq']}",
                       "X-OpenMV-Delivery": d["delivery_id"],
                       "X-OpenMV-Attempt": str(d["attempt"] + 1),
                       "X-OpenMV-Signature": sign(hook["secret"], ts, body)}
            code, error, deadline = None, "", None
            try:
                # Resolved and checked at every send, not only when the endpoint was saved (a
                # name that pointed somewhere public then can point inside the network now),
                # and the connection goes to the address that was checked.
                url, host, name = pinned(hook["url"],
                                         allow_private=self._settings.webhook_allow_private)
                # The STATUS and nothing after it: the endpoint's answer is never read. Read
                # whole (and inflated: the client asks for gzip unless told otherwise) it was
                # as much memory as the endpoint cared to send, in the server's own process.
                deadline = _Deadline(self._settings.webhook_timeout_s * DEADLINE_FACTOR)
                with deadline, self._client().stream(
                        "POST", url, content=body,
                        headers=dict(headers, Host=host, Connection="close",
                                     **{"Accept-Encoding": "identity"}),
                        timeout=self._settings.webhook_timeout_s,
                        extensions={"sni_hostname": name, "trace": deadline.trace}) as r:
                    code = r.status_code
                if not 200 <= code < 300:
                    error = f"HTTP {code}"
            except WebhookError as e:
                error = str(e)
            except Exception as e:                 # noqa: BLE001 - any transport failure is a retry
                # The kind of failure and no more: the transport's own message names hosts
                # and ports, and the account that owns the endpoint reads this back.
                error = type(e).__name__
                if deadline is not None and deadline.expired:
                    error = "no answer within %d s" % (self._settings.webhook_timeout_s
                                                       * DEADLINE_FACTOR)
            attempt = d["attempt"] + 1
            if not error:
                self._ms.finish_delivery(d["delivery_id"], status="delivered", attempt=attempt,
                                         code=code, error="", next_at=now)
                self._ms.note_webhook_result(hook["webhook_id"], ok=True, code=code)
                sent += 1
                continue
            failures = self._ms.note_webhook_result(hook["webhook_id"], ok=False, code=code)
            if attempt >= MAX_ATTEMPTS:
                self._ms.finish_delivery(d["delivery_id"], status="dead", attempt=attempt,
                                         code=code, error=error, next_at=now)
                dead += 1
            else:
                self._ms.finish_delivery(d["delivery_id"], status="pending", attempt=attempt,
                                         code=code, error=error, next_at=now + BACKOFF_S[attempt - 1])
                failed += 1
            if failures >= DISABLE_AFTER:
                self._ms.disable_webhook(hook["webhook_id"],
                                         f"{failures} consecutive failed deliveries")
                self._ms.append_audit(actor="webhooks", action="webhook.disabled",
                                      entity_type="webhook", entity_id=hook["webhook_id"],
                                      data={"failures": failures, "last_error": error},
                                      account_id=hook["account_id"])
        return {"sent": sent, "failed": failed, "dead": dead}
