"""Response schemas for the admin + device API — **documentation, not enforcement**.

Every operation used to describe its 200 as an untyped object, so ``/openapi.json`` said
nothing about what comes back: ``/docs`` showed request bodies and blank responses, and anyone
generating a client from the spec got ``Any`` from every call. These models fill that in.

**They are attached with ``responses={200: {"model": X}}``, deliberately NOT ``response_model``.**
That distinction is the whole design here:

* ``response_model`` *filters* — FastAPI drops any field the model does not declare. Our rows
  come back from ``SELECT *`` through the metastore, so a model that lags a migration by one
  column would make that column **silently vanish from the API**. Silent truncation is exactly
  the failure this API has been burned by before, and a schema is not worth introducing it.
* ``responses={200: ...}`` only *documents*. The wire bytes are untouched, so a field this file
  forgets is still delivered; the cost of being wrong here is an incomplete doc, not lost data.

So: rows below are ``extra="allow"`` and their fields optional. The models describe the shape a
consumer can rely on, and stay quiet about anything they do not know. When the shapes have
settled and there is a test proving model-vs-store parity, tightening to ``response_model`` is
a deliberate follow-up — not something to drift into.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class _Row(BaseModel):
    """A store row. Open by construction — see the module docstring."""

    model_config = ConfigDict(extra="allow")


class ErrorDetail(BaseModel):
    """Every non-2xx answer except a 422: ``detail`` says what was wrong, for a person."""

    detail: Any = ""


# --- rows -------------------------------------------------------------------------------------

class Account(_Row):
    account_id: str = ""
    name: str = ""
    created_at: str = ""
    active: int = 1
    device_limit: int | None = None
    client_ref: str | None = None
    devices: int = 0                 # registered devices
    releases: int = 0
    active_rollouts: int = 0
    last_seen: str | None = None     # the newest device check-in, or None
    """Max registered devices (an entitlement set by the operator); null = unlimited."""


class TokenInfo(_Row):
    """A token's METADATA. The secret itself is returned exactly once, by issue/rotate."""

    token_hash: str = ""
    name: str = ""
    scopes: str | list[str] = ""
    products: list[int] = []
    """The product ids this token is limited to; empty is the whole account."""
    created_at: str = ""
    revoked: int = 0
    account_id: str = ""


class Release(_Row):
    release_id: str = ""
    product_id: int = 0
    product_id_str: str = ""
    """The same id as a string. JSON numbers are doubles in JavaScript, so a 63-bit
    id loses precision in JSON.parse -- silently. Read this one from JS."""
    product: str = ""
    version: str = ""
    payload_version: int = 0
    min_platform_version: int = 0
    min_stub: int = 0
    """The oldest boot stub that can install this release's image (``0`` = no stub
    involved). The server offers the release only to cameras whose ``stub_version`` meets
    it; the camera refuses it before any download if offered anyway."""
    firmware: bool = False
    """Whether the image carries the firmware too (a component the boot stub installs), or
    the app alone. Spelled out from ``min_stub`` by the API: a stub floor is set only when a
    firmware component rides along."""
    image_sha256: str = ""
    image_size: int = 0
    representations: Any = None
    key_id: int | None = None
    uploaded_by: str = ""
    uploaded_at: str = ""
    account_id: str = ""
    dev: int = 0
    display_name: str = ""


class Rollout(_Row):
    rollout_id: str = ""
    release_id: str = ""
    product_id: int = 0
    product_id_str: str = ""
    """The same id as a string. JSON numbers are doubles in JavaScript, so a 63-bit
    id loses precision in JSON.parse -- silently. Read this one from JS."""
    cohort: str = ""
    percent: float = 0.0
    cohort_devices: int = 0
    up_to_date: int = 0
    """Of those, the devices running this rollout's release or newer -- its real progress."""
    pause_reason: str | None = None
    """Why it is paused: ``operator``, ``superseded`` (a newer rollout took its cohort) or
    ``failure_limit`` (auto-paused); None while active or stopped."""
    """Devices in this rollout's (product, cohort) right now -- the audience its percent
    applies to. Computed live on list reads; cohort membership shifts under the rollout."""
    state: str = ""
    failure_threshold: float = 0.0
    attempted: int = 0
    updated: int = 0
    failures: int = 0
    created_at: str = ""
    updated_at: str = ""
    account_id: str = ""


class Device(_Row):
    device_id: str = ""
    product_id: int = 0
    product_id_str: str = ""
    """The same id as a string. JSON numbers are doubles in JavaScript, so a 63-bit
    id loses precision in JSON.parse -- silently. Read this one from JS."""
    board: str | None = None
    """``null`` = the camera did not say (a check-in's ``board``, ``app_version``, ``slot``
    and ``representation`` are all optional), as for the fields below."""
    cohort: str = ""
    current_version: str | None = None
    current_payload_version: int = 0
    slot: str | None = None
    representation: str | None = None
    fallback_reason: str | None = None
    confirmed: int = 0
    last_offered_release_id: str | None = None
    first_seen: str = ""
    last_seen: str = ""
    pinned_release_id: str | None = None
    account_id: str = ""
    publish_seq: int = 0
    """The running image's account publish counter, as the camera last reported it."""
    orders_by_seq: int = 0
    """1 when this camera orders images by ``publish_seq`` rather than ``payload_version``
    -- its firmware's product_id is 0, so it can be moved between products."""
    fallback_payload_version: int | None = None
    fallback_version: str | None = None
    """Decoded from ``fallback_payload_version`` by the API, so a reader need not unpack the
    uint32 the device reports. ``null`` when the device did not say — deliberately distinct
    from a device that reported no fallback."""
    body_sha256: str | None = None
    """The RUNNING slot's exact bytes (its trailer's body_sha256, hex) as the device reported
    them. A delta base matches by version AND these bytes; ``null`` = the device did not say."""
    stub_version: int | None = None
    """The boot stub that installed and chose this camera's running firmware, as the camera
    last reported it. A stub never updates itself, so the fleet carries mixed versions forever,
    and a release reaches only the cameras whose stub meets its ``min_stub``. ``null`` = a board
    with no stub, or a camera that did not say."""
    stub_reason: str | None = None
    """Why the stub installed what is running: ``normal``, ``trial``, ``reverted`` (the other
    slot failed its trial) or ``reinstalled`` (the firmware area was corrupt). ``null`` with
    ``stub_version``."""
    firmware_updates: bool | None = None
    """Whether a firmware release will ever reach this camera over the air: its board has a
    boot stub. Read off the board table by the API, not reported by the camera. ``false`` on
    the discontinued M4/M7/H7, whose releases carry the app alone; ``null`` for a board the
    table does not know."""


class FleetBase(_Row):
    payload_version: int = 0
    version: str = ""
    """Decoded from ``payload_version`` by the API."""
    body_sha256: str = ""
    """"" = devices that did not report a sha (pre-sha payloads) — they can only take full
    images, so a delta plan need not cover them."""
    devices: int = 0


class FleetBases(BaseModel):
    bases: list[FleetBase] = []


class RampPresets(BaseModel):
    presets: dict[str, list[dict]]
    """Each named ramp's stages (``percent``, ``min_soak`` seconds, ``min_attempted``), as a
    rollout created with ``ramp: <name>`` declares them."""


class ReleaseCoverage(BaseModel):
    """Where a release stands in its product's fleet."""
    release_id: str
    adoption: dict[str, int]
    """``on``: the product's devices running this release (by payload version); ``total``:
    the product's devices."""
    uncovered_bases: list[FleetBase] = []
    """Fleet bases BELOW this release that no delta of it was built from (exact bytes): a
    device on one downloads the full image. Bases at or above it never take it
    (anti-rollback), so they are not listed."""
    pinned_cohorts: list[str] = []
    """Cohorts pinned to this release."""


class InstallDay(BaseModel):
    """One UTC day of the install series. Every day in the window is present, zero
    included, so a caller draws the series without inventing the gaps."""

    day: str = ""
    """The UTC date, ``YYYY-MM-DD``."""
    installed: int = 0
    failed: int = 0


class InstallDays(BaseModel):
    days: list[InstallDay] = []
    """Oldest first."""
    installed: int = 0
    failed: int = 0
    """Totals over the whole window."""


class Cohort(_Row):
    cohort: str = ""
    devices: int = 0
    by_product: dict[str, int] = {}
    """Device counts per product id within the cohort (JSON object keys are strings) --
    a cohort name spans products, and targeting is always (product, cohort)."""
    pins: dict[str, str] = {}
    """Release id the cohort is pinned to, per product id -- devices there stay on it
    and rollouts don't move them. Absent product = not pinned."""


class ActivityEvent(_Row):
    """The newest event of one (action, actor) pair, with how many times that pair
    appears in the log. An overview draws a fixed number of these; a burst of one act
    is one row carrying its count, not the whole panel."""

    seq: int = 0
    ts: str = ""
    actor: str = ""
    action: str = ""
    entity_type: str = ""
    entity_id: str = ""
    data: Any = None
    count: int = 0
    """Occurrences of this (action, actor) in the log."""


class ActivityList(BaseModel):
    events: list[ActivityEvent] = []
    """Newest group first."""


class AuditEvent(_Row):
    seq: int = 0
    ts: str = ""
    actor: str = ""
    action: str = ""
    entity_type: str = ""
    entity_id: str = ""
    data: Any = None
    product_id: int | None = None
    """The product this happened to, where there is one -- account-level acts (tokens,
    limits) have none. It is what a product-limited credential's history is filtered by, so
    the hash chain covers it, as it covers the account: refiling an entry under another
    product or account breaks the chain."""
    prev_hash: str = ""
    entry_hash: str = ""
    account_id: str = ""


# --- collections ------------------------------------------------------------------------------
# `total` is the count the page was drawn from, so a FULL page can be told apart from a
# TRUNCATED list; it is account-scoped like the rows, and never discloses another tenant's size.

class AccountLimited(BaseModel):
    account_id: str
    device_limit: int | None = None
    devices: int = 0
    """Registered devices right now, so the caller sees headroom (or the overrun)."""


class AccountList(BaseModel):
    accounts: list[Account]
    total: int                       # what the filter matched, not the page


class TokenList(BaseModel):
    tokens: list[TokenInfo]


class ReleaseList(BaseModel):
    releases: list[Release]
    total: int


class RolloutRow(_Row):
    """A list row: just enough to find and recognize a rollout. Everything else --
    policy, timestamps, counters, the derived score -- is the /status read."""

    rollout_id: str = ""
    release_id: str = ""
    product_id: int = 0
    product_id_str: str = ""
    """The same id as a string. JSON numbers are doubles in JavaScript, so a 63-bit
    id loses precision in JSON.parse -- silently. Read this one from JS."""
    cohort: str = ""
    percent: float = 0.0
    state: str = ""
    cohort_devices: int = 0
    ramp: dict | None = None
    """``{"stage": i, "of": n}`` for a ramping rollout (stage is 0-based); null for manual."""


class RolloutList(BaseModel):
    rollouts: list[RolloutRow]
    total: int


class DeviceList(BaseModel):
    devices: list[Device]
    total: int


class RolloutDevice(Device):
    rollout_state: str
    """Where the device stands against the rollout's release, the first that holds: ``failed``
    (its last boot rejected a slot), ``updated`` (runs the release), ``ahead`` (runs something
    newer, so it never takes this one), ``offered`` (staged by the percent and told so) or
    ``unoffered`` (outside the current offer). By payload version."""


class RolloutDeviceList(BaseModel):
    devices: list[RolloutDevice]
    total: int
    """Rows matching ``q`` and ``state`` (the page's denominator)."""
    states: dict[str, int]
    """Every state's count across the whole audience, ``q`` and ``state`` aside."""


class CohortList(BaseModel):
    cohorts: list[Cohort]
    total: int = 0


class AuditList(BaseModel):
    events: list[AuditEvent]
    total: int = 0


# --- summaries + action results -----------------------------------------------------------------

class ProductFleet(BaseModel):
    """One product's slice of the fleet. ``by_fallback`` is keyed by decoded version,
    with ``"unknown"`` for a device that did not report one (a single-image board)."""

    total: int
    by_version: dict[str, int]
    by_fallback: dict[str, int]
    by_cohort: dict[str, int]
    releases: dict[str, dict] = {}
    """version string -> ``{release_id, display_name}`` for the product's published
    releases (newest when a version was republished): links a running version to its release."""
    fell_back: int
    unconfirmed: int
    up_to_date: int
    """Devices at or past this product's newest release."""
    measured: int
    """The devices that count toward that: `total` once anything is published, 0 while
    nothing is (with no newest release, a device is outside adoption, not behind it)."""


class DataUsage(BaseModel):
    """The account's datalake reading. ``ingested_today`` is what the daily quota measures
    (UTC day; refused batches count too); once it passes ``quota_bytes_per_day`` the datalake
    refuses every upload until midnight UTC, each one counted in ``rejected_today``. A quota
    of 0 means unlimited."""
    stored_bytes: int
    ingested_today: int
    quota_bytes_per_day: int | None
    rejected_today: int
    retention_days: int | None


class DashboardCounts(BaseModel):
    """Every count an overview page shows, from one read. Device counts are the account's (or
    a product-scoped token's products'); ``quiet_hours`` is the line that ``checked_in`` and
    ``quiet`` split the fleet on, echoed back."""
    devices: int
    up_to_date: int
    """Devices at or past their own product's newest release (as ``GET /fleet``)."""
    measured: int
    """Devices whose product has published something: the adoption denominator."""
    checked_in: int
    quiet: int
    fell_back: int
    unconfirmed: int
    products: int
    rollouts_active: int
    rollouts_paused_failure: int
    """Rollouts the server paused because their failures passed the limit."""
    advisories: int
    """Active CVE findings in the account's released software."""
    refused: int
    """Devices the plan's device limit turned away (one audit row per device id)."""
    quiet_hours: float


class FleetSummary(BaseModel):
    """The fleet, structured per product (version strings and cohort composition only
    mean anything within one product). The top level carries the account-wide alarms;
    ``products`` is keyed by product id (JSON object keys are strings)."""

    total: int
    fell_back: int
    unconfirmed: int
    up_to_date: int
    """Account-wide adoption: devices at or past their own product's newest release."""
    measured: int
    """Adoption's denominator: the devices whose product HAS a newest release. Devices in
    a product with nothing published are outside the ratio, never 0% of it."""
    products: dict[str, ProductFleet]
    """Empty when the read asked for `totals`: the counters above are all it returns."""


class AccountCreated(BaseModel):
    account_id: str
    name: str
    token: str | None
    """The account's first admin token. Returned ONCE, here — it is not recoverable.
    ``null`` on a repeated create (see ``created``): the token was handed over on the
    call that made the account, and minting a second one on a retry would leave a live
    credential nobody is tracking."""
    created: bool = True
    """False when this call matched an existing ``client_ref`` and returned that account
    instead of making another."""
    client_ref: str = ""


class AccountNamed(BaseModel):
    account_id: str
    name: str


class AccountActive(_Row):
    account_id: str
    active: bool | int
    tokens_revoked: int | None = None
    """Present on deactivate: how many of the account's tokens were revoked with it."""


class TokenIssued(BaseModel):
    token_hash: str
    name: str
    scopes: list[str]
    account_id: str
    token: str
    """The secret. Returned ONCE, here — store it now; only its hash is kept."""


class TokenRevoked(BaseModel):
    token_hash: str
    revoked: bool


class RolloutCreated(BaseModel):
    rollout_id: str
    product_id: int
    product_id_str: str = ""
    """The same id as a string. JSON numbers are doubles in JavaScript, so a 63-bit
    id loses precision in JSON.parse -- silently. Read this one from JS."""
    cohort: str
    percent: float
    state: str


class RolloutState(BaseModel):
    rollout_id: str
    state: str


class RolloutStatus(BaseModel):
    """The complete single-rollout read: the stored row plus the derived score."""

    rollout_id: str
    release_id: str = ""
    product_id: int = 0
    product_id_str: str = ""
    """The same id as a string. JSON numbers are doubles in JavaScript, so a 63-bit
    id loses precision in JSON.parse -- silently. Read this one from JS."""
    cohort: str = ""
    state: str
    percent: float
    failure_threshold: float = 0.0
    created_at: str = ""
    updated_at: str = ""
    account_id: str = ""
    cohort_devices: int = 0
    """Devices in the rollout's (product, cohort) right now -- its current audience."""
    staged_devices: int = 0
    """The current target: ``round(cohort_devices * percent / 100)``. An estimate --
    membership is a hash, not a list, so the true staged count varies around it."""
    attempted: int
    updated: int
    failures: int
    rates: dict[str, float] | None = None
    """Each counter as a fraction of ``staged_devices`` (keys ``attempted`` /
    ``updated`` / ``failures``); null until anything is staged."""
    reported: dict[str, int]
    """Explicit device reports (``POST /feedback``) for this rollout's release."""
    on_release: int = 0
    """Audience devices on this release OR NEWER -- progress that cannot pass 100%, since a
    device already past the release is done as far as this rollout goes."""
    superseded_by: dict | None = None
    """For a rollout paused as ``superseded``: the one that took its cohort (``rollout_id``,
    ``display_name``). Null otherwise."""
    stages: list[dict] = []
    """The declared ramp (``percent``, ``min_soak`` seconds, ``min_attempted``, optional
    ``max_failure_rate`` per stage); empty for a manual rollout."""
    stage_index: int = 0
    stage_entered_at: str | None = None
    ramp: dict | None = None
    """For a ramping rollout: ``stage``/``of``, the ``current`` and ``next`` stage, and the
    current stage's ``progress`` toward its raise gates (``soaked_s``, ``soak_left_s``,
    ``attempted``, ``attempted_left``, ``failures``, ``failure_rate``, ``max_failure_rate``).
    Null for a manual rollout."""


class CohortDeleted(BaseModel):
    cohort: str
    devices: int
    """Devices returned to __default__."""
    pins: int


class CohortCreated(BaseModel):
    cohort: str
    """The declared label, empty until its first assign."""


class CohortRenamed(BaseModel):
    cohort: str
    """The new label."""
    renamed_from: str
    devices: int
    rollouts: int
    pins: int


class CohortAssigned(BaseModel):
    cohort: str
    assigned: int


class DevicePinned(BaseModel):
    device_id: str
    pinned_release_id: str | None = None


class DeviceBound(BaseModel):
    device_id: str
    account_id: str


class DeskKeyInfo(BaseModel):
    key_id: int
    label: str
    pubkey: str
    expires: str
    revoked: bool
    updated_at: str = ""
    cert: str = ""
    """The desk's certificate (hex), signed by the project's issuer: the chain the server
    checked against the account's pinned roots before recording this key."""
    issuer_cert: str = ""
    """That issuer's own certificate (hex), signed by one of the pinned roots."""
    issuer_revoked: bool = False
    """The account revoked the issuer that certified this key: it registers no camera."""


class DeskKeyList(BaseModel):
    desk_keys: list[DeskKeyInfo]


class IssuerRevoked(BaseModel):
    key_id: int
    pubkey: str
    """The issuer's public key (hex), as its certificate names it."""
    desk_keys: list[int]
    """The account's desk keys that issuer certified: none registers a camera from now on."""


class RootInfo(BaseModel):
    root_id: int
    pubkey: str
    """Uncompressed P-256 point, hex: a root the account's cameras embed."""
    set_at: str = ""


class RootsInfo(BaseModel):
    roots: list[RootInfo]
    """The roots the account is pinned to -- what every desk key must chain to. Empty until
    the project pushed them (`openmv-ota project keys roots push`)."""
    replaced: bool = False
    """On a PUT: whether this write replaced a different pinned set (under a root-signed
    statement) rather than setting the first one or repeating the same one."""


class DeviceRegistered(BaseModel):
    device_id: str
    account_id: str
    fingerprint: str
    """SHA-256 of the identity public key, hex: the camera's key as a person compares it."""
    rekeyed: bool
    """True when this replaced a registration with a different identity key."""


class Registration(BaseModel):
    device_id: str
    fingerprint: str
    identity: str
    exchange: str
    desk_key_id: int
    issued: str
    registered_at: str
    registered_by: str
    record: str
    """The record exactly as the desk signed it."""
    signature: str
    last_signed_at: str | None = None
    """When the camera last checked in with a good signature (null: never yet)."""
    refused_checkins: int = 0
    """Check-ins whose signature didn't verify against this registration."""
    last_refused_at: str | None = None
    last_refusal: str | None = None
    """Why the last one was refused (``bad signature``, ``stale``, ``malformed``, ...)."""


class CohortPinned(BaseModel):
    product_id: int
    product_id_str: str = ""
    """The same id as a string. JSON numbers are doubles in JavaScript, so a 63-bit
    id loses precision in JSON.parse -- silently. Read this one from JS."""
    cohort: str
    release_id: str | None = None


class Advisory(_Row):
    release_id: str = ""
    vuln_id: str = ""
    component: str = ""
    version: str = ""
    severity: str = "unknown"
    summary: str = ""
    first_seen: str = ""
    last_seen: str = ""
    cleared_at: str | None = None
    account_id: str = ""
    release_name: str = ""
    """The release's display name ('' when unnamed) -- a label without a second lookup."""


class AdvisoryList(BaseModel):
    advisories: list[Advisory]
    total: int = 0


class Product(BaseModel):
    product_id: int
    product_id_str: str = ""
    """The same id as a string. JSON numbers are doubles in JavaScript, so a 63-bit
    id loses precision in JSON.parse -- silently. Read this one from JS."""
    product: str | None = None
    """Friendly name from the newest release; None until one is published."""
    """The label to show: the operator's display name, else the newest release's
    manifest name; None until either exists."""
    display_name: str = ""
    """The operator's own label ('' = none set)."""
    manifest_name: str | None = None
    """The product name the newest release's manifest carries."""
    devices: int = 0
    releases: int = 0
    newest_version: str | None = None
    """The newest release's version string; None until one is published."""
    newest_payload_version: int | None = None
    up_to_date: int = 0
    """Devices running the newest release or past it -- the product's adoption in one figure."""


class ProductList(BaseModel):
    products: list[Product]
    total: int = 0


class ProductDeclared(BaseModel):
    product_id: int
    product_id_str: str = ""
    """The same id as a string. JSON numbers are doubles in JavaScript, so a 63-bit
    id loses precision in JSON.parse -- silently. Read this one from JS."""
    display_name: str
    created: bool = True
    """False when the product was already known to this account."""


class Webhook(BaseModel):
    webhook_id: str
    url: str
    events: list[str]
    """Subscribed event types: exact (`rollout.stop`), a family (`rollout.*`) or `*`."""
    active: int = 1
    description: str = ""
    created_at: str = ""
    created_by: str = ""
    failures: int = 0
    """Consecutive failed attempts; 50 disables the endpoint."""
    disabled_reason: str = ""
    last_delivery_at: str | None = None
    last_status: int | None = None


class WebhookCreated(Webhook):
    secret: str
    """Shown once. Verify `X-OpenMV-Signature` (`t=<ts>,v1=<hex>`) as HMAC-SHA256 of
    `<ts>.<body>` under it."""


class WebhookList(BaseModel):
    webhooks: list[Webhook]
    events: dict[str, str]
    """The event catalogue: every type a subscription may name, with what it means."""


class WebhookDeleted(BaseModel):
    webhook_id: str
    deleted: bool = True


class WebhookPinged(BaseModel):
    webhook_id: str
    delivery_id: str
    """A `webhook.ping` event was queued; watch it in the deliveries list."""


class Delivery(BaseModel):
    delivery_id: str
    webhook_id: str
    audit_seq: int
    event: str
    status: str
    """pending (queued or awaiting a retry), delivered, dead (every attempt failed)."""
    attempt: int
    next_at: float
    last_code: int | None = None
    last_error: str = ""
    created_at: str
    delivered_at: str | None = None


class DeliveryList(BaseModel):
    deliveries: list[Delivery]
    total: int


class DeviceNeighbor(BaseModel):
    device_id: str
    display_name: str = ""


class DeviceNeighbors(BaseModel):
    """A device's place in its product: the devices either side of it in the product's
    device order (name, then id) and its position among the product's devices."""
    product_id: int
    prev: DeviceNeighbor | None = None
    next: DeviceNeighbor | None = None
    position: int
    total: int


class DeviceReleased(BaseModel):
    device_id: str
    account_id: str
    """The account that held it."""
    released: bool = True


class UnclaimedDevice(BaseModel):
    device_id: str
    account_id: str
    board: str
    product_id: int | None = None
    product_id_str: str = ""
    first_seen: str
    last_seen: str


class UnclaimedList(BaseModel):
    devices: list[UnclaimedDevice]
    total: int
    """Every unclaimed board in scope, not just this page."""


class DeviceForgotten(BaseModel):
    device_id: str
    forgotten: bool = True
    data_deleted: int | None = None
    """Objects the datalake erased with it; None when the data was kept (``keep_data``)
    or the server has no datalake."""
    data_bytes: int | None = None


class ProductRenamed(BaseModel):
    product_id: int
    product_id_str: str = ""
    """The same id as a string. JSON numbers are doubles in JavaScript, so a 63-bit
    id loses precision in JSON.parse -- silently. Read this one from JS."""
    display_name: str


class AdvisoryScan(BaseModel):
    releases_scanned: int
    findings: int
    new: list[Advisory]


class Published(BaseModel):
    release_id: str
    product_id: int
    product_id_str: str = ""
    """The same id as a string. JSON numbers are doubles in JavaScript, so a 63-bit
    id loses precision in JSON.parse -- silently. Read this one from JS."""
    version: str | None = None
    payload_version: int
    representations: list[str]
    display_name: str = ""


class ViewerGrant(_Row):
    """A short-lived viewer token plus the URLs it opens. Watch-only: it can never publish
    frames or ingest data (see ``live.camera_grant`` for the asymmetry). ``token`` opens
    the relay's watch URLs; the datalake read endpoints ride their OWN token under
    ``datalake`` -- the two services sign with separate secrets."""

    token: str = ""
    streams: dict[str, dict[str, str]] = {}
    expires_in_s: int = 0
    datalake: dict | None = None
    """``{token, topics_url, logs_url, series_url, expires_in_s}`` when the datalake is
    configured; absent otherwise."""


class ViewerGrants(BaseModel):
    grants: dict[str, ViewerGrant | None] = {}
    """One entry per requested device id: its grant, or ``null`` when this credential may
    not view it (missing, another account's, or outside a limited token's products)."""


class ProductViewerGrant(BaseModel):
    """A short-lived read credential for one product's data across all its devices:
    the datalake's product ``viewer`` token under ``datalake`` with the URLs it opens
    (``topics_url``; ``series_url`` + ``/{topic}``)."""

    datalake: dict
    expires_in_s: int = 0


# --- device-facing ------------------------------------------------------------------------------

class CheckAnswer(_Row):
    """The check-in answer. ``update`` false is the common case and carries nothing else."""

    update: bool = False
    manifest_url: str | None = None
    release_id: str | None = None
    poll_after_s: int | None = None
    lockbox: str | None = None
    """With an offer of a release encrypted for each camera: its content key, wrapped for this
    camera's exchange key alone (145 bytes, hex)."""


class Ok(BaseModel):
    ok: bool


class KeykeeperChain(BaseModel):
    chain: list[dict]
    """``[{"record": str, "signature": hex}]``, oldest first: each record names a generation of
    keykeeper keys and is signed by the generation before it."""


class Health(BaseModel):
    ok: bool
    commit: str = ""        # the deployment's build commit, when the host provides one
