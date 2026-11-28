"""The FastAPI application factory + the device-facing API.

``create_app(settings, *, storage, metastore, verifier, admin_auth)`` is the embeddable core:
every collaborator is injectable (OpenMV's website supplies its own), defaulting to the
settings-driven backends for self-hosters. The device endpoints:

* ``POST /api/v1/check`` -- rate-limit (per IP) -> **registration verify** (unregistered leaves
  zero footprint) -> **signature check** (unsigned gets offers only) -> device-registry upsert ->
  rollout decision -> a capability manifest URL.
* ``GET /d/{token}/{filename}`` -- the capability gateway: validate the token, then 302-redirect
  to a presigned artifact URL (s3) or stream it (local). One token guards the whole bundle.
* ``GET /healthz``.

Routes live at module scope (not closed over ``create_app``) so FastAPI can resolve their type
hints under ``from __future__ import annotations``; per-request collaborators come off
``request.app.state``.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, RedirectResponse,
                               StreamingResponse)
from pydantic import BaseModel, Field, field_validator

from openmv_ota import __version__
from openmv_ota.ota import checkin_sig
from openmv_ota.ota import boot_journal
from openmv_ota.ota.install_record import REASONS as STUB_REASONS

from . import capability
from . import datalog as datalog_mod
from . import keykeeper as keykeeper_mod
from . import live as live_mod
from .auth import TokenAuth
from .scopes import allows
from .errors import ServerError
from .metastore import build_metastore
from .ratelimit import RateLimiter, SharedRateLimiter
from .schemas import CheckAnswer, Health, KeykeeperChain, Ok
from .rollout import (AUTOPAUSE_MIN_ATTEMPTED, autopause_floor, fallback_payload_version,
                      offers_update, ramp_action, running_body_sha256, settled,
                      should_autopause, soak_elapsed_s, staged_in, stub_meets)
from .storage import build_storage
from .verify import Registration, build_verifier

# A throttled check-in is told to retry after this many seconds, chosen at random per answer.
_THROTTLED_RETRY_S = (60, 300)


def _paced(settings) -> int:
    """The poll backoff to hand a device, spread by +/- ``poll_jitter`` so a fleet that checked
    in together does not return in step (see ``poll_jitter``). Never below 1 s. ``poll_jitter``
    of 0 returns ``poll_after_s`` unchanged, which is what the tests that pin an exact value set."""
    base = settings.poll_after_s
    jitter = settings.poll_jitter
    if jitter <= 0:
        return base
    return max(1, round(base * random.uniform(1.0 - jitter, 1.0 + jitter)))  # noqa: S311 - jitter


router = APIRouter()

_MEDIA = {"manifest.bin": "application/octet-stream"}

# --- human-readable API reference (ReDoc, self-hosted) --------------------------------------

_DOCS_DIR = Path(__file__).parent / "docs_static"

# JSON answers: nothing to load, nothing to frame, nothing to post to.
_API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"
# The self-hosted ReDoc page: same origin for everything it fetches, plus the inline
# style and script ReDoc and the theme toggle need.
_DOCS_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
             "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
             "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")

_API_DESCRIPTION = """\
The OpenMV OTA update server delivers **signed over-the-air updates** to OpenMV
cameras. Update bundles are signed at build time and verified on-device; the
server distributes them and manages rollouts, and never holds signing keys.

## Device flow

A camera checks in at `POST /api/v1/check`; if an update is offered it downloads
the bundle over a short-lived link, then reports the result at
`POST /api/v1/feedback`.

## Authentication

* **Device endpoints** are rate-limited and gated by device registration.
* **Admin and publishing endpoints** use `Authorization: Bearer <token>`; tokens
  belong to an account and carry scopes (`publish`, `manage`, `observe`,
  `accounts`), and every operation is scoped to the token's account.

Self-hosting and operations are covered in the
[server manual](https://github.com/openmv/openmv-ota/blob/main/docs/tutorial/21-self-hosting.md).

## The objects, and where they come from

**Account** — the tenant. Every token belongs to one, and every read and write is
scoped to it: another account's release, device or rollout answers **404**, the same
as one that does not exist.

A token may be narrowed further to a **list of products** (`products` on
`POST /accounts/{account_id}/tokens`). Then every collection read is filtered to
that list, every entity outside it answers 404 — the same answer another account's
would give, so the error cannot be used to discover product ids — and any write
naming another product is refused. That is the credential a platform hands its own
customer: `scopes` says what it may do, `products` says what it may do it to. The
audit log shows such a token the rows that name one of its products and no others,
and the routes that act on the account as a whole (webhooks, roots, desk keys,
registrations, cohort labels) refuse it with a 403. Such a token cannot also carry
the operator `accounts` scope.

**Product** — a `(product, board)` pair, identified by a 32-bit `product_id` that is
**computed, not assigned**: the low 63 bits of `sha256("<product>:<board>")`, so the
same name and board always give the same id, on any machine, without a round trip. A
million products collide with probability around 5e-8, and publishing a second product
name onto an id the account already knows is refused rather than merged -- the id is a
device's cross-flash guard, so a silent merge would offer one product line's firmware
to another's devices. Two consequences worth planning around: one product line built
for two camera models is **two products** here, and you may override the id in the
project config if you would rather map it onto your own identifiers.

**Reading a product id from JavaScript.** The id is 63 bits, and JSON numbers are
IEEE doubles in JS: anything above 2^53 is rounded by `JSON.parse`, silently, and a
lookup with the rounded value simply misses. Every response that carries
`product_id` also carries **`product_id_str`**, the same value as a string — read
that one from JS or TS (or parse with a reviver that yields `BigInt`). Python and
MicroPython are exact and can use either.

There is no "create product" call. A product exists once something refers to it —
publishing a release for that id, or a device checking in reporting it — and then
appears in `GET /api/v1/admin/products`, where `PATCH .../name` gives it a label for
humans.

**Device** — a camera. It is not enrolled through this API: `account_id` and
`product_id` are built into the firmware it ships with, and the first valid check-in
*learns* the binding, which is then sticky. `POST /devices/{device_id}/account` is the
operator override for recovering a device bound to the wrong account.
`GET /api/v1/admin/devices` is the fleet view, with the filters a support workflow
needs (`fell_back`, `unconfirmed`, `not_seen_since`).

**Cohort** — a label on a device within a product (`__default__` until you set one),
and the unit a rollout targets. `pilot`, `early`, `rest`, or one per customer site.

**Release → rollout** — publishing uploads signed bytes; it does not ship them.
`POST /api/v1/admin/rollouts` offers a release to a cohort at a percentage, raises it
as the numbers hold, and pauses itself if failures cross the threshold you set.

## Reading collections

Every collection read (`/releases`, `/rollouts`, `/devices`, `/products`, `/audit`)
takes `limit`, `offset`, `sort` and `dir`, and answers with the rows **and a
filter-aware `total`**. Page on `total`, never on "a short page means the end".

## Reaching the other services

Live video and device data are separate services, and this server is what authorises
them: `POST /devices/{device_id}/viewer-grant` and
`POST /products/{product_id}/viewer-grant` mint short-lived tokens for the live relay
and the datalake. A camera gets its ingest credential the same way, in the answer to
its check-in. Nothing else hands out those tokens.
"""

_OPENAPI_TAGS = [
    {"name": "Device API",
     "description": "Called by cameras in the field: check-in, capability-URL downloads, "
                    "and install feedback."},
    {"name": "Admin",
     "description": "Account-scoped management of accounts, tokens, rollouts, cohorts, and "
                    "devices. Bearer-token auth with scopes."},
    {"name": "Publishing",
     "description": "Upload and publish signed release bundles built by `openmv-ota build`."},
    {"name": "Health", "description": "Liveness probe."},
]

# The docs page carries OpenMV's standard theme toggle (same button graphics, same
# Auto -> Light -> Dark cycle, same `theme-preference` localStorage key as the other
# OpenMV sites). ReDoc takes its colors at init time, so the toggle re-inits ReDoc
# with the matching theme object; the logo swaps to the white variant on dark.
_REDOC_HTML = """<!DOCTYPE html>
<html>
<head>
<title>OpenMV OTA Update Server — API Reference</title>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<meta name="color-scheme" content="light dark"/>
<link rel="icon" type="image/x-icon" href="/favicon.ico"/>
<script>
/* Apply theme before first paint to avoid a flash of the wrong theme. */
(function () {
  try {
    var pref = localStorage.getItem('theme-preference') || 'auto';
    var resolved = pref === 'auto'
      ? (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light') : pref;
    document.documentElement.dataset.theme = resolved;
    document.documentElement.dataset.themePref = pref;
  } catch (e) {
    document.documentElement.dataset.theme = 'light';
    document.documentElement.dataset.themePref = 'auto';
  }
})();
</script>
<style>
  body { margin: 0; padding: 0; }
  :root[data-theme="dark"] body { background: #0f172a; }
  :root[data-theme="dark"] .menu-content input { color: #e7eefb; }
  /* Schema header labels ("REQUEST BODY SCHEMA:", the content-type chip) keep
     ReDoc's default dark ink regardless of theme — lift them in dark mode. */
  :root[data-theme="dark"] .api-content h5,
  :root[data-theme="dark"] .api-content h5 span { color: #9fb8d8; }
  /* Sample tabs: ReDoc's selected tab is white-on-anything by default. Restyle
     for dark; response tabs (.tab-success/.tab-error) keep their status colors. */
  :root[data-theme="dark"] .react-tabs__tab--selected {
    background: #0f172a;
    border: 1px solid #475569;
  }
  :root[data-theme="dark"] .react-tabs__tab--selected:not(.tab-success):not(.tab-error) {
    color: #e7eefb;
  }
  :root[data-theme="dark"] .react-tabs__tab--selected.tab-success { color: #34d399; }
  /* ReDoc draws the heading anchor as a DARK glyph inside a base64 background-image,
     so on a dark page it is a dark smudge on dark. Invert it rather than swap in our
     own icon: it stays ReDoc's mark, just legible. */
  :root[data-theme="dark"] .share-link::before { filter: invert(1); opacity: 0.55; }
  :root[data-theme="dark"] .share-link:hover::before { opacity: 0.95; }
  :root[data-theme="dark"] .react-tabs__tab--selected.tab-error { color: #f87171; }
  /* Deep-link anchor icon in section/tag headings: ReDoc's default (~#9E9EFF)
     is too low-contrast on the dark slate -- use the theme accent. */
  :root[data-theme="dark"] .api-content h1 > a,
  :root[data-theme="dark"] .api-content h2 > a,
  :root[data-theme="dark"] .api-content h3 > a { color: #60a5fa; }
  /* Tighten only the intro prose: the markdown sections of info.description get
     `section/` ids, and the title/description block is .api-content's first child
     (40px bottom padding by default). The endpoint groups (`tag/` ids) keep
     ReDoc's default spacing. */
  div[id^="section/"] { padding-top: 16px; padding-bottom: 16px; }
  .api-content > div:first-child { padding-bottom: 16px; }

  /* Slim fixed header bar: the toggle lives here (never floats over content).
     ReDoc is told about it via scrollYOffset, so its sticky sidebar and
     endpoint headers start below the bar. */
  .topbar {
    position: fixed; top: 0; left: 0; right: 0; height: 3.25rem; z-index: 1000;
    display: flex; align-items: center; justify-content: space-between;
    padding: 0 1rem; box-sizing: border-box;
    background: #ffffff; border-bottom: 1px solid #d1d5db;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  :root[data-theme="dark"] .topbar { background: #1e293b; border-bottom-color: #475569; }
  .topbar-title {
    display: flex; align-items: center; gap: 0.75rem;
    color: #6b7280; font-size: 0.875rem; font-weight: 600;
  }
  :root[data-theme="dark"] .topbar-title { color: #94a3b8; }
  /* The full wordmark: blue in light mode, swapped to the white variant in dark. */
  .topbar-logo { height: 1.75rem; width: auto; display: block; }
  :root[data-theme="dark"] img.topbar-logo { content: url("/docs/logo-dark.png"); }
  /* Nudge the label down so it sits on the wordmark's visual baseline. */
  .topbar-label { margin-top: 0.3rem; }
  #redoc-container { padding-top: 3.25rem; }

  .theme-toggle {
    display: inline-flex; align-items: center; justify-content: center;
    width: 2.25rem; height: 2.25rem; padding: 0; flex-shrink: 0;
    background: transparent; border: 1px solid #d1d5db; border-radius: 50%;
    color: #6b7280; cursor: pointer;
  }
  .theme-toggle:hover { color: #111827; border-color: #9ca3af; }
  :root[data-theme="dark"] .theme-toggle { border-color: #475569; color: #94a3b8; }
  :root[data-theme="dark"] .theme-toggle:hover { color: #f1f5f9; border-color: #64748b; }
  .theme-toggle svg { width: 1rem; height: 1rem; display: none; }
  :root[data-theme-pref="auto"]  .theme-toggle .icon-auto,
  :root[data-theme-pref="light"] .theme-toggle .icon-light,
  :root[data-theme-pref="dark"]  .theme-toggle .icon-dark { display: block; }

  /* Language switcher: the globe borrows .theme-toggle's button styling (it has
     no icon-auto/light/dark class, so un-hide its svg). English-only for now —
     the menu is the standard rail for future translations. */
  .topbar-controls { display: flex; align-items: center; gap: 0.5rem; }
  .lang-toggle svg { display: block; }
  .lang-switcher { position: relative; }
  .lang-menu {
    position: absolute; top: calc(100% + 0.375rem); right: 0; z-index: 1100;
    min-width: 11rem; max-height: 70vh; overflow-y: auto;
    margin: 0; padding: 0.25rem; list-style: none;
    background: #ffffff; border: 1px solid #d1d5db; border-radius: 0.5rem;
    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.1);
  }
  :root[data-theme="dark"] .lang-menu {
    background: #1e293b; border-color: #475569; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.4);
  }
  .lang-menu[hidden] { display: none; }
  .lang-menu li { margin: 0; padding: 0; }
  .lang-option {
    display: block; width: 100%; margin: 0; padding: 0.375rem 0.75rem;
    font-size: 0.875rem; font-family: inherit; text-align: left;
    background: transparent; border: none; border-radius: 0.375rem;
    color: #111827; cursor: pointer;
  }
  :root[data-theme="dark"] .lang-option { color: #f1f5f9; }
  .lang-option:hover { background: rgba(0, 0, 0, 0.04); }
  :root[data-theme="dark"] .lang-option:hover { background: rgba(255, 255, 255, 0.06); }
  .lang-option[aria-current="true"] { font-weight: 600; color: #2563eb; }
  :root[data-theme="dark"] .lang-option[aria-current="true"] { color: #60a5fa; }
</style>
</head>
<body>
<div class="topbar">
<span class="topbar-title"><img class="topbar-logo" src="/docs/logo.png" alt="OpenMV"> <span class="topbar-label">API Reference</span></span>
<div class="topbar-controls">
<div class="lang-switcher">
<button type="button" class="theme-toggle lang-toggle" aria-haspopup="true" aria-expanded="false" aria-label="Language" title="Language">
<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>
</button>
<ul class="lang-menu" role="menu" hidden>
<li role="none"><button type="button" role="menuitem" class="lang-option" data-lang="en" aria-current="true">English</button></li>
</ul>
</div>
<button type="button" class="theme-toggle" aria-label="Toggle theme" title="Theme">
<svg class="icon-auto"  width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="4" width="20" height="14" rx="2"/><line x1="8" y1="20" x2="16" y2="20"/><line x1="12" y1="16" x2="12" y2="20"/></svg>
<svg class="icon-light" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><line x1="12" y1="2" x2="12" y2="5"/><line x1="12" y1="19" x2="12" y2="22"/><line x1="2" y1="12" x2="5" y2="12"/><line x1="19" y1="12" x2="22" y2="12"/><line x1="4.93" y1="4.93" x2="7.05" y2="7.05"/><line x1="16.95" y1="16.95" x2="19.07" y2="19.07"/><line x1="4.93" y1="19.07" x2="7.05" y2="16.95"/><line x1="16.95" y1="7.05" x2="19.07" y2="4.93"/></svg>
<svg class="icon-dark"  width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>
</button>
</div>
</div>
<div id="redoc-container"></div>
<script src="/docs/redoc.standalone.js"></script>
<script>
(function () {
  var LIGHT = {};
  var DARK = {
    colors: {
      primary: { main: "#60a5fa" },
      success: { main: "#34d399" },
      error: { main: "#f87171" },
      warning: { main: "#fbbf24" },
      text: { primary: "#e7eefb", secondary: "#9fb8d8" },
      border: { dark: "#334155", light: "#1e293b" }
    },
    sidebar: { backgroundColor: "#1e293b", textColor: "#e7eefb" },
    rightPanel: { backgroundColor: "#1e293b" },
    schema: { nestedBackground: "#273449", typeNameColor: "#9fb8d8",
              typeTitleColor: "#9fb8d8" },
    typography: { code: { backgroundColor: "#1e293b", color: "#e7eefb" } }
  };
  var media = window.matchMedia('(prefers-color-scheme: dark)');

  function resolve(pref) { return pref === 'auto' ? (media.matches ? 'dark' : 'light') : pref; }

  function render() {
    var dark = document.documentElement.dataset.theme === 'dark';
    Redoc.init('/openapi.json', { scrollYOffset: 52, theme: dark ? DARK : LIGHT },
               document.getElementById('redoc-container'));
  }

  function apply(pref) {
    document.documentElement.dataset.themePref = pref;
    document.documentElement.dataset.theme = resolve(pref);
    render();
  }

  // The globe borrows .theme-toggle styling but is not a theme control.
  document.querySelector('.theme-toggle:not(.lang-toggle)').addEventListener('click', function () {
    var order = ['auto', 'light', 'dark'], current;
    try { current = localStorage.getItem('theme-preference') || 'auto'; } catch (e) { current = 'auto'; }
    var next = order[(order.indexOf(current) + 1) % order.length];
    try { localStorage.setItem('theme-preference', next); } catch (e) {}
    apply(next);
  });

  // Language switcher (same behavior as OpenMV's other sites: cookie + reload).
  var langBtn = document.querySelector('.lang-toggle');
  var langMenu = document.querySelector('.lang-menu');
  function closeLangMenu() { langMenu.hidden = true; langBtn.setAttribute('aria-expanded', 'false'); }
  langBtn.addEventListener('click', function (e) {
    e.stopPropagation();
    var willOpen = langMenu.hidden;
    langMenu.hidden = !willOpen;
    langBtn.setAttribute('aria-expanded', String(willOpen));
  });
  langMenu.querySelectorAll('.lang-option').forEach(function (opt) {
    opt.addEventListener('click', function () {
      var code = opt.getAttribute('data-lang');
      if (!code) return;
      document.cookie = 'lang=' + encodeURIComponent(code) + ';path=/;max-age=31536000;samesite=Lax';
      location.reload();
    });
  });
  document.addEventListener('click', function () { if (!langMenu.hidden) closeLangMenu(); });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && !langMenu.hidden) closeLangMenu();
  });

  if (media.addEventListener) {
    media.addEventListener('change', function () {
      var pref;
      try { pref = localStorage.getItem('theme-preference') || 'auto'; } catch (e) { pref = 'auto'; }
      if (pref === 'auto') apply(pref);
    });
  }

  render();
})();
</script>
</body>
</html>
"""


@router.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")


@router.get("/docs", include_in_schema=False)
def docs_page():
    # no-cache: revalidate on every visit so deploys (and reviews) show current HTML;
    # the heavy assets (redoc bundle, logos) remain cacheable.
    return HTMLResponse(_REDOC_HTML, headers={"Cache-Control": "no-cache"})


@router.get("/docs/redoc.standalone.js", include_in_schema=False)
def docs_js():
    return FileResponse(_DOCS_DIR / "redoc.standalone.js", media_type="text/javascript")


@router.get("/docs/logo.png", include_in_schema=False)
def docs_logo():
    return FileResponse(_DOCS_DIR / "logo.png", media_type="image/png")


@router.get("/docs/logo-dark.png", include_in_schema=False)
def docs_logo_dark():
    return FileResponse(_DOCS_DIR / "logo-dark.png", media_type="image/png")


@router.get("/favicon.ico", include_in_schema=False)
def favicon():  # the OpenMV aperture icon mark (browsers request this path by default)
    return FileResponse(_DOCS_DIR / "favicon.ico", media_type="image/x-icon")


_INT32_MAX = 0x7FFFFFFF      # the largest version (or stub version) a fleet row holds
_INT63_MAX = (1 << 63) - 1   # ...and the largest product id (signed 64-bit columns)
_UINT32_MAX = 0xFFFFFFFF     # ...and the largest payload version


def _storable(text: str) -> str:
    """``text`` as a store keeps it: no NUL and no lone surrogate (JSON can carry both, and
    Postgres refuses both -- an error after the request has started writing)."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


# Control characters, the marks that reorder the text around them (U+061C, U+200E/F,
# U+202A-U+202E, U+2066-U+2069), the line and paragraph separators (U+2028/9, which split a
# line as a newline does), and the characters that show as nothing (U+200B-D, U+2060-4,
# U+FEFF), which make two words that read alike different.
_UNPRINTABLE = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028\u2029"
                          "\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")


def _word(text: str) -> str:
    """A camera's one-line word as the fleet keeps it: storable, and without what would make
    it read as something else where it is shown -- a newline or an ANSI escape in a log line
    or a terminal table, a right-to-left override turning ``1.2.3-rc`` around on a page."""
    return _UNPRINTABLE.sub("", _storable(text))


class CheckIn(BaseModel):
    device_id: str
    # The numbers are bounded by what stores them: one past its column was an error from the
    # store, after the request had already written what it writes first.
    # A product id is 63 bits (a derived one is the top of a SHA-256): bounding it to 32 here
    # turned away every camera of a project that never set a small one by hand.
    product_id: int = Field(ge=0, le=_INT63_MAX)   # the release<->device join key (from identity())
    account_id: str = ""                     # the maker's account (from identity()); '' = self-host
    board: str | None = None               # camera model, display-only
    product: str | None = None
    app_version: str | None = None
    payload_version: int = Field(0, ge=0, le=_UINT32_MAX)   # major << 24, major up to 255
    publish_seq: int = Field(0, ge=0, lt=2 ** 48)   # the running image's account publish counter
    orders_by_seq: bool = False              # ...and whether THIS camera compares it
    #                                          (its firmware's PRODUCT_ID is 0, so it can be
    #                                          moved between products and a per-product
    #                                          version cannot order its images)
    slot: str | None = None
    representation: str | None = None
    fallback_reason: str | None = None
    confirmed: bool = False
    streams: list[str] = []                  # live image stream names (multi-camera boards);
    #                                          empty -> the default single stream
    # EVERY slot, newest first (v2). The fields above describe the RUNNING image; this says what
    # the device would fall back to, and whether its current image has settled. Absent from a
    # single-image device and from any older payload, which is why every reader treats an empty
    # list as "unknown" rather than as "no fallback".
    slots: list[dict] = []
    # The boot stub that installed and chose the running firmware, on a board that has one:
    # ``{"version": <stub version>, "reason": <install reason code>}``. The fleet carries mixed
    # stub versions forever (a stub never updates itself), and a stub installs only releases
    # whose ``min_stub`` it meets -- so this is what an operator reads to know which cameras a
    # release can reach. None (or absent) = no stub, or a boot the stub did not record.
    # ``journal``, where the stub keeps one: the newest entries of its boot journal, oldest
    # first, each ``[seq, slot, reason, cause_a, cause_b, events]`` (``ota.boot_journal``) --
    # what the stub decided on the boots that were not ordinary ones. The camera sends them
    # with every check-in; each one new to the server becomes a ``device.boot`` audit event.
    # (any JSON: one that is not a report reads as "did not say", see _stub_fields)
    stub: object = None
    # The image that last failed to install on this camera: ``{"image": <sha256 prefix, 6 hex>,
    # "fails": <in a row>}`` (the camera's hold record). An install that fails before its commit
    # reboots into the image it came from and reports no fallback, so this is the one word of
    # it the server gets. (any JSON: see _hold_fields)
    install_hold: object = None

    @field_validator("product", "app_version", "slot", "representation", "fallback_reason")
    @classmethod
    def _short(cls, v):
        """A camera's words are kept in its fleet row, the audit trail and every webhook they
        reach, and the camera chooses them: each is a short one, cut, never refused (this
        endpoint does not turn a camera away over a cosmetic field)."""
        return _word(v)[:_REASON_MAX] if v else v

    @field_validator("streams")
    @classmethod
    def _few(cls, v):
        return [_word(s)[:_STREAM_MAX] for s in v[:_STREAMS_MAX]]


def _stub_fields(stub) -> tuple[int | None, str | None]:
    """The device-row columns from a check-in's ``stub``: ``(version, reason)``, the reason
    decoded to the install record's word (``normal``, ``trial``, ``reverted``, ``reinstalled``,
    ``repaired``; ``unknown-<n>`` for a code a newer stub wrote) so a reader never has to know
    the codes. Anything that is not a well-formed report
    reads as "did not say" rather than failing the check-in -- the camera is the one party
    this endpoint must never refuse over a cosmetic field."""
    if not isinstance(stub, dict):
        return None, None
    version, reason = stub.get("version"), stub.get("reason")
    if isinstance(version, bool) or not isinstance(version, int) \
            or not 0 <= version <= _INT32_MAX:
        return None, None
    if isinstance(reason, bool) or not isinstance(reason, int):
        return version, "unknown"
    return version, boot_journal.name(STUB_REASONS, reason)


_HOLD_IMAGE = re.compile(r"[0-9a-f]{6}")


def _hold_fields(hold) -> tuple[str, int] | None:
    """``(image prefix, failures in a row)`` from a check-in's ``install_hold``, or None for
    anything that is not a well-formed report (read as "did not say", never a refusal)."""
    if not isinstance(hold, dict):
        return None
    image, fails = hold.get("image"), hold.get("fails")
    if not isinstance(image, str) or not _HOLD_IMAGE.fullmatch(image) \
            or isinstance(fails, bool) or not isinstance(fails, int) or not 1 <= fails <= 255:
        return None
    return image, fails


def _journal_entries(stub) -> list:
    """The boot journal entries a check-in's ``stub`` carries (none when it carries none)."""
    return boot_journal.from_wire(stub.get("journal")) if isinstance(stub, dict) else []


class Feedback(BaseModel):
    device_id: str
    product_id: int
    account_id: str = ""                     # the maker's account (from identity()); '' = self-host
    board: str | None = None               # firmware board name (for the registration gate)
    release_id: str
    status: str                            # terminal outcome: 'installed' | 'failed'
    reason: str | None = None


_REASON_MAX = 200           # a failure reason is a short code, not a place to write
_STREAMS_MAX, _STREAM_MAX = 16, 64     # image streams a camera names, and a name's length


def _identity(req) -> str:
    """The device identity this server stores, keyed by BOARD as well as unit.

    The unit id a device reports (``omv.board_id()``) is unique among boards of the same
    type -- it is the MCU's die id -- and nothing makes it unique ACROSS types: two
    different parts can report the same bytes. That id is the primary key of the device table, the subject of a
    viewer grant, the relay's room name and the datalake's path segment, so a clash is
    not cosmetic: two physical cameras become one row, the sticky account binding hands
    the second device the first's account, and one customer's live view and telemetry
    open onto another's.

    The registration gate already keys on (board, id) -- the registry has always known
    this -- so the fix is to key the same way here. Qualify the raw unit id with the
    board it came from, after the gate has run on the raw parts. Devices that report no
    board cannot be registered anyway, so they keep the raw id and are served read-only.
    """
    return "%s:%s" % (req.board, req.device_id) if req.board else req.device_id


def _media_type(filename: str) -> str:
    return _MEDIA.get(filename, "application/gzip")


def _artifact_key(release: dict, filename: str) -> str | None:
    """The storage key for the artifact named ``filename`` within ``release`` (or None).

    Derived from the release id and the requested name rather than from a per-format column.
    That is what lets a release carry SEVERAL deltas: it does now, one per base version, and a
    lookup keyed on format would hand every one of them the same stored object -- so a device
    asking for the 1.1.0 patch would receive the 1.0.0 patch, fail its sha256, and never
    install. The name must still match a representation the SIGNED manifest names, so this
    cannot be used to fish for arbitrary keys."""
    if filename == "manifest.bin":
        return release["manifest_key"]
    for rep in release["representations"]:
        if rep["url"].rsplit("/", 1)[-1] == filename:
            if rep["format"] == "full":
                return release["image_key"]
            return "artifacts/%s/%s" % (release["release_id"], filename)
    return None


def _offer(state, rel):
    """Mint a capability manifest URL for a release."""
    token = capability.mint(state.secret, rel["release_id"], ttl=state.settings.capability_ttl)
    return "%s/d/%s/manifest.bin" % (state.settings.base_url.rstrip("/"), token)


def _ordering(checkin, rel=None):
    """``(what the camera is on, what the release is)`` in the units this camera orders by.

    Anti-rollback lives on the device; this is the server declining to OFFER something the
    device would refuse, which is where that decision reads better. A camera whose firmware
    carries a real product id orders by payload_version -- it can only ever be offered its
    own product's images. One built with PRODUCT_ID 0 can change product, so it orders by
    the account's publish counter instead."""
    if checkin.orders_by_seq:
        return checkin.publish_seq, int((rel or {}).get("publish_seq", 0) or 0)
    return checkin.payload_version, int((rel or {}).get("payload_version", 0) or 0)


def _decide(state, checkin, cohort, existing=None, account_id=""):
    """The release to offer this device (a pin overrides the rollout) and whether to offer it.
    ``account_id`` is the device's *effective* account (its sticky binding, not the raw report).
    Returns ``(rollout | None, release | None, offered: bool, manifest_url | None)``."""
    ms = state.metastore
    # A pin (device wins over cohort) overrides the rollout: offer the pinned release iff it's an
    # upgrade -- a pin to the current/older version just holds the device (no rollout reaches it).
    # Read by device id, not off the fleet row: a pin can be recorded before a camera has
    # ever checked in, and the first check-in is exactly when it should take effect.
    pinned = ms.get_device_pin(checkin.device_id, account_id) \
        or ms.get_cohort_pin(checkin.product_id, cohort, account_id=account_id)
    if pinned:
        rel = ms.get_release(pinned)
        # a release is only ever offered to a device of its own account (defense in depth behind
        # the admin-side pin check): a cross-account or missing/older pin just holds the device.
        # A pin overrides the ROLLOUT, not the device's own safety: a mid-trial device would
        # defer the install anyway, so offering here would only mint a token nobody uses.
        on, offering = _ordering(checkin, rel)
        if (rel is None or rel["account_id"] != account_id
                or offering <= on
                or not settled(checkin.slots)
                or not stub_meets(_stub_fields(checkin.stub)[0], rel.get("min_stub", 0))):
            return None, rel, False, None
        return None, rel, True, _offer(state, rel)
    ro = ms.active_rollout(checkin.product_id, cohort, account_id=account_id)
    if ro is None:
        return None, None, False, None
    rel = ms.get_release(ro["release_id"])
    if rel is None:
        return ro, None, False, None
    on, offering = _ordering(checkin, rel)
    offered = offers_update(
        current_payload_version=on,
        release_payload_version=offering, rollout_state=ro["state"],
        rollout_percent=ro["percent"], rollout_id=ro["rollout_id"], device_id=checkin.device_id,
        allow_downgrade=state.settings.test_offer_downgrades, slots=checkin.slots,
        stub_version=_stub_fields(checkin.stub)[0], min_stub=rel.get("min_stub", 0))
    if not offered:
        return ro, rel, False, None
    return ro, rel, True, _offer(state, rel)


def _account(ms, ro, rel, checkin, existing, offered):
    """Feed the rollout's counters from this check-in + auto-pause on the failure threshold."""
    if ro is None or rel is None:
        return
    rid = ro["rollout_id"]
    prev_offered = existing["last_offered_release_id"] if existing else None
    prev_fallback = existing["fallback_reason"] if existing else None
    prev_pv = existing["current_payload_version"] if existing else None
    # EACH COUNTER COUNTS CAMERAS, ONCE EACH (count_once). They pause the rollout and advance a
    # ramp, and every input here is the camera's own report: counted per transition, one camera
    # alternating its reports could fail a rollout into a pause, or pad `attempted` past a
    # stage's gate, by itself.
    if offered and prev_offered != rel["release_id"]:            # newly entering this rollout
        ms.count_once(rid, checkin.device_id, "attempted")
    # a device we offered this release, now *transitioning to running it* -> a success
    # Each outcome also lands in the install history (deployments, one row per device and
    # release), which the dashboards chart. The device never POSTs /feedback on its own, so
    # without this every real install was invisible there -- the chart read 0 after a day of
    # updates while the rollout said 1/1.
    if (prev_offered == rel["release_id"] and prev_pv != rel["payload_version"]
            and checkin.payload_version == rel["payload_version"]):
        ms.count_once(rid, checkin.device_id, "updated")
        ms.record_deployment(device_id=checkin.device_id, release_id=rel["release_id"],
                             product_id=checkin.product_id, status="installed",
                             account_id=ro.get("account_id", ""))
    # a device we offered this release, transitioning *into* a fallback -> one failure
    if prev_offered == rel["release_id"] and checkin.fallback_reason and not prev_fallback:
        ms.count_once(rid, checkin.device_id, "failures")
        ms.record_deployment(device_id=checkin.device_id, release_id=rel["release_id"],
                             product_id=checkin.product_id, status="failed",
                             reason=checkin.fallback_reason, account_id=ro.get("account_id", ""))
    # ...or one whose install of it failed before its commit: the camera is back on what it
    # ran, with no fallback to report, and names the image in its hold record. Counted once a
    # camera, like a fallback, so a rollout that fails this way pauses too.
    held = _hold_fields(checkin.install_hold)
    if (prev_offered == rel["release_id"] and held is not None
            and str(rel.get("image_sha256") or "").startswith(held[0])
            and ms.count_once(rid, checkin.device_id, "failures")):
        ms.record_deployment(device_id=checkin.device_id, release_id=rel["release_id"],
                             product_id=checkin.product_id, status="failed",
                             reason="install failed (%d in a row)" % held[1],
                             account_id=ro.get("account_id", ""))
    # Lazily advance or pause the rollout on this check-in's numbers. A ramp (declared stages)
    # raises itself once the current stage has soaked + reached enough devices, and pauses if that
    # stage's failure rate crosses its ceiling (pause beats raise). A manual rollout keeps the
    # single failure-threshold auto-pause. Cheap: one re-read and a pure decision.
    _ramp_or_autopause(ms, rid, ro)


def _soak_elapsed_s(entered_at: str | None) -> float:
    """Seconds since the current stage began, from its stored ISO timestamp. 0 if unknown."""
    return soak_elapsed_s(entered_at, datetime.now(timezone.utc))


_REACH: dict = {}        # every figure the count reads -> reach; see _rollout_reach


def _rollout_reach(ms, ro, rel, account_id, product_id) -> int:
    """How many cameras this rollout can reach at its percent, up to the most the auto-pause
    floor asks for above what it has already counted: those it brought to the release, and
    those still behind it that fall in its slice. Counted one camera at a time (the slice is
    a hash), so it is remembered until a figure it was counted from changes -- and asked for
    only when a pause is in question.

    "Behind" is in each camera's own order, the one the offer uses: by payload version, or
    by the account's publish counter for a camera built with PRODUCT_ID 0. By payload
    version alone, a fleet of those that the rollout was offered to counted as none. A
    camera a pin holds, or whose boot stub cannot install the image, is never offered it by
    the rollout, and is not counted either (see ``reachable_by``). A camera mid-trial is:
    it is held only until it confirms."""
    offer = (int(rel.get("payload_version", 0) or 0), int(rel.get("publish_seq", 0) or 0),
             int(rel.get("min_stub", 0) or 0))
    behind = ms.count_devices(product_id=product_id, account_id=account_id,
                              cohort=ro["cohort"], reachable_by=offer)
    base = ro.get("stage_attempted_base", 0)
    # The base is in the key: a resume or a raise to an equal percent moves it and keeps
    # everything else, and a reach counted for the old base gave the new stage a floor of 1.
    key = (ro["rollout_id"], offer, ro["percent"], base, ro["updated"], behind)
    if key not in _REACH:
        want = AUTOPAUSE_MIN_ATTEMPTED + base
        reach = ro["updated"]
        for device_id in ms.device_ids(product_id=product_id, account_id=account_id,
                                       cohort=ro["cohort"], reachable_by=offer):
            if reach >= want:
                break
            reach += staged_in(ro["rollout_id"], device_id, ro["percent"])
        if len(_REACH) >= 1024:
            _REACH.clear()
        _REACH[key] = reach
    return _REACH[key]


def _ramp_or_autopause(ms, rid, ro):
    """Advance a ramping rollout to its next stage, or pause it, from the rollout's fresh numbers.

    A ramp judges the CURRENT stage on its own window (attempts/failures since the stage began,
    via the stored baselines); an auto-raise stamps a new baseline + entry time and is audited, and
    a stage over its failure ceiling pauses (which ``ramp_action`` prefers over a raise). A rollout
    with no stages keeps the original single-threshold auto-pause. Called after the check-in's
    attempted/failure bumps, so it sees the up-to-date counts."""
    fresh = ms.get_rollout(rid)
    if fresh is None or fresh["state"] != "active":
        return
    acct, pid = ro.get("account_id", ""), ro.get("product_id")
    stages = json.loads(fresh["stages"]) if fresh.get("stages") else None

    def floor():
        # counted only when a pause is in question: the cameras this rollout can still
        # reach (a ramp: in this stage), not the whole cohort -- one already on the release,
        # or outside the staged slice, never attempts, and counting it held a rollout whose
        # every camera failed from ever pausing
        reach = _rollout_reach(ms, fresh, ms.get_release(fresh["release_id"]) or {}, acct, pid)
        return autopause_floor(reach - (fresh["stage_attempted_base"] if stages else 0))
    if stages:
        idx = fresh["stage_index"]
        stage_attempted = fresh["attempted"] - fresh["stage_attempted_base"]
        stage_failures = fresh["failures"] - fresh["stage_failures_base"]
        args = (stages, idx, stage_attempted, stage_failures,
                _soak_elapsed_s(fresh["stage_entered_at"]), fresh["failure_threshold"])
        action, nxt = ramp_action(*args)
        if action == "pause":
            action, nxt = ramp_action(*args, floor())
        # The raise, like the pause, is written only while the rollout is still active (a
        # supersede or a pause by hand can land between the read above and the write) and
        # still at the stage judged: a hand raise past the next stage landing there too was
        # rewound to the next stage, its percent lowered to that stage's.
        if action == "raise":
            # never lower the dial: an operator may have raised it by hand
            nxt = max(nxt, fresh["percent"])
            if ms.update_rollout(rid, if_state="active", if_stage=idx, percent=nxt,
                                 stage_index=idx + 1,
                                 stage_entered_at=datetime.now(timezone.utc).isoformat(),
                                 stage_attempted_base=fresh["attempted"],
                                 stage_failures_base=fresh["failures"]):
                ms.append_audit(actor="system", action="rollout.autoraise",
                                entity_type="rollout", entity_id=rid, account_id=acct,
                                data={"stage": idx + 1, "percent": nxt}, product_id=pid)
        elif action == "pause":
            _autopause(ms, rid, acct, pid, {"stage": idx, "failures": stage_failures,
                                            "attempted": stage_attempted})
    elif should_autopause(fresh["failures"], fresh["attempted"], fresh["failure_threshold"]) \
            and should_autopause(fresh["failures"], fresh["attempted"],
                                 fresh["failure_threshold"], floor()):
        _autopause(ms, rid, acct, pid, {"failures": fresh["failures"],
                                        "attempted": fresh["attempted"]})


def _autopause(ms, rid, acct, pid, data) -> None:
    """Pause a rollout for its failures, and audit it, if it is still active. The decision
    was made on an earlier read, and a rollout superseded since then was otherwise turned
    into a "failure_limit" pause, which a resume lets through."""
    if ms.update_rollout(rid, if_state="active", state="paused", pause_reason="failure_limit"):
        ms.append_audit(actor="system", action="rollout.autopause", entity_type="rollout",
                        entity_id=rid, account_id=acct, data=data, product_id=pid)


_BOARD_RE = re.compile(r"[A-Z][A-Z0-9_]{0,39}")
_ID_RE = re.compile(r"[0-9A-Za-z_.-]{1,64}")
_ACCOUNT_RE = re.compile(r"[0-9A-Za-z_.-]{0,64}")


def _wellformed(req) -> bool:
    """Whether a check-in or report names a camera the way a camera does: a board in a
    firmware name's own spelling, an id and an account that are plain tokens. The registrar
    answers for a name it NORMALIZES (case, surrounding space), so without this one
    registered camera had as many identities here as it had spellings -- each one a row,
    and each free to claim a different account and be offered that account's release."""
    return ((req.board is None or _BOARD_RE.fullmatch(req.board) is not None)
            and _ID_RE.fullmatch(req.device_id or "") is not None
            and _ACCOUNT_RE.fullmatch(req.account_id or "") is not None)


def _verify(state, req):
    """The registration check, with the check-in's board name sent VERBATIM -- the
    registry normalizes and owns board identity. ``req`` is a CheckIn or Feedback
    (both carry ``board`` + ``device_id``).

    A board TYPE the registry never registers (the Arduino ones) is CLAIMED instead: it counts
    as registered once a desk has registered its keys to the account the check-in reports
    (`openmv-ota flash factory` or `flash register`, logged in), and only for that account."""
    reg = state.verifier.verify(req.board or "", req.device_id)
    if reg.unregistered_board_type:
        claim = state.metastore.get_registration(_identity(req))
        if claim is not None and claim["account_id"] == (req.account_id or ""):
            return Registration(True, registrar_ref="claim")
    return reg


def _effective_account(ms, checkin):
    """The device's authoritative account for scoping. A binding (learned on the first valid
    check-in, or an admin override) is **sticky** and wins -- so a later golden fallback reporting
    a different/empty account can't strand the device. Absent a binding, the first non-empty report
    is *learned* (and returned); a device that has only ever reported '' stays in the '' account.
    Only reached for a registered device, so no unregistered id can create a binding."""
    bound = ms.device_account(checkin.device_id)
    if bound is not None:
        return bound["account_id"]
    registered = ms.get_registration(checkin.device_id)
    if registered is not None and registered["account_id"]:
        # Forgotten from the fleet, and still registered: the account its key was registered
        # to is its account, whatever the request says. Learned from the report instead, the
        # binding went to whoever sent that camera's id first -- no signature needed -- and
        # the camera's own signed check-ins were then filed, and granted, under that account.
        ms.bind_device_account(checkin.device_id, registered["account_id"], source="learned")
        return registered["account_id"]
    if checkin.account_id:
        ms.bind_device_account(checkin.device_id, checkin.account_id, source="learned")
        return checkin.account_id
    return ""


@router.get("/api/v1/keykeeper/chain", tags=["Publishing"],
            responses={200: {"model": KeykeeperChain}})
def keykeeper_chain(request: Request):
    """The chain of keykeeper's public keys, for publishers sealing releases encrypted for each
    camera. Public, and no reason to trust this server for it: each generation is signed by the
    one before, and a publisher verifies the chain from the generation it pinned
    (``openmv-ota project keys keykeeper sync``). 404 when this server has no keykeeper; 503 when it
    can't be reached."""
    kk = request.app.state.keykeeper
    if kk is None:
        raise HTTPException(status_code=404, detail="this server has no keykeeper")
    ip = request.client.host if request.client else "-"
    if not request.app.state.ratelimit.allow(ip):      # each call is a call to keykeeper
        raise HTTPException(status_code=429, detail="too many requests")
    chain = kk.chain()
    if chain is None:
        raise HTTPException(status_code=503, detail="keykeeper is unavailable")
    return {"chain": chain}


@router.get("/healthz", tags=["Health"], responses={200: {"model": Health}})
def healthz():
    """Liveness. No token, no database read -- a load balancer can poll it freely.

    `commit` is the build this process came from, when the host sets it (Render's
    `RENDER_GIT_COMMIT`). It exists so a deploy that silently never happened can be
    seen from outside: a platform that skips a service whose files did not change, and
    does not retry one it skipped, can leave a green repo serving an older build."""
    return {"ok": True, "commit": os.environ.get("RENDER_GIT_COMMIT", "")[:7]}


async def _raw_body(request: Request) -> bytes:
    """The request body as sent: a signed check-in is signed over these exact bytes, not over
    the model they parse into. Starlette caches it, so the model is parsed from the same read."""
    return await request.body()


def _signature(ms, device_id: str, header: str | None, body: bytes,
               context: bytes = checkin_sig.CONTEXT) -> tuple[str, str | None]:
    """How a request is signed: ``("signed", None)``, ``("unsigned", None)``, or
    ``("refused", reason)`` -- a signature from a camera with no registration, or one that doesn't
    verify against the identity key its registration names. ``context`` is which request it
    is (a check-in, a feedback report): one signed as the other does not verify."""
    if header is None:
        return "unsigned", None
    reg = ms.get_registration(device_id)
    if reg is None:
        return "refused", "unregistered"
    try:
        ts = checkin_sig.verify(header, body, reg["identity"], time.time(), context)
    except checkin_sig.CheckinSignatureError as e:
        return "refused", str(e)
    if not _fresh((device_id, context), ts):
        # The signature is good and the request is not new: its time is not past the last
        # one this camera signed. A capture replayed inside the window, so it proves what a
        # stale one proves and gets what a stale one gets (offers, no fleet row, no grants).
        return "refused", "stale"
    return "signed", None


_LAST_SIGNED: dict = {}                # (device id, context) -> the newest time it signed
_LAST_SIGNED_MAX = 200_000


def _fresh(who, ts: int) -> bool:
    """Whether a signed request is new: signed LATER than every one that camera signed
    before. The time, and not the header's text: one signed request has many spellings that
    verify (field order, hex case, a second valid ``s``), and a camera signs once a poll.
    Kept in this process: with several workers a replay has to reach the one that saw the
    original, and a restart forgets, both inside ``checkin_sig.WINDOW_S`` either way."""
    last = _LAST_SIGNED.get(who)
    if last is not None and ts <= last:
        return False
    if last is None and len(_LAST_SIGNED) >= _LAST_SIGNED_MAX:
        _LAST_SIGNED.clear()                # bounded; forgetting only re-opens the window
    _LAST_SIGNED[who] = ts
    return True


def _lockbox(st, rel, device_id: str):
    """``(offerable, lockbox)`` for offering ``rel`` to ``device_id``: a release encrypted for
    each camera needs this camera's lockbox from keykeeper, and without one it isn't offered."""
    sealed = keykeeper_mod.sealed_of(rel)
    if sealed is None:
        return True, None
    reg = st.metastore.get_registration(device_id) if st.keykeeper is not None else None
    if reg is None:
        return False, None
    box = st.keykeeper.lockbox(sealed, reg["record"], reg["signature"])
    return box is not None, box


def _offer_answer(st, rel, manifest_url, device_id: str):
    """The answer offering ``rel``, or None when it can't be offered to this camera."""
    ok, box = _lockbox(st, rel, device_id)
    if not ok:
        return None
    answer = {"update": True, "manifest_url": manifest_url, "release_id": rel["release_id"],
              "poll_after_s": _paced(st.settings)}
    if box is not None:
        answer["lockbox"] = box
    return answer


def _sent_to_product(ms, existing, checkin, account_id, known) -> bool:
    """Whether this account sent this camera to the product it now reports: the release it
    was last offered, or the one it is pinned to, is a release of that product -- or it was
    pinned to one, and the pin was lifted before it arrived (a claim flow that pins, then
    unpins, ahead of the camera's next signed check-in). All are what the server did, so a
    camera cannot report its way into any of them."""
    if ms.sent_product(checkin.device_id) == checkin.product_id:
        return True
    for release_id in (existing.get("last_offered_release_id"),
                       ms.get_device_pin(checkin.device_id, account_id),
                       # a cohort pinned across products, under the product it is known as
                       # (``known``, not the row: the row is under whatever it last reported)
                       ms.get_cohort_pin(known, existing["cohort"],
                                         account_id=account_id) if existing else None):
        rel = ms.get_release(release_id) if release_id else None
        if rel is not None and (rel.get("account_id") or "") == account_id \
                and rel["product_id"] == checkin.product_id:
            return True
    return False


def _offer_only(st, checkin, cohort, existing, account_id, nothing):
    """An update offer and nothing else: no fleet row, no telemetry, no grants. What a check-in
    gets that can't prove which camera sent it."""
    _, rel, _offered, manifest_url = _decide(st, checkin, cohort, existing, account_id)
    if manifest_url:
        return _offer_answer(st, rel, manifest_url, checkin.device_id) or nothing
    return nothing


@router.post("/api/v1/check", tags=["Device API"], responses={200: {"model": CheckAnswer}})
def check(checkin: CheckIn, request: Request, raw: bytes = Depends(_raw_body)):
    """A camera asks whether there is an update for it. This is the only endpoint a
    device calls on a schedule, and the whole device-side protocol besides the
    download and `/api/v1/feedback`.

    The body reports who the device is (`device_id`, `board`, `product_id`) and what it
    is running (`version`, `payload_version`, slot state); the answer is either
    `{"update": false, "poll_after_s": n}` or an offer carrying a manifest and a
    one-time download URL under `/d/{token}/...`.

    **No bearer token.** A device holds no account credential: it is gated by the
    registration verifier (an unregistered board is answered but never stored), by a
    per-IP rate limit, and by the signature its firmware checks on whatever it
    downloads. The account a device belongs to is *learned* from the first valid
    check-in that reports one, and that binding is sticky -- see
    `POST /api/v1/admin/devices/{device_id}/account` for the operator override.

    **Signed check-ins.** A registered camera whose clock is set signs the body with its
    identity key, in an `X-OMV-Signature: v=1;ts=<unix>;sig=<DER hex>` header. Only a signed
    check-in gets the full treatment (fleet row, telemetry, Live and ingest grants). An unsigned
    one, or one signed at a stale time, gets update offers only; one whose signature doesn't
    verify, or that comes from a camera with no registration, gets nothing.

    `poll_after_s` is the server pacing the fleet; respect it rather than polling on a
    fixed timer, so a large fleet does not arrive in step."""
    st = request.app.state
    nothing = {"update": False, "poll_after_s": _paced(st.settings)}
    ip = request.client.host if request.client else "-"
    if not st.ratelimit.allow(ip):
        # Come back in minutes, not a full poll, and at a random point: a crowd that hit the
        # limit together (a site powering on) spreads itself out instead of returning in step.
        retry = random.randint(*_THROTTLED_RETRY_S)          # noqa: S311 - jitter, not a secret
        return JSONResponse({"update": False, "poll_after_s": retry}, status_code=429,
                            headers={"Retry-After": str(retry)})
    if not _wellformed(checkin):
        return nothing                    # not a name a camera reports: no footprint, no offer

    if not st.settings.swd_ids_verify_url:
        # NO REGISTRATION SERVER ATTACHED (a self-host that cannot reach OpenMV's
        # registrar). The default policy is READ-ONLY serving for every device: offers
        # work -- scoped by the account the device claims, which is safe because a
        # mis-claimed offer still cannot install (firmware-baked keys) -- but nothing
        # is written: no device registry, no telemetry, no grants. Data collection is
        # the registration gate's privilege, because without the gate every row would
        # be attacker-growable.
        checkin.device_id = _identity(checkin)     # board-qualified from here down
        _, rel, offered, manifest_url = _decide(st, checkin, "__default__",
                                                account_id=checkin.account_id)
        if manifest_url:
            return _offer_answer(st, rel, manifest_url, checkin.device_id) or nothing
        return nothing

    reg = _verify(st, checkin)
    if reg.unregistered_board_type:
        # The REGISTRY says this board type is structurally never registered (it owns
        # that set; we keep no copy). Serve OTA READ-ONLY: offers work, but no
        # device-registry write, so a fake id can't grow the DB -- zero footprint,
        # at the cost of no fleet tracking for these boards.
        checkin.device_id = _identity(checkin)     # board-qualified from here down
        # UNCLAIMED: listed for the account it reports, so its owner sees a board to claim -- in a
        # table capped per account, and only for an account that exists, so a stream of made-up
        # ids can't grow it.
        if checkin.account_id and st.metastore.get_account(checkin.account_id) is not None:
            st.metastore.note_unclaimed(checkin.device_id, checkin.account_id, checkin.board,
                                        checkin.product_id)
        # Scoped by the CLAIMED account, as with no registrar above: there is no sticky binding
        # without a registry row. Left at the default '' it matched only self-host releases, so
        # on the multi-tenant hosted server no Arduino board was ever offered an update.
        _, rel, offered, manifest_url = _decide(st, checkin, "__default__",
                                                account_id=checkin.account_id)
        if manifest_url:
            return _offer_answer(st, rel, manifest_url, checkin.device_id) or nothing
        return nothing
    if not reg.registered:
        return nothing                                          # ZERO footprint for unregistered ids
    checkin.device_id = _identity(checkin)   # board-qualified: the registry ran on the raw parts
    ms = st.metastore
    account_id = _effective_account(ms, checkin)                # sticky binding, not the raw report
    existing = ms.get_device(checkin.device_id)
    signed, refusal = _signature(ms, checkin.device_id, request.headers.get(checkin_sig.HEADER),
                                 raw)
    if signed == "signed":
        ms.note_signed_checkin(checkin.device_id)
    elif signed == "refused":
        # Counted on the camera's registration (none to count on for an unregistered id: zero
        # footprint), and audited when it is news, not on every poll of a camera that keeps failing.
        # Filed under the product the camera is KNOWN to be (its fleet row), not the one this
        # request names: a refused request is one nobody proved they sent.
        if ms.note_refused_checkin(checkin.device_id, refusal):
            ms.append_audit(actor="checkin", action="device.checkin_refused", entity_type="device",
                            entity_id=checkin.device_id, data={"reason": refusal},
                            account_id=account_id,
                            product_id=existing["product_id"] if existing else None)
        if refusal != "stale":
            return nothing
    if signed != "signed":
        # Unsigned, or signed at a time too far from ours: a camera whose RTC drifted while it was
        # off (it trusts one that reads past its build until this answer's Date corrects it), or
        # a replay. A stale signature proves no more than none, so it gets what none gets.
        return _offer_only(st, checkin, existing["cohort"] if existing else "__default__",
                           existing, account_id, nothing)
    # The product this camera is KNOWN under is the one on its registration: written by every
    # check-in that stores its row, and kept when the row is forgotten. None is "not yet":
    # never enrolled, forgotten by a token for the whole account, or registered again at a desk.
    known = ms.registration_product(checkin.device_id)
    # A CAMERA THAT CHANGES PRODUCT BY ITSELF IS SERVED, AND AUDITED. Its signature says which
    # camera, not which product: the product is a number in a body the camera wrote. An
    # account moves a camera by pinning it to another product's release (claim, transfer and
    # reset are all that), and a camera reporting a product it was sent to is the server's
    # own doing. One reporting a product it was NOT sent to -- reflashed by hand, back from a
    # trial that failed after it was noted, a pin lifted before it arrived -- is filed under
    # what it reports like any other, and the change is one audit event for the account to
    # see. It was refused once; every legitimate way to change product then had to be told
    # apart from that, and a camera refused by mistake is a camera that stops updating.
    moved_itself = known is not None and known != checkin.product_id and \
        not _sent_to_product(ms, existing or {}, checkin, account_id, known)
    if existing is None and ms.over_device_limit(account_id) and \
            (ms.get_registration(checkin.device_id) or {}).get("account_id") != account_id:
        # A NEW device past the account's entitlement: not registered (zero footprint,
        # like an unregistered id), served nothing, and audited once so the overrun is
        # visible to the operator. Every device already in the fleet is unaffected, and so is
        # a camera registered to this account: it took its seat when it registered.
        if not ms.limit_refusal_seen(account_id, checkin.device_id):
            ms.append_audit(actor="checkin", action="device.refused", entity_type="device",
                            entity_id=checkin.device_id,
                            data={"reason": "device_limit", "product_id": checkin.product_id},
                            account_id=account_id, product_id=checkin.product_id)
        return nothing
    cohort = existing["cohort"] if existing else "__default__"
    ro, rel, offered, manifest_url = _decide(st, checkin, cohort, existing, account_id)
    box = None
    if manifest_url:
        ok, box = _lockbox(st, rel, checkin.device_id)
        if not ok:                       # encrypted for each camera, and no lockbox for this one
            offered, manifest_url = False, None
    # (An offer to a camera that moved itself is not kept, so its outcome is never counted:
    # counting the attempt alone would thin a rollout's failure rate and pad a stage's gate.)
    _account(ms, ro, rel, checkin, existing, offered and not moved_itself)
    release_id = rel["release_id"] if offered else None
    journal = _journal_entries(checkin.stub)
    if moved_itself:
        # THE OFFER IT HELD IS FORGOTTEN. A rollout's offer is for the product a camera
        # reports, so one made after it moved itself says nothing about where the account
        # sent it -- and the row keeps an offer until the next one, so that offer stood as
        # "sent there" for every later move to the same product. This check-in's own offer
        # is answered and not kept either: it is that same offer.
        ms.forget_offer(checkin.device_id)
    ms.upsert_device(
        device_id=checkin.device_id, product_id=checkin.product_id, board=checkin.board, cohort=cohort,
        current_version=checkin.app_version, current_payload_version=checkin.payload_version,
        slot=checkin.slot, representation=checkin.representation,
        streams=checkin.streams,
        fallback_payload_version=fallback_payload_version(checkin.slots),
        body_sha256=running_body_sha256(checkin.slots),
        fallback_reason=checkin.fallback_reason, confirmed=1 if checkin.confirmed else 0,
        publish_seq=checkin.publish_seq, orders_by_seq=checkin.orders_by_seq,
        stub=_stub_fields(checkin.stub), journal_seq=journal[-1].seq if journal else None,
        last_offered_release_id=None if moved_itself else release_id,
        registrar_ref=reg.registrar_ref or None,
        account_id=account_id)
    # The product this camera is in the fleet under, kept on its registration: the fleet row
    # can be forgotten, and a change is measured against this. Written whenever it differs
    # from what this check-in stored (a camera with a row and no note gets one).
    # A camera that moved itself keeps the product it was known under UNTIL the move is
    # audited: the event is once a day, and a note that followed every move let a camera
    # spend the day's event on one product and settle unseen in another.
    noted = moved_itself and ms.note_product_mismatch(checkin.device_id)
    if known != checkin.product_id and (noted or not moved_itself):
        ms.set_registration_product(checkin.device_id, checkin.product_id)
    # WHAT A CAMERA REPORTS REACHES THE AUDIT TRAIL AFTER ITS ROW IS WRITTEN, AND ON A DAILY
    # BUDGET. After: a report the store refused used to leave its audit rows behind and its
    # journal mark where it was, so the same rows were written again by the next one. On a
    # budget: the trail is one append-only chain for the whole server and every row is a
    # delivery to each of the account's webhooks, while a camera chooses its fallback reason
    # and its journal's numbers -- eight fresh entries a check-in, for as long as it liked.
    if noted:
        # Filed under the product it left: the one whose fleet no longer has it. Once a day,
        # and NOT from the camera's audit budget: that budget is spent by what the camera
        # chooses to report, so one that spent it first changed product unseen.
        ms.append_audit(actor="checkin", action="device.product_mismatch", entity_type="device",
                        entity_id=checkin.device_id,
                        data={"product_id": known, "reported": checkin.product_id},
                        account_id=account_id, product_id=known)
    if existing is None:
        ms.append_audit(actor="checkin", action="device.enrolled", entity_type="device",
                        entity_id=checkin.device_id,
                        data={"product_id": checkin.product_id, "board": checkin.board,
                              "version": checkin.app_version},
                        account_id=account_id, product_id=checkin.product_id)
    if checkin.fallback_reason and (existing is None
                                    or existing.get("fallback_reason") != checkin.fallback_reason) \
            and ms.audit_budget(checkin.device_id):
        ms.append_audit(actor="checkin", action="device.fallback", entity_type="device",
                        entity_id=checkin.device_id,
                        data={"product_id": checkin.product_id, "reason": checkin.fallback_reason,
                              "version": checkin.app_version},
                        account_id=account_id, product_id=checkin.product_id)
    # What the boot stub decided since the server last heard: one audit event per journal
    # entry it has not seen, so a slot refused or a repair from the other slot reaches the
    # audit trail (and the account's webhooks) instead of a UART nobody is reading.
    for entry in boot_journal.after(journal, existing.get("journal_seq") if existing else None):
        if not ms.audit_budget(checkin.device_id):
            break
        ms.append_audit(actor="checkin", action="device.boot", entity_type="device",
                        entity_id=checkin.device_id,
                        data={"product_id": checkin.product_id, "version": checkin.app_version,
                              **boot_journal.describe(entry)},
                        account_id=account_id, product_id=checkin.product_id)
    if manifest_url:
        resp = {"update": True, "manifest_url": manifest_url, "release_id": release_id,
                "poll_after_s": _paced(st.settings)}
        if box is not None:
            resp["lockbox"] = box
    else:
        resp = dict(nothing)
    # OpenMV Live: registered devices get a fresh camera grant each check-in (the
    # unverified-board bypass above never reaches here -- Live requires registration).
    grant = live_mod.camera_grant(st.settings, checkin.device_id, checkin.streams)
    if grant is not None:
        resp["live"] = grant
    # Datalake: registered devices get a fresh ingest grant each check-in too.
    # ...under the product the account knows it by: one it moved itself to is not where
    # its data is filed until the move is known.
    ingest = datalog_mod.ingest_grant(st.settings, account_id, checkin.device_id,
                                      known if moved_itself else checkin.product_id)
    if ingest is not None:
        resp["ingest"] = ingest
    return resp


@router.post("/api/v1/feedback", tags=["Device API"], responses={200: {"model": Ok}})
def feedback(report: Feedback, request: Request, raw: bytes = Depends(_raw_body)):
    """Explicit terminal outcome of an offered update (precise success/failure vs. inferring it
    from the next check-in). Recorded ONLY for a registered device -- an unregistered or bypassed
    board is a no-op, so this stays zero-footprint too.

    It writes a fleet row and, for a failure, an audit entry, so it takes what a check-in
    takes to do that: the camera's signature (`X-OMV-Signature`) over the body. The account
    is the camera's own binding and the release must be one of that account's; neither is
    read from the report."""
    st = request.app.state
    ip = request.client.host if request.client else "-"
    if not st.ratelimit.allow(ip):
        return JSONResponse({"ok": False}, status_code=429,
                            headers={"Retry-After": str(st.settings.poll_after_s)})
    if report.status not in ("installed", "failed"):
        raise HTTPException(status_code=400, detail="status must be 'installed' or 'failed'")
    if not _wellformed(report):
        return {"ok": False}
    if not st.settings.swd_ids_verify_url:
        return {"ok": False}          # no registrar attached -> read-only: nothing is logged
    reg = _verify(st, report)
    if reg.unregistered_board_type or not reg.registered:
        return {"ok": False}                                    # untracked / unregistered -> no write
    report.device_id = _identity(report)     # the same board-qualified key check-in writes
    ms = st.metastore
    signed, _refusal = _signature(ms, report.device_id, request.headers.get(checkin_sig.HEADER),
                                  raw, checkin_sig.FEEDBACK_CONTEXT)
    if signed != "signed":
        return {"ok": False}                 # anyone can name a camera; only it can sign as one
    # The camera's EFFECTIVE account (its sticky binding), the one its check-ins are filed
    # under -- and a release of that account, or the report is about nothing this camera
    # was ever offered.
    account_id = (ms.device_account(report.device_id) or {}).get("account_id") or ""
    rel = ms.get_release(report.release_id)
    if rel is None or (rel.get("account_id") or "") != account_id:
        return {"ok": False}
    dev = ms.get_device(report.device_id)
    if dev is None or dev.get("product_id") != rel["product_id"]:
        # Not a release of the product this camera runs -- and a camera with no fleet row
        # runs none: it was never offered anything, so it has no install to report.
        return {"ok": False}
    reason = _word(report.reason or "")[:_REASON_MAX] or None
    ms.record_deployment(device_id=report.device_id, release_id=report.release_id,
                         product_id=rel["product_id"], status=report.status, reason=reason,
                         account_id=account_id)
    if report.status == "failed" and ms.audit_budget(report.device_id):
        ms.append_audit(actor="device", action="install.failed", entity_type="device",
                        entity_id=report.device_id,
                        data={"release_id": report.release_id, "product_id": rel["product_id"],
                              "reason": reason or ""},
                        account_id=account_id, product_id=rel["product_id"])
    return {"ok": True}


@router.get("/d/{token}/{filename}", tags=["Device API"], responses={200: {"content": {"application/gzip": {}}, "description": "the artifact bytes"}})
def artifact(token: str, filename: str, request: Request):
    """Download an artifact named by an offer. The token in the path IS the
    authorisation: a capability minted for one release when the offer was made, so no
    credential travels with the request and a leaked URL grants nothing else. Unknown,
    tampered or expired tokens are 404, never 403, so the URL space cannot be probed.

    On S3-style storage the answer is a 302 to a short-lived presigned URL; on local
    storage the bytes stream from here. Responses are resumable: an interrupted
    download continues from its byte offset rather than starting again."""
    st = request.app.state
    release_id = capability.verify(st.secret, token)
    if release_id is None:
        raise HTTPException(status_code=404)
    rel = st.metastore.get_release(release_id)
    key = _artifact_key(rel, filename) if rel is not None else None
    if key is None:
        raise HTTPException(status_code=404)
    url = st.storage.url_for(key)
    if url is not None:
        return RedirectResponse(url, status_code=302)           # offload to object storage
    try:
        f = st.storage.open(key)
    except ServerError:
        raise HTTPException(status_code=404) from None
    return _ranged(f, _media_type(filename), request.headers.get("range"))


# A single open byte range ("bytes=START-" / "bytes=START-END"); a device resuming an interrupted
# download only ever asks for an open-ended suffix. Multi-range (comma-separated) is deliberately
# unsupported -- nothing we serve needs it, and a partial implementation would be worse than none.
_RANGE_RE = re.compile(r"^bytes=(\d+)-(\d*)$")


_SEND_CHUNK = 64 * 1024          # an artifact is sent from its file this much at a time


def _ranged(f, media_type: str, header: str | None) -> Response:
    """Serve the open artifact ``f`` (closed once sent), honouring a single ``Range`` request
    with a 206. It is streamed from the file, never read whole: an image is up to 512 MiB, and
    every camera of a fleet downloading one would otherwise hold its own copy in this process.
    The length is sent up front -- the device reads a ``Content-Length`` body, not chunks.

    A device on a poor link cannot finish a long download in one connection (the WINC1500 aborts
    at ~50 s regardless of progress), so the installer resumes from the compressed byte offset it
    reached rather than restarting from zero. That only works if the artifact endpoint speaks
    ranges. The prod path already does -- it 302s to object storage (R2/S3), which serves ranges
    natively -- so this is the SELF-HOSTED path catching up. Without it the bench, which is the
    local path, could not exercise resume at all.
    """
    headers = {"Accept-Ranges": "bytes"}          # advertise it even on a full response
    size = f.seek(0, 2)
    m = _RANGE_RE.match((header or "").strip()) if header else None
    start, end, status = 0, size - 1, 200
    if m is not None:
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
        if start >= size or end < start:          # unsatisfiable -> 416 with the true length
            f.close()
            return Response(status_code=416, headers={**headers,
                                                      "Content-Range": "bytes */%d" % size})
        end = min(end, size - 1)
        status = 206
        headers["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
    headers["Content-Length"] = str(end + 1 - start)
    return StreamingResponse(_sent(f, start, end + 1 - start), status_code=status,
                             media_type=media_type, headers=headers)


def _sent(f, start: int, n: int):
    """``n`` bytes of ``f`` from ``start``, a chunk at a time; ``f`` is closed however it ends
    (a client that drops mid-download included)."""
    try:
        f.seek(start)
        while n > 0:
            chunk = f.read(min(_SEND_CHUNK, n))
            if not chunk:                         # shorter than it was a moment ago: stop; the
                break                             # client's length check fails the download
            n -= len(chunk)
            yield chunk
    finally:
        f.close()


_DEVICE_BODY_MAX = 64 * 1024       # a check-in is a few hundred bytes; slots and streams, a few KiB
_ADMIN_BODY_MAX = 1024 * 1024      # the admin API's JSON: device id lists, a registration record
_PUBLISH_PATH = "/api/v1/admin/releases"
_PUBLISH_DELTAS_MAX = 1          # delta parts are small beside an image: room for one image's worth
_HOST_MAX = 39                   # the longest address there is, written out in full (IPv6)


def _client_host(raw) -> str:
    """``raw`` as an address -- ``1.2.3.4``, ``1.2.3.4:5678``, ``2001:db8::1`` or
    ``[2001:db8::1]:443`` -- in its one canonical spelling, or ``"-"`` when it is none.
    The client's host is the rate limiters' key and is written into audit rows, and behind a
    proxy that is trusted for it, it is whatever a client put in ``X-Forwarded-For``: as
    text, ``acct:<id>`` was another account's registration budget, and a port or a spelling
    of its own a fresh key on every request. An IPv6 zone (``%eth0``, any text the sender
    likes) is dropped and an IPv4-mapped address (``::ffff:1.2.3.4``) is the IPv4 one:
    kept, each was another key for the same client."""
    if not isinstance(raw, str):
        return "-"
    s = raw.strip()
    if s.startswith("["):                                   # [v6]:port
        s = s[1:].split("]", 1)[0] if "]" in s else ""
    elif s.count(":") == 1:                                 # v4:port
        s = s.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(s)
    except ValueError:
        return "-"
    if addr.version == 6:
        # rebuilt from its number, which carries no zone
        addr = addr.ipv4_mapped or ipaddress.IPv6Address(int(addr))
    return str(addr)[:_HOST_MAX]


class _ClientAddress:
    """The client's address, as an address (see :func:`_client_host`). With ``hops``, from
    the proxies' own entries in ``X-Forwarded-For``: each proxy in front of the server
    appends the address it heard from, so with ``hops`` of them the entry that many from the
    right is what the outermost one saw. Everything to the left of it is what the client
    sent, and is not read. A request with fewer entries did not come through them all: it
    has no address anyone vouches for, and shares one ("-")."""

    def __init__(self, app, hops: int = 0, header: str = ""):
        self.app, self.hops = app, hops
        self.header = header.lower().encode("latin-1")

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            if self.header:                           # set by the edge alone: nothing else read
                raw = next((v.decode("latin-1").strip() for k, v in scope.get("headers") or ()
                            if k == self.header), None)
            elif self.hops:
                seen = b",".join(v for k, v in scope.get("headers") or ()
                                 if k == b"x-forwarded-for")
                hop = [e.strip() for e in seen.decode("latin-1").split(",") if e.strip()]
                raw = hop[-self.hops] if len(hop) >= self.hops else None
            else:
                raw = (scope.get("client") or (None,))[0]
            scope["client"] = (_client_host(raw), 0)
        return await self.app(scope, receive, send)


class _BodyLimit:
    """Caps every request body. The framework reads and parses a body BEFORE it runs a
    route's credential check, so without this anyone could have the server buffer whatever
    they sent, to any route. A camera's routes take 64 KiB and the admin API's JSON 1 MiB.
    A release upload is as large as the images it carries (the route caps each part), so
    that one asks for the bearer token first: no valid token, no body read."""

    _DEVICE = ("/api/v1/check", "/api/v1/feedback")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") in ("GET", "HEAD", "OPTIONS"):
            return await self.app(scope, receive, send)
        path = (scope.get("path") or "").rstrip("/")
        headers = dict(scope.get("headers") or ())
        if path.endswith(_PUBLISH_PATH) and scope.get("method") == "POST":
            state = scope["app"].state
            try:
                who = state.admin_auth.authenticate(
                    headers.get(b"authorization", b"").decode("latin-1"))
            except HTTPException as e:
                return await self._answer(send, e.status_code, str(e.detail))
            if not allows(who.scopes, "publish"):      # the route's own check, before the body
                return await self._answer(send, 403, "missing scope: publish")
            # the image, as many deltas again, the manifest and the SBOM: what one release is
            st = state.settings
            cap = (st.max_manifest_bytes + st.max_sbom_bytes
                   + st.max_image_bytes * (1 + _PUBLISH_DELTAS_MAX) + 1024 * 1024)
        else:
            cap = _DEVICE_BODY_MAX if path.endswith(self._DEVICE) else _ADMIN_BODY_MAX
        declared = headers.get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > cap:
            return await self._answer(send, 413, "request body too large")
        seen, over = 0, False

        async def limited():
            nonlocal seen, over
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body") or b"")
                if seen > cap:                     # chunked: no length to refuse up front
                    over = True
                    return {"type": "http.disconnect"}     # the app stops reading here
            return message

        async def guarded(message):
            if not over:                           # whatever the app says of a cut-off body
                await send(message)                # is not the answer; the 413 below is

        try:
            await self.app(scope, limited, guarded)
        except Exception:                          # noqa: BLE001 - the app's view of a client
            if not over:                           # that hung up, which this one did not
                raise
        if over:
            await self._answer(send, 413, "request body too large")

    @staticmethod
    async def _answer(send, status: int, detail: str):
        body = json.dumps({"detail": detail}, separators=(",", ":")).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", b"%d" % len(body))]})
        await send({"type": "http.response.body", "body": body})


def _rate_limiter(settings, metastore):
    """The check-in limiter ``checkin_rate_backend`` asks for ("auto": shared on Postgres)."""
    from .metastore import PostgresMetadataStore

    backend = settings.checkin_rate_backend
    if backend not in ("auto", "memory", "shared"):
        raise ValueError("checkin_rate_backend must be auto, memory or shared (got %r)" % backend)
    shared = backend == "shared" or (
        backend == "auto" and isinstance(metastore, PostgresMetadataStore))
    if shared:
        return SharedRateLimiter(metastore, settings.checkin_rate_per_min,
                                 per_prefix_per_minute=settings.checkin_rate_per_prefix_per_min)
    return RateLimiter(settings.checkin_rate_per_min,
                       per_prefix_per_minute=settings.checkin_rate_per_prefix_per_min)


def create_app(settings, *, storage=None, metastore=None, verifier=None, admin_auth=None,
               osv=None, datalake=None, webhooks=None, keykeeper=None):
    """Build the ASGI app. Collaborators default to the settings-driven backends; the website
    injects its own. The server HMAC secret comes from the DB (seeded by ``server init``) or
    ``OPENMV_OTA_CAPABILITY_SECRET`` -- required so capability tokens are stable across workers."""
    storage = storage if storage is not None else build_storage(settings)
    metastore = metastore if metastore is not None else build_metastore(settings)
    verifier = verifier if verifier is not None else build_verifier(settings)
    secret = metastore.get_meta("capability_secret") or settings.capability_secret
    if not secret:
        raise ServerError("no server secret -- run `server init` or set OPENMV_OTA_CAPABILITY_SECRET",
                          exit_code=2)
    if not settings.swd_ids_verify_url:
        print("note: no registration server configured -- serving ALL devices READ-ONLY "
              "(offers work; no device registry, telemetry, or grants)", file=sys.stderr)
    if settings.test_offer_downgrades:      # loud: a real deployment must never boot with this on
        print("WARNING: test_offer_downgrades is ON -- the server will OFFER anti-rollback "
              "downgrades (a TEST-ONLY hook; devices still reject them). Never in production.",
              file=sys.stderr)

    app = FastAPI(title="OpenMV OTA Update Server", version=__version__,
                  description=_API_DESCRIPTION, openapi_tags=_OPENAPI_TAGS,
                  docs_url=None, redoc_url=None)  # /docs is our self-hosted ReDoc page
    app.add_middleware(_BodyLimit)
    app.add_middleware(_ClientAddress, hops=settings.trusted_proxy_hops,
                       header=settings.client_ip_header)
    app.state.settings = settings
    app.state.keykeeper = (keykeeper if keykeeper is not None
                           else keykeeper_mod.build_keykeeper(settings))

    @app.exception_handler(OverflowError)
    async def _number_out_of_range(request: Request, exc: OverflowError):
        # A number past what the store holds (a 64-bit column) reached a query: the request
        # was wrong, not the server -- a 422 like any other invalid parameter, never a 500.
        from fastapi.responses import JSONResponse
        # FastAPI's own 422 shape, so a client parses this one like any other.
        return JSONResponse(status_code=422, content={"detail": [
            {"loc": ["request"], "msg": "a number in the request is out of range",
             "type": "value_error"}]})

    @app.exception_handler(RequestValidationError)
    async def _invalid_request(request: Request, exc: RequestValidationError):
        # WHERE, WHAT AND WHY, AND NOT THE VALUE. The stock answer echoes what was sent, and
        # a number JSON cannot carry (an infinity, a NaN: Python's parser takes both) then
        # failed to be written back: the refusal itself was a 500.
        return JSONResponse(status_code=422, content={"detail": [
            {"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
            for e in exc.errors()]})
    app.state.storage = storage
    app.state.metastore = metastore
    app.state.verifier = verifier
    app.state.admin_auth = admin_auth if admin_auth is not None else TokenAuth(metastore)
    app.state.secret = secret
    app.state.ratelimit = _rate_limiter(settings, metastore)
    # Registrations per account, and per address with the check-in limiter's IPv6 /64 tier:
    # without it, one /64 (2**64 addresses) was a fresh address budget a request. The /64
    # gets the per-address rate: it is one site, and registering is a desk's, not a fleet's.
    app.state.reg_ratelimit = RateLimiter(settings.registration_rate_per_min)
    app.state.reg_addr_ratelimit = RateLimiter(
        settings.registration_rate_per_min,
        per_prefix_per_minute=settings.registration_rate_per_min)
    from .advisor import OsvClient
    app.state.osv = osv if osv is not None else OsvClient()
    from .datalake import DatalakeAdmin
    app.state.datalake = datalake if datalake is not None else DatalakeAdmin(settings)
    from .webhooks import Deliverer
    app.state.webhooks = webhooks if webhooks is not None else Deliverer(metastore, settings)
    if settings.webhook_interval_s > 0:           # pragma: no cover - the worker thread
        import threading

        def _deliver_forever():
            while True:
                try:
                    app.state.webhooks.run_once()
                except Exception:                  # noqa: BLE001 - the worker never dies
                    logging.getLogger(__name__).exception("webhook delivery pass failed")
                time.sleep(settings.webhook_interval_s)
        threading.Thread(target=_deliver_forever, name="webhooks", daemon=True).start()

    @app.middleware("http")
    async def _security_headers(request, call_next):
        """Browser-facing headers on every response.

        An API answer is JSON that nothing should ever load resources from or frame, so
        it gets `default-src 'none'`. The docs page is the exception: ReDoc styles
        itself at runtime and this server's page carries its own inline theme script,
        so that one keeps inline script and style rather than shipping a policy that
        silently breaks the API reference for whoever is reading it."""
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        html = resp.headers.get("content-type", "").startswith("text/html")
        resp.headers.setdefault("Content-Security-Policy", _DOCS_CSP if html else _API_CSP)
        if request.url.scheme == "https":
            resp.headers.setdefault("Strict-Transport-Security",
                                    "max-age=31536000; includeSubDomains")
        return resp

    origins = [o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()]
    if "*" in origins:
        # REFUSE, rather than quietly honour it. Starlette reads a "*" in this list as
        # allow-all-origins, so without this check the setting documented as "name your origins"
        # would hand a wildcard to anyone who typed the obvious thing -- and a wildcard lets any
        # page on the internet read admin responses using a token obtained some other way. Failing
        # to boot is the right loudness: a silent wildcard is a security hole nobody would notice,
        # whereas a silent refusal would look like a UI bug.
        raise ServerError(
            "OPENMV_OTA_CORS_ALLOW_ORIGINS does not accept '*' -- list the UI origins explicitly, "
            "e.g. 'https://cloud.openmv.io'. A wildcard would let any page on the internet read "
            "admin responses with a token it obtained some other way.", exit_code=2)
    if origins:
        # Only when a deployment names its UI origins -- see `cors_allow_origins`. Credentials stay
        # OFF: this API authenticates with a bearer token the UI attaches itself, so it never needs
        # the browser to send cookies, and leaving them off keeps a stolen session cookie from ever
        # being a way in. Methods/headers are explicit for the same reason.
        from fastapi.middleware.cors import CORSMiddleware
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=False,
                           allow_methods=["GET", "POST", "PATCH", "DELETE"],
                           allow_headers=["Authorization", "Content-Type"])
    # The errors any route can answer with, declared once per router so the schema lists every
    # status a client must handle (a route's own 409/422 sits on the route).
    from .schemas import ErrorDetail
    err = {"model": ErrorDetail}
    app.include_router(router, responses={c: err for c in (400, 401, 403, 404, 429, 503)})
    from .admin import admin
    from .publish import publish
    admin_errors = {c: err for c in (400, 401, 403, 404, 409, 429, 503)}
    app.include_router(admin, tags=["Admin"], responses=admin_errors)
    app.include_router(publish, tags=["Publishing"], responses=admin_errors)

    def _openapi():
        """The stock schema plus this deployment's public server URL (when ``base_url``
        is configured) so examples show real endpoints, plus the bearer requirement
        every admin route carries. No x-logo: the page's header bar carries the
        wordmark, so the sidebar starts at search.

        The auth is added here because ``require_scope`` reads the Authorization header
        itself: FastAPI sees an ordinary dependency and infers nothing, so a generated
        client would send no credentials. Each route's dependency carries its scope
        (``openmv_scope``), which becomes the operation's security requirement and a
        line in its description."""
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(title=app.title, version=app.version,
                             description=app.description, routes=app.routes,
                             tags=_OPENAPI_TAGS)
        if settings.base_url:
            schema["servers"] = [{"url": settings.base_url}]
        schema.setdefault("components", {})["securitySchemes"] = {
            "bearerAuth": {
                "type": "http", "scheme": "bearer",
                "description": (
                    "An account's admin token: `Authorization: Bearer <token>`. Tokens are "
                    "issued by `POST /api/v1/admin/accounts/{account_id}/tokens` and carry "
                    "scopes on a ladder -- `publish` implies `manage` implies `observe` -- "
                    "plus the operator scope `accounts`. Every read and write is scoped to "
                    "the token's account; anything belonging to another account answers 404, "
                    "which is indistinguishable from 'does not exist'."),
            },
        }
        # Walk the routers we included, not app.routes: FastAPI wraps an included
        # router in a lazy object whose real routes are not reachable from there.
        for included in (router, admin, publish):
            for route in included.routes:
                deps = getattr(getattr(route, "dependant", None), "dependencies", [])
                scope = next((s for s in (getattr(d.call, "openmv_scope", None) for d in deps)
                              if s is not None), None)
                if scope is None:
                    continue
                for method in route.methods:      # route.path already carries the prefix
                    op = schema["paths"].get(route.path, {}).get(method.lower())
                    if op is None:                  # pragma: no cover - not in the schema
                        continue
                    op["security"] = [{"bearerAuth": []}]
                    note = "**Requires scope:** `%s`" % scope
                    op["description"] = (op["description"] + "\n\n" + note
                                         if op.get("description") else note)
        app.openapi_schema = schema
        return schema

    app.openapi = _openapi
    return app
