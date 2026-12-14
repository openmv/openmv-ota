"""The admin API -- rollouts + fleet observability. Token+scope-authed; every mutation audited.

(Release *publish* is in ``publish.py``; it needs the artifact codec.) Handlers read the metastore
off ``request.app.state`` and gate on a scope via ``require_scope``.
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field

from . import datalog as datalog_mod
from . import live as live_mod
from .auth import Principal, hash_token, require_account_scope, require_scope
from .datalake import DatalakeError
from .rollout import (RAMP_PRESETS, ramp_progress, soak_elapsed_s, stage_for_percent,
                      validate_stages)
from . import webhooks as webhooks_mod
from .schemas import (
    DataUsage,
    DeviceReleased, UnclaimedList,
    Account,
    AccountActive,
    AccountCreated,
    AccountLimited,
    AccountList,
    Delivery, DeliveryList, Webhook, WebhookCreated, WebhookDeleted, WebhookList, WebhookPinged,
    AccountNamed,
    AdvisoryList,
    Product, ProductDeclared, ProductList, ProductRenamed, ProductViewerGrant, ViewerGrants,
    AdvisoryScan,
    AuditList,
    Cohort,
    CohortAssigned,
    CohortList,
    CohortPinned,
    CohortDeleted,
    CohortCreated,
    CohortRenamed,
    Device,
    DeviceBound,
    DeskKeyInfo,
    DeskKeyList,
    IssuerRevoked,
    RootsInfo,
    DeviceRegistered,
    Registration,
    DeviceForgotten,
    DeviceNeighbors,
    DashboardCounts,
    DeviceList,
    DevicePinned,
    ActivityList,
    FleetBases,
    FleetSummary,
    InstallDays,
    Release,
    RampPresets, ReleaseCoverage, ReleaseList,
    Rollout,
    RolloutCreated,
    RolloutList,
    RolloutState,
    RolloutDeviceList, RolloutStatus,
    TokenIssued,
    TokenList,
    TokenRevoked,
    ViewerGrant,
)
from .scopes import ACCOUNT_ADMIN, ACCOUNT_ROOT, ALL_SCOPES, SCOPES, expand

log = logging.getLogger(__name__)

admin = APIRouter(prefix="/api/v1/admin")


# Default page size for the paginated admin lists. `/devices` already capped at 100; `/releases`
# and `/rollouts` defaulted to NO limit, so a fleet with thousands of releases returned all of
# them in one response. Same number everywhere is the point -- a caller should not have to
# remember which collection happens to be unbounded.
_PAGE = 100
# The most rows one request may ask for. Without a ceiling, `?limit=100000000` makes
# the server build a hundred million dicts -- on a SHARED server, so one account's
# token can starve every other fleet's update service. Paging past it with `offset`
# still reads everything; asking for all of it in one breath does not.
_MAX_PAGE = 1000
_INT63_MAX = (1 << 63) - 1   # the largest product id (signed 64-bit columns)
_LIMIT_Q = Query(_PAGE, ge=1, le=_MAX_PAGE, description="rows per page (max %d)" % _MAX_PAGE)
# A product id in a path or a query, in the range a product id takes (as the bodies' are),
# checked where it is declared so the API's schema says so; past it the store's OverflowError
# made the same request a 422 only once it had reached a query.
_PID = Annotated[int, Path(ge=0, le=_INT63_MAX)]
_PID_Q = Annotated[int | None, Query(ge=0, le=_INT63_MAX)]

# The list contract every collection endpoint follows (documented on the API page via
# these Query descriptions): ?sort=<column>&dir=asc|desc&limit&offset plus the list's
# own filters, returning the page and a `total` that respects those filters. Unknown
# sort keys fall back to the list's natural order -- never an error, never raw SQL.
def _sort_q(cols: str):
    return Query(None, description="sort column: one of " + cols)


_DIR_Q = Query("asc", description="sort direction: asc or desc (with sort)")


def new_id(prefix: str) -> str:
    return "%s_%s" % (prefix, secrets.token_hex(8))


def _may_product(product_id, principal):
    """404 unless this credential may act on ``product_id``.

    For paths where the caller NAMES a product rather than fetching an entity that
    carries one: assigning a cohort by product, pinning one, renaming a product, minting
    a product grant, publishing. 404 rather than 403, so a limited token cannot use the
    error to learn which products exist."""
    if not principal.may(product_id):
        raise HTTPException(status_code=404)
    return product_id


def _owned(entity, principal):
    """Return ``entity`` iff this credential may act on it; else 404 -- a missing entity and
    one the caller may not see are indistinguishable, so probing leaks nothing.

    Two gates, not one. The account gate keeps tenants apart. The product gate keeps a
    product-limited token inside its products: a platform that models each of its own
    customers as a product can hand out a credential per customer, and this is what makes
    that boundary real for entities fetched by id, where no list filter applies."""
    if entity is None or entity.get("account_id", "") != principal.account_id:
        raise HTTPException(status_code=404)
    if "product_id" in entity and not principal.may(entity["product_id"]):
        raise HTTPException(status_code=404)
    return entity


class RolloutCreate(BaseModel):
    release_id: str
    cohort: str = "__default__"
    percent: float | None = Field(None, ge=0, le=100)   # required UNLESS stages are given
    failure_threshold: float = Field(0.05, ge=0, le=1)
    display_name: str = ""                 # a label only; need not be unique
    # Optional declared ramp: an ordered list of stages the rollout raises itself through
    # (see rollout.validate_stages). Given stages, the rollout starts at stage 0's percent and
    # `percent` above is ignored. Omit for a manual rollout raised by PATCH.
    stages: list[dict] | None = None
    # ...or a named ramp instead (GET /ramp-presets lists them); not both.
    ramp: str | None = None


class RolloutPatch(BaseModel):
    percent: float | None = Field(None, ge=0, le=100)
    state: str | None = None
    failure_threshold: float | None = Field(None, ge=0, le=1)  # 0..1; changing it never resumes a paused rollout


class CohortAssign(BaseModel):
    cohort: str
    device_ids: list[str] | None = None    # surgical: these exact devices
    product_id: int | None = Field(None, ge=0, le=_INT63_MAX)   # bulk: every device of this product


class CohortCreate(BaseModel):
    cohort: str                            # the label to declare (no devices yet)


class CohortRename(BaseModel):
    cohort: str                            # the label to rename
    name: str                              # the new label


class DevicePin(BaseModel):
    release_id: str | None = None          # null unpins


class DeskKeyIn(BaseModel):
    label: str
    pubkey: str                            # uncompressed P-256 point, hex
    expires: str                           # ISO 8601 UTC
    revoked: bool = False
    cert: str                              # the desk's KIND_DESK certificate (by the issuer), hex
    issuer_cert: str                       # the issuer's KIND_ISSUER certificate (by a root), hex


class IssuerRevokeIn(BaseModel):
    issuer_cert: str                       # the issuer's KIND_ISSUER certificate (by a root), hex


class RootsIn(BaseModel):
    roots: list[dict]                      # [{"root_id": int, "pubkey": hex}, ...]
    statement: dict | None = None          # {"signed_by": root_id, "signature": hex}: a current
    #                                        root's signature over the new set (replacing only)


class RegistrationIn(BaseModel):
    record: str                            # the record's exact JSON text, as the desk signed it
    signature: str                         # raw R||S, hex


class CohortPin(BaseModel):
    product_id: int = Field(ge=0, le=_INT63_MAX)
    cohort: str
    release_id: str | None = None          # null unpins (the account comes from the caller's token)


class AccountCreate(BaseModel):
    name: str
    client_ref: str | None = None
    """The caller's own id for this account (a workspace id in the platform that is
    provisioning it). Optional, and the thing that makes creation safe to retry: ask
    again with the same `client_ref` and the account you already made comes back, with
    `created: false` and no new token, instead of a second account or a 409 you cannot
    tell apart from someone else's name."""


def _owner(principal) -> str | None:
    """The operator identity accounts are filed under, or None for the server's own root.

    A token with ``accounts.all`` is the operator of the SERVER and sees everything. Any
    other ``accounts`` token is an operator of its own customers -- our website, or a
    platform reselling this server -- and is filed under its token name."""
    return None if ACCOUNT_ROOT in principal.scopes else principal.name


def _clean_name(ms, name, except_id=None, owner=None):
    """A non-empty account name, unique among ``owner``'s accounts (case-insensitive), or an
    HTTPException (400 empty / 409 taken). Shared by create + rename so both enforce the same
    rule.

    Uniqueness stops at the operator who created the account. Server-wide uniqueness read as
    one namespace for everyone, which is wrong twice over: two platforms reselling this
    server cannot both have a customer called "Acme", and the 409 telling them so is a way
    to ask whether the other platform has one."""
    name = (name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="account name must not be empty")
    if ms.account_name_exists(name, except_id, created_by=owner):
        raise HTTPException(status_code=409, detail="an account named %r already exists" % name)
    return name


def _owned_account(ms, account_id: str, principal):
    """The account, or 404 unless this credential provisioned it.

    404 and not 403: an operator must not be able to learn that another operator's
    account exists by the shape of the refusal."""
    acc = ms.get_account(account_id)
    owner = _owner(principal)
    if acc is None or (owner is not None and (acc.get("created_by") or "") != owner):
        raise HTTPException(status_code=404)
    return acc


@admin.post("/accounts", responses={200: {"model": AccountCreated}})
def create_account(body: AccountCreate, request: Request,
                   principal: Principal = Depends(require_scope("accounts"))):
    """Operator-only (``accounts``): create a tenant account + issue its first admin token.
    The remote equivalent of ``server account create``; the website, a self-host
    super-admin, or a platform provisioning its own customers drives it. The token is
    returned once and only its hash is stored.

    The account is filed under the credential that created it. That operator then sees it
    in `GET /accounts` and may manage it; another operator on the same server cannot, and
    cannot see that it exists.

    Pass `client_ref` and the call becomes idempotent -- see the field."""
    ms = request.app.state.metastore
    owner = _owner(principal) or principal.name
    if body.client_ref:
        seen = ms.account_by_client_ref(owner, body.client_ref)
        if seen is not None:
            # The token is NOT reissued: it was handed over once, the caller either kept
            # it or rotates it, and minting a fresh one on a retry would leave a live
            # credential nobody is tracking.
            return {"account_id": seen["account_id"], "name": seen["name"], "token": None,
                    "created": False, "client_ref": body.client_ref}
    name = _clean_name(ms, body.name, owner=_owner(principal))
    account_id = "acct_" + secrets.token_hex(8)
    token = secrets.token_urlsafe(32)
    ms.add_account(account_id, name, created_by=owner, client_ref=body.client_ref or "")
    ms.add_token(hash_token(token), name, list(SCOPES), account_id=account_id)
    ms.append_audit(actor=principal.name, action="account.create", entity_type="account",
                    entity_id=account_id, data={"name": name},
                    account_id=principal.account_id)
    return {"account_id": account_id, "name": name, "token": token, "created": True,
            "client_ref": body.client_ref or ""}


@admin.get("/accounts", responses={200: {"model": AccountList}})
def list_accounts(request: Request,
                  q: str | None = Query(None, description="name, id or client_ref contains"),
                  active: bool | None = Query(None, description="only active (true) or "
                                              "deactivated (false) accounts"),
                  limit: int = Query(_MAX_PAGE, ge=1, le=_MAX_PAGE), offset: int = Query(0, ge=0),
                  principal: Principal = Depends(require_scope("accounts"))):
    """The operator's account directory. Operator scope, not an account credential:
    a normal account token can neither list accounts nor see another one exists.

    An `accounts` credential sees the accounts IT provisioned. Only `accounts.all` -- the
    server's own root -- sees every account on the server. Without that split, handing a
    partner the ability to create customers also hands them the customer list of everyone
    else on the server.

    Each row carries what a directory shows beside a name: registered devices, releases,
    active rollouts and the newest check-in. `q` searches, `active` narrows to live or
    deactivated accounts, `limit`/`offset` page, and `total` counts what the filters
    matched -- so "how many accounts are switched off" is `active=false&limit=1`."""
    ms = request.app.state.metastore
    owner = _owner(principal)
    rows = ms.list_accounts(created_by=owner, q=q, limit=limit, offset=offset, active=active)
    counts = ms.account_counts(r["account_id"] for r in rows)
    for r in rows:
        r.update(counts.get(r["account_id"], {}))
    return {"accounts": rows,
            "total": ms.count_accounts(created_by=owner, q=q, active=active)}


@admin.get("/accounts/{account_id}", responses={200: {"model": Account}})
def get_account(account_id: str, request: Request,
                principal: Principal = Depends(require_scope("accounts"))):
    """One account's directory row -- the same shape the listing carries, without the
    listing: a page about one tenant reads its own row, never all of them. 404 unless
    this credential provisioned it (or holds the root scope)."""
    ms = request.app.state.metastore
    row = dict(_owned_account(ms, account_id, principal))
    row.update(ms.account_counts([account_id]).get(account_id, {}))
    return row


@admin.get("/devices/lookup", responses={200: {"model": DeviceList}})
def lookup_devices(request: Request, q: str = Query(..., min_length=2, max_length=128),
                   limit: int = Query(50, ge=1, le=_MAX_PAGE), offset: int = Query(0, ge=0),
                   principal: Principal = Depends(require_scope(ACCOUNT_ROOT))):
    """Find a camera across EVERY account, by a fragment of its id or its display name.
    The server's root only: "which account is this device in" is the first question a
    support request asks, and no account credential can answer it about a device that is
    not its own (that answers 404, as it should)."""
    ms = request.app.state.metastore
    return {"devices": _with_fallback_version(ms.list_devices(q=q, limit=limit, offset=offset)),
            "total": ms.count_devices(q=q)}


class AccountPatch(BaseModel):
    name: str


@admin.patch("/accounts/{account_id}", responses={200: {"model": AccountNamed}})
def patch_account(account_id: str, body: AccountPatch, request: Request,
                  principal: Principal = Depends(require_scope("accounts"))):
    """Rename an account or change its contact address. Operator scope."""
    ms = request.app.state.metastore
    _owned_account(ms, account_id, principal)
    name = _clean_name(ms, body.name, except_id=account_id, owner=_owner(principal))
    ms.rename_account(account_id, name)
    ms.append_audit(actor=principal.name, action="account.rename", entity_type="account",
                    entity_id=account_id, data={"name": name}, account_id=principal.account_id)
    return {"account_id": account_id, "name": name}


class AccountLimit(BaseModel):
    device_limit: int | None = None        # null = unlimited


class StorageLimit(BaseModel):
    storage_limit: int | None = None       # bytes; null = no limit


class AccountStorageLimited(BaseModel):
    account_id: str
    storage_limit: int | None = None
    storage_used: int


@admin.put("/accounts/{account_id}/storage-limit",
           responses={200: {"model": AccountStorageLimited}})
def set_account_storage_limit(account_id: str, body: StorageLimit, request: Request,
                              principal: Principal = Depends(require_scope("accounts"))):
    """The bytes the account's releases may keep in storage (operator-only). A publish that
    would take it past this is refused (403); nothing already stored is removed. ``null`` lifts
    the limit. The hosted service sets it from the account's plan."""
    ms = request.app.state.metastore
    _owned_account(ms, account_id, principal)
    if body.storage_limit is not None and not 0 <= body.storage_limit <= _INT63_MAX:
        raise HTTPException(status_code=400, detail="storage_limit must be >= 0 or null")
    ms.set_storage_limit(account_id, body.storage_limit)
    ms.append_audit(actor=principal.name, action="account.storage_limit", entity_type="account",
                    entity_id=account_id, data={"storage_limit": body.storage_limit},
                    account_id=principal.account_id)
    return {"account_id": account_id, "storage_limit": body.storage_limit,
            "storage_used": ms.storage_used(account_id)}


@admin.put("/accounts/{account_id}/limit", responses={200: {"model": AccountLimited}})
def set_account_limit(account_id: str, body: AccountLimit, request: Request,
                      principal: Principal = Depends(require_scope("accounts"))):
    """The account's device entitlement (operator-only): how many devices it may hold -- its
    fleet and the cameras registered to it, each counted once (``devices``). Enforced when a NEW
    camera registers (403) and when a new device checks in; none it holds is ever dropped.
    ``null`` lifts the limit."""
    ms = request.app.state.metastore
    _owned_account(ms, account_id, principal)
    if body.device_limit is not None and body.device_limit < 0:
        raise HTTPException(status_code=400, detail="device_limit must be >= 0 or null")
    ms.set_device_limit(account_id, body.device_limit)
    ms.append_audit(actor=principal.name, action="account.limit", entity_type="account",
                    entity_id=account_id, data={"device_limit": body.device_limit},
                    account_id=principal.account_id)
    return {"account_id": account_id, "device_limit": body.device_limit,
            "devices": ms.claimed_count(account_id)}


@admin.post("/accounts/{account_id}/deactivate", responses={200: {"model": AccountActive}})
def deactivate_account(account_id: str, request: Request, body: TokenActor | None = None,
                       principal: Principal = Depends(require_scope("accounts"))):
    """Soft off-switch: revoke every token + set active=0. Admin access dies; fielded devices keep
    being served (a billing lapse doesn't brick a fleet), and no new token can be minted until the
    account is reactivated.

    `actor` names the person on whose behalf an operator credential is calling, as
    token revoke and rotate already do; the operator is kept as `via`."""
    ms = request.app.state.metastore
    _owned_account(ms, account_id, principal)
    # First, so that authentication refuses the account's tokens from here on: an issue or
    # rotate that passed its active check before this can still mint one after the revoke.
    ms.set_account_active(account_id, False)
    n = ms.revoke_account_tokens(account_id)
    # `actor` names the PERSON, the way revoke and rotate already allow: a console
    # calls this with an operator credential, and "the operator retired the account"
    # loses the one fact worth keeping about the end of a tenant -- who ended it. This
    # log is also the only one that survives it, since the tenant's own rows go too.
    who, via = _audit_actor(principal, body.actor if body else None)
    ms.append_audit(actor=who, action="account.deactivate", entity_type="account",
                    entity_id=account_id, data={"tokens_revoked": n, **via},
                    account_id=principal.account_id)
    return {"account_id": account_id, "active": False, "tokens_revoked": n}


class AccountDeleted(BaseModel):
    account_id: str
    deleted: bool
    rows: dict                              # per-table counts of what went
    artifacts: int                          # release artifacts the account owned
    artifacts_removed: int                  # of those, the ones storage confirmed gone


@admin.delete("/accounts/{account_id}", responses={200: {"model": AccountDeleted},
                                                   409: {"description": "the account is active"}})
def delete_account(account_id: str, request: Request, body: TokenActor | None = None,
                   principal: Principal = Depends(require_scope(ACCOUNT_ROOT))):
    """The one hard delete, and only the server's root may make it: a DEACTIVATED
    account and everything it owned -- tokens, products, releases and their artifacts,
    rollouts, cohorts and pins, deployments, devices and their bindings, advisories,
    webhooks -- go for good. An active account is refused (409): deactivate is the
    off-switch, this is the end. The audit log keeps the account's history (it is one
    chain for the whole server) and records the deletion, with `actor` naming the
    person the operator acted for, as deactivate does. Rows go first, then the
    artifacts, so a storage failure can only leave an orphaned object behind, never a
    release row pointing at nothing; the counts say how many were confirmed gone."""
    ms = request.app.state.metastore
    acc = _owned_account(ms, account_id, principal)
    if acc.get("active"):
        raise HTTPException(status_code=409, detail="the account is active: deactivate it first")
    who, via = _audit_actor(principal, body.actor if body else None)
    res = ms.delete_account(account_id, actor=who, via=via)
    storage = request.app.state.storage
    removed = 0
    for key in res["keys"]:
        try:
            storage.delete(key)
            removed += 1
        except Exception:                          # noqa: BLE001 - counted, never fatal
            # the rows are gone, so this key is the only trace of the orphan: name it
            log.exception("account %s deleted; artifact %s was not", account_id, key)
    return {"account_id": account_id, "deleted": True, "rows": res["rows"],
            "artifacts": len(res["keys"]), "artifacts_removed": removed}


@admin.post("/accounts/{account_id}/activate", responses={200: {"model": AccountActive}})
def activate_account(account_id: str, request: Request,
                     principal: Principal = Depends(require_scope("accounts"))):
    """Re-enable an account (active=1). Does NOT un-revoke old tokens -- issue fresh ones."""
    ms = request.app.state.metastore
    _owned_account(ms, account_id, principal)
    ms.set_account_active(account_id, True)
    ms.append_audit(actor=principal.name, action="account.activate", entity_type="account",
                    entity_id=account_id, account_id=principal.account_id)
    return {"account_id": account_id, "active": True}


# --- token management (operator-only: 'accounts' scope) ------------------------------------
# Deliberately NOT reachable by a normal worker token -- so a stolen publish/manage/observe token
# can't mint a second, revocation-surviving token. A token secret is returned ONLY here (issue /
# rotate), never in a list/get; the store keeps only the hash. token_hash is the non-secret id.

class TokenIssue(BaseModel):
    name: str
    scopes: list[str] | None = None        # default: the worker set (publish/manage/observe)
    products: list[int] | None = None
    """Limit the token to these product ids. Omitted (or empty) is the whole account,
    which is what an ordinary token wants. A platform that models each of its own
    customers as a product issues one limited token per customer: `scopes` says what it
    may do, `products` says what it may do it to. Every read is filtered to the list and
    anything outside it answers 404, exactly as another account's would."""
    actor: str | None = None
    """Who is really doing this, for the audit log, when an operator credential acts on a
    person's behalf (a web console). The operator's own name is kept as ``via``."""


class TokenActor(BaseModel):
    actor: str | None = None               # same as TokenIssue.actor, for revoke/rotate


def _audit_actor(principal, hint):
    """(actor, extra): the person named by ``hint`` acting via the operator, else the operator."""
    if hint:
        return hint, {"via": principal.name}
    return principal.name, {}


def _mint(ms, principal, name, scopes, account_id, action, extra=None, actor=None,
          products=()):
    token = secrets.token_urlsafe(32)
    th = hash_token(token)
    ms.add_token(th, name, scopes, account_id=account_id, products=products)
    acc = ms.get_account(account_id) if account_id else None
    if acc is not None and not acc["active"]:
        # A deactivate landed after the caller's active check: authentication refuses this
        # token now, but a reactivation would have brought it back to life, and reactivating
        # never un-revokes. Deactivate clears the flag before it revokes, so a mint that
        # lands after its revoke always sees the flag here.
        ms.revoke_token(th)
        raise HTTPException(status_code=409, detail="account is deactivated")
    who, via = _audit_actor(principal, actor)
    # Recorded under the TOKEN's account, not the caller's: tokens are minted by an operator
    # credential (account "" ), and the tenant is who needs to see it in their audit log.
    ms.append_audit(actor=who, action=action, entity_type="token", entity_id=th,
                    data={"account_id": account_id, "name": name, **via, **(extra or {})},
                    account_id=account_id)
    return {"token_hash": th, "name": name, "scopes": scopes, "account_id": account_id,
            "products": list(products), "token": token}


def _active_account(ms, account_id, principal):
    """The account, requiring that this credential provisioned it (404) and that it is active
    (409). Gate for minting tokens -- a deactivated account must never get a fresh working
    credential (issue *or* rotate), and one operator must never mint a credential into
    another operator's account."""
    acc = _owned_account(ms, account_id, principal)
    if not acc["active"]:
        raise HTTPException(status_code=409, detail="account is deactivated")
    return acc


@admin.post("/accounts/{account_id}/tokens", responses={200: {"model": TokenIssued}})
def issue_token(account_id: str, body: TokenIssue, request: Request,
                principal: Principal = Depends(require_scope("accounts"))):
    """Mint an admin token for an account. The token is returned **once, in full** --
    only its hash is stored, so a lost token is rotated, never recovered.

    `scopes` defaults to every scope; pass the narrowest that works. The ladder is
    `publish` > `manage` > `observe`, so a CI job that only publishes needs `publish`,
    and a dashboard that only reads needs `observe`. `accounts` is the operator scope
    and is not implied by any of the others."""
    ms = request.app.state.metastore
    _active_account(ms, account_id, principal)                 # 404 not ours / 409 deactivated
    scopes = body.scopes if body.scopes is not None else list(SCOPES)
    bad = [s for s in scopes if s not in ALL_SCOPES]
    if bad:
        raise HTTPException(status_code=400, detail="unknown scope(s): %s" % ", ".join(bad))
    operator = [s for s in scopes if s in (ACCOUNT_ADMIN, ACCOUNT_ROOT)]
    if operator and ACCOUNT_ROOT not in principal.scopes:
        # An operator provisions customers and hands them fleet scopes; only the server's
        # root makes another operator. `accounts.all` would be every account on the server,
        # and an `accounts` token is filed under its NAME -- one minted here under another
        # operator's name would be that operator.
        raise HTTPException(status_code=403, detail="only a token that holds %s can grant %s"
                            % (ACCOUNT_ROOT, ", ".join(operator)))
    if ms.token_name_in_use(account_id, body.name):
        raise HTTPException(status_code=409, detail="token name already in use: %s" % body.name)
    products = body.products or []
    if products and "accounts" in expand(scopes):
        # The operator scope acts across accounts, where a product list means nothing --
        # allowing both would read as a limit that is not one.
        raise HTTPException(status_code=400,
                            detail="a product-scoped token cannot carry the accounts scope")
    return _mint(ms, principal, body.name, expand(scopes), account_id, "token.issue",
                 actor=body.actor, products=products,
                 extra={"products": products} if products else None)


@admin.get("/accounts/{account_id}/tokens", responses={200: {"model": TokenList}})
def list_account_tokens(account_id: str, request: Request,
                        principal: Principal = Depends(require_scope("accounts"))):
    """The account's tokens: name, scopes, when issued, whether revoked -- never the
    token itself, which exists only in the response that created it."""
    ms = request.app.state.metastore
    _owned_account(ms, account_id, principal)
    return {"tokens": ms.list_tokens(account_id=account_id)}   # metadata only -- never the secret


@admin.post("/tokens/{token_hash}/revoke", responses={200: {"model": TokenRevoked}})
def revoke_token(token_hash: str, request: Request, body: TokenActor | None = None,
                 principal: Principal = Depends(require_scope("accounts"))):
    """Revoke a token by its hash. Immediate: the next request carrying it is 401.
    Revocation is recorded in the audit log with the actor who did it."""
    ms = request.app.state.metastore
    old = ms.get_token(token_hash)
    if old is None:
        raise HTTPException(status_code=404)
    _owned_account(ms, old["account_id"], principal)    # not ours: not even its existence
    ms.revoke_token(token_hash)
    who, via = _audit_actor(principal, body.actor if body else None)
    ms.append_audit(actor=who, action="token.revoke", entity_type="token",
                    entity_id=token_hash, data={"name": old["name"], **via},
                    account_id=old["account_id"])                # the token's account, see _mint
    return {"token_hash": token_hash, "revoked": True}


@admin.post("/tokens/{token_hash}/rotate", responses={200: {"model": TokenIssued}})
def rotate_token(token_hash: str, request: Request, body: TokenActor | None = None,
                 principal: Principal = Depends(require_scope("accounts"))):
    """Issue a replacement (same name/scopes/account) and revoke the old one -- the recovery path
    for a lost/leaked token. Returns the new secret once."""
    ms = request.app.state.metastore
    old = ms.get_token(token_hash)
    if old is None:
        raise HTTPException(status_code=404)
    _active_account(ms, old["account_id"], principal)          # nor into one that is not ours
    if old["revoked"]:
        # a revoked token is finished: rotating it would hand back a live one, with its scopes
        raise HTTPException(status_code=409, detail="this token is revoked; issue a new one")
    if ACCOUNT_ROOT not in principal.scopes and \
            any(s in (ACCOUNT_ADMIN, ACCOUNT_ROOT) for s in old["scopes"]):
        # the same rule as issuing: only the server's root makes (or re-makes) an operator
        raise HTTPException(status_code=403, detail="only a token that holds %s can rotate "
                            "a token with an operator scope" % ACCOUNT_ROOT)
    if not ms.revoke_token(token_hash):
        # the old one goes first, and only the caller that revoked it mints: two rotations
        # at once each passed the check above and left two live replacements
        raise HTTPException(status_code=409, detail="this token is revoked; issue a new one")
    try:
        return _mint(ms, principal, old["name"], expand(old["scopes"]), old["account_id"],
                     "token.rotate", extra={"replaced": token_hash},
                     actor=body.actor if body else None,
                     products=list(old.get("products") or ()))  # a limited token stays limited
    except Exception:
        ms.restore_token(token_hash)     # no replacement was handed over: the old one stands
        raise


class PublishSeq(BaseModel):
    publish_seq: int


@admin.post("/publish-seq", responses={200: {"model": PublishSeq}})
def allocate_publish_seq(request: Request,
                         principal: Principal = Depends(require_scope("publish"))):
    """Allocate this account's next publish counter -- the number a build stamps into the
    image it is about to sign.

    Only a fleet whose cameras are built with ``product_id = 0`` needs one. Those cameras
    can be moved between product lines, so their images cannot be ordered by a per-product
    version; they are ordered by this, which spans the account. Every other project leaves
    the field at 0 and never calls this.

    It is allocated here because a counter is the one part of a build that cannot be copied
    the way a signing key can: two builds must never take the same number. Gaps are
    expected and harmless -- a build that fails after taking one simply burns it.
    """
    seq = request.app.state.metastore.next_publish_seq(principal.account_id)
    if seq is None:
        raise HTTPException(status_code=409,
                            detail="no publish counter for this credential's account; "
                                   "platform builds need a real account, not a self-host's "
                                   "implicit one")
    return {"publish_seq": seq}


@admin.post("/rollouts", responses={200: {"model": RolloutCreated}})
def create_rollout(body: RolloutCreate, request: Request,
                   principal: Principal = Depends(require_scope("manage"))):
    """Offer an already-published release to a cohort, a percentage at a time.

    One active rollout per product and cohort: creating a second supersedes the first,
    which is paused with `pause_reason: "superseded"` rather than deleted, so the
    history stays readable. `percent` is the share of that cohort offered the release
    now -- raise it with `PATCH /rollouts/{rollout_id}` as the numbers come in.

    `failure_threshold` is the fraction of offered devices that may fall back before
    the rollout pauses itself (`pause_reason: "failure_limit"`). It is the safety net
    that makes a staged rollout meaningfully different from flipping every device at
    once; the default is 0.05."""
    ms = request.app.state.metastore
    rel = _owned(ms.get_release(body.release_id), principal)   # 404 if missing or another account's
    product_id = rel["product_id"]
    account_id = principal.account_id                      # the rollout inherits the caller's account
    display_name = _label(body.display_name)
    # A declared ramp overrides the starting percent with its first stage's; a bad ramp is a 400,
    # not a 500 (validate_stages raises ValueError with the offending stage). All of this BEFORE
    # the active rollout is superseded: a refused request must leave it running.
    if body.ramp is not None and body.stages is not None:
        raise HTTPException(status_code=400, detail="give ramp or stages, not both")
    if body.ramp is not None and body.ramp not in RAMP_PRESETS:
        raise HTTPException(status_code=400, detail="ramp is one of " + ", ".join(RAMP_PRESETS))
    declared = RAMP_PRESETS[body.ramp] if body.ramp is not None else body.stages
    stages = None
    if declared is not None:
        try:
            stages = validate_stages(declared)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    if stages:
        start_percent = stages[0]["percent"]              # a ramp starts at its first stage
    elif body.percent is not None:
        start_percent = body.percent
    else:
        raise HTTPException(status_code=400, detail="provide percent, stages or ramp")
    rid = new_id("ro")

    superseded: list[str] = []

    def supersede():
        # One active per (account, product, cohort): the active one is superseded, and so is
        # any paused one, which a resume would otherwise have put back beside this one.
        for prior in ms.live_rollouts(product_id, body.cohort, account_id=account_id):
            ms.update_rollout(prior["rollout_id"], state="paused", pause_reason="superseded")
            superseded.append(prior["rollout_id"])

    def audit_superseded(by):
        # after the insert decided: audited (and webhooked) before it, a create that lost the
        # cohort twice named, as what superseded them, a rollout that never existed
        for prior_id in superseded:
            ms.append_audit(actor=principal.name, action="rollout.superseded",
                            entity_type="rollout", entity_id=prior_id, data={"by": by},
                            account_id=account_id, product_id=product_id)

    def add() -> bool:
        return ms.add_rollout(rollout_id=rid, release_id=body.release_id, product_id=product_id,
                              cohort=body.cohort, percent=start_percent,
                              failure_threshold=body.failure_threshold, account_id=account_id,
                              display_name=display_name, stages=stages)
    supersede()
    # The database holds one active rollout per cohort. Refused, another create (or a resume)
    # went active between the supersede and the insert: this one is the newer, so it
    # supersedes that one too, once; a second refusal is a cohort being fought over.
    if not add():
        supersede()
        if not add():
            audit_superseded(None)            # paused all the same, by a create that did not land
            raise HTTPException(status_code=409, detail="another rollout went active for this "
                                "product and cohort while this one was created -- try again")
    audit_superseded(rid)
    ms.append_audit(actor=principal.name, action="rollout.create", entity_type="rollout",
                    entity_id=rid, data={"release_id": body.release_id, "cohort": body.cohort,
                                         "percent": start_percent,
                                         "stages": len(stages) if stages else 0},
                    account_id=account_id, product_id=product_id)
    return {"rollout_id": rid, "product_id": product_id, "product_id_str": str(product_id),
            "cohort": body.cohort, "percent": start_percent, "state": "active",
            "display_name": display_name, "stages": stages or []}


@admin.get("/ramp-presets", responses={200: {"model": RampPresets}})
def ramp_presets(principal: Principal = Depends(require_scope("observe"))):
    """The named ramps `POST /rollouts` takes as `ramp` instead of `stages`: each preset's
    stages exactly as a rollout started from it declares them."""
    return {"presets": {name: validate_stages(stages) for name, stages in RAMP_PRESETS.items()}}


@admin.patch("/rollouts/{rollout_id}", responses={200: {"model": Rollout}})
def patch_rollout(rollout_id: str, body: RolloutPatch, request: Request,
                  principal: Principal = Depends(require_scope("manage"))):
    """Change a live rollout: raise `percent`, adjust `failure_threshold`, or move
    `state` between `active` and `paused`. Pausing by hand records
    `pause_reason: "operator"`, which is how the dashboard tells your decision apart
    from the auto-pause."""
    ms = request.app.state.metastore
    ro = _owned(ms.get_rollout(rollout_id), principal)
    if ro.get("pause_reason") == "superseded":
        # a newer rollout took its cohort: resumed, there were two active for one product
        # and cohort, and this one's release was offered again whenever the newer paused.
        # Nor paused by hand: that rewrote why it was paused, and the resume then went
        # through. Its percent and threshold are read by nothing now, so they are refused too.
        raise HTTPException(status_code=409, detail="rollout was superseded by a newer one "
                            "-- create a new rollout for this release to go back to it")
    changes: dict = {}
    if body.percent is not None:
        if body.percent < ro["percent"]:
            raise HTTPException(status_code=400, detail="percent is monotonic (can only rise)")
        changes["percent"] = body.percent
    if body.failure_threshold is not None:
        # the auto-pause limit as a fraction of offered devices; an operator raises it
        # after diagnosing spurious fallbacks, or tightens it for a risky build. It is
        # only the limit: a rollout paused by the old limit stays paused until resumed.
        changes["failure_threshold"] = body.failure_threshold
    if body.state is not None:
        if body.state not in ("active", "paused"):
            raise HTTPException(status_code=400, detail="state must be active or paused")
        if ro["state"] == "stopped":
            # stop is TERMINAL -- the docs promise it, and a resume here would silently
            # re-offer a release the operator decided nobody else should get
            raise HTTPException(status_code=409, detail="rollout is stopped -- create a new one")
        changes["state"] = body.state
    if not changes:
        raise HTTPException(status_code=400, detail="nothing to change")
    stage: dict = {}
    if ro.get("stages"):
        stages = json.loads(ro["stages"])
        idx = ro["stage_index"]
        if "percent" in changes:
            # a hand raise on a ramp skips to the furthest stage that percent reached
            idx = stage_for_percent(stages, idx, changes["percent"])
        if idx != ro["stage_index"] or (body.state == "active" and ro["state"] != "active"):
            # a new stage, or a resume, starts the stage's soak and failure window afresh --
            # otherwise a rollout resumed after a failure-limit pause would re-pause at once
            stage = {"stage_index": idx,
                     "stage_entered_at": datetime.now(timezone.utc).isoformat(),
                     "stage_attempted_base": ro["attempted"],
                     "stage_failures_base": ro["failures"]}
    # Written only while the rollout is in the state it was read in and not superseded: a
    # create superseding it in between was otherwise undone -- a resume left two active, a
    # pause by hand made it resumable. Nor beside another active rollout of its cohort (a
    # resume that one went active ahead of): the database refuses a second.
    # On a ramp, also only while it is at the stage it was read at: the soak's auto-raise
    # moving it on in between had a hand change land on the stage it left (a raise skipped
    # from the old stage, a resume restarting the new stage's window from the old counts).
    guard = {"if_stage": ro["stage_index"]} if ro.get("stages") else {}
    if not ms.update_rollout(rollout_id, if_state=ro["state"], **guard, **changes, **stage,
                             **({"pause_reason": "operator" if body.state == "paused" else None}
                                if body.state is not None else {})):
        raise HTTPException(status_code=409, detail="the rollout changed while this was "
                            "decided, or another rollout is active for its product and cohort "
                            "-- read it again")
    if stage and stage["stage_index"] != ro["stage_index"]:
        changes["stage"] = stage["stage_index"]
    ms.append_audit(actor=principal.name, action="rollout.update", entity_type="rollout",
                    entity_id=rollout_id, data=changes, account_id=principal.account_id,
                    product_id=ro["product_id"])
    return _ramp_view(ms.get_rollout(rollout_id))


@admin.post("/rollouts/{rollout_id}/stop", responses={200: {"model": RolloutState}})
def stop_rollout(rollout_id: str, request: Request,
                     principal: Principal = Depends(require_scope("manage"))):
    """Stop offering a release for good. Devices that already took it keep it -- this
    is not a downgrade, and there is no way to pull an installed release back. To move
    a fleet off a bad build, publish one that supersedes it."""
    ms = request.app.state.metastore
    ro = _owned(ms.get_rollout(rollout_id), principal)
    ms.update_rollout(rollout_id, state="stopped", pause_reason=None)   # stops offering; does not downgrade
    ms.append_audit(actor=principal.name, action="rollout.stop", entity_type="rollout",
                    entity_id=rollout_id, account_id=principal.account_id,
                    product_id=ro["product_id"])
    return {"rollout_id": rollout_id, "state": "stopped"}


# The list is pure ENUMERATION -- enough to find and recognize a rollout -- while
# /status is the complete single-rollout read (identity, policy, timestamps, counters,
# derived score). Everything specific to one rollout lives there, once.
_ROLLOUT_ROW = ("rollout_id", "release_id", "product_id", "product_id_str", "cohort",
                "percent", "state",
                "cohort_devices", "up_to_date", "pause_reason", "display_name")


def _ramp_brief(r: dict) -> dict | None:
    """A list row's ramp: which stage of how many, or null for a manual rollout."""
    n = len(json.loads(r["stages"])) if r.get("stages") else 0
    return {"stage": r.get("stage_index", 0), "of": n} if n else None


@admin.get("/rollouts", responses={200: {"model": RolloutList}})
def list_rollouts(request: Request, product_id: _PID_Q = None, limit: int = _LIMIT_Q,
                  offset: int = Query(0, ge=0), state: str | None = None, cohort: str | None = None,
                  release_id: str | None = Query(None, description="only rollouts of this release"),
                  pause_reason: str | None = Query(
                      None, description="only rollouts paused for this reason: operator, "
                                        "superseded, failure_limit"),
                  sort: str | None = _sort_q("created, percent, state, cohort, product, name, "
                                             "devices, rollout"),
                  dir: str = _DIR_Q,
                  principal: Principal = Depends(require_scope("observe"))):
    """``cohort`` narrows to the rollouts targeting one label (any product) -- the
    question a cohort's page asks; combine with ``state`` for "live" vs "history".
    ``total`` counts what the filters match, not the whole table."""
    ms = request.app.state.metastore
    rows = ms.list_rollouts(product_id, account_id=principal.account_id,
                            limit=limit, offset=offset, state=state, cohort=cohort,
                            sort=sort, direction=dir, release_id=release_id,
                            pause_reason=pause_reason, products=principal.scoped())
    return {"rollouts": [{**{k: r[k] for k in _ROLLOUT_ROW}, "ramp": _ramp_brief(r)}
                         for r in rows],
            "total": ms.count_rollouts(product_id, principal.account_id, state, cohort,
                                       release_id, pause_reason, products=principal.scoped())}


def _ramp_view(ro: dict) -> dict:
    """Present a rollout's ramp for reading. The stored ``stages`` is a JSON string; parse it to a
    list, add a ``ramp`` summary (which stage, of how many, the current stage, the next one, and
    the current stage's ``progress`` toward its raise gates) when there is one, and drop the
    internal per-stage baselines. A manual rollout gets ``stages: []`` and ``ramp: null``."""
    raw = ro.get("stages")
    stages = json.loads(raw) if raw else []
    view = {k: v for k, v in ro.items()
            if k not in ("stages", "stage_attempted_base", "stage_failures_base")}
    view["stages"] = stages
    if stages:
        i = ro.get("stage_index", 0)
        progress = ramp_progress(
            stages, i, ro.get("attempted", 0) - ro.get("stage_attempted_base", 0),
            ro.get("failures", 0) - ro.get("stage_failures_base", 0),
            soak_elapsed_s(ro.get("stage_entered_at"), datetime.now(timezone.utc)),
            ro.get("failure_threshold", 0.0))
        view["ramp"] = {"stage": i, "of": len(stages), "current": stages[i],
                        "next": stages[i + 1] if i + 1 < len(stages) else None,
                        "progress": progress}
    else:
        view["ramp"] = None
    return view


@admin.get("/rollouts/{rollout_id}/status", responses={200: {"model": RolloutStatus}})
def rollout_status(rollout_id: str, request: Request,
                   principal: Principal = Depends(require_scope("observe"))):
    """One rollout's numbers: how many devices the cohort holds, how many were
    offered the release, how many confirmed it, and how many fell back. This is what to
    poll while a rollout is live, and what the failure threshold is measured against.
    A ramping rollout also reports its ``ramp`` progress (current stage, and the next)."""
    ms = request.app.state.metastore
    ro = _ramp_view(_owned(ms.get_rollout(rollout_id), principal))
    cohort_devices = ms.cohort_device_count(ro["product_id"], ro["cohort"],
                                            ro.get("account_id", ""))
    rel = ms.get_release(ro["release_id"])
    behind = (ms.count_devices(ro["product_id"], ro.get("account_id", ""), cohort=ro["cohort"],
                               older_than=(rel["payload_version"], rel["publish_seq"]))
              if rel else cohort_devices)
    # The current target: percent of the audience. An ESTIMATE -- membership is a hash,
    # not a list, so the true staged count varies around it (and shifts as the cohort does).
    staged = round(cohort_devices * ro["percent"] / 100)
    rates = ({k: ro[k] / staged for k in ("attempted", "updated", "failures")}
             if staged else None)
    # the COMPLETE single-rollout read: the stored row (identity, policy, timestamps,
    # counters), plus the audience and the derived score
    return {**ro, "cohort_devices": cohort_devices, "staged_devices": staged,
            # each counter as a fraction of staged_devices -- how far through the current
            # target each metric is; null until anything is staged
            "rates": rates,
            # explicit device reports (POST /feedback) for this rollout's release
            "reported": ms.deployment_counts(ro["release_id"]),
            # on this release or newer: progress that cannot pass 100%
            "on_release": max(0, cohort_devices - behind),
            "superseded_by": (ms.rollout_successor(ro)
                              if ro.get("pause_reason") == "superseded" else None)}


@admin.get("/rollouts/{rollout_id}/devices", responses={200: {"model": RolloutDeviceList}})
def rollout_devices(rollout_id: str, request: Request,
                    state: str | None = Query(None, description="only devices in this state: "
                                                                "failed, updated, ahead, offered "
                                                                "or unoffered"),
                    q: str | None = Query(None, description="name-or-id substring, case-insensitive"),
                    limit: int = Query(100, ge=1, le=_MAX_PAGE), offset: int = Query(0, ge=0),
                    sort: str | None = _sort_q("seen, device, product, version, cohort, first_seen"),
                    dir: str = _DIR_Q,
                    principal: Principal = Depends(require_scope("observe"))):
    """The rollout's audience -- the devices of its product and cohort -- each with where it
    stands against the rollout's release (`rollout_state`, in the order the offer takes):
    `failed` (fell back), `updated`, `ahead` (runs something newer, so it never takes this
    one), `offered` or `unoffered`. `states` counts each across the whole audience; `q` and
    `state` narrow the rows. The read behind "why hasn't this camera updated?"."""
    ms = request.app.state.metastore
    if state is not None and state not in ms.ROLLOUT_STATES:
        raise HTTPException(status_code=400, detail="state is one of " + ", ".join(ms.ROLLOUT_STATES))
    ro = _owned(ms.get_rollout(rollout_id), principal)
    rel = ms.get_release(ro["release_id"], include_deleted=True)   # a rollout's history
    rows, total, states = ms.rollout_devices(ro, (rel["payload_version"], rel["publish_seq"]),
                                             limit=limit,
                                             offset=offset, sort=sort, direction=dir, q=q,
                                             state=state)
    return {"devices": _with_fallback_version(rows), "total": total, "states": states}


@admin.get("/cohorts", responses={200: {"model": CohortList}})
def list_cohorts(request: Request, product_id: _PID_Q = None,
                 limit: int | None = Query(None, ge=1, le=_MAX_PAGE),
                 offset: int = Query(0, ge=0),
                 sort: str | None = _sort_q("cohort, devices, products, pins"),
                 dir: str = _DIR_Q,
                 principal: Principal = Depends(require_scope("observe"))):
    """The account's cohorts with a device count each. A cohort is a label on a
    device (`__default__` until you assign one), and it is the unit a rollout targets."""
    rows, total = request.app.state.metastore.page_cohorts(
        product_id, account_id=principal.account_id, sort=sort, direction=dir,
        limit=limit, offset=offset, products=principal.scoped())
    return {"cohorts": rows, "total": total}


@admin.get("/cohorts/{cohort}", responses={200: {"model": Cohort}})
def get_cohort(cohort: str, request: Request,
               principal: Principal = Depends(require_scope("observe"))):
    """One cohort's row: its device count, the split per product, its pins. 404 when no
    device is in it and nothing declared it."""
    rows, _ = request.app.state.metastore.page_cohorts(
        None, account_id=principal.account_id, products=principal.scoped())
    row = next((r for r in rows if r["cohort"] == cohort), None)
    if row is None:
        raise HTTPException(status_code=404)
    return row


@admin.post("/cohorts/assign", responses={200: {"model": CohortAssigned}})
def assign_cohort(body: CohortAssign, request: Request,
                  principal: Principal = Depends(require_scope("manage"))):
    """Move devices into a cohort -- surgically by id, or in bulk by product (exactly one
    selector). Both are scoped to the caller's account: an id (or a product's device)
    belonging to another account is silently skipped, never revealed."""
    ms = request.app.state.metastore
    if (body.device_ids is None) == (body.product_id is None):
        raise HTTPException(status_code=400,
                            detail="pass exactly one of device_ids or product_id")
    if body.product_id is not None:
        _may_product(body.product_id, principal)
    if body.device_ids is not None:
        if principal.products:
            # by id there is no product to check: a limited token moves devices by product
            raise HTTPException(status_code=403, detail="this token is limited to a list of "
                                "products: assign by product_id")
        n = ms.assign_cohort(body.device_ids, body.cohort, account_id=principal.account_id)
        # the WHICH, not just the how-many: a history view lists the devices moved
        # (bounded, so a giant bulk assign can't bloat one audit row)
        data = {"assigned": n, "requested": len(body.device_ids),
                "device_ids": body.device_ids[:100]}
        if len(body.device_ids) > 100:
            data["truncated"] = len(body.device_ids) - 100
    else:
        n = ms.assign_cohort_product(body.product_id, body.cohort,
                                     account_id=principal.account_id)
        data = {"assigned": n, "product_id": body.product_id}
    ms.append_audit(actor=principal.name, action="cohort.assign", entity_type="cohort",
                    entity_id=body.cohort, data=data, account_id=principal.account_id,
                    product_id=body.product_id)
    return {"cohort": body.cohort, "assigned": n}


@admin.post("/cohorts/create", responses={200: {"model": CohortCreated}})
def create_cohort(body: CohortCreate, request: Request,
                  principal: Principal = Depends(require_account_scope("manage"))):
    """Declare a cohort ahead of its first device, so an empty label exists to assign
    into (a label also springs into being implicitly on `assign`). ``__default__`` is
    refused (it always exists), and so is a name already in use anywhere -- on devices,
    rollouts, pins, or declared -- because two things called `beta` is a merge, not a
    creation."""
    ms = request.app.state.metastore
    cohort = (body.cohort or "").strip()
    if not cohort:
        raise HTTPException(status_code=400, detail="cohort name is required")
    if cohort == "__default__":
        raise HTTPException(status_code=400, detail="__default__ always exists")
    if ms.cohort_in_use(cohort, account_id=principal.account_id):
        raise HTTPException(status_code=409, detail="cohort %r is already in use" % cohort)
    ms.create_cohort(cohort, account_id=principal.account_id)
    ms.append_audit(actor=principal.name, action="cohort.create", entity_type="cohort",
                    entity_id=cohort, data={}, account_id=principal.account_id)
    return {"cohort": cohort}


@admin.post("/cohorts/rename", responses={200: {"model": CohortRenamed}})
def rename_cohort(body: CohortRename, request: Request,
                  principal: Principal = Depends(require_account_scope("manage"))):
    """Relabel a cohort everywhere at once -- device rows, rollouts, pins -- so nothing
    orphans: a rollout keeps reaching exactly the devices it did (staging hashes on ids,
    never the name). ``__default__`` is refused on either side (it is where new devices
    arrive, not a label you own), and a target already in use is refused too: merging
    two cohorts is an explicit `assign`, never a rename surprise."""
    ms = request.app.state.metastore
    old, new = (body.cohort or "").strip(), (body.name or "").strip()
    if not old or not new or old == new:
        raise HTTPException(status_code=400, detail="need two different, non-empty names")
    if "__default__" in (old, new):
        raise HTTPException(status_code=400, detail="__default__ cannot be renamed or targeted")
    if ms.cohort_in_use(new, account_id=principal.account_id):
        raise HTTPException(status_code=409,
                            detail="cohort %r is already in use -- merging is `assign`, "
                                   "not rename" % new)
    counts = ms.rename_cohort(old, new, account_id=principal.account_id)
    ms.append_audit(actor=principal.name, action="cohort.rename", entity_type="cohort",
                    entity_id=old, data={"to": new, **counts}, account_id=principal.account_id)
    return {"cohort": new, "renamed_from": old, **counts}


class CohortDelete(BaseModel):
    cohort: str


@admin.post("/cohorts/delete", responses={200: {"model": CohortDeleted}})
def delete_cohort(body: CohortDelete, request: Request,
                  principal: Principal = Depends(require_account_scope("manage"))):
    """Retire a label: its devices return to ``__default__`` and its pins drop.
    ``__default__`` itself is refused, and so is a cohort an **active** rollout still
    targets (pause or stop it first) -- deleting the audience out from under a live
    rollout would silently strand it. Paused/stopped rollout rows keep the old name:
    they are history."""
    ms = request.app.state.metastore
    cohort = (body.cohort or "").strip()
    if not cohort or cohort == "__default__":
        raise HTTPException(status_code=400, detail="__default__ cannot be deleted")
    if ms.cohort_has_active_rollout(cohort, account_id=principal.account_id):
        raise HTTPException(status_code=409,
                            detail="an active rollout targets cohort %r -- pause or stop "
                                   "it first" % cohort)
    counts = ms.delete_cohort(cohort, account_id=principal.account_id)
    ms.append_audit(actor=principal.name, action="cohort.delete", entity_type="cohort",
                    entity_id=cohort, data=counts, account_id=principal.account_id)
    return {"cohort": cohort, **counts}


def _check_pin_release(ms, release_id, principal):
    """If the pin targets an *existing* release, it must belong to the caller's account (else the
    device could be handed another account's signed bytes). A None/not-yet-published release_id is
    allowed -- the device path simply holds until such a release exists (and the device-path guard
    re-checks the account when it does)."""
    if release_id is not None:
        rel = ms.get_release(release_id, include_deleted=True)
        if rel is not None:
            _owned(rel, principal)       # the account's, and a product this token may touch
            if rel.get("deleted_at"):    # it will never exist again: the camera would hold forever
                raise HTTPException(status_code=409, detail="release %s was deleted" % release_id)


def _note_sent(ms, principal, release_id, **which):
    """A pin to a release that exists sends its cameras to that release's product: noted on
    each one's registration, where it outlasts the pin (see ``note_sent``)."""
    rel = ms.get_release(release_id) if release_id else None
    if rel is not None:
        ms.note_sent(principal.account_id, rel["product_id"], **which)


def _label(name: str) -> str:
    """Validate a display label: stripped, max 64 chars, '' allowed (= cleared)."""
    name = name.strip()
    if len(name) > 64:
        raise HTTPException(status_code=400, detail="name too long (max 64)")
    return name


class DeviceName(BaseModel):
    name: str                              # display label; '' clears it


class DeviceRenamed(BaseModel):
    device_id: str
    display_name: str


@admin.patch("/devices/{device_id}/name", responses={200: {"model": DeviceRenamed}})
def rename_device(device_id: str, body: DeviceName, request: Request,
                  principal: Principal = Depends(require_scope("manage"))):
    """Set the device's operator-facing display name -- a pure label (the
    device_id stays the identity everywhere). '' clears it."""
    name = _label(body.name)
    ms = request.app.state.metastore
    dev = _owned(ms.get_device(device_id), principal)        # 404 if missing or another account's
    ms.set_device_name(device_id, name)
    ms.append_audit(actor=principal.name, action="device.rename", entity_type="device",
                    entity_id=device_id, data={"name": name},
                    account_id=principal.account_id,
                    product_id=(dev or {}).get("product_id"))
    return {"device_id": device_id, "display_name": name}


class ReleaseRenamed(BaseModel):
    release_id: str
    display_name: str


@admin.patch("/releases/{release_id}/name", responses={200: {"model": ReleaseRenamed}})
def rename_release(release_id: str, body: DeviceName, request: Request,
                   principal: Principal = Depends(require_scope("manage"))):
    """Set a release's display name -- a label for dashboards and lists, never
    identity (the release_id stays the key everywhere). '' clears it."""
    name = _label(body.name)
    ms = request.app.state.metastore
    rel = _owned(ms.get_release(release_id), principal)
    ms.set_release_name(release_id, name)
    ms.append_audit(actor=principal.name, action="release.rename", entity_type="release",
                    entity_id=release_id, data={"name": name},
                    account_id=principal.account_id, product_id=rel["product_id"])
    return {"release_id": release_id, "display_name": name}


class ReleaseDeleted(BaseModel):
    release_id: str
    freed_bytes: int


@admin.delete("/releases/{release_id}", responses={200: {"model": ReleaseDeleted},
                                                   409: {"description": "the release is in use"}})
def delete_release(release_id: str, request: Request,
                   principal: Principal = Depends(require_scope("publish"))):
    """Delete a release's artifacts -- its manifest, image, deltas and SBOM -- to make room in
    the account's storage (`GET /api/v1/admin/storage`). Refused (409, naming them) while a
    rollout offers it or could again (active, or paused other than by being superseded), or a
    camera's or a cohort's pin names it.

    The release's row stays, so its history (rollouts, installs) still reads, and its version is
    still the product's anti-rollback floor: a deleted release is not published again at that
    version. To everything that offers, pins or serves releases it is gone. Deleting one already
    deleted removes whatever of its artifacts a failed delete left, and frees nothing more."""
    st = request.app.state
    ms = st.metastore
    rel = ms.get_release(release_id, include_deleted=True)
    _owned(rel, principal)
    held = ms.release_holds(release_id)
    if held:
        raise HTTPException(status_code=409, detail="the release is in use: %s" % ", ".join(held))
    freed = 0 if rel.get("deleted_at") else int(rel.get("stored_bytes") or 0)
    if not rel.get("deleted_at"):
        ms.delete_release(release_id)                # first: nothing serves it from here on
        ms.append_audit(actor=principal.name, action="release.delete", entity_type="release",
                        entity_id=release_id, data={"freed_bytes": freed},
                        account_id=principal.account_id, product_id=rel["product_id"])
    keys = {rel["manifest_key"], rel["image_key"]}
    keys.update("artifacts/%s/%s" % (release_id, str(r.get("url") or "").rsplit("/", 1)[-1])
                for r in rel["representations"] if isinstance(r, dict) and r.get("url"))
    if rel.get("sbom_key"):
        keys.add(rel["sbom_key"])
    for key in sorted(keys):
        st.storage.delete(key)
    return {"release_id": release_id, "freed_bytes": freed}


class StorageUse(BaseModel):
    used_bytes: int
    limit_bytes: int | None = None         # null: no limit


@admin.get("/storage", responses={200: {"model": StorageUse}})
def storage_use(request: Request, principal: Principal = Depends(require_scope("observe"))):
    """What the account's releases keep in storage, and the limit a publish may not take it
    past (null: none). A deleted release keeps nothing."""
    ms = request.app.state.metastore
    return {"used_bytes": ms.storage_used(principal.account_id),
            "limit_bytes": ms.storage_limit(principal.account_id)}


class RolloutRenamed(BaseModel):
    rollout_id: str
    display_name: str


@admin.patch("/rollouts/{rollout_id}/name", responses={200: {"model": RolloutRenamed}})
def rename_rollout(rollout_id: str, body: DeviceName, request: Request,
                   principal: Principal = Depends(require_scope("manage"))):
    """Set a rollout's display name -- same label rules as releases."""
    name = _label(body.name)
    ms = request.app.state.metastore
    ro = _owned(ms.get_rollout(rollout_id), principal)
    ms.set_rollout_name(rollout_id, name)
    ms.append_audit(actor=principal.name, action="rollout.rename", entity_type="rollout",
                    entity_id=rollout_id, data={"name": name},
                    account_id=principal.account_id, product_id=ro["product_id"])
    return {"rollout_id": rollout_id, "display_name": name}


@admin.patch("/devices/{device_id}/pin", responses={200: {"model": DevicePinned}})
def pin_device(device_id: str, body: DevicePin, request: Request,
               principal: Principal = Depends(require_scope("manage"))):
    """Pin one device to a release, overriding any rollout, or clear the pin with
    `{"release_id": null}`. The pin wins over cohort pins and rollouts both, so this is
    how you hold a single unit on a known build -- a device on a bench, or one a
    customer is mid-incident with.

    **The device need not have checked in yet.** A pin is an intent about a device id, so
    it can be recorded when hardware ships and is waiting on that camera's very first
    check-in -- which is what a platform claiming a unit at the point of sale needs. An id
    already bound to another account is still a 404.
    """
    ms = request.app.state.metastore
    dev = ms.get_device(device_id)
    if dev is not None:
        _owned(dev, principal)                              # 404 if another account's
    else:
        if principal.products:
            # no fleet row, so no product to hold a limited token to
            raise HTTPException(status_code=403, detail="this token is limited to a list of "
                                "products, and this device has not checked in under one")
        # Never seen. The only thing to check is that the id is not already spoken for:
        # without a fleet row there is no account on it, so the binding is what says.
        cur = ms.device_account(device_id)
        if cur is not None and cur["source"] == "admin" \
                and cur["account_id"] != principal.account_id:
            raise HTTPException(status_code=404)
        # ...and that another account has not pinned it first. A pin is keyed by the id
        # alone, so without this any account could overwrite or clear one it did not set.
        # A camera registered to the caller is the caller's to pin whatever is there.
        held = ms.device_pin_account(device_id)
        if held not in (None, principal.account_id) and \
                (ms.get_registration(device_id) or {}).get("account_id") != principal.account_id:
            raise HTTPException(status_code=404)
    _check_pin_release(ms, body.release_id, principal)
    ms.set_device_pin(device_id, body.release_id,            # release_id=None unpins
                      account_id=principal.account_id)
    _note_sent(ms, principal, body.release_id, device_id=device_id)
    ms.append_audit(actor=principal.name, action="device.pin", entity_type="device",
                    entity_id=device_id, data={"release_id": body.release_id},
                    account_id=principal.account_id, product_id=(dev or {}).get("product_id"))
    return {"device_id": device_id, "pinned_release_id": body.release_id}


@admin.post("/devices/{device_id}/account", responses={200: {"model": DeviceBound}})
def bind_device(device_id: str, request: Request,
                principal: Principal = Depends(require_account_scope("manage"))):
    """Operator override: (re)bind a device to the caller's account -- the authority for
    re-accounting a device or recovering one wrongly *learned* onto another account (which the
    signature already stops from installing anything). A device already *admin*-bound to a
    different account, or registered to one, is 404 (not yours; no existence leak), so one account
    can't take another's camera via the API: its holder releases it first. Registration is the
    proof of ownership; a camera never registered is bound on the caller's word (see
    docs/compliance/residual-threats.md), until it is registered: the registration takes it."""
    ms = request.app.state.metastore
    cur = ms.device_account(device_id)
    claim = ms.get_registration(device_id)
    if (cur is not None and cur["source"] == "admin" and cur["account_id"] != principal.account_id) \
            or (claim is not None and claim["account_id"] != principal.account_id):
        raise HTTPException(status_code=404)                # registered elsewhere: release it first
    ms.bind_device_account(device_id, principal.account_id, source="admin")
    ms.set_device_account(device_id, principal.account_id)   # sync the row so fleet views update now
    ms.append_audit(actor=principal.name, action="device.bind", entity_type="device",
                    entity_id=device_id, data={"account_id": principal.account_id},
                    account_id=principal.account_id,
                    # None when the camera has not checked in yet: an install can be bound
                    # before the device that will fill it exists
                    product_id=(ms.get_device(device_id) or {}).get("product_id"))
    return {"device_id": device_id, "account_id": principal.account_id}


# --- signed identity: desk keys and camera registrations ----------------------------------

def _fingerprint(identity_hex: str) -> str:
    import hashlib
    return hashlib.sha256(bytes.fromhex(identity_hex)).hexdigest()


@admin.put("/roots", responses={200: {"model": RootsInfo}})
def put_roots(body: RootsIn, request: Request,
              principal: Principal = Depends(require_account_scope("manage"))):
    """Pin the account to its project's roots (`openmv-ota project keys roots push` sends
    `keys/root_keys.json`): the keys its cameras embed, and what every desk key's certificate
    must chain to from now on. Set once: a fresh account takes its first set from the token;
    the same set again is a no-op; a DIFFERENT set is a 409 unless `statement` carries a
    current root's signature over it (`roots push --rotation-key`), so the token alone can
    never swap an account's trust anchor. Malformed roots or a statement that does not verify
    are a 400."""
    from openmv_ota.ota import account_roots as ar
    ms = request.app.state.metastore
    try:
        roots = ar.check_roots(body.roots)
    except ar.RootsError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    current = [{"root_id": r["root_id"], "pubkey": r["pubkey"]}
               for r in ms.account_roots(principal.account_id)]
    replaced = False
    if current and current != roots:
        if body.statement is None:
            raise HTTPException(status_code=409, detail="the account is pinned to different roots; "
                                "replacing them takes a statement signed by a current root")
        try:
            ar.verify_statement(principal.account_id, roots, body.statement, current)
        except ar.RootsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        replaced = True
    if not current or replaced:
        ms.set_account_roots(principal.account_id, roots)
        ms.append_audit(actor=principal.name,
                        action="account.roots_replaced" if replaced else "account.roots_pinned",
                        entity_type="account", entity_id=principal.account_id,
                        data={"roots": [{"root_id": r["root_id"],
                                         "fingerprint": _fingerprint(r["pubkey"])} for r in roots],
                              **({"signed_by": int(body.statement["signed_by"])} if replaced else {})},
                        account_id=principal.account_id)
    return {"roots": ms.account_roots(principal.account_id), "replaced": replaced}


@admin.get("/roots", responses={200: {"model": RootsInfo}})
def get_roots(request: Request, principal: Principal = Depends(require_account_scope("observe"))):
    """The roots the account is pinned to: what its desk keys must chain to. Empty until the
    project pushed them."""
    return {"roots": request.app.state.metastore.account_roots(principal.account_id)}


@admin.put("/desk-keys/{key_id}", responses={200: {"model": DeskKeyInfo}})
def put_desk_key(key_id: int, body: DeskKeyIn, request: Request,
                 principal: Principal = Depends(require_account_scope("manage"))):
    """Record one of the account's desk keys (`openmv-ota project keys desk push` sends them):
    the public half of a key a desk signs registration records with, and its chain of trust.
    The key is recorded only if `cert` is a desk certificate over exactly this key, signed by
    the issuer `issuer_cert` names, and that issuer's certificate is signed by one of the
    account's pinned roots (`PUT /roots` first, else a 400): the token that pushes is not what
    makes a desk trusted. A key whose issuer the account revoked is a 400, unless it comes
    revoked itself. The key's id must be the one its public key derives. A key's public
    half is fixed once recorded (a different one under the same id is a 409), and revoking is
    one-way. A key that isn't a P-256 point, an expiry without a time zone, or a chain that
    does not verify is a 400 saying why."""
    from openmv_ota.ota import certificate as certificate_mod
    from openmv_ota.ota import registration as reg
    from openmv_ota.ota.errors import OtaError
    try:
        reg.check_public_key(body.pubkey)
        if datetime.fromisoformat(body.expires.replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("no time zone")
    except (reg.RegistrationError, ValueError):
        raise HTTPException(status_code=400, detail="not a P-256 public key and UTC expiry") from None
    ms = request.app.state.metastore
    pubkey = body.pubkey.lower()
    roots = {r["root_id"]: bytes.fromhex(r["pubkey"]) for r in ms.account_roots(principal.account_id)}
    if not roots:
        raise HTTPException(status_code=400, detail="the account has no pinned roots yet: push "
                            "the project's roots first (openmv-ota project keys roots push)")
    try:
        desk, issuer = certificate_mod.verify_chain(bytes.fromhex(body.cert),
                                                    bytes.fromhex(body.issuer_cert), roots)
        if not body.revoked and issuer.pubkey.hex() in ms.revoked_issuers(principal.account_id):
            raise OtaError("its issuer (key %d) has been revoked" % issuer.key_id)
        if desk.pubkey.hex() != pubkey:
            raise OtaError("the desk certificate is for a different key")
        if desk.key_id != key_id:
            raise OtaError("desk key id %d is not this key's (%d)" % (key_id, desk.key_id))
    except (OtaError, ValueError) as e:
        ms.append_audit(actor=principal.name, action="desk_key.refused", entity_type="desk_key",
                        entity_id=str(key_id), data={"reason": str(e), "label": body.label},
                        account_id=principal.account_id)
        raise HTTPException(status_code=400, detail="desk key chain does not verify: %s" % e) from None
    try:
        ms.put_desk_key(principal.account_id, key_id, label=body.label, pubkey=pubkey,
                        expires=body.expires, revoked=body.revoked, cert=body.cert.lower(),
                        issuer_cert=body.issuer_cert.lower())
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    row = next(k for k in _desk_rows(ms, principal.account_id) if k["key_id"] == key_id)
    ms.append_audit(actor=principal.name, action="desk_key.put", entity_type="desk_key",
                    entity_id=str(key_id), data={"label": row["label"], "expires": row["expires"],
                                                 "revoked": row["revoked"]},
                    account_id=principal.account_id)
    return row


@admin.post("/issuers/revoke", responses={200: {"model": IssuerRevoked}})
def revoke_issuer(body: IssuerRevokeIn, request: Request,
                  principal: Principal = Depends(require_account_scope("manage"))):
    """Stop trusting one of the project's issuers, at once and for good (`openmv-ota project keys
    issuer revoke`; an issuer key may leak, and it is what certifies desks): no desk key it
    certified registers a camera from now on, and no desk key it certifies is taken. Cameras its
    desks registered stay registered. `issuer_cert` is the issuer's certificate, and is taken only
    if one of the account's pinned roots signed it (a 400 otherwise), so an account records its
    own project's issuers and no others. Revoking one already revoked changes nothing."""
    from openmv_ota.ota import certificate as certificate_mod
    from openmv_ota.ota.errors import OtaError
    ms = request.app.state.metastore
    roots = {r["root_id"]: bytes.fromhex(r["pubkey"]) for r in ms.account_roots(principal.account_id)}
    try:
        issuer = certificate_mod.verify(bytes.fromhex(body.issuer_cert), roots,
                                        kinds=(certificate_mod.KIND_ISSUER,))
    except (OtaError, ValueError) as e:
        raise HTTPException(status_code=400, detail="not an issuer of this account's roots: %s"
                            % e) from None
    pubkey = issuer.pubkey.hex()
    desks = [k["key_id"] for k in ms.desk_keys(principal.account_id)
             if _issuer_pubkey(k["issuer_cert"]) == pubkey]
    if ms.revoke_issuer(principal.account_id, pubkey):
        ms.append_audit(actor=principal.name, action="issuer.revoked", entity_type="issuer",
                        entity_id=str(issuer.key_id), data={"desk_keys": desks},
                        account_id=principal.account_id)
    return {"key_id": issuer.key_id, "pubkey": pubkey, "desk_keys": desks}


@admin.get("/desk-keys", responses={200: {"model": DeskKeyList}})
def list_desk_keys(request: Request, principal: Principal = Depends(require_account_scope("observe"))):
    """The account's desk keys: the public halves of the keys its desks sign camera registrations
    with, each with its label (which desk), expiry, whether it has been revoked, and whether the
    issuer that certified it has been (`POST /issuers/revoke`)."""
    return {"desk_keys": _desk_rows(request.app.state.metastore, principal.account_id)}


def _issuer_pubkey(issuer_cert: str) -> str | None:
    """The public key (hex) of the issuer a desk key's stored issuer certificate names; None for
    a key recorded without one."""
    from openmv_ota.ota import certificate as certificate_mod
    from openmv_ota.ota.errors import OtaError
    try:
        return certificate_mod.parse(bytes.fromhex(issuer_cert)).pubkey.hex()
    except (OtaError, ValueError):
        return None


def _desk_rows(ms, account_id: str) -> list[dict]:
    """The account's desk keys, each saying whether its issuer is revoked."""
    gone = ms.revoked_issuers(account_id)
    return [k | {"issuer_revoked": bool(gone) and _issuer_pubkey(k["issuer_cert"]) in gone}
            for k in ms.desk_keys(account_id)]


@admin.post("/registrations", responses={200: {"model": DeviceRegistered}})
def register_device(body: RegistrationIn, request: Request,
                    principal: Principal = Depends(require_account_scope("register"))):
    """Register a camera's keys to the account: a record signed by one of the account's desk keys
    (`openmv-ota flash factory` uploads it). The signature is checked against the account's desk
    keys -- unrevoked, unexpired now, and the record freshly issued -- so a token alone registers
    nothing. Registering binds the camera to the account. A camera registered to another account
    is a 404; one another account only bound (`POST /devices/{id}/account`) is taken from it, and
    that account's audit trail says so (`device.released`, reason `registered_elsewhere`). Registering again with new keys (after a bootloader reflash wiped them)
    replaces the old ones and is audited as a re-key. A record that doesn't verify is a 400
    saying why. The camera is the one the registrar counts (boards.json `registers_as`): an H7
    Plus registered as OPENMV4P:X is the 404 to a registration of OPENMV4:X or OPENMVPT:X.

    Registering is how a board is CLAIMED, so it is bounded like one: only a known board type,
    a new camera only within the account's device limit (a 403 -- the camera takes a seat now,
    before its first check-in), and a 429 past `registration_rate_per_min` for the account,
    the address, or the address's IPv6 /64."""
    from openmv_ota.ota import registration as reg
    from openmv_ota.romfs.boards import board_names, registry_unit
    ms = request.app.state.metastore
    ip = request.client.host if request.client else "-"
    # (an account and an address are counted by separate limiters: an address is the
    # client's to name behind a proxy that passes its X-Forwarded-For on, and the address
    # limiter's IPv6 /64 tier reads its key as an address)
    if not request.app.state.reg_ratelimit.allow(principal.account_id) \
            or not request.app.state.reg_addr_ratelimit.allow(ip):
        raise HTTPException(status_code=429, detail="too many registrations, try again shortly")
    record = body.record.encode("utf-8")
    keys = [reg.DeskKey(k["key_id"], k["pubkey"], k["expires"],
                        k["revoked"] or k["issuer_revoked"])      # either is a revoked desk
            for k in _desk_rows(ms, principal.account_id)]
    try:
        got = reg.verify(record, body.signature, keys, account=principal.account_id)
        reg.check_upload(got, keys, datetime.now(timezone.utc))
        if not got.device_id.startswith(got.board + ":"):
            raise reg.RegistrationError("the device id isn't the board's")
        if got.board not in board_names():
            raise reg.RegistrationError("unknown board %r" % got.board)
    except reg.RegistrationError as e:
        ms.append_audit(actor=principal.name, action="device.register_refused",
                        entity_type="device", entity_id="", data={"reason": str(e)},
                        account_id=principal.account_id)
        raise HTTPException(status_code=400, detail=str(e)) from None
    prev = ms.get_registration(got.device_id)
    if prev is not None and prev["account_id"] != principal.account_id:
        raise HTTPException(status_code=404)                # another account's camera
    # Another account's admin bind with no registration behind it is that account's word only,
    # and the registration is the proof of ownership: it takes the camera. Held against it, a
    # bind of an id nobody had registered locked the camera's owner out, with nothing to undo it.
    bound = ms.device_account(got.device_id)
    unproven = bound if bound is not None and bound["source"] == "admin" \
        and bound["account_id"] != principal.account_id else None
    held = prev is not None or (ms.get_device(got.device_id) or {}).get("account_id") == \
        principal.account_id
    # The checks above read; the store's write decides, so a request that cut in between
    # them (another account registering this camera, another new camera taking the last
    # seat) is refused here and not overwritten.
    refused = ms.put_registration(
        got.device_id, principal.account_id, record=record, signature=body.signature,
        identity=got.identity, exchange=got.exchange, desk_key_id=got.desk, issued=got.issued,
        registered_by=principal.name, new=not held, unit=registry_unit(got.device_id))
    if refused == "taken":
        raise HTTPException(status_code=404)                # another account's camera
    if refused == "full":
        # The same event a new camera checking in past the limit used to raise: with signed
        # check-ins required, registering is where the limit turns a camera away, and the
        # dashboard's alert and the device.refused webhook count it from here.
        ms.append_audit(actor=principal.name, action="device.refused",
                        entity_type="device", entity_id=got.device_id,
                        data={"reason": "device_limit", "at": "registration"},
                        account_id=principal.account_id)
        raise HTTPException(status_code=403, detail="the account is at its device limit")
    ms.bind_device_account(got.device_id, principal.account_id, source="admin")
    ms.set_device_account(got.device_id, principal.account_id)
    ms.drop_unclaimed(got.device_id)
    if unproven is not None:                    # the account that had bound it is told it went
        ms.append_audit(actor="registration", action="device.released", entity_type="device",
                        entity_id=got.device_id, data={"reason": "registered_elsewhere"},
                        account_id=unproven["account_id"])
    rekeyed = prev is not None and prev["identity"] != got.identity
    fp = _fingerprint(got.identity)
    ms.append_audit(actor=principal.name,
                    action="device.rekeyed" if rekeyed else "device.registered",
                    entity_type="device", entity_id=got.device_id,
                    data={"fingerprint": fp, "desk_key_id": got.desk,
                          **({"previous_fingerprint": _fingerprint(prev["identity"])}
                             if rekeyed else {})},
                    account_id=principal.account_id,
                    product_id=(ms.get_device(got.device_id) or {}).get("product_id"))
    return {"device_id": got.device_id, "account_id": principal.account_id,
            "fingerprint": fp, "rekeyed": rekeyed}


@admin.get("/devices/{device_id}/registration", responses={200: {"model": Registration}})
def device_registration(device_id: str, request: Request,
                        principal: Principal = Depends(require_account_scope("observe"))):
    """A camera's registration: its keys, which desk registered it and when, the signed record
    itself (exactly as the desk signed it), and how its signed check-ins are going: the last good
    one, and how many were refused and why."""
    row = _owned(request.app.state.metastore.get_registration(device_id), principal)
    return {"device_id": device_id, "fingerprint": _fingerprint(row["identity"]),
            "identity": row["identity"], "exchange": row["exchange"],
            "desk_key_id": row["desk_key_id"], "issued": row["issued"],
            "registered_at": row["registered_at"], "registered_by": row["registered_by"],
            "record": row["record"].decode("utf-8"), "signature": row["signature"],
            "last_signed_at": row["last_signed_at"], "refused_checkins": row["refused_checkins"],
            "last_refused_at": row["last_refused_at"], "last_refusal": row["last_refusal"]}


@admin.delete("/devices/{device_id}/registration", responses={200: {"model": DeviceReleased}})
def release_device(device_id: str, request: Request,
                   principal: Principal = Depends(require_account_scope("manage"))):
    """Release a camera the account holds: its registration, its account binding and its fleet
    row go, so another account can register (claim) it. Its past data stays with this account.
    The server's root token can release any account's camera -- how a disputed board is settled;
    whoever then has it in hand registers it again (`flash register` or `flash factory`)."""
    ms = request.app.state.metastore
    row = ms.get_registration(device_id)
    if row is None or (_owner(principal) is not None and row["account_id"] != principal.account_id):
        raise HTTPException(status_code=404)
    ms.delete_registration(device_id)
    ms.append_audit(actor=principal.name, action="device.released", entity_type="device",
                    entity_id=device_id, data={"fingerprint": _fingerprint(row["identity"])},
                    account_id=row["account_id"])
    return {"device_id": device_id, "account_id": row["account_id"], "released": True}


@admin.get("/unclaimed", responses={200: {"model": UnclaimedList}})
def list_unclaimed(request: Request, limit: int = Query(50, ge=1, le=200),
                   offset: int = Query(0, ge=0),
                   principal: Principal = Depends(require_account_scope("observe"))):
    """Boards checking in under the account that it hasn't claimed: a board type the registrar
    never registers (an Arduino board) with no registration here. Served update offers only until
    claimed -- connect it over USB and run `openmv-ota flash register`, logged in. Most recently
    seen first; the server's root token sees every account's."""
    ms = request.app.state.metastore
    rows, total = ms.unclaimed(None if _owner(principal) is None else principal.account_id,
                               limit, offset)
    return {"devices": [r | {"product_id_str": "" if r["product_id"] is None
                             else str(r["product_id"])} for r in rows], "total": total}


@admin.delete("/devices/{device_id}", responses={200: {"model": DeviceForgotten}})
def forget_device(device_id: str, request: Request,
                  keep_data: bool = Query(False, description="leave the device's telemetry, "
                                          "logs and frames in the datalake (default: erase them)"),
                  principal: Principal = Depends(require_scope("manage"))):
    """Remove a device from the fleet: the install is gone and the camera is not coming
    back. Its data goes with it: unless ``keep_data`` is set, the datalake erases
    everything the device stored under this account BEFORE the fleet row goes, so a
    datalake that cannot be reached leaves the device in place (502) to be retried rather
    than forgotten with its data orphaned. A token limited to a list of products erases
    what the device stored under the product it is in now, the data that token can read.

    This is the other half of binding one. A platform that maps each install of its
    product to a device needs a way to say an install ended -- without it a decommissioned
    camera stays in the fleet views for good and keeps consuming the account's device
    limit.

    What survives: its install history, because a deployment row records what happened on
    a day that has already passed and rollout counters are built from those rows; and the
    audit log, which is append-only and gains an entry for this.

    A camera that DOES check in again is simply a device the server has not seen before:
    it enrols from scratch. To stop one coming back, retire its registration -- this call
    is about the fleet, not about entitlement.

    A registered camera is still noted as of the product it was under when a token limited
    to a list of products forgets it: coming back under another product is audited as a
    change (`device.product_mismatch`). Forgotten by a token for the whole account, it
    starts under whatever product it reports next."""
    ms = request.app.state.metastore
    dev = ms.get_device(device_id)
    if dev is None or dev.get("account_id") != principal.account_id \
            or not principal.may(dev.get("product_id")):
        raise HTTPException(status_code=404)
    data = {"product_id": dev.get("product_id")}
    purged = None
    lake = request.app.state.datalake
    if keep_data:
        data["data_kept"] = True
    elif lake.configured:
        # A token for the whole account erases the camera's whole history, every product it
        # was in; one limited to some products, only what the camera filed under the product
        # it is in now -- what it reads (_viewer_grant_for). Purging every product let a token
        # for the product a camera was moved to erase what it stored under the one it left.
        product = (dev.get("product_id") or 0) if principal.products else "*"
        try:
            purged = lake.purge_device(principal.account_id, product, device_id)
        except DatalakeError as e:
            raise HTTPException(
                status_code=502,
                detail=f"datalake did not erase the device's data ({e}); "
                       "the device was kept -- retry, or pass keep_data=true") from e
        data["data_deleted"] = purged["deleted"]
        data["data_bytes"] = purged["bytes"]
    ms.forget_device(device_id)
    if not principal.products:
        # A token for the whole account lets the camera go from its product too: whatever it
        # reports next is where it starts. After a token limited to a product, a camera that
        # comes back under another product is audited as having changed.
        ms.set_registration_product(device_id, None)
    ms.append_audit(actor=principal.name, action="device.forget", entity_type="device",
                    entity_id=device_id, data=data,
                    account_id=principal.account_id, product_id=dev.get("product_id"))
    return {"device_id": device_id, "forgotten": True,
            "data_deleted": purged["deleted"] if purged else None,
            "data_bytes": purged["bytes"] if purged else None}


@admin.post("/cohorts/pin", responses={200: {"model": CohortPinned}})
def pin_cohort(body: CohortPin, request: Request,
               principal: Principal = Depends(require_scope("manage"))):
    """Pin a whole cohort of a product to a release, or clear it with
    `{"release_id": null}`. A cohort pin beats a rollout but loses to a device pin, so
    a pinned cohort is a fleet-wide hold that individual devices can still be excepted
    from."""
    ms = request.app.state.metastore
    _may_product(body.product_id, principal)
    _check_pin_release(ms, body.release_id, principal)
    ms.set_cohort_pin(body.product_id, body.cohort, body.release_id,
                      account_id=principal.account_id)       # account from the token, not the body
    _note_sent(ms, principal, body.release_id, cohort=(body.product_id, body.cohort))
    ms.append_audit(actor=principal.name, action="cohort.pin", entity_type="cohort",
                    entity_id=body.cohort, data={"product_id": body.product_id,
                                                 "release_id": body.release_id},
                    account_id=principal.account_id, product_id=body.product_id)
    return {"product_id": body.product_id, "product_id_str": str(body.product_id),
            "cohort": body.cohort, "release_id": body.release_id}


@admin.get("/fleet", responses={200: {"model": FleetSummary}})
def fleet(request: Request, product_id: _PID_Q = None, cohort: str | None = None,
          totals: bool = Query(False, description="the account-wide counters alone, with an "
                                                  "empty `products` -- an overview need not "
                                                  "receive every product's breakdown"),
          principal: Principal = Depends(require_scope("observe"))):
    """The fleet summary behind a dashboard: device counts by product, how each
    product splits across versions, which release each version maps to, how many devices
    are mid-trial or fell back, and when they were last seen. `up_to_date` is the adoption
    count, per product and account-wide: devices at or past that product's OWN newest
    release (a version string cannot be compared, so the server counts it). Filter to one
    product or one cohort with the query parameters, or ask for `totals` alone."""
    from openmv_ota.ota.version import decode_app_version

    summary = request.app.state.metastore.fleet_summary(product_id,
                                                        account_id=principal.account_id,
                                                        cohort=cohort,
                                                        products=principal.scoped(),
                                                        totals=totals)
    # by_fallback is keyed by the packed uint32 the device reports; render it the way
    # by_version already reads. "unknown" is the device that did not say -- a single-image
    # board, or one on a payload from before the slots field existed.
    for prod in summary["products"].values():
        prod["by_fallback"] = {
            (decode_app_version(k) if k else "unknown"): n
            for k, n in prod["by_fallback"].items()}
    return summary


@admin.get("/data/usage", responses={200: {"model": DataUsage},
                                    404: {"description": "this server has no datalake"},
                                    502: {"description": "the datalake did not answer"}})
def data_usage(request: Request, principal: Principal = Depends(require_account_scope("observe"))):
    """The account's device data as the datalake meters it: what it stores, what it uploaded
    today against its daily quota, the uploads that quota refused today, and how long data is
    kept. The read that says why a console or a chart went quiet mid-day: past the quota, the
    datalake refuses everything until midnight UTC, and only this count records it."""
    lake = request.app.state.datalake
    if not lake.configured:
        raise HTTPException(status_code=404, detail="this server has no datalake")
    try:
        return lake.account_usage(datalog_mod.account_key(principal.account_id))
    except DatalakeError as e:
        raise HTTPException(status_code=502, detail="the datalake did not answer: %s" % e) from None


@admin.get("/dashboard", responses={200: {"model": DashboardCounts}})
def dashboard(request: Request,
              quiet_hours: float = Query(2, gt=0, le=24 * 30,
                                         description="hours without a check-in before a device "
                                                     "counts as quiet"),
              principal: Principal = Depends(require_scope("observe"))):
    """Every count an overview page shows, in one read: the fleet's size and adoption, how many
    devices checked in within ``quiet_hours`` and how many have gone quiet, fell back or are
    mid-trial, the products, the active rollouts and those paused for failures, active
    advisories, and devices the plan's limit refused. Each number is the same count the
    matching list's filter answers (``GET /devices?fell_back=1`` and so on), so a dashboard
    can link straight into that list -- it is one request instead of one per number."""
    import time

    ms = request.app.state.metastore
    acct, scoped = principal.account_id, principal.scoped()
    fleet = ms.fleet_summary(None, account_id=acct, products=scoped, totals=True)
    since = time.time() - quiet_hours * 3600

    def n(**kw):
        return ms.count_devices(account_id=acct, products=scoped, **kw)
    return {
        "devices": int(fleet.get("total") or 0),
        "up_to_date": int(fleet.get("up_to_date") or 0),
        "measured": int(fleet.get("measured") or 0),
        "checked_in": n(seen_since=since),
        "quiet": n(not_seen_since=since),
        "fell_back": n(fell_back=True),
        "unconfirmed": n(unconfirmed=True),
        "products": ms.page_products(account_id=acct, products=scoped, limit=1)[1],
        "rollouts_active": ms.count_rollouts(account_id=acct, state="active", products=scoped),
        "rollouts_paused_failure": ms.count_rollouts(account_id=acct, state="paused",
                                                     pause_reason="failure_limit",
                                                     products=scoped),
        # advisories are per release and not filtered by product: a limited token gets none
        "advisories": 0 if principal.products else ms.count_advisories(acct),
        "refused": ms.count_audit(account_id=acct, action="device.refused", products=scoped),
        "quiet_hours": quiet_hours,
    }


@admin.get("/activity", responses={200: {"model": ActivityList}})
def activity(request: Request, limit: int = Query(6, ge=1, le=50),
             action_not: str | None = Query(None, description="hide one action, e.g. the "
                                                              "periodic `advisory.scan`"),
             principal: Principal = Depends(require_account_scope("observe"))):
    """What has been happening, grouped: the newest event of each (action, actor) with
    how many times that pair appears, newest group first.

    This is what an overview wants, and a tail of `/audit` is not it: onboarding four
    hundred devices writes four hundred consecutive rows, so the newest N of anything is
    that one act repeated, with everything before it out of view no matter how deep the
    caller pages. Use `/audit` for the log itself."""
    return {"events": request.app.state.metastore.recent_activity(
        limit=limit, account_id=principal.account_id, action_not=action_not)}


@admin.get("/fleet/installs", responses={200: {"model": InstallDays}})
def fleet_installs(request: Request, days: int = Query(14, ge=1, le=90),
                   product_id: _PID_Q = None,
                   principal: Principal = Depends(require_scope("observe"))):
    """Installs and failures per UTC day over the last `days` -- whether updates are
    actually landing, which no other read answers: `/fleet` is the fleet as it stands
    right now, and a rollout's counters are one release's story. Every day in the window
    comes back, zero included, oldest first, so the series can be drawn as given."""
    return request.app.state.metastore.installs_by_day(
        days=days, product_id=product_id, account_id=principal.account_id,
        products=principal.scoped())


@admin.get("/fleet/bases", responses={200: {"model": FleetBases}})
def fleet_bases(request: Request, product_id: _PID_Q = None,
                principal: Principal = Depends(require_scope("observe"))):
    """The distinct (version, body_sha256) bases the fleet is RUNNING, with device counts --
    the release-planning answer to "which delta bases must this release cover?". Grouped by
    exact bytes: two rows for one version means a republish split the fleet, and only the
    row matching the store's bytes can take a delta (`client release bases --fleet` reads
    exactly this and warns about the rest)."""
    from openmv_ota.ota.version import decode_app_version

    rows = request.app.state.metastore.fleet_bases(product_id,
                                                   account_id=principal.account_id,
                                                   products=principal.scoped())
    for r in rows:
        r["version"] = decode_app_version(r["payload_version"])
    return {"bases": rows}


@admin.get("/releases/{release_id}/coverage", responses={200: {"model": ReleaseCoverage}})
def release_coverage(release_id: str, request: Request,
                     principal: Principal = Depends(require_scope("observe"))):
    """Where a release stands in its product's fleet, in one read: its `adoption` (devices
    running it, of the product's), the fleet `uncovered_bases` -- bases below it that no
    delta of it was built from, so a device on one downloads the full image (the case for
    building another delta) -- and the `pinned_cohorts`."""
    from openmv_ota.ota.version import decode_app_version

    ms = request.app.state.metastore
    rel = _owned(ms.get_release(release_id), principal)
    account, pid, pv = rel.get("account_id", ""), rel["product_id"], rel["payload_version"]
    covered = {(r.get("base_payload_version"), r.get("base_body_sha256"))
               for r in rel.get("representations") or [] if r.get("base_payload_version")}
    uncovered = [dict(b, version=decode_app_version(b["payload_version"]))
                 for b in ms.fleet_bases(pid, account_id=account)
                 if b["payload_version"] < pv
                 and (b["payload_version"], b["body_sha256"]) not in covered]
    return {"release_id": release_id,
            "adoption": {"on": ms.count_on_payload(account, pid, pv),
                         "total": ms.count_devices(pid, account)},
            "uncovered_bases": uncovered,
            "pinned_cohorts": ms.release_pinned_cohorts(rel)}


@admin.get("/releases", responses={200: {"model": ReleaseList}})
def releases(request: Request, product_id: _PID_Q = None, limit: int = _LIMIT_Q,
             offset: int = Query(0, ge=0),
             sort: str | None = _sort_q("version, product, size, uploaded, name, release"),
             dir: str = _DIR_Q,
             principal: Principal = Depends(require_scope("observe"))):
    """The account's publish history, newest first. On the list contract like every
    collection: `limit`, `offset`, `sort`, `dir`, and a filter-aware `total` beside the
    rows, so a full page is never mistaken for a complete list."""
    ms = request.app.state.metastore
    return {"releases": _with_contents(ms.list_releases(product_id, account_id=principal.account_id,
                                                        limit=limit, offset=offset, sort=sort,
                                                        direction=dir, products=principal.scoped())),
            "total": ms.count_releases(product_id, principal.account_id,
                                       products=principal.scoped())}


def _firmware_updates(board) -> bool | None:
    """Whether a camera of this board takes firmware over the air -- its board has a boot
    stub -- read off the board table the server ships with. None for a board the table does
    not know (or a row that never said its board), which is "no idea", not "no"."""
    from openmv_ota.romfs.boards import update_capability

    if not isinstance(board, str) or not board:
        return None
    try:
        cap = update_capability(board)
    except KeyError:
        return None
    return None if cap is None else cap.firmware


def _with_fallback_version(rows: list[dict]) -> list[dict]:
    """Add a human-readable ``fallback_version`` beside the stored uint32, and
    ``firmware_updates`` beside the board.

    The store keeps the packed number because that is what the device reports and what
    comparisons need; a reader should not have to decode `16711680` in their head to answer
    "what would this device fall back to". Absent when the device did not tell us, which is
    deliberately distinct from a device that reported no fallback. ``firmware_updates`` is the
    board table's answer to "will a firmware release ever reach this camera" -- the thing an
    operator wonders when an H7 sits on old firmware -- and nothing the camera reports."""
    from openmv_ota.ota.version import decode_app_version

    for row in rows:
        packed = row.get("fallback_payload_version")
        row["fallback_version"] = decode_app_version(packed) if packed else None
        row["firmware_updates"] = _firmware_updates(row.get("board"))
    return rows


def _with_contents(rows: list[dict]) -> list[dict]:
    """Add ``firmware`` to release rows: whether the image carries a firmware component for
    a boot stub to install. The manifest's stub floor is set only when one does, so the
    stored ``min_stub`` already says it; this spells it out for the reader."""
    for row in rows:
        row["firmware"] = bool(row.get("min_stub", 0))
    return rows


@admin.get("/releases/{release_id}", responses={200: {"model": Release}})
def release(release_id: str, request: Request,
            principal: Principal = Depends(require_scope("observe"))):
    """One release. A UI's release page had no way to ask for a single release -- only to LIST and
    filter client-side, which means paging until the row turns up on any fleet with real history.
    Ownership is checked the same way as everywhere else, so another account's release is a 404 and
    not a probe."""
    return _with_contents([_owned(request.app.state.metastore.get_release(release_id), principal)])[0]


@admin.get("/devices/{device_id}", responses={200: {"model": Device}})
def device(device_id: str, request: Request,
           principal: Principal = Depends(require_scope("observe"))):
    """One device, shaped exactly like a row of ``GET /devices`` (same ``fallback_version``
    decoding) so a UI can render a list row and a detail page from one model."""
    row = _owned(request.app.state.metastore.get_device(device_id), principal)
    return _with_fallback_version([row])[0]


@admin.get("/devices/{device_id}/neighbors", responses={200: {"model": DeviceNeighbors}})
def device_neighbors(device_id: str, request: Request,
                     principal: Principal = Depends(require_scope("observe"))):
    """The devices before and after this one in its product, in the product's device order
    (name, then id), with its position and the product's device count -- so a device page
    can step through a product one camera at a time. Another account's device is a 404."""
    ms = request.app.state.metastore
    _owned(ms.get_device(device_id), principal)
    return ms.device_neighbors(device_id, principal.account_id)


@admin.get("/releases/{release_id}/image", responses={200: {"content": {"application/gzip": {}}, "description": "the artifact bytes"}})
def release_image(release_id: str, request: Request,
                  principal: Principal = Depends(require_scope("observe"))):
    """Download a retained release's image -- the bytes needed to build a delta FROM it.

    The server keeps every published image, and this is what that retention is for. A delta
    must be named in the SIGNED manifest, and the server never holds signing keys, so it can
    never generate one itself: the maker builds deltas locally and therefore needs the older
    images. Serving them back means a build machine does not have to hoard artifacts for every
    version still in the field -- lose the directory, re-clone the repo, or hand the release
    to a colleague, and the bases are still there.

    Account-scoped like every other release read: another account's release is a 404, not a
    403, so this cannot be used to probe for release ids."""
    from .errors import ServerError

    st = request.app.state
    rel = _owned(st.metastore.get_release(release_id), principal)
    try:
        data = st.storage.get(rel["image_key"])
    except ServerError:
        # The row survives its bytes: a storage lifecycle rule, a bucket migration, or a
        # retention tier that has expired. Say so plainly -- "the release exists but its image
        # is gone" is a different problem for the caller than "no such release".
        raise HTTPException(status_code=404,
                            detail="image is no longer retained") from None
    return Response(content=data, media_type="application/gzip")


@admin.get("/advisories", responses={200: {"model": AdvisoryList}})
def list_advisories(request: Request, release_id: str | None = None,
                    active_only: bool = True,
                    limit: int | None = Query(None, ge=1, le=_MAX_PAGE),
                    offset: int = Query(0, ge=0),
                    sort: str | None = _sort_q("severity, advisory, component, release, "
                                               "first_seen, last_seen"),
                    dir: str = _DIR_Q,
                    principal: Principal = Depends(require_scope("observe"))):
    """The account's CVE findings from SBOM scans -- active by default;
    ``active_only=false`` includes cleared rows (the monitoring history)."""
    ms = request.app.state.metastore
    if release_id is not None:
        _owned(ms.get_release(release_id), principal)
    elif principal.products:
        # the account-wide list names every product's releases: a limited token asks per release
        raise HTTPException(status_code=403, detail="this token is limited to a list of "
                            "products: pass release_id")
    return {"advisories": ms.list_advisories(account_id=principal.account_id,
                                             release_id=release_id, active_only=active_only,
                                             sort=sort, direction=dir, limit=limit,
                                             offset=offset),
            "total": ms.count_advisories(principal.account_id, release_id, active_only)}


class AdvisoryScanRequest(BaseModel):
    release_id: str | None = None          # one release, or the whole live fleet


@admin.post("/advisories/scan", responses={200: {"model": AdvisoryScan}})
def scan_advisories(body: AdvisoryScanRequest, request: Request,
                    principal: Principal = Depends(require_scope("manage"))):
    """Run a scan NOW -- one release, or every release the fleet still runs.
    The daily scheduler calls the same code (audited as actor `scheduler`); this is the
    on-demand edge (a dashboard button, CI), audited as its caller."""
    from . import advisor

    st = request.app.state
    try:
        if body.release_id is not None:
            rel = _owned(st.metastore.get_release(body.release_id), principal)
            out = advisor.scan_release(st, rel, actor=principal.name, wait=False)
            return {"releases_scanned": 1, "findings": out["findings"], "new": out["new"]}
        if principal.products:
            raise HTTPException(status_code=403, detail="this token is limited to a list of "
                                "products: pass release_id")
        return advisor.scan_account(st, principal.account_id, actor=principal.name, wait=False)
    except advisor.ScanBusy:
        raise HTTPException(status_code=409, detail="a scan of this account is already "
                            "running; its findings appear when it ends") from None


@admin.get("/releases/{release_id}/manifest",
           responses={200: {"content": {"application/octet-stream": {}},
                            "description": "the release's SIGNED manifest, byte-exact"}})
def release_manifest(release_id: str, request: Request,
                     principal: Principal = Depends(require_scope("observe"))):
    """Download the signed manifest exactly as published -- the root of trust a
    device verifies. Completes the artifact set for audit workflows."""
    from .errors import ServerError

    st = request.app.state
    rel = _owned(st.metastore.get_release(release_id), principal)
    try:
        data = st.storage.get(rel["manifest_key"])
    except ServerError:
        raise HTTPException(status_code=404,
                            detail="manifest is no longer retained") from None
    return Response(content=data, media_type="application/octet-stream")


@admin.get("/releases/{release_id}/artifacts/{filename}",
           responses={200: {"content": {"application/gzip": {}},
                            "description": "one artifact of the release (full image or a delta)"}})
def release_artifact(release_id: str, filename: str, request: Request,
                     principal: Principal = Depends(require_scope("observe"))):
    """Download ONE of the release's artifacts by the filename its manifest declares --
    the full image or any delta. The filename must be one of the release's declared
    representation urls (a whitelist, so this can never read outside the release's own
    artifact directory). Account-scoped like every release read."""
    from .errors import ServerError

    st = request.app.state
    rel = _owned(st.metastore.get_release(release_id), principal)
    if filename not in {r.get("url") for r in rel["representations"]}:
        raise HTTPException(status_code=404)
    try:
        data = st.storage.get("artifacts/%s/%s" % (release_id, filename))
    except ServerError:
        raise HTTPException(status_code=404,
                            detail="artifact is no longer retained") from None
    return Response(content=data, media_type="application/gzip")


@admin.get("/releases/{release_id}/sbom", responses={200: {"content": {"application/json": {}}, "description": "the release's CycloneDX SBOM"}})
def release_sbom(release_id: str, request: Request,
                 principal: Principal = Depends(require_scope("observe"))):
    """The release's SBOM (CycloneDX JSON), as uploaded at publish -- the dependency evidence
    for the exact bytes this release ships. 404 when the release was published without one
    (an older client) or the object is no longer retained. Account-scoped like every other
    release read."""
    from .errors import ServerError

    st = request.app.state
    rel = _owned(st.metastore.get_release(release_id), principal)
    if not rel.get("sbom_key"):
        raise HTTPException(status_code=404, detail="release has no SBOM")
    try:
        data = st.storage.get(rel["sbom_key"])
    except ServerError:
        raise HTTPException(status_code=404, detail="sbom is no longer retained") from None
    return Response(content=data, media_type="application/json")


@admin.get("/devices", responses={200: {"model": DeviceList}})
def devices(request: Request, product_id: _PID_Q = None,
            limit: int = Query(100, ge=1, le=_MAX_PAGE),
            cohort: str | None = None, offset: int = Query(0, ge=0),
            q: str | None = Query(None, description="name-or-id substring, case-insensitive"),
            cohort_not: str | None = Query(None, description="exclude devices in this cohort"),
            version: str | None = Query(None, description="only devices running this version"),
            older_than_release: str | None = Query(
                None, description="only devices running something older than this release "
                                  "(by payload version) -- a rollout's not-yet-updated set"),
            fell_back: bool = Query(False, description="only devices whose last boot rejected a slot"),
            unconfirmed: bool = Query(False, description="only devices mid-trial (install unconfirmed)"),
            not_seen_since: float | None = Query(
                None, description="only devices with no check-in since this epoch second"),
            seen_since: float | None = Query(
                None, description="only devices that HAVE checked in since this epoch second "
                                  "-- the exact complement of not_seen_since"),
            behind: bool = Query(False, description="only devices with a newer release "
                                                    "published for their own product"),
            up_to_date: bool = Query(False, description="only devices at or past their own "
                                                        "product's newest release -- the "
                                                        "complement of behind among devices "
                                                        "whose product has published one"),
            installed_on: str | None = Query(None, description="only devices whose deployment "
                                                               "was last reported installed on "
                                                               "this UTC day (YYYY-MM-DD) -- one "
                                                               "column of /fleet/installs"),
            failed_on: str | None = Query(None, description="the same for a reported failure"),
            sort: str | None = _sort_q("seen, device, product, version, cohort, first_seen"),
            dir: str = _DIR_Q,
            principal: Principal = Depends(require_scope("observe"))):
    """Every device in the account, with what it is running and when it last checked
    in. On the list contract (`limit`, `offset`, `sort`, `dir`, `total`), plus the
    filters a fleet view actually needs: `product_id` and `cohort` to narrow,
    `version` and `older_than_release` to find what is behind, `fell_back` and
    `unconfirmed` for devices that need attention, `not_seen_since` / `seen_since` (an
    epoch second) for the ones that have gone quiet, or are alive, and `behind` /
    `up_to_date` for the two halves of the adoption the fleet summary counts, and
    `installed_on` / `failed_on` for one day of the install series as a list."""
    ms = request.app.state.metastore
    older = None                                    # the release's (payload_version, publish_seq)
    if older_than_release is not None:
        rel = _owned(ms.get_release(older_than_release), principal)
        older = (rel["payload_version"], rel["publish_seq"])
    return {"devices": _with_fallback_version(ms.list_devices(
                product_id, limit, account_id=principal.account_id, cohort=cohort, offset=offset,
                sort=sort, direction=dir, q=q, cohort_not=cohort_not, version=version,
                older_than=older, fell_back=fell_back or None, unconfirmed=unconfirmed or None,
                not_seen_since=not_seen_since, products=principal.scoped(),
                seen_since=seen_since, behind=behind or None,
                up_to_date=up_to_date or None, installed_on=installed_on,
                failed_on=failed_on)),
            "total": ms.count_devices(product_id, principal.account_id, cohort, q, cohort_not,
                                      version, older, fell_back or None, unconfirmed or None,
                                      not_seen_since, products=principal.scoped(),
                                      seen_since=seen_since, behind=behind or None,
                                      up_to_date=up_to_date or None,
                                      installed_on=installed_on, failed_on=failed_on)}


@admin.get("/products", responses={200: {"model": ProductList}})
def products(request: Request, limit: int | None = Query(None, ge=1, le=_MAX_PAGE),
             offset: int = Query(0, ge=0),
             sort: str | None = _sort_q("product, devices, releases, newest"), dir: str = _DIR_Q,
             principal: Principal = Depends(require_scope("observe"))):
    """The account's product directory: every product id seen on a device or a
    release, its friendly name and newest version (from the newest release), and
    device / release counts. On the list contract like every collection."""
    rows, total = request.app.state.metastore.page_products(
        account_id=principal.account_id, sort=sort, direction=dir, limit=limit, offset=offset,
        products=principal.scoped())
    return {"products": rows, "total": total}


@admin.get("/products/{product_id}", responses={200: {"model": Product}})
def get_product(product_id: _PID, request: Request,
                principal: Principal = Depends(require_scope("observe"))):
    """One product's directory row (label, newest version, counts). 404 for a product
    the account has never seen, or one outside a product-scoped token."""
    _may_product(product_id, principal)
    rows, _ = request.app.state.metastore.page_products(
        account_id=principal.account_id, products=principal.scoped())
    row = next((r for r in rows if r["product_id"] == product_id), None)
    if row is None:
        raise HTTPException(status_code=404)
    return row


class ProductDeclare(BaseModel):
    product_id: int = Field(ge=0, le=_INT63_MAX)
    """The id from the project's own config (`ota.toml`), which is where it is computed:
    the low 63 bits of sha256("<product>:<board>"). The server does not derive it, so the
    project stays the one place a product is named."""
    display_name: str = ""


@admin.post("/products", responses={200: {"model": ProductDeclared}})
def declare_product(body: ProductDeclare, request: Request,
                    principal: Principal = Depends(require_scope("manage"))):
    """Declare a product for this account before anything has been published to it.

    A product used to come into existence only as a side effect of publishing, which is
    the wrong order for a platform: it wants to create the project, name it, and bind its
    first cameras -- and only then build and publish an image for them. A declared
    product appears in `GET /api/v1/admin/products` with no releases and no devices.

    Idempotent: declaring a product that already exists sets its display name (when one
    is given) and answers `created: false`."""
    ms = request.app.state.metastore
    _may_product(body.product_id, principal)
    known = ms.has_product(body.product_id, account_id=principal.account_id)
    name = _label(body.display_name)
    if not known or name:
        ms.set_product_name(body.product_id, name, account_id=principal.account_id)
    if not known:
        ms.append_audit(actor=principal.name, action="product.create", entity_type="product",
                        entity_id=str(body.product_id), data={"name": name},
                        account_id=principal.account_id, product_id=body.product_id)
    return {"product_id": body.product_id, "product_id_str": str(body.product_id),
            "display_name": name, "created": not known}


@admin.patch("/products/{product_id}/name", responses={200: {"model": ProductRenamed}})
def rename_product(product_id: _PID, body: DeviceName, request: Request,
                   principal: Principal = Depends(require_scope("manage"))):
    """Set a product's display name -- a label for dashboards and lists; the product
    id stays the identity and the manifest's own name shows again when cleared ('').
    A product the account has never seen (no device, no release) is a 404."""
    name = _label(body.name)
    ms = request.app.state.metastore
    _may_product(product_id, principal)
    if not ms.has_product(product_id, account_id=principal.account_id):
        raise HTTPException(status_code=404)
    ms.set_product_name(product_id, name, account_id=principal.account_id)
    ms.append_audit(actor=principal.name, action="product.rename", entity_type="product",
                    entity_id=str(product_id), data={"name": name},
                    account_id=principal.account_id, product_id=product_id)
    return {"product_id": product_id, "product_id_str": str(product_id), "display_name": name}


@admin.post("/products/{product_id}/viewer-grant", responses={200: {"model": ProductViewerGrant}})
def product_viewer_grant(product_id: _PID, request: Request,
                         principal: Principal = Depends(require_scope("observe"))):
    """Mint a short-lived read credential for a product's data across ALL its devices:
    the datalake's product viewer token and the URLs it opens (topics, series). The
    product must be one of the account's (seen on a device or a release), else 404;
    a server with no datalake answers 503."""
    st = request.app.state
    _may_product(product_id, principal)
    if not st.metastore.has_product(product_id, account_id=principal.account_id):
        raise HTTPException(status_code=404)
    grant = datalog_mod.product_grant(st.settings, principal.account_id, product_id)
    if grant is None:
        raise HTTPException(status_code=503, detail="the datalake is not configured")
    return grant


@admin.post("/devices/{device_id}/viewer-grant", responses={200: {"model": ViewerGrant}})
def viewer_grant(device_id: str, request: Request,
                 principal: Principal = Depends(require_scope("observe"))):
    """Mint a short-lived, single-device ``viewer`` credential for a dashboard.

    This is the issuer for the read side: the relay and the datalake both refuse
    anything without a viewer token, and the signing secret lives only here. A
    dashboard backend authenticates its own user however it likes, then calls
    this with its account's ``observe`` token to get a credential it can hand to
    that user's browser.

    Ownership comes from the sticky device->account binding, not from whatever
    the device last claimed, and an unowned device is a 404 like any other
    entity -- so this cannot be used to discover other accounts' devices."""
    grant = _viewer_grant_for(request.app.state, principal, device_id)
    if grant is None:
        raise HTTPException(status_code=404)
    if not grant:
        raise HTTPException(status_code=503, detail="live/viewing is not configured")
    return grant


def _viewer_grant_for(st, principal, device_id: str):
    """One device's viewer grant, or None when the device is not this credential's to
    view (missing, or bound elsewhere -- indistinguishable on purpose), or ``{}`` when
    live/viewing is not configured on this deployment at all."""
    ms = st.metastore
    device = ms.get_device(device_id)
    if device is None:
        return None
    bound = ms.device_account(device_id)          # the sticky binding wins
    owner = bound["account_id"] if bound else device.get("account_id", "")
    if owner != principal.account_id or not principal.may(device.get("product_id")):
        return None
    # A credential for the whole account reads the camera's whole history, every product it
    # was in (the account's data); one limited to some products reads only what the camera
    # filed under the product it is in now, not the one it was moved from.
    # The relay token names the credential it was minted for (live.member_of), so the relay
    # holds that credential's viewers to a few however many grants it asks for.
    grant = live_mod.viewer_grant(
        st.settings, device_id, (device.get("streams") or "").split(","),
        datalake_url=getattr(st.settings, "datalake_url", "") or "", account_id=owner,
        product=(device.get("product_id") or 0) if principal.products else "*",
        member=live_mod.member_of(principal.key))
    return grant if grant is not None else {}


class ViewerGrantsRequest(BaseModel):
    device_ids: list[str]


_VIEWER_GRANTS_MAX = 100


@admin.post("/devices/viewer-grants", responses={200: {"model": ViewerGrants}})
def viewer_grants(body: ViewerGrantsRequest, request: Request,
                  principal: Principal = Depends(require_scope("observe"))):
    """Viewer grants for a page of devices in one call -- a dashboard drawing a hundred
    tiles should not have to make a hundred round trips to mint a hundred credentials.

    Each entry is exactly what the single-device call returns, or ``null`` for a device
    this credential may not view (missing, bound to another account, outside a limited
    token's products -- the page still renders, with that tile empty). At most 100 ids,
    which is a page; 400 above that. 503 only when live/viewing is not configured at all.
    """
    if len(body.device_ids) > _VIEWER_GRANTS_MAX:
        raise HTTPException(status_code=400,
                            detail="at most %d device ids per call" % _VIEWER_GRANTS_MAX)
    st = request.app.state
    if not (st.settings.live_relay_url and st.settings.live_token_secret) \
            and not (getattr(st.settings, "datalake_url", "") and st.settings.datalake_token_secret):
        raise HTTPException(status_code=503, detail="live/viewing is not configured")
    return {"grants": {did: (_viewer_grant_for(st, principal, did) or None)
                       for did in dict.fromkeys(body.device_ids)}}


@admin.get("/audit", responses={200: {"model": AuditList}})
def audit(request: Request, since: int = 0,
          limit: int = Query(100, ge=1, le=_MAX_PAGE), offset: int = Query(0, ge=0),
          entity_id: str | None = None, newest: bool = False,
          action: str | None = Query(None, description="only this action, e.g. device.refused"),
          action_not: str | None = Query(None, description="hide one action, e.g. advisory.scan"),
          sort: str | None = _sort_q("when, action, actor, entity"), dir: str = _DIR_Q,
          account_id: str | None = Query(None, description="(server root only) one account's log"),
          all_accounts: bool = Query(False, alias="all",
                                     description="(server root only) every account's log"),
          principal: Principal = Depends(require_scope("observe"))):
    """The append-only record. ``entity_id`` narrows it to one release, rollout,
    or device -- a dashboard's per-entity history. ``newest`` returns the most
    recent events first (otherwise: append order from ``since``, a log tail);
    ``sort``/``dir`` generalise both, ``offset`` pages, ``total`` counts the filter.

    A product-limited credential reads the history of ITS products: the entries that
    happened to one of them, and not the account-level ones (tokens, billing, other
    products) that belong to whoever owns the account rather than to its customer."""
    ms = request.app.state.metastore
    # `scoped()` is None for an ordinary token (the whole account) and a list for a
    # limited one -- deliberately not the empty list for the unlimited case, where empty
    # would mean "allowed nothing".
    products = principal.scoped()
    scope = principal.account_id
    if ACCOUNT_ROOT in principal.scopes:
        # The server's root reads any account's log by naming it, or every account's at
        # once with `all` -- the operator's console, and no one else's: an account
        # credential's `account_id` is its own, whatever it puts in the query.
        scope = None if all_accounts else (account_id or principal.account_id or None)
    return {"events": ms.read_audit(limit, since, account_id=scope,
                                    entity_id=entity_id, newest=newest, sort=sort,
                                    direction=dir, offset=offset, action_not=action_not,
                                    action=action, products=products),
            "total": ms.count_audit(since, scope, entity_id, action_not, action,
                                    products=products)}


# --- webhooks ---------------------------------------------------------------------------------

class WebhookCreate(BaseModel):
    url: str
    events: list[str] = ["*"]
    description: str = ""


class WebhookPatch(BaseModel):
    url: str | None = None
    events: list[str] | None = None
    description: str | None = None
    active: bool | None = None


def _public_hook(hook: dict) -> dict:
    return {k: v for k, v in hook.items() if k not in ("secret", "account_id")}


def _clean_events(events: list[str]) -> list[str]:
    out = []
    for e in events:
        e = (e or "").strip()
        if not e or len(e) > 64:
            raise HTTPException(status_code=400, detail="an event name is empty or too long")
        if e != "*" and not all(part.replace("_", "").isalnum() or part == "*"
                                for part in e.split(".")):
            raise HTTPException(status_code=400, detail=f"not an event pattern: {e!r}")
        if e not in out:
            out.append(e)
    if not out:
        raise HTTPException(status_code=400, detail="subscribe to at least one event ('*' for all)")
    return out


def _checked_url(request: Request, url: str) -> str:
    try:
        return webhooks_mod.check_url(url, allow_private=request.app.state.settings.webhook_allow_private)
    except webhooks_mod.WebhookError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _own_hook(ms, webhook_id: str, principal: Principal) -> dict:
    hook = ms.get_webhook(webhook_id, principal.account_id)
    if hook is None:
        raise HTTPException(status_code=404)
    return hook


@admin.get("/webhooks", responses={200: {"model": WebhookList}})
def list_webhooks(request: Request, principal: Principal = Depends(require_account_scope("manage"))):
    """The account's endpoints, and the event catalogue a subscription may name. Secrets
    are never listed: one was shown at creation, `rotate` mints another."""
    ms = request.app.state.metastore
    return {"webhooks": [_public_hook(h) for h in ms.list_webhooks(principal.account_id)],
            "events": webhooks_mod.EVENTS}


@admin.post("/webhooks", responses={200: {"model": WebhookCreated}})
def create_webhook(body: WebhookCreate, request: Request,
                   principal: Principal = Depends(require_account_scope("manage"))):
    """Subscribe an HTTPS endpoint to some of the account's events. Every matching audit
    entry is POSTed to it as JSON, signed with the secret this call returns ONCE. The URL
    must resolve to a public address (a self-host may allow private ones); at most 20
    endpoints per account."""
    ms = request.app.state.metastore
    if ms.count_webhooks(principal.account_id) >= webhooks_mod.MAX_ENDPOINTS:
        raise HTTPException(status_code=409, detail=f"at most {webhooks_mod.MAX_ENDPOINTS} endpoints per account")
    url = _checked_url(request, body.url)
    events = _clean_events(body.events)
    secret = "whsec_" + secrets.token_urlsafe(32)
    hook = ms.add_webhook(account_id=principal.account_id, url=url, events=events, secret=secret,
                          description=body.description[:200], created_by=principal.name)
    ms.append_audit(actor=principal.name, action="webhook.create", entity_type="webhook",
                    entity_id=hook["webhook_id"], data={"url": url, "events": events},
                    account_id=principal.account_id)
    return {**_public_hook(hook), "secret": secret}


@admin.get("/webhooks/{webhook_id}", responses={200: {"model": Webhook}})
def get_webhook(webhook_id: str, request: Request,
                principal: Principal = Depends(require_account_scope("manage"))):
    """One endpoint: its subscription, its consecutive-failure count, and the last
    delivery's status."""
    return _public_hook(_own_hook(request.app.state.metastore, webhook_id, principal))


@admin.patch("/webhooks/{webhook_id}", responses={200: {"model": Webhook}})
def update_webhook(webhook_id: str, body: WebhookPatch, request: Request,
                   principal: Principal = Depends(require_account_scope("manage"))):
    """Change the URL, the subscription or the description, or switch the endpoint off
    and on. Re-enabling one the server disabled clears its failure count."""
    ms = request.app.state.metastore
    _own_hook(ms, webhook_id, principal)
    fields: dict = {}
    if body.url is not None:
        fields["url"] = _checked_url(request, body.url)
    if body.events is not None:
        fields["events"] = _clean_events(body.events)
    if body.description is not None:
        fields["description"] = body.description[:200]
    if body.active is not None:
        fields["active"] = 1 if body.active else 0
    if not fields:
        raise HTTPException(status_code=400, detail="nothing to change")
    ms.update_webhook(webhook_id, **fields)
    ms.append_audit(actor=principal.name, action="webhook.update", entity_type="webhook",
                    entity_id=webhook_id, data=fields, account_id=principal.account_id)
    return _public_hook(ms.get_webhook(webhook_id))


@admin.delete("/webhooks/{webhook_id}", responses={200: {"model": WebhookDeleted}})
def delete_webhook(webhook_id: str, request: Request,
                   principal: Principal = Depends(require_account_scope("manage"))):
    """Remove an endpoint and its delivery history. Pending deliveries are dropped."""
    ms = request.app.state.metastore
    hook = _own_hook(ms, webhook_id, principal)
    ms.delete_webhook(webhook_id)
    ms.append_audit(actor=principal.name, action="webhook.delete", entity_type="webhook",
                    entity_id=webhook_id, data={"url": hook["url"]}, account_id=principal.account_id)
    return {"webhook_id": webhook_id, "deleted": True}


@admin.post("/webhooks/{webhook_id}/rotate", responses={200: {"model": WebhookCreated}})
def rotate_webhook(webhook_id: str, request: Request,
                   principal: Principal = Depends(require_account_scope("manage"))):
    """A new signing secret, shown once; the old one stops verifying immediately."""
    ms = request.app.state.metastore
    _own_hook(ms, webhook_id, principal)
    secret = "whsec_" + secrets.token_urlsafe(32)
    ms.update_webhook(webhook_id, secret=secret)
    ms.append_audit(actor=principal.name, action="webhook.update", entity_type="webhook",
                    entity_id=webhook_id, data={"secret": "rotated"}, account_id=principal.account_id)
    return {**_public_hook(ms.get_webhook(webhook_id)), "secret": secret}


@admin.post("/webhooks/{webhook_id}/test", responses={200: {"model": WebhookPinged}})
def ping_webhook(webhook_id: str, request: Request,
                 principal: Principal = Depends(require_account_scope("manage"))):
    """Queue a `webhook.ping` event to this endpoint alone, whatever it subscribes to,
    so a receiver can be checked end to end. The worker sends it on its next pass; one more
    is refused (429) while it is still pending, since the one worker sends every account's
    deliveries in turn."""
    ms = request.app.state.metastore
    _own_hook(ms, webhook_id, principal)
    pending, _ = ms.list_deliveries(webhook_id, limit=50, status="pending")
    if any(d["event"] == "webhook.ping" for d in pending):
        raise HTTPException(429, "a test ping to this endpoint is still pending",
                            headers={"Retry-After": "30"})
    # the account's own entry, kept from its other endpoints
    seq = ms.append_audit(actor=principal.name, action="webhook.ping", entity_type="webhook",
                          entity_id=webhook_id, data={"requested_by": principal.name},
                          account_id=principal.account_id, fan_out=False)
    return {"webhook_id": webhook_id, "delivery_id": ms.enqueue_delivery(webhook_id, seq, "webhook.ping")}


@admin.get("/webhooks/{webhook_id}/deliveries", responses={200: {"model": DeliveryList}})
def list_deliveries(webhook_id: str, request: Request,
                    status: str | None = Query(None, description="pending, delivered or dead"),
                    limit: int = Query(50, ge=1, le=_MAX_PAGE), offset: int = Query(0, ge=0),
                    principal: Principal = Depends(require_account_scope("manage"))):
    """What was sent to this endpoint, newest first: the event, the attempt count, the
    last response code or error, and when it landed. Bodies are not kept."""
    ms = request.app.state.metastore
    _own_hook(ms, webhook_id, principal)
    if status not in (None, "pending", "delivered", "dead"):
        raise HTTPException(status_code=400, detail="status is pending, delivered or dead")
    rows, total = ms.list_deliveries(webhook_id, limit=limit, offset=offset, status=status)
    return {"deliveries": rows, "total": total}


@admin.post("/webhooks/{webhook_id}/deliveries/{delivery_id}/retry", responses={200: {"model": Delivery}})
def retry_delivery(webhook_id: str, delivery_id: str, request: Request,
                   principal: Principal = Depends(require_account_scope("manage"))):
    """Send a dead delivery again, now. The attempt count carries on from where it was."""
    ms = request.app.state.metastore
    _own_hook(ms, webhook_id, principal)
    d = ms.get_delivery(delivery_id, webhook_id)
    if d is None:
        raise HTTPException(status_code=404)
    if d["status"] != "dead":
        raise HTTPException(status_code=409, detail=f"the delivery is {d['status']}, not dead")
    ms.retry_delivery(delivery_id)
    return ms.get_delivery(delivery_id, webhook_id)
