"""CLI handlers for ``openmv-ota client``.

    login / logout           save/remove the server URL + admin token
    release publish|list|show|sbom|bases|rename|artifact|manifest
    rollout create|raise|pause|resume|stop|status|list|rename
    cohort  list|assign|rename|delete|pin
    advisories list|scan
    device  list|show|pin|bind|grant|watch
    data    topics|logs|series   device data from the datalake
    account / token          tenant + credential management
    fleet / dashboard / audit  the account-wide reads

One verb per entity; every action lives under its entity.

Everything here runs on a base install: the API verbs use httpx (a base dependency, via
``api.Api``), never the ``server`` extra.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from openmv_ota.server.scopes import ALL_SCOPES, SCOPES

from openmv_ota.project.outdir import check_path, output_dir

from . import config
from .errors import ClientError


def _list_flags(p: argparse.ArgumentParser, cols: str, paging: bool = True) -> None:
    """The list contract every `list` verb shares: --sort/--dir, --limit/--offset."""
    p.add_argument("--sort", metavar="COL", help="sort column: " + cols)
    p.add_argument("--dir", choices=("asc", "desc"), default=None, help="sort direction")
    if paging:
        p.add_argument("--limit", type=int, help="page size")
        p.add_argument("--offset", type=int, help="page offset")


def _creds(p: argparse.ArgumentParser) -> None:
    p.add_argument("--server", help="server URL (else OPENMV_OTA_SERVER / saved profile)")
    p.add_argument("--token", help="admin token (else OPENMV_OTA_TOKEN / saved profile)")
    # THE READS HAVE ALWAYS PRINTED JSON (see `_read`); the writes printed prose only, so
    # publishing a release or issuing a token could not be scripted without parsing English.
    # `_creds` is on every verb that talks to the server, which makes it exactly the right
    # place for this -- the flag lands on the whole remote surface and nowhere else.
    p.add_argument("--json", action="store_true",
                   help="print the server's response as JSON instead of a summary")


_AGO = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


def _when(text: str) -> float:
    """A moment for a --since/--until-style option, as epoch seconds. A number already is one;
    ``30m``/``2h``/``1d``/``1w`` is that long ago; anything else is an ISO 8601 date or time,
    UTC unless it names a zone."""
    import datetime as dt
    import time

    t = text.strip()
    try:
        return float(t)
    except ValueError:
        pass
    if len(t) > 1 and t[-1] in _AGO:
        try:
            return time.time() - float(t[:-1]) * _AGO[t[-1]]
        except ValueError:
            pass
    try:
        d = dt.datetime.fromisoformat(t)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "%r is not a time: give epoch seconds, 30m/2h/1d/1w ago, or an ISO date "
            "(2026-10-15 or 2026-10-15T03:00)" % text) from None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


_WHEN = "epoch seconds, 30m/2h/1d/1w ago, or an ISO date (UTC)"


def _emit(args: argparse.Namespace, payload, *lines: str) -> int:
    """The server's response as JSON under ``--json``, else the human summary.

    Prints the response VERBATIM rather than a re-rendering of it, so a field the summary does
    not bother to mention is still there for a caller that needs it -- the same reason the API's
    own schemas document without filtering."""
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
    else:
        for line in lines:
            print(line)
    return 0


def register(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="_subcommand")

    p_login = sub.add_parser("login", help="save the server URL + admin token")
    p_login.add_argument("--server",
                         help="server base URL (else OPENMV_OTA_SERVER; default: %s)"
                              % config.DEFAULT_SERVER_URL)
    p_login.add_argument("--token", help="admin API token (else OPENMV_OTA_TOKEN, else prompted "
                                          "at a terminal / read from stdin)")
    p_login.add_argument("--json", action="store_true",
                         help="print the saved profile as JSON instead of a summary")
    p_login.set_defaults(func=cmd_login, _command="client login")

    p_logout = sub.add_parser("logout", help="remove the saved server URL + token")
    p_logout.add_argument("--json", action="store_true",
                          help="print what was removed as JSON instead of a summary")
    p_logout.set_defaults(func=cmd_logout, _command="client logout")

    p_rel = sub.add_parser("release", help="publish / list / show / sbom / bases releases")
    rlsub = p_rel.add_subparsers(dest="_rel")
    p_pub = rlsub.add_parser("publish", help="upload a built release (+ optional rollout)")
    p_pub.add_argument("project", nargs="?", default=".", help="project dir (default: .)")
    p_pub.add_argument("-b", "--board", required=True, help="board to publish")
    p_pub.add_argument("-o", "--output", help="artifact dir (default: <project>/build)")
    # Staging at publish time uses the SAME flags as `rollout create` -- one syntax for
    # one concept. --percent is the trigger; --cohort refines it.
    p_pub.add_argument("--percent", type=float,
                       help="also stage the release: create a rollout at this percent")
    p_pub.add_argument("--cohort", default=None,
                       help="cohort for that rollout (default: __default__, the un-assigned devices)")
    p_pub.add_argument("--name", default="",
                       help="display name for the release (a label; rename any time)")
    p_pub.add_argument("--allow-republish", action="store_true",
                       help="re-upload a version the server already has (dev loop)")
    _creds(p_pub)
    p_pub.set_defaults(func=cmd_publish, _command="client release publish")
    p_rll = rlsub.add_parser("list", help="the publish history, newest first (JSON)")
    p_rll.add_argument("--product-id", type=int, help="only this product")
    _list_flags(p_rll, "version, product, size, uploaded, name, release")
    _creds(p_rll)
    p_rll.set_defaults(func=cmd_releases, _command="client release list")
    p_rsh = rlsub.add_parser("show", help="one release (JSON)")
    p_rsh.add_argument("--release-id", required=True, metavar="RELEASE_ID",
                       help="the release to read")
    _creds(p_rsh)
    p_rsh.set_defaults(func=cmd_release_show, _command="client release show")
    p_rcv = rlsub.add_parser("coverage", help="where a release stands in its product's fleet: "
                                              "adoption, bases no delta covers, pinned cohorts (JSON)")
    p_rcv.add_argument("--release-id", required=True, metavar="RELEASE_ID", help="the release")
    _creds(p_rcv)
    p_rcv.set_defaults(func=cmd_release_coverage, _command="client release coverage")
    p_rsb = rlsub.add_parser("sbom", help="download a release's SBOM (CycloneDX JSON)")
    p_rsb.add_argument("--release-id", required=True, metavar="RELEASE_ID",
                       help="the release whose SBOM to fetch")
    p_rsb.add_argument("-o", "--output", help="write to this file (default: stdout)")
    _creds(p_rsb)
    p_rsb.set_defaults(func=cmd_release_sbom, _command="client release sbom")
    p_art = rlsub.add_parser("artifact", help="download one artifact (full image or a delta)")
    p_art.add_argument("--release-id", required=True, metavar="RELEASE_ID",
                       help="the release to read")
    p_art.add_argument("--filename", required=True,
                       help="artifact filename as `release show` lists it")
    p_art.add_argument("-o", "--output", help="write to this file (default: the filename)")
    _creds(p_art)
    p_art.set_defaults(func=cmd_release_artifact, _command="client release artifact")
    p_man = rlsub.add_parser("manifest", help="download the SIGNED manifest, byte-exact")
    p_man.add_argument("--release-id", required=True, metavar="RELEASE_ID",
                       help="the release to read")
    p_man.add_argument("-o", "--output", help="write to this file (default: manifest.bin)")
    _creds(p_man)
    p_man.set_defaults(func=cmd_release_manifest, _command="client release manifest")
    p_rrn = rlsub.add_parser("rename", help="set a release's display name (a label; --clear removes)")
    p_rrn.add_argument("--release-id", required=True, metavar="RELEASE_ID", help="release to rename")
    grn = p_rrn.add_mutually_exclusive_group(required=True)
    grn.add_argument("--name", help="the display name (max 64 chars)")
    grn.add_argument("--clear", action="store_true", help="remove the display name")
    _creds(p_rrn)
    p_rrn.set_defaults(func=cmd_release_rename, _command="client release rename")
    p_rdel = rlsub.add_parser("delete", help="delete a release's artifacts, freeing the account's "
                                             "storage (refused while a rollout or pin uses it)")
    p_rdel.add_argument("--release-id", required=True, metavar="RELEASE_ID",
                        help="release to delete")
    _creds(p_rdel)
    p_rdel.set_defaults(func=cmd_release_delete, _command="client release delete")

    p_ro = sub.add_parser("rollout", help="create / drive / read rollouts")
    rsub = p_ro.add_subparsers(dest="_ro")
    p_rc = rsub.add_parser("create", help="stage an already-published release to a cohort")
    p_rc.add_argument("--release-id", required=True, metavar="RELEASE_ID",
                      help="release to stage (ids come from `client release list`)")
    p_rc.add_argument("--cohort", default="__default__",
                      help="cohort to stage it to (default: __default__, the un-assigned devices)")
    p_rc.add_argument("--percent", type=float,
                      help="share of the cohort to offer it to, 0-100 (omit when using --stage)")
    p_rc.add_argument("--stage", action="append", metavar="PCT[:SOAK[:ATTEMPTED[:MAXFAIL]]]",
                      help="a ramp stage, repeatable: PERCENT then optional min_soak seconds, "
                           "min_attempted devices, and max_failure_rate 0-1. The rollout starts at "
                           "the first stage and raises itself through them as each soaks and holds. "
                           "e.g. --stage 1:86400:50 --stage 10:86400:200 --stage 100")
    p_rc.add_argument("--ramp", choices=("cautious", "quick"),
                      help="a named ramp instead of --stage: cautious (5, 25, 50, 100%%, a day "
                           "each) or quick (10, 50, 100%%, an hour each); `client rollout presets` "
                           "prints their stages")
    p_rc.add_argument("--failure-threshold", type=float, default=0.05,
                      help="fallback rate among offered devices that auto-pauses it (default 0.05)")
    p_rc.add_argument("--name", default="",
                      help="display name for the rollout (a label; rename any time)")
    _creds(p_rc)
    p_rc.set_defaults(func=cmd_rollout, _command="client rollout create", action="create")
    p_rl = rsub.add_parser("limit", help="set the auto-pause failure limit (percent of offered devices)")
    p_rl.add_argument("--rollout-id", required=True, metavar="ROLLOUT_ID",
                      help="the rollout to act on (ids come from `client rollout list`)")
    p_rl.add_argument("percent", type=float, help="failures allowed before auto-pause, 0-100")
    _creds(p_rl)
    p_rl.set_defaults(func=cmd_rollout, _command="client rollout limit", action="limit")
    for action, needs_pct, blurb in (
            ("raise", True, "widen the rollout to --percent of the cohort"),
            ("pause", False, "stop offering it (it auto-pauses on failures too)"),
            ("resume", False, "start offering it again after a pause"),
            ("stop", False, "stop offering it for good; devices that took it keep it")):
        pr = rsub.add_parser(action, help=blurb)
        pr.add_argument("--rollout-id", required=True, metavar="ROLLOUT_ID",
                        help="the rollout to act on (ids come from `client rollout list`)")
        if needs_pct:
            # positional: the percent IS the action ("raise 50"), not a modifier of it
            pr.add_argument("percent", type=float,
                            help="share of the cohort to offer it to, 0-100")
        _creds(pr)
        pr.set_defaults(func=cmd_rollout, _command="client rollout " + action, action=action)
    p_rs = rsub.add_parser("status", help="a rollout's counters (attempted/updated/failures)")
    p_rs.add_argument("--rollout-id", required=True, metavar="ROLLOUT_ID",
                      help="the rollout to read (ids come from `client rollout list`)")
    _creds(p_rs)
    p_rs.set_defaults(func=cmd_rollout, _command="client rollout status", action="status")
    p_rp = rsub.add_parser("presets", help="the named ramps `rollout create --ramp` takes, "
                                           "with their stages (JSON)")
    _creds(p_rp)
    p_rp.set_defaults(func=cmd_rollout, _command="client rollout presets", action="presets")
    p_rd = rsub.add_parser("devices", help="the rollout's audience, each device with where it "
                                           "stands against the release (JSON)")
    p_rd.add_argument("--rollout-id", required=True, metavar="ROLLOUT_ID", help="the rollout")
    p_rd.add_argument("--state", choices=("failed", "updated", "ahead", "offered", "unoffered"),
                      help="only devices in this state")
    p_rd.add_argument("--q", help="name-or-id substring, case-insensitive")
    _list_flags(p_rd, "seen, device, product, version, cohort, first_seen")
    _creds(p_rd)
    p_rd.set_defaults(func=cmd_rollout, _command="client rollout devices", action="devices")
    p_rol = rsub.add_parser("list", help="every rollout, newest first (JSON)")
    p_rol.add_argument("--product-id", type=int, help="only this product")
    p_rol.add_argument("--state", choices=("active", "paused", "stopped"),
                       help="only rollouts in this state")
    p_rol.add_argument("--cohort", help="only rollouts targeting this cohort")
    p_rol.add_argument("--release-id", metavar="RELEASE_ID", help="only rollouts of this release")
    p_rol.add_argument("--pause-reason", choices=("operator", "superseded", "failure_limit"),
                       help="only rollouts paused for this reason")
    _list_flags(p_rol, "created, percent, state, cohort, product, name, devices, rollout")
    _creds(p_rol)
    p_rol.set_defaults(func=cmd_rollouts, _command="client rollout list")
    p_ron = rsub.add_parser("rename", help="set a rollout's display name (a label; --clear removes)")
    p_ron.add_argument("--rollout-id", required=True, metavar="ROLLOUT_ID", help="rollout to rename")
    gon = p_ron.add_mutually_exclusive_group(required=True)
    gon.add_argument("--name", help="the display name (max 64 chars)")
    gon.add_argument("--clear", action="store_true", help="remove the display name")
    _creds(p_ron)
    p_ron.set_defaults(func=cmd_rollout_rename, _command="client rollout rename")

    p_pr = sub.add_parser("product", help="the account's products")
    prsub = p_pr.add_subparsers(dest="_pr")
    p_prl = prsub.add_parser("list", help="every product: id, friendly name, newest version, "
                                          "device/release counts (JSON)")
    _list_flags(p_prl, "product, devices, releases, newest")
    _creds(p_prl)
    p_prl.set_defaults(func=cmd_products, _command="client product list")
    p_prs = prsub.add_parser("show", help="one product: label, newest version, counts (JSON)")
    p_prs.add_argument("--product-id", required=True, type=int, metavar="PRODUCT_ID",
                       help="the product id (from ota.toml)")
    _creds(p_prs)
    p_prs.set_defaults(func=cmd_product_show, _command="client product show")
    p_prc = prsub.add_parser("create", help="declare a product before publishing to it, so it "
                                            "can be named and have devices bound first")
    p_prc.add_argument("--product-id", required=True, type=int, metavar="PRODUCT_ID",
                       help="the id from the project's ota.toml")
    p_prc.add_argument("--name", default=None, help="display name (optional)")
    _creds(p_prc)
    p_prc.set_defaults(func=cmd_product_create, _command="client product create")
    p_prg = prsub.add_parser("grant", help="a short-lived read credential for the product's data "
                                           "across all its devices (the datalake token + URLs)")
    p_prg.add_argument("--product-id", required=True, type=int, metavar="PRODUCT_ID",
                       help="the product to read")
    _creds(p_prg)
    p_prg.set_defaults(func=cmd_product_grant, _command="client product grant")
    p_prn = prsub.add_parser("rename", help="set a product's display name (a label; --clear "
                                            "shows the manifest name again)")
    p_prn.add_argument("--product-id", required=True, type=int, metavar="PRODUCT_ID",
                       help="product to rename")
    gpn = p_prn.add_mutually_exclusive_group(required=True)
    gpn.add_argument("--name", help="the display name (max 64 chars)")
    gpn.add_argument("--clear", action="store_true", help="remove the display name")
    _creds(p_prn)
    p_prn.set_defaults(func=cmd_product_rename, _command="client product rename")

    p_co = sub.add_parser("cohort", help="list / create / assign / rename / delete / pin cohorts")
    cosub = p_co.add_subparsers(dest="_co")
    p_col = cosub.add_parser("list", help="list cohorts in use, with a device count each")
    p_col.add_argument("--product-id", type=int, help="only this product's cohorts")
    _list_flags(p_col, "cohort, devices, products, pins")
    _creds(p_col)
    p_col.set_defaults(func=cmd_cohort, _command="client cohort list", action="list")
    p_cos = cosub.add_parser("show", help="one cohort: devices, per-product split, pins (JSON)")
    p_cos.add_argument("--cohort", required=True, help="the cohort's name")
    _creds(p_cos)
    p_cos.set_defaults(func=cmd_cohort, _command="client cohort show", action="show")
    p_coc = cosub.add_parser("create", help="declare an empty cohort to assign devices into later")
    p_coc.add_argument("--cohort", required=True, help="the label to create")
    _creds(p_coc)
    p_coc.set_defaults(func=cmd_cohort, _command="client cohort create", action="create")
    p_coa = cosub.add_parser("assign", help="move devices into a cohort (by id, or a whole product)")
    p_coa.add_argument("--cohort", required=True, help="cohort to move the devices into")
    ga = p_coa.add_mutually_exclusive_group(required=True)   # surgical or bulk, exactly one
    ga.add_argument("--device-id", action="append", dest="devices", metavar="DEVICE_ID",
                    help="device id to assign (repeatable)")
    ga.add_argument("--product-id", type=int,
                    help="assign EVERY device of this product instead")
    _creds(p_coa)
    p_coa.set_defaults(func=cmd_cohort, _command="client cohort assign", action="assign")
    p_corn = cosub.add_parser("rename", help="relabel a cohort everywhere (devices, rollouts, pins)")
    p_corn.add_argument("--cohort", required=True, help="the label to rename")
    p_corn.add_argument("--name", required=True, help="the new label (must not be in use)")
    _creds(p_corn)
    p_corn.set_defaults(func=cmd_cohort, _command="client cohort rename", action="rename")
    p_cod = cosub.add_parser("delete", help="retire a label: devices return to __default__")
    p_cod.add_argument("--cohort", required=True, help="the label to delete")
    _creds(p_cod)
    p_cod.set_defaults(func=cmd_cohort, _command="client cohort delete", action="delete")
    p_cop = cosub.add_parser("pin", help="pin a whole cohort to a release (or --clear)")
    p_cop.add_argument("--product-id", type=int, required=True,
                       help="product the cohort belongs to")
    p_cop.add_argument("--cohort", required=True, help="cohort to pin")
    gc = p_cop.add_mutually_exclusive_group(required=True)
    gc.add_argument("--release-id", help="release to pin to")
    gc.add_argument("--clear", action="store_true", help="unpin")
    _creds(p_cop)
    p_cop.set_defaults(func=cmd_pin, _command="client cohort pin", target="cohort")

    p_bases = rlsub.add_parser("bases", help="download release images to build deltas from")
    p_bases.add_argument("-b", "--board", required=True,
                         help="board these bases are for (names the files)")
    p_bases.add_argument("--product-id", type=int,
                         help="only this product's releases (required with --fleet)")
    gb = p_bases.add_mutually_exclusive_group()
    gb.add_argument("--fleet", action="store_true",
                    help="fetch the bases the FLEET is actually running (asks the server's "
                         "fleet report) instead of the most recent releases")
    gb.add_argument("--last", type=int, default=3,
                    help="how many recent releases to fetch (default: 3)")
    p_bases.add_argument("-o", "--output", default="build/bases",
                         help="directory to write into (default: build/bases)")
    # Stored releases are encrypted; a delta is built against the plaintext, and the
    # project is where the key that opens them lives.
    p_bases.add_argument("--project", default=".",
                         help="project whose payload keys decrypt the bases (default: .)")
    p_bases.add_argument("--key-passphrase-file", metavar="FILE",
                         help="passphrase (from a file) for the project's payload keys (else "
                              "the OPENMV_OTA_KEY_PASSPHRASE env var, or an interactive prompt)")
    _creds(p_bases)
    p_bases.set_defaults(func=cmd_bases, _command="client release bases")


    p_dev = sub.add_parser("device", help="list / show / pin / bind / release devices")
    dsub = p_dev.add_subparsers(dest="_dev")
    p_dvl = dsub.add_parser("list", help="the per-device rows (JSON)")
    p_dvl.add_argument("--product-id", type=int, help="only this product")
    p_dvl.add_argument("--cohort", help="only devices in this cohort")
    p_dvl.add_argument("--not-cohort", dest="cohort_not", metavar="COHORT",
                       help="exclude devices in this cohort")
    p_dvl.add_argument("--q", metavar="TEXT", help="name-or-id substring, case-insensitive")
    p_dvl.add_argument("--version", dest="running_version", help="only devices running this version")
    p_dvl.add_argument("--fell-back", action="store_true", help="only devices whose last boot rejected a slot")
    p_dvl.add_argument("--unconfirmed", action="store_true", help="only devices mid-trial (install unconfirmed)")
    p_dvl.add_argument("--not-seen-since", type=_when, metavar="WHEN",
                       help="only devices with no check-in since WHEN: %s" % _WHEN)
    p_dvl.add_argument("--seen-since", type=_when, metavar="WHEN",
                       help="only devices that HAVE checked in since WHEN: %s" % _WHEN)
    p_dvl.add_argument("--behind", action="store_true",
                       help="only devices with a newer release published for their product")
    p_dvl.add_argument("--up-to-date", action="store_true",
                       help="only devices at or past their product's newest release")
    p_dvl.add_argument("--installed-on", metavar="YYYY-MM-DD",
                       help="only devices whose install was reported on this UTC day")
    p_dvl.add_argument("--failed-on", metavar="YYYY-MM-DD",
                       help="only devices whose failure was reported on this UTC day")
    p_dvl.add_argument("--older-than-release", metavar="RELEASE_ID",
                       help="only devices running something older than this release")
    _list_flags(p_dvl, "seen, device, product, version, cohort, first_seen")
    _creds(p_dvl)
    p_dvl.set_defaults(func=cmd_devices, _command="client device list")
    p_dvl = dsub.add_parser("lookup", help="(server root) find a device across every account")
    p_dvl.add_argument("--q", required=True, metavar="TEXT",
                       help="a fragment of the device id or display name")
    p_dvl.add_argument("--limit", type=int, metavar="N", help="page size (default 50)")
    p_dvl.add_argument("--offset", type=int, default=0, metavar="N", help="page start")
    _creds(p_dvl)
    p_dvl.set_defaults(func=cmd_device_lookup, _command="client device lookup")
    p_dvs = dsub.add_parser("show", help="one device (JSON)")
    p_dvs.add_argument("--device-id", required=True, metavar="DEVICE_ID",
                       help="the device to read")
    _creds(p_dvs)
    p_dvs.set_defaults(func=cmd_device_show, _command="client device show")
    p_dvp = dsub.add_parser("pin", help="pin ONE device to a release (or --clear to unpin)")
    p_dvp.add_argument("--device-id", required=True, metavar="DEVICE_ID", help="device to pin")
    gd = p_dvp.add_mutually_exclusive_group(required=True)
    gd.add_argument("--release-id", help="release to pin to")
    gd.add_argument("--clear", action="store_true", help="unpin")
    _creds(p_dvp)
    p_dvp.set_defaults(func=cmd_pin, _command="client device pin", target="device")
    p_dvn = dsub.add_parser("rename", help="set a device's display name (a label; --clear removes)")
    p_dvn.add_argument("--device-id", required=True, metavar="DEVICE_ID", help="device to rename")
    gn = p_dvn.add_mutually_exclusive_group(required=True)
    gn.add_argument("--name", help="the display name (max 64 chars)")
    gn.add_argument("--clear", action="store_true", help="remove the display name")
    _creds(p_dvn)
    p_dvn.set_defaults(func=cmd_device_rename, _command="client device rename")
    p_bind = dsub.add_parser("bind", help="bind a device to your account (re-account / recover)")
    p_bind.add_argument("--device-id", required=True, metavar="DEVICE_ID",
                        help="device to bind to the caller's account")
    _creds(p_bind)
    p_bind.set_defaults(func=cmd_bind, _command="client device bind")
    p_forget = dsub.add_parser("forget", help="remove a device from the fleet (the install "
                                              "ended); history and audit are kept")
    p_forget.add_argument("--keep-data", action="store_true",
                          help="leave its telemetry, logs and frames in the datalake "
                               "(default: erase them with it)")
    p_forget.add_argument("--device-id", required=True, metavar="DEVICE_ID",
                          help="device to remove")
    _creds(p_forget)
    p_forget.set_defaults(func=cmd_device_forget, _command="client device forget")
    p_rel = dsub.add_parser("release", help="release (unclaim) a camera so another account can "
                                            "register it; its data stays")
    p_rel.add_argument("--device-id", required=True, metavar="DEVICE_ID",
                       help="camera to release (BOARD:ID)")
    _creds(p_rel)
    p_rel.set_defaults(func=cmd_device_release, _command="client device release")
    p_unc = dsub.add_parser("unclaimed", help="boards checking in under your account that it "
                                              "hasn't claimed")
    p_unc.add_argument("--limit", type=int, default=50, help="page size (default 50)")
    p_unc.add_argument("--offset", type=int, default=0, help="skip this many")
    _creds(p_unc)
    p_unc.set_defaults(func=cmd_device_unclaimed, _command="client device unclaimed")
    p_dvg = dsub.add_parser("grant", help="mint a short-lived viewer credential for one device "
                                          "(the relay watch token + the datalake token and URLs)")
    p_dvg.add_argument("--device-id", required=True, metavar="DEVICE_ID",
                       help="the device to read")
    _creds(p_dvg)
    p_dvg.set_defaults(func=cmd_device_grant, _command="client device grant")
    p_dvr = dsub.add_parser("registration", help="a claimed camera's registration: identity key, "
                                                 "desk, last signed check-in, refused check-ins")
    p_dvr.add_argument("--device-id", required=True, metavar="DEVICE_ID", help="the device")
    _creds(p_dvr)
    p_dvr.set_defaults(func=cmd_device_registration, _command="client device registration")
    p_dvn = dsub.add_parser("neighbors", help="the devices before and after this one in its "
                                              "product, with its position")
    p_dvn.add_argument("--device-id", required=True, metavar="DEVICE_ID", help="the device")
    _creds(p_dvn)
    p_dvn.set_defaults(func=cmd_device_neighbors, _command="client device neighbors")
    p_dvw = dsub.add_parser("watch", help="the dashboard's Live view: save a device's frames, or "
                                          "(--console) print its console as it runs")
    p_dvw.add_argument("--device-id", required=True, metavar="DEVICE_ID", help="the device to watch")
    p_dvw.add_argument("--stream", help="the video stream (default: the device's first)")
    p_dvw.add_argument("--console", action="store_true",
                       help="the console instead of video: each line as the camera prints it, "
                            "until Ctrl-C or --seconds")
    p_dvw.add_argument("--out", type=Path, metavar="DIR",
                       help="save every frame here, as <stream>-000001.jpg, ...")
    p_dvw.add_argument("--latest", type=Path, metavar="FILE",
                       help="keep FILE replaced with the newest frame")
    p_dvw.add_argument("--frames", type=int, metavar="N",
                       help="stop after N frames (default 1, a snapshot; no limit with --seconds; "
                            "0 = no limit)")
    p_dvw.add_argument("--seconds", type=float, metavar="S", help="stop after S seconds")
    p_dvw.add_argument("--idle", type=float, metavar="S",
                       help="give up after S seconds with nothing from the camera (default 60 for "
                            "video, never for --console; 0 = never)")
    _creds(p_dvw)
    p_dvw.set_defaults(func=cmd_device_watch, _command="client device watch")

    p_data = sub.add_parser("data", help="read device data from the datalake: one device, "
                                         "or a whole product's devices together (JSON)")
    dasub = p_data.add_subparsers(dest="_data")
    p_dat = dasub.add_parser("topics", help="topics: fields, types, latest values (a device's, "
                                            "or the fleet's across a product)")
    gdt = p_dat.add_mutually_exclusive_group(required=True)
    gdt.add_argument("--device-id", metavar="DEVICE_ID", help="the device to read")
    gdt.add_argument("--product-id", type=int, metavar="PRODUCT_ID",
                     help="every device of this product together")
    _creds(p_dat)
    p_dat.set_defaults(func=cmd_data_topics, _command="client data topics")
    p_dal = dasub.add_parser("logs", help="a page of a text topic's records (newest session)")
    p_dal.add_argument("--device-id", required=True, metavar="DEVICE_ID", help="the device to read")
    p_dal.add_argument("--topic", default="console", help="the topic (default: console)")
    p_dal.add_argument("--sid", help="a boot session id (default: the newest)")
    p_dal.add_argument("--before-seq", type=int, help="page back: records with seq below this")
    p_dal.add_argument("--limit", type=int, default=200, help="records per page (default 200)")
    p_dal.add_argument("--until", type=_when, metavar="WHEN",
                       help="the page ending at this moment, in whatever session that was: %s"
                            % _WHEN)
    _creds(p_dal)
    p_dal.set_defaults(func=cmd_data_logs, _command="client data logs")
    p_das = dasub.add_parser("series", help="a numeric field downsampled into time buckets "
                                            "(a device's, or pooled across a product)")
    gds = p_das.add_mutually_exclusive_group(required=True)
    gds.add_argument("--device-id", metavar="DEVICE_ID", help="the device to read")
    gds.add_argument("--product-id", type=int, metavar="PRODUCT_ID",
                     help="every device of this product together")
    p_das.add_argument("--topic", required=True, help="the topic, e.g. telemetry")
    p_das.add_argument("--field", required=True,
                       help="the field under data, dotted for nested (imu.ax); with --format csv, "
                            "several, comma-separated, side by side")
    p_das.add_argument("--since", type=_when, metavar="WHEN",
                       help="window start: %s (default: the data's span)" % _WHEN)
    p_das.add_argument("--until", type=_when, metavar="WHEN",
                       help="window end: %s (default: the data's span)" % _WHEN)
    p_das.add_argument("--buckets", type=int, default=200, help="time buckets across the window (default 200)")
    p_das.add_argument("--format", choices=("json", "csv"), default="json",
                       help="json (default), or csv: one row per bucket, avg/min/max/n per field")
    _creds(p_das)
    p_das.set_defaults(func=cmd_data_series, _command="client data series")
    p_dau = dasub.add_parser("usage", help="the account's data as the datalake meters it: stored, "
                                           "today's uploads against the daily quota, refusals")
    _creds(p_dau)
    p_dau.set_defaults(func=cmd_data_usage, _command="client data usage")
    p_dax = dasub.add_parser("export", help="a text topic's records between two moments, oldest "
                                            "first across reboots: the console as a file")
    p_dax.add_argument("--device-id", required=True, metavar="DEVICE_ID", help="the device to read")
    p_dax.add_argument("--topic", default="console", help="the topic (default: console)")
    p_dax.add_argument("--since", type=_when, metavar="WHEN",
                       help="window start: %s (default: a day before --until)" % _WHEN)
    p_dax.add_argument("--until", type=_when, metavar="WHEN",
                       help="window end: %s (default: now)" % _WHEN)
    p_dax.add_argument("--limit", type=int, default=5000,
                       help="at most this many records, the newest when the window holds more "
                            "(default 5000; the datalake allows up to 20000)")
    p_dax.add_argument("--format", choices=("csv", "ndjson"), default="csv",
                       help="csv (default: time_utc, session, seq, line) or ndjson (the records)")
    p_dax.add_argument("--out", type=Path, metavar="FILE", help="write here instead of stdout")
    _creds(p_dax)
    p_dax.set_defaults(func=cmd_data_export, _command="client data export")

    p_wh = sub.add_parser("webhook", help="endpoints that receive the account's events as they happen")
    whsub = p_wh.add_subparsers(dest="_wh")
    p_whl = whsub.add_parser("list", help="every endpoint, and the event catalogue (JSON)")
    _creds(p_whl)
    p_whl.set_defaults(func=cmd_webhook, _command="client webhook list", action="list")
    p_whc = whsub.add_parser("create", help="subscribe an HTTPS endpoint; prints its signing secret ONCE")
    p_whc.add_argument("--url", required=True, help="https://... that receives the POSTs")
    p_whc.add_argument("--events", default="*", metavar="LIST",
                       help="comma-separated event types or families: rollout.autopause,device.* "
                            "(default: *, everything)")
    p_whc.add_argument("--description", default="", help="a label for the endpoint")
    _creds(p_whc)
    p_whc.set_defaults(func=cmd_webhook, _command="client webhook create", action="create")
    p_whs = whsub.add_parser("show", help="one endpoint (JSON)")
    p_whs.add_argument("--webhook-id", required=True, metavar="WEBHOOK_ID", help="the endpoint")
    _creds(p_whs)
    p_whs.set_defaults(func=cmd_webhook, _command="client webhook show", action="show")
    p_whu = whsub.add_parser("update", help="change the URL, the subscription, or switch it on/off")
    p_whu.add_argument("--webhook-id", required=True, metavar="WEBHOOK_ID", help="the endpoint")
    p_whu.add_argument("--url", default=None, help="a new URL")
    p_whu.add_argument("--events", default=None, metavar="LIST", help="a new comma-separated subscription")
    p_whu.add_argument("--description", default=None, help="a new label")
    g = p_whu.add_mutually_exclusive_group()
    g.add_argument("--enable", action="store_true", help="switch the endpoint on (clears its failure count)")
    g.add_argument("--disable", action="store_true", help="switch the endpoint off; its pending deliveries are dropped")
    _creds(p_whu)
    p_whu.set_defaults(func=cmd_webhook, _command="client webhook update", action="update")
    p_whd = whsub.add_parser("delete", help="remove an endpoint and its delivery history")
    p_whd.add_argument("--webhook-id", required=True, metavar="WEBHOOK_ID", help="the endpoint")
    _creds(p_whd)
    p_whd.set_defaults(func=cmd_webhook, _command="client webhook delete", action="delete")
    p_whr = whsub.add_parser("rotate", help="a new signing secret, printed ONCE; the old one stops at once")
    p_whr.add_argument("--webhook-id", required=True, metavar="WEBHOOK_ID", help="the endpoint")
    _creds(p_whr)
    p_whr.set_defaults(func=cmd_webhook, _command="client webhook rotate", action="rotate")
    p_wht = whsub.add_parser("test", help="queue a webhook.ping event to the endpoint")
    p_wht.add_argument("--webhook-id", required=True, metavar="WEBHOOK_ID", help="the endpoint")
    _creds(p_wht)
    p_wht.set_defaults(func=cmd_webhook, _command="client webhook test", action="test")
    p_whv = whsub.add_parser("deliveries", help="what was sent to an endpoint, newest first (JSON)")
    p_whv.add_argument("--webhook-id", required=True, metavar="WEBHOOK_ID", help="the endpoint")
    p_whv.add_argument("--status", default=None, choices=["pending", "delivered", "dead"],
                       help="only deliveries in this state")
    p_whv.add_argument("--limit", type=int, default=None, metavar="N", help="page size (default 50)")
    p_whv.add_argument("--offset", type=int, default=0, metavar="N", help="page start")
    _creds(p_whv)
    p_whv.set_defaults(func=cmd_webhook, _command="client webhook deliveries", action="deliveries")
    p_why = whsub.add_parser("retry", help="send a dead delivery again, now")
    p_why.add_argument("--webhook-id", required=True, metavar="WEBHOOK_ID", help="the endpoint")
    p_why.add_argument("--delivery-id", required=True, metavar="DELIVERY_ID", help="the delivery, from `webhook deliveries`")
    _creds(p_why)
    p_why.set_defaults(func=cmd_webhook, _command="client webhook retry", action="retry")
    p_acct = sub.add_parser("account", help="create/list tenant accounts (needs accounts)")
    acsub = p_acct.add_subparsers(dest="_acct")
    p_acc = acsub.add_parser("create", help="create an account + get its first admin token")
    p_acc.add_argument("--name", required=True, help="human-readable account name")
    p_acc.add_argument("--client-ref", default=None, metavar="REF",
                       help="your own id for this account; makes the call idempotent -- "
                            "the same ref returns the account you already made")
    _creds(p_acc)
    p_acc.set_defaults(func=cmd_account, _command="client account create", action="create")
    p_acl = acsub.add_parser("list", help="list accounts (with device/release counts)")
    p_acl.add_argument("--q", metavar="TEXT", help="only accounts whose name, id or client "
                                                    "reference contains TEXT")
    p_acl.add_argument("--limit", type=int, metavar="N", help="page size (default: all)")
    p_acl.add_argument("--offset", type=int, default=0, metavar="N", help="page start")
    g = p_acl.add_mutually_exclusive_group()
    g.add_argument("--active", action="store_true", help="only accounts that are switched on")
    g.add_argument("--inactive", action="store_true", help="only deactivated accounts")
    _creds(p_acl)
    p_acl.set_defaults(func=cmd_account, _command="client account list", action="list")
    p_acs = acsub.add_parser("show", help="one account, with its device/release counts (JSON)")
    p_acs.add_argument("--account-id", required=True, metavar="ACCOUNT_ID", help="the account")
    _creds(p_acs)
    p_acs.set_defaults(func=cmd_account, _command="client account show", action="show")
    p_acl2 = acsub.add_parser("limit", help="set an account's device entitlement (operator)")
    p_acl2.add_argument("--account-id", required=True, metavar="ACCOUNT_ID", help="the account")
    g = p_acl2.add_mutually_exclusive_group(required=True)
    g.add_argument("--devices", type=int, help="max registered devices")
    g.add_argument("--unlimited", action="store_true", help="lift the limit")
    _creds(p_acl2)
    p_acl2.set_defaults(func=cmd_account, _command="client account limit", action="limit")
    p_acsl = acsub.add_parser("storage-limit", help="set the storage an account's releases may "
                                                    "keep (operator)")
    p_acsl.add_argument("--account-id", required=True, metavar="ACCOUNT_ID", help="the account")
    gs = p_acsl.add_mutually_exclusive_group(required=True)
    gs.add_argument("--mib", type=int, help="the limit, in MiB")
    gs.add_argument("--unlimited", action="store_true", help="lift the limit")
    _creds(p_acsl)
    p_acsl.set_defaults(func=cmd_account, _command="client account storage-limit",
                        action="storage-limit")
    p_acr = acsub.add_parser("rename", help="rename an account")
    p_acr.add_argument("--account-id", required=True, metavar="ACCOUNT_ID", help="account to rename")
    p_acr.add_argument("--name", required=True, help="the new name")
    _creds(p_acr)
    p_acr.set_defaults(func=cmd_account, _command="client account rename", action="rename")
    p_acd = acsub.add_parser("deactivate", help="revoke all tokens + disable an account")
    p_acd.add_argument("--account-id", required=True, metavar="ACCOUNT_ID",
                       help="account to deactivate (revokes all of its tokens)")
    _creds(p_acd)
    p_acd.set_defaults(func=cmd_account, _command="client account deactivate", action="deactivate")
    p_acx = acsub.add_parser("delete", help="hard-delete a DEACTIVATED account and everything it "
                                            "owned (server root only)")
    p_acx.add_argument("--account-id", required=True, metavar="ACCOUNT_ID",
                       help="the account (deactivate it first; an active one is refused)")
    _creds(p_acx)
    p_acx.set_defaults(func=cmd_account, _command="client account delete", action="delete")
    p_aca = acsub.add_parser("activate", help="re-enable an account (issue fresh tokens after)")
    p_aca.add_argument("--account-id", required=True, metavar="ACCOUNT_ID",
                       help="account to re-enable (issue fresh tokens afterwards)")
    _creds(p_aca)
    p_aca.set_defaults(func=cmd_account, _command="client account activate", action="activate")

    p_tok = sub.add_parser("token", help="manage account API tokens (needs accounts scope)")
    tksub = p_tok.add_subparsers(dest="_tok")
    p_tki = tksub.add_parser("issue", help="issue a token for an account")
    p_tki.add_argument("--account-id", required=True, metavar="ACCOUNT_ID",
                       help="account the token acts for")
    p_tki.add_argument("--name", required=True, help="label for the token, e.g. ci")
    # SAME `choices` AS `server token issue`. The API validates scopes against ALL_SCOPES and
    # 400s on an unknown one, so without this a typo ("observer") costs a round trip and comes
    # back as a server error, while the identical mistake on the server CLI is caught at the
    # prompt. scopes.py is dependency-free precisely so the client can import it on a base
    # install -- it just was not doing so.
    p_tki.add_argument("--scope", action="append", default=[], choices=ALL_SCOPES,
                       help="the highest rung, implying the ones below (%s); default: all" % " > ".join(SCOPES))
    # `--scope` says what the token may do; this says what it may do it TO. A platform
    # with a product per end customer issues one limited token per customer.
    p_tki.add_argument("--product-id", action="append", default=[], type=int, metavar="ID",
                       help="limit the token to this product (repeatable); default: the "
                            "whole account")
    _creds(p_tki)
    p_tki.set_defaults(func=cmd_token, _command="client token issue", action="issue")
    p_tkl = tksub.add_parser("list", help="list an account's tokens (metadata only, no secrets)")
    p_tkl.add_argument("--account-id", required=True, metavar="ACCOUNT_ID",
                       help="account whose tokens to list")
    _creds(p_tkl)
    p_tkl.set_defaults(func=cmd_token, _command="client token list", action="list")
    p_tkr = tksub.add_parser("revoke", help="revoke a token by its hash")
    p_tkr.add_argument("token_hash", help="hash from `token list` (never the secret)")
    _creds(p_tkr)
    p_tkr.set_defaults(func=cmd_token, _command="client token revoke", action="revoke")
    p_tkrot = tksub.add_parser("rotate", help="issue a replacement + revoke the old (by hash)")
    p_tkrot.add_argument("token_hash", help="hash of the token to replace")
    _creds(p_tkrot)
    p_tkrot.set_defaults(func=cmd_token, _command="client token rotate", action="rotate")

    p_adv = sub.add_parser("advisories", help="CVE findings from SBOM scans")
    advsub = p_adv.add_subparsers(dest="_adv")
    p_advl = advsub.add_parser("list", help="the account's findings (JSON)")
    p_advl.add_argument("--release-id", metavar="RELEASE_ID", help="only this release")
    _list_flags(p_advl, "severity, advisory, component, release, first_seen, last_seen")
    p_advl.add_argument("--all", action="store_true",
                        help="include cleared findings (the monitoring history)")
    _creds(p_advl)
    p_advl.set_defaults(func=cmd_advisories, _command="client advisories list", action="list")
    p_advs = advsub.add_parser("scan", help="scan now (one release, or the live fleet)")
    p_advs.add_argument("--release-id", metavar="RELEASE_ID", help="only this release")
    _creds(p_advs)
    p_advs.set_defaults(func=cmd_advisories, _command="client advisories scan", action="scan")

    p_db = sub.add_parser("dashboard", help="every count the dashboard shows, in one read (JSON)")
    p_db.add_argument("--quiet-hours", type=float, metavar="H",
                      help="hours without a check-in before a device counts as quiet (default 2)")
    _creds(p_db)
    p_db.set_defaults(func=cmd_dashboard, _command="client dashboard")

    p_fl = sub.add_parser("fleet", help="the fleet summary (JSON)")
    p_fl.add_argument("--product-id", type=int, help="only this product")
    p_fl.add_argument("--cohort", help="only devices in this cohort")
    p_fl.add_argument("--totals", action="store_true",
                      help="the account-wide counters alone, without the per-product breakdown")
    _creds(p_fl)
    p_fl.set_defaults(func=cmd_fleet, _command="client fleet")

    p_ac = sub.add_parser("activity", help="what has been happening, grouped (JSON)")
    p_ac.add_argument("--limit", type=int, default=6, help="how many groups (default 6)")
    p_ac.add_argument("--not-action", dest="action_not", metavar="ACTION",
                      help="hide one action, e.g. advisory.scan")
    _creds(p_ac)
    p_ac.set_defaults(func=cmd_activity, _command="client activity")

    p_in = sub.add_parser("installs", help="installs and failures per day (JSON)")
    p_in.add_argument("--days", type=int, default=14, help="how many days back (default 14)")
    p_in.add_argument("--product-id", type=int, help="only this product")
    _creds(p_in)
    p_in.set_defaults(func=cmd_installs, _command="client installs")

    p_st = sub.add_parser("storage", help="what the account's releases keep in storage, and "
                                          "its limit")
    _creds(p_st)
    p_st.set_defaults(func=cmd_storage, _command="client storage")

    p_au = sub.add_parser("audit", help="the append-only audit log (JSON)")
    p_au.add_argument("--entity-id", metavar="ID",
                      help="only events for one release/rollout/device id")
    _list_flags(p_au, "when, action, actor, entity")
    p_au.add_argument("--action", metavar="ACTION", help="only this action, e.g. device.refused")
    p_au.add_argument("--not-action", dest="action_not", metavar="ACTION",
                      help="hide one action (e.g. advisory.scan)")
    p_au.add_argument("--since", type=int, default=0, metavar="SEQ",
                      help="only events after this sequence number (a cursor, not an offset)")
    g = p_au.add_mutually_exclusive_group()
    g.add_argument("--account-id", metavar="ACCOUNT_ID",
                   help="(server root only) one account's log instead of your own")
    g.add_argument("--all", action="store_true", help="(server root only) every account's log")
    _creds(p_au)
    p_au.set_defaults(func=cmd_audit, _command="client audit")


def _account_label(account_id: str) -> str:
    """How an account_id reads in human output. '' is the sentinel for 'no account assigned'
    (unset firmware / a self-host that never made accounts) -- render it, never store a row for it."""
    return account_id or "(unassigned)"


def cmd_login(args: argparse.Namespace) -> int:
    # The same resolution every other verb uses, minus the profile (login WRITES it):
    # flag > OPENMV_OTA_SERVER > the hosted default. Requiring the flag here while the
    # rest of the surface honoured the env var meant a CI setup had the value and login
    # would not take it -- and a fresh pip install has neither, which is what the
    # hosted default is for.
    server = args.server or os.environ.get("OPENMV_OTA_SERVER") or config.DEFAULT_SERVER_URL
    token = args.token or os.environ.get("OPENMV_OTA_TOKEN")
    if not token:
        # No flag, no env: prompt (hidden) at a terminal, else read one line from stdin.
        # Either way the secret stays out of shell history and the process list.
        if sys.stdin.isatty():
            import getpass
            token = getpass.getpass("token: ").strip()
        else:
            token = sys.stdin.readline().strip()
    if not token:
        print("error: no token (paste it at the prompt, pass --token, set OPENMV_OTA_TOKEN, "
              "or pipe it on stdin)",
              file=sys.stderr)
        return 2
    # login/logout are LOCAL (they write the saved profile, they do not call the API), but they
    # take --json anyway: a group where one verb speaks JSON and its neighbour does not is the
    # inconsistency this change exists to remove, and a setup script wants the path it wrote.
    path = config.save(server.rstrip("/"), token)
    return _emit(args, {"saved": str(path), "server": server.rstrip("/")},
                 "saved %s" % path)


def cmd_logout(args: argparse.Namespace) -> int:
    if config.remove():
        return _emit(args, {"removed": str(config.config_path())},
                     "removed %s" % config.config_path())
    return _emit(args, {"removed": None}, "no saved profile")


def _make_api(cfg):
    from .api import Api
    return Api(cfg)


def _manifest_body(manifest: Path) -> dict:
    """The signed body of a built manifest, or a ClientError naming the file."""
    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.manifest import parse_manifest, representations

    try:
        body = parse_manifest(manifest.read_bytes()).body
        representations(body)                     # what the callers below walk
        return body
    except OtaError as e:
        raise ClientError("unreadable manifest %s: %s" % (manifest, e)) from None


def _artifact_name(manifest: Path, rep: dict) -> str:
    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.manifest import artifact_name
    try:
        return artifact_name(rep)
    except OtaError as e:
        raise ClientError("unreadable manifest %s: %s" % (manifest, e)) from None


def _declared_image(manifest: Path, out: Path) -> bytes:
    """The full-image artifact this manifest declares.

    Read from the SIGNED manifest rather than assumed from the board name: the file
    that gets published is the encrypted one, and the manifest is the only authority
    on which bytes belong to this release."""
    body = _manifest_body(manifest)
    rep = next((r for r in body.get("representations", []) if r.get("format") == "full"), None)
    if rep is None:
        raise ClientError("%s declares no full image to publish" % manifest.name)
    path = out / _artifact_name(manifest, rep)
    if not path.exists():
        raise ClientError("%s declares image %s but %s is missing -- rebuild with "
                          "`build ota-romfs`" % (manifest.name, path.name, path))
    return path.read_bytes()


def _declared_deltas(manifest: Path, out: Path) -> dict:
    """The delta files this manifest declares, as ``{filename: bytes}``.

    Read from the SIGNED manifest rather than guessed from a filename pattern: a release now
    ships one delta per base version, so there is no single name to look for, and the manifest
    is the only authority on which artifacts belong to it. A declared file that is missing is
    an error here rather than a 400 from the server, because the fix is local."""
    from openmv_ota.ota.manifest import DELTA_FORMAT

    body = _manifest_body(manifest)
    deltas = {}
    for rep in body.get("representations", []):
        if rep.get("format") != DELTA_FORMAT:
            continue
        name = _artifact_name(manifest, rep)
        path = out / name
        if not path.exists():
            raise ClientError("%s declares delta %s but %s is missing -- rebuild with "
                              "`build ota-romfs`" % (manifest.name, name, path))
        deltas[name] = path.read_bytes()
    return deltas


BASE_PREFIX = "-base-"       # <board>-base-<version>.img.gz, what `build --delta-from <dir>` picks up


class _BaseDecryptor:
    """Turns a stored release back into the image bytes a delta is built against.

    Published artifacts are encrypted, so the copies the server keeps are ciphertext.
    A delta has to be computed against the plaintext, and the only place the key
    exists is the project -- which is why this verb takes one. The project's keys are
    read ONCE, and only if something actually needs decrypting, so a release published
    before any of this still downloads without a passphrase prompt."""

    def __init__(self, project, board: str, key_passphrase_file):
        self._project, self._board = project, board
        self._passphrase_file = key_passphrase_file
        self._keys = None

    def _board_keys(self):
        if self._keys is None:
            from openmv_ota.project import passphrase as passphrase_mod
            from openmv_ota.project import payload_keys as payload_mod
            from openmv_ota.project.errors import ProjectError
            from openmv_ota.project.project import ProjectPaths

            try:
                phrase, _ = passphrase_mod.resolve_passphrase(
                    self._project, passphrase_file=self._passphrase_file)
                keys = payload_mod.read(ProjectPaths(Path(self._project)).private_keys_dir, phrase)
            except ProjectError as e:
                raise ClientError(str(e), exit_code=e.exit_code) from None
            if self._board not in keys:
                raise ClientError("%s has no payload key in this project -- these bases were "
                                  "published by a project that has one" % self._board)
            self._keys = keys[self._board]
        return self._keys

    def __call__(self, data: bytes, rel: dict) -> bytes:
        import hashlib

        from openmv_ota.ota import payload
        from openmv_ota.ota.errors import OtaError
        from openmv_ota.ota.gunzip import gunzip

        reps = rel.get("representations") or []
        rep = next((r for r in reps if isinstance(r, dict) and r.get("format") == "full"), None)
        enc = (rep or {}).get("enc")
        if not enc:
            return data
        try:
            plain = payload.decrypt_artifact(data, self._board_keys(), enc)
        except OtaError as e:
            raise ClientError("release %s does not decrypt with this project's payload keys: %s"
                              % (rel.get("release_id", "?"), e)) from None
        # CBC does not fail on a wrong key, it produces noise -- and noise written into the
        # base directory would surface as an unreadable delta days later, or as a delta
        # built against the wrong bytes. The release row carries the image digest the
        # manifest was signed with, so check it and fail here.
        want = rel.get("image_sha256")
        if want:
            try:
                got = hashlib.sha256(gunzip(plain)).hexdigest()
            except OtaError:
                got = ""
            if got != want:
                raise ClientError(
                    "release %s does not decrypt with this project's payload keys (the image "
                    "does not match its own digest) -- is this the project that published it?"
                    % rel.get("release_id", "?"), exit_code=1)
        return plain



_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")      # C0 (bar \t \n \r) and all of C1


def _file_part(text) -> str:
    """``text`` (a version the SERVER reported) as part of a file name, or a ClientError: a
    version is digits, letters, dots, dashes and plus signs, never a path."""
    if not isinstance(text, str) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}", text):
        raise ClientError("the server reported a version %r, which is not a version" % text,
                          exit_code=1)
    return text

def cmd_bases(args: argparse.Namespace) -> int:
    """Download recent release images to build deltas FROM.

    A device patches against the release it is running, so a fleet mid-rollout needs one delta
    base per version still out there. Those bases are the published images, and the server
    keeps them -- so a build machine does not have to. This pulls the most recent N back into
    a directory that `build ota-romfs --delta-from <dir>` reads directly."""
    try:
        cfg = config.resolve(args.server, args.token)
        api = _make_api(cfg)
        out = Path(args.output)
        # build/bases by default, in a directory someone else may have made: a link on the
        # way there takes the decrypted bases wherever it points
        check_path(".", out, ClientError)
        out.mkdir(parents=True, exist_ok=True)
        plain = _BaseDecryptor(args.project, args.board, args.key_passphrase_file)
        if args.fleet:
            return _fleet_bases(args, api, out, plain)
        releases = api.releases(args.product_id, limit=args.last)["releases"]
        if not releases:
            raise ClientError("no retained releases to use as delta bases")
        # `bases` has no single API response to echo -- it WRITES files -- so the JSON is what
        # a caller actually needs from it: where each base landed and which release it is. A
        # build script chaining `bases` into `build ota-romfs --delta-from` reads exactly this.
        got, lines = [], []
        for rel in releases:
            path = out / ("%s%s%s.img.gz" % (args.board, BASE_PREFIX,
                                             _file_part(rel["version"])))
            config.write_private(path, plain(api.release_image(rel["release_id"]), rel))
            got.append({"path": str(path), "release_id": rel["release_id"],
                        "version": rel["version"], "bytes": path.stat().st_size})
            lines.append("%s  (%s, %d bytes)" % (path, rel["version"], path.stat().st_size))
        return _emit(args, {"bases": got}, *lines)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return 0


def _fleet_bases(args: argparse.Namespace, api, out: Path, plain) -> int:
    """``release bases --fleet``: ask the server which (version, exact-bytes) bases the
    fleet is RUNNING (its check-ins report each slot's body sha) and download the stored
    release matching each -- the curated base set ``build ota-romfs --delta-from`` wants.
    The two groups no download can cover are named here, at fetch time: a version with
    no stored release (never published through the server), and a republish whose stored
    bytes differ from what devices run. Both are safe -- those devices take the full
    image -- but silence would read as covered."""
    from openmv_ota.ota import geometry
    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.gunzip import gunzip
    from openmv_ota.ota.trailer import parse_trailer

    if args.product_id is None:
        raise ClientError("--fleet needs --product-id (whose fleet to ask; see `client fleet`)")
    rows = api.fleet_bases(args.product_id)["bases"]
    releases = {r["payload_version"]: r
                for r in api.releases(args.product_id, limit=500)["releases"]}
    got, lines = [], []
    for row in rows:
        if not row["body_sha256"]:
            continue                       # a sha-less device takes the full image by design
        rel = releases.get(row["payload_version"])
        if rel is None:
            print("warning: %d device(s) run %s but no stored release matches "
                  "-- they will take the full image" % (row["devices"], row["version"]),
                  file=sys.stderr)
            continue
        data = plain(api.release_image(rel["release_id"]), rel)
        try:
            stored_sha = parse_trailer(
                gunzip(data)[-geometry.control_block():]).body_sha256.hex()
        except OtaError:
            stored_sha = ""                      # unverifiable bytes can't cover anyone
        if stored_sha != row["body_sha256"]:
            print("warning: %d device(s) run %s with different bytes than the store "
                  "(republished version?) -- they will take the full image"
                  % (row["devices"], row["version"]), file=sys.stderr)
            continue
        path = out / ("%s%s%s.img.gz" % (args.board, BASE_PREFIX, _file_part(rel["version"])))
        config.write_private(path, data)
        got.append({"path": str(path), "release_id": rel["release_id"],
                    "version": rel["version"], "devices": row["devices"],
                    "bytes": path.stat().st_size})
        lines.append("%s  (%s, %d device(s), %d bytes)"
                     % (path, rel["version"], row["devices"], path.stat().st_size))
    if not got:
        lines = ["no coverable fleet bases -- the next release ships full-image only"]
    return _emit(args, {"bases": got}, *lines)


def cmd_publish(args: argparse.Namespace) -> int:
    try:
        cfg = config.resolve(args.server, args.token)
        out = output_dir(args.project, args.output, ClientError)
        manifest = out / ("%s-manifest.bin" % args.board)
        if not manifest.exists():
            raise ClientError("no built release for %s in %s -- run `build ota-romfs` first"
                              % (args.board, out))
        image_bytes = _declared_image(manifest, out)
        if args.cohort is not None and args.percent is None:
            raise ClientError("--cohort stages a rollout only with --percent (how much of it)")
        api = _make_api(cfg)
        # The SBOM is rendered fresh from the committed lock (deterministic, no firmware
        # checkout needed) and rides with the release -- dependency evidence beside the bytes
        # it describes. A project the renderer cannot read publishes without one, with a
        # warning: evidence is worth carrying, never worth blocking a release over.
        sbom_bytes = None
        try:
            from openmv_ota.build.sbom import render_sbom
            sbom_bytes = render_sbom(args.project).encode()
        except Exception as e:                                    # noqa: BLE001
            print("warning: no SBOM attached (%s)" % e, file=sys.stderr)
        res = api.publish_release(manifest.read_bytes(), image_bytes,
                                  _declared_deltas(manifest, out), args.allow_republish,
                                  sbom=sbom_bytes, display_name=args.name)
        body = _manifest_body(manifest)
        # Where the fact matters most: someone publishing a firmware fix expects it to reach
        # the fleet. On a board with a boot stub every release carries the firmware, which the
        # stub installs; without one, cameras take the app alone. (Not the manifest's
        # min_stub: that is a floor on the stub, 0 when any stub can install the image.)
        from openmv_ota.romfs.boards import get_board
        board = body.get("board", args.board)
        reaches = ("app + firmware" if get_board(board).stub is not None
                   else "app only (no boot stub on %s)" % board)
        lines = ["published %s  version %s  (%s; reaches %s)"
                 % (res["release_id"], res.get("version"), ", ".join(res["representations"]),
                    reaches)]
        payload = dict(res)
        # No CVE scan here: CVE monitoring covers the releases devices RUN, and the scheduled
        # pass picks this one up once one does (`client advisories scan --release-id` asks now).
        if args.percent is not None:
            ro = api.create_rollout(res["release_id"], args.cohort or "__default__", args.percent)
            lines.append("rollout %s  %s%%  cohort=%s"
                         % (ro["rollout_id"], ro["percent"], ro["cohort"]))
            # ONE object for one command: `publish --percent` is two API calls, and a caller
            # scripting it needs both ids. Nesting the rollout keeps the release fields where a
            # plain `publish` leaves them, so parsers do not need a special case.
            payload["rollout"] = ro
        return _emit(args, payload, *lines)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return 0


def _parse_stage(spec: str) -> dict:
    """One ``--stage PCT[:SOAK[:ATTEMPTED[:MAXFAIL]]]`` into a stage dict. The server validates the
    ramp as a whole (monotonic percents, bounds); this only splits the colon fields."""
    parts = spec.split(":")
    try:
        stage = {"percent": float(parts[0])}
        if len(parts) > 1 and parts[1] != "":
            stage["min_soak"] = float(parts[1])
        if len(parts) > 2 and parts[2] != "":
            stage["min_attempted"] = int(parts[2])
        if len(parts) > 3 and parts[3] != "":
            stage["max_failure_rate"] = float(parts[3])
    except ValueError:
        raise ClientError("bad --stage %r: expected PCT[:SOAK[:ATTEMPTED[:MAXFAIL]]]"
                          % spec) from None
    return stage


def cmd_rollout(args: argparse.Namespace) -> int:
    try:
        api = _make_api(config.resolve(args.server, args.token))
        if args.action == "create":
            stages = [_parse_stage(s) for s in args.stage] if args.stage else None
            if args.ramp and stages is not None:
                raise ClientError("rollout create takes --ramp or --stage, not both")
            if stages is None and args.percent is None and not args.ramp:
                raise ClientError("rollout create needs --percent, --ramp, or one or more --stage")
            ro = api.create_rollout(args.release_id, args.cohort, args.percent,
                                    failure_threshold=args.failure_threshold,
                                    display_name=args.name, stages=stages, ramp=args.ramp)
            return _emit(args, ro, "rollout %s  %s%%  cohort=%s"
                         % (ro["rollout_id"], ro["percent"], ro["cohort"]))
        if args.action == "status":
            print(json.dumps(api.rollout_status(args.rollout_id), indent=2))
            return 0
        if args.action == "presets":
            print(json.dumps(api.ramp_presets(), indent=2))
            return 0
        if args.action == "devices":
            print(json.dumps(api.rollout_devices(args.rollout_id, state=args.state, q=args.q,
                                                 limit=args.limit, offset=args.offset,
                                                 sort=args.sort, direction=args.dir), indent=2))
            return 0
        if args.action == "raise":
            ro = api.patch_rollout(args.rollout_id, percent=args.percent)
        elif args.action == "limit":
            ro = api.patch_rollout(args.rollout_id, failure_threshold=args.percent / 100)
            return _emit(args, ro, "rollout %s limit -> %g%%"
                         % (args.rollout_id, ro["failure_threshold"] * 100))
        elif args.action == "pause":
            ro = api.patch_rollout(args.rollout_id, state="paused")
        elif args.action == "resume":
            ro = api.patch_rollout(args.rollout_id, state="active")
        else:
            ro = api.stop_rollout(args.rollout_id)
        return _emit(args, ro, "rollout %s -> %s" % (args.rollout_id, ro.get("state", "")))
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return 0


def cmd_cohort(args: argparse.Namespace) -> int:
    try:
        api = _make_api(config.resolve(args.server, args.token))
        if args.action == "list":
            print(json.dumps(api.list_cohorts(args.product_id, limit=args.limit,
                                              offset=args.offset, sort=args.sort,
                                              direction=args.dir), indent=2))
        elif args.action == "show":
            print(json.dumps(api.cohort(args.cohort), indent=2))
        elif args.action == "create":
            res = api.create_cohort(args.cohort)
            return _emit(args, res, "cohort %s created (no devices yet)" % res["cohort"])
        elif args.action == "rename":
            res = api.rename_cohort(args.cohort, args.name)
            return _emit(args, res, "cohort %s renamed to %s (%d device(s), %d rollout(s), "
                         "%d pin(s))" % (res["renamed_from"], res["cohort"], res["devices"],
                                         res["rollouts"], res["pins"]))
        elif args.action == "delete":
            res = api.delete_cohort(args.cohort)
            return _emit(args, res, "cohort %s deleted (%d device(s) back to __default__, "
                         "%d pin(s) dropped)" % (res["cohort"], res["devices"], res["pins"]))
        elif args.devices is not None:
            res = api.assign_cohort(args.cohort, device_ids=args.devices)
            return _emit(args, res, "assigned %d/%d device(s) to cohort %s"
                         % (res["assigned"], len(args.devices), res["cohort"]))
        else:
            res = api.assign_cohort(args.cohort, product_id=args.product_id)
            return _emit(args, res, "assigned %d device(s) (product %d) to cohort %s"
                         % (res["assigned"], args.product_id, res["cohort"]))
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return 0


def cmd_pin(args: argparse.Namespace) -> int:
    try:
        api = _make_api(config.resolve(args.server, args.token))
        release = None if args.clear else args.release_id
        if args.target == "device":
            res = api.pin_device(args.device_id, release)
            return _emit(args, res, "device %s pinned to %s"
                         % (args.device_id, res["pinned_release_id"] or "(unpinned)"))
        else:
            res = api.pin_cohort(args.product_id, args.cohort, release)
            return _emit(args, res, "cohort %s pinned to %s"
                         % (args.cohort, res["release_id"] or "(unpinned)"))
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return 0


def cmd_bind(args: argparse.Namespace) -> int:
    try:
        res = _make_api(config.resolve(args.server, args.token)).bind_device(args.device_id)
        return _emit(args, res,
                     "device %s bound to %s" % (args.device_id, _account_label(res["account_id"])))
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return 0


def cmd_device_forget(args: argparse.Namespace) -> int:
    """Remove a device from the fleet. The camera is gone; what it installed is history."""
    try:
        res = _make_api(config.resolve(args.server, args.token)).forget_device(
            args.device_id, keep_data=args.keep_data)
        if res.get("data_deleted") is None:
            tail = " (data kept)" if args.keep_data else ""
        else:
            tail = " and %d stored object(s), %d bytes, erased" % (res["data_deleted"], res["data_bytes"])
        return _emit(args, res, "device %s removed from the fleet%s" % (args.device_id, tail))
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code


def cmd_device_release(args: argparse.Namespace) -> int:
    """Release a camera: another account can then register (claim) it."""
    try:
        res = _make_api(config.resolve(args.server, args.token)).release_device(args.device_id)
        return _emit(args, res, "device %s released" % args.device_id)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code


def cmd_device_unclaimed(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.unclaimed(limit=args.limit, offset=args.offset))


def cmd_product_create(args: argparse.Namespace) -> int:
    """Declare a product before anything is published to it."""
    try:
        res = _make_api(config.resolve(args.server, args.token)).declare_product(
            args.product_id, "" if args.name is None else args.name)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if not res.get("created", True):
        return _emit(args, res, "product %s already known" % args.product_id)
    return _emit(args, res, "product %s created" % args.product_id)


def cmd_webhook(args: argparse.Namespace) -> int:
    try:
        api = _make_api(config.resolve(args.server, args.token))
        if args.action == "list":
            print(json.dumps(api.list_webhooks(), indent=2))
        elif args.action == "create":
            events = [e.strip() for e in args.events.split(",") if e.strip()]
            res = api.create_webhook(args.url, events, args.description)
            return _emit(args, res, "webhook %s created for %s" % (res["webhook_id"], res["url"]),
                         "signing secret (store it now -- not recoverable): %s" % res["secret"])
        elif args.action == "show":
            print(json.dumps(api.webhook(args.webhook_id), indent=2))
        elif args.action == "update":
            fields = {"url": args.url, "description": args.description,
                      "events": ([e.strip() for e in args.events.split(",") if e.strip()]
                                 if args.events is not None else None),
                      "active": True if args.enable else (False if args.disable else None)}
            res = api.update_webhook(args.webhook_id, **fields)
            return _emit(args, res, "webhook %s updated" % args.webhook_id)
        elif args.action == "delete":
            res = api.delete_webhook(args.webhook_id)
            return _emit(args, res, "webhook %s deleted" % args.webhook_id)
        elif args.action == "rotate":
            res = api.rotate_webhook(args.webhook_id)
            return _emit(args, res, "webhook %s secret rotated" % args.webhook_id,
                         "signing secret (store it now -- not recoverable): %s" % res["secret"])
        elif args.action == "test":
            res = api.ping_webhook(args.webhook_id)
            return _emit(args, res, "webhook.ping queued as %s" % res["delivery_id"])
        elif args.action == "deliveries":
            print(json.dumps(api.webhook_deliveries(args.webhook_id, status=args.status,
                                                    limit=args.limit, offset=args.offset or None),
                             indent=2))
        else:
            res = api.retry_delivery(args.webhook_id, args.delivery_id)
            return _emit(args, res, "delivery %s queued again" % args.delivery_id)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return 0


def cmd_account(args: argparse.Namespace) -> int:
    try:
        api = _make_api(config.resolve(args.server, args.token))
        if args.action == "create":
            res = api.create_account(args.name, client_ref=args.client_ref)
            if not res.get("created", True):
                # A repeat of a call that already succeeded. No token: it was handed over
                # once, and minting a second here would leave a live credential nobody
                # asked for. Rotate if it was lost.
                return _emit(args, res, "account %s already exists for that --client-ref"
                             % res["account_id"])
            # The secret is IN the JSON under --json, which is the point: this is the one moment
            # it exists, and a script that cannot capture it has to mint another account.
            return _emit(args, res, "account %s created" % res["account_id"],
                         "working token (store it now -- not recoverable): %s" % res["token"])
        elif args.action == "limit":
            res = api.set_account_limit(args.account_id, None if args.unlimited else args.devices)
            lim = "unlimited" if res["device_limit"] is None else str(res["device_limit"])
            return _emit(args, res, f"account {res['account_id']} device limit: {lim} "
                                    f"({res['devices']} registered)")
        elif args.action == "storage-limit":
            res = api.set_account_storage_limit(
                args.account_id, None if args.unlimited else args.mib << 20)
            lim = ("no limit" if res["storage_limit"] is None
                   else "%s" % _mib(res["storage_limit"]))
            return _emit(args, res, "account %s storage limit: %s (%s kept)"
                         % (res["account_id"], lim, _mib(res["storage_used"])))
        elif args.action == "rename":
            res = api.rename_account(args.account_id, args.name)
            return _emit(args, res, "account %s renamed to %s" % (args.account_id, args.name))
        elif args.action == "deactivate":
            res = api.deactivate_account(args.account_id)
            return _emit(args, res, "account %s deactivated (%d token(s) revoked)"
                         % (args.account_id, res["tokens_revoked"]))
        elif args.action == "delete":
            res = api.delete_account(args.account_id)
            return _emit(args, res, "account %s deleted (%d row(s), %d/%d artifact(s) removed)"
                         % (args.account_id, sum(res["rows"].values()),
                            res["artifacts_removed"], res["artifacts"]))
        elif args.action == "activate":
            res = api.activate_account(args.account_id)
            return _emit(args, res, "account %s activated" % args.account_id)
        elif args.action == "show":
            print(json.dumps(api.account(args.account_id), indent=2))
        else:
            active = True if args.active else (False if args.inactive else None)
            print(json.dumps(api.list_accounts(q=args.q, limit=args.limit,
                                               offset=args.offset or None, active=active),
                             indent=2))
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return 0


def cmd_token(args: argparse.Namespace) -> int:
    try:
        api = _make_api(config.resolve(args.server, args.token))
        if args.action == "issue":
            res = api.issue_token(args.account_id, args.name, args.scope or None,
                                  products=args.product_id or None)
            return _emit(args, res,
                         "token %s issued for %s" % (res["token_hash"][:16], res["account_id"]),
                         "token (store it now -- not recoverable): %s" % res["token"])
        elif args.action == "rotate":
            res = api.rotate_token(args.token_hash)
            return _emit(args, res, "rotated -> %s (old revoked)" % res["token_hash"][:16],
                         "token (store it now -- not recoverable): %s" % res["token"])
        elif args.action == "revoke":
            res = api.revoke_token(args.token_hash)
            return _emit(args, res, "revoked %s" % args.token_hash[:16])
        else:
            print(json.dumps(api.list_account_tokens(args.account_id), indent=2))
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return 0


def _read(args, call) -> int:
    try:
        print(json.dumps(call(_make_api(config.resolve(args.server, args.token))), indent=2))
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return 0


def cmd_release_show(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.release(args.release_id))


def cmd_release_coverage(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.release_coverage(args.release_id))


def cmd_device_show(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.device(args.device_id))


def cmd_device_lookup(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.lookup_devices(args.q, limit=args.limit,
                                                      offset=args.offset or None))


def cmd_device_grant(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.viewer_grant(args.device_id))


def cmd_device_registration(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.device_registration(args.device_id))


def cmd_device_neighbors(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.device_neighbors(args.device_id))


def cmd_dashboard(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.dashboard(args.quiet_hours))


def cmd_device_watch(args: argparse.Namespace) -> int:
    """Watch one stream (see client/watch.py). Video frames go to --out/--latest, a line each
    on stdout; the console's text goes to stdout as-is, so it pipes like a log. The relay's
    state (online, offline, reconnecting) and the closing summary go to stderr. --json makes
    stdout one JSON object per event instead (frame data is never printed)."""
    from openmv_ota import __version__

    from . import watch

    if args.console and (args.out or args.latest or args.frames is not None):
        print("error: --out, --latest and --frames are for video, not --console", file=sys.stderr)
        return 2
    frames = args.frames if args.frames is not None else (0 if args.seconds else 1)
    idle = args.idle if args.idle is not None else (0 if args.console else 60)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
    counts = {"frames": 0, "batches": 0}

    def say(line):
        print(line, file=sys.stderr, flush=True)

    def event(kind, info):
        saved = []
        if kind == "frame":
            counts["frames"] = info["n"]
            if args.out:
                path = args.out / ("%s-%06d.jpg" % (info["stream"], info["n"]))
                config.write_private(path, info["data"])
                saved.append(str(path))
            if args.latest:
                config.write_private(args.latest, info["data"])  # no reader sees half a frame
                saved.append(str(args.latest))
        elif kind == "console":
            counts["batches"] += 1
        if args.json:
            out = {k: v for k, v in info.items() if k != "data"}
            if kind == "frame":
                out.update(bytes=len(info["data"]), saved=saved)
            print(json.dumps(dict(out, event=kind)), flush=True)
        elif kind == "frame":
            print("frame %d  %.1f KiB%s" % (info["n"], len(info["data"]) / 1024,
                                            ("  -> " + ", ".join(saved)) if saved else ""),
                  flush=True)
        elif kind == "console":
            # the camera's text, on the operator's terminal: its escape sequences are not
            sys.stdout.write(_CONTROL.sub("?", info["text"]))
            sys.stdout.flush()
        elif kind == "hello":
            say("camera %s (%s viewer%s)%s" % (
                "online" if info["online"] else "offline", info["viewers"],
                "" if info["viewers"] == 1 else "s", "" if info["online"] else "; waiting for it"))
        elif kind == "offline":
            say("camera went offline; waiting")
        else:
            say("relay connection lost; reconnecting in %g s" % info["after_s"])

    try:
        api = _make_api(config.resolve(args.server, args.token))
        agent = "openmv-ota/%s" % __version__
        done = watch.watch(lambda: api.viewer_grant(args.device_id),
                           lambda url, token: watch.connect(url, token, agent), event,
                           stream=args.stream, console=args.console, frames=frames,
                           seconds=args.seconds, idle=idle)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    except KeyboardInterrupt:
        done = dict(counts, seconds=None)
    if args.json:
        print(json.dumps(dict(done, event="done")), flush=True)
    elif args.console:
        say("%d console batch(es)" % done["batches"])
    else:
        say("%d frame(s)%s" % (done["frames"], "" if done["seconds"] is None
                                else " in %.1f s" % done["seconds"]))
    return 0


def cmd_data_usage(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.data_usage())


def cmd_data_topics(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.data_topics(args.device_id, product_id=args.product_id))


def cmd_data_logs(args: argparse.Namespace) -> int:
    if args.until is not None and args.sid:
        print("error: --until picks its own session; page on from it with --sid/--before-seq",
              file=sys.stderr)
        return 2
    return _read(args, lambda api: api.data_logs(args.device_id, args.topic, sid=args.sid,
                                                 before_seq=args.before_seq, limit=args.limit,
                                                 until=args.until))


# A cell opening like one of these is a formula to a spreadsheet: "=HYPERLINK(...)" in a camera's
# console line would run in whoever opens the export. Such a cell gets a leading apostrophe,
# which the spreadsheet shows as text (OWASP's CSV-injection advice); numbers pass untouched.
_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r")


def _cells(row: list) -> list:
    return ["'" + c if isinstance(c, str) and c.startswith(_FORMULA_LEAD) else c for c in row]


def _utc(ts) -> str:
    """A CSV's time column: UTC, to the second."""
    import datetime as dt
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def cmd_data_series(args: argparse.Namespace) -> int:
    fields = [f for f in args.field.split(",") if f]
    if args.format == "json":
        if len(fields) != 1:
            print("error: several fields need --format csv", file=sys.stderr)
            return 2
        return _read(args, lambda api: api.data_series(args.device_id, args.topic, fields[0],
                                                       since=args.since, until=args.until,
                                                       buckets=args.buckets,
                                                       product_id=args.product_id))
    import csv
    try:
        api = _make_api(config.resolve(args.server, args.token))
        rows: dict = {}
        for name in fields:
            got = api.data_series(args.device_id, args.topic, name, since=args.since,
                                  until=args.until, buckets=args.buckets, product_id=args.product_id)
            for b in got["buckets"]:
                rows.setdefault(b["t"], {})[name] = b
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    w = csv.writer(sys.stdout)
    w.writerow(_cells(["time_utc"] + ["%s_%s" % (f, k) for f in fields for k in ("avg", "min", "max", "n")]))
    for t in sorted(rows):
        line = [_utc(t)]
        for f in fields:
            b = rows[t].get(f)
            line += [b["avg"], b["min"], b["max"], b["n"]] if b else ["", "", "", ""]
        w.writerow(line)
    return 0


_STAMP = re.compile(r"^\[[^\]]*\]\s*")   # a console line's own leading [time]


def cmd_data_export(args: argparse.Namespace) -> int:
    """A text topic over a time window, oldest first across reboots: CSV as the device page's
    download writes it (the line without its own leading [time] stamp, which time_utc carries),
    or the records as JSON lines. A window that held more than --limit says so on stderr."""
    import csv
    try:
        win = _make_api(config.resolve(args.server, args.token)).data_window(
            args.device_id, args.topic, since=args.since, until=args.until, limit=args.limit)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if args.json:
        print(json.dumps(win, indent=2))
        return 0
    import io
    # The window is in memory already (--limit bounds it), so a file is written as every
    # download is: opened in place it followed a link at the name and was made under the umask.
    out = io.StringIO() if args.out else sys.stdout
    if args.format == "ndjson":
        for r in win["records"]:
            out.write(json.dumps(r) + "\n")
    else:
        w = csv.writer(out)
        w.writerow(["time_utc", "session", "seq", "line"])
        for r in win["records"]:
            ts = r.get("ts")
            w.writerow(_cells([_utc(ts) if isinstance(ts, (int, float)) else "",
                               r.get("sid") or "", r.get("seq"),
                               _STAMP.sub("", str(r.get("text") or "").rstrip("\n"), count=1)]))
    if args.out:
        config.write_private(args.out, out.getvalue().encode("utf-8"))
        print("%d record(s) -> %s" % (len(win["records"]), args.out), file=sys.stderr)
    if win.get("truncated"):
        print("note: the window held more than %d records; these are its newest (narrow "
              "--since/--until, or raise --limit)" % args.limit, file=sys.stderr)
    return 0


def cmd_device_rename(args: argparse.Namespace) -> int:
    """Set (or --clear) the device's operator-facing display name -- a label
    for dashboards and lists; the device_id stays the identity everywhere."""
    name = "" if args.clear else args.name
    try:
        out = _make_api(config.resolve(args.server, args.token)).rename_device(
            args.device_id, name)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if name:
        return _emit(args, out, "device %s named %r" % (args.device_id, name))
    return _emit(args, out, "device %s name cleared" % args.device_id)


def _mib(n) -> str:
    return "%.1f MiB" % (n / (1 << 20))


def cmd_release_delete(args: argparse.Namespace) -> int:
    try:
        out = _make_api(config.resolve(args.server, args.token)).delete_release(args.release_id)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return _emit(args, out, "release %s deleted: %s freed" % (args.release_id,
                                                              _mib(out.get("freed_bytes", 0))))


def cmd_storage(args: argparse.Namespace) -> int:
    try:
        out = _make_api(config.resolve(args.server, args.token)).storage()
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    limit = out.get("limit_bytes")
    return _emit(args, out, "releases keep %s%s" % (
        _mib(out.get("used_bytes", 0)), " of %s" % _mib(limit) if limit is not None else
        " (no limit)"))


def cmd_release_rename(args: argparse.Namespace) -> int:
    """Set (or --clear) a release's display name -- a label for dashboards and
    lists; the release_id stays the identity everywhere."""
    name = "" if args.clear else args.name
    try:
        out = _make_api(config.resolve(args.server, args.token)).rename_release(
            args.release_id, name)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if name:
        return _emit(args, out, "release %s named %r" % (args.release_id, name))
    return _emit(args, out, "release %s name cleared" % args.release_id)


def cmd_product_grant(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.product_grant(args.product_id))


def cmd_product_rename(args: argparse.Namespace) -> int:
    """Set (or --clear) a product's display name -- a label; the id stays the identity."""
    name = "" if args.clear else args.name
    try:
        out = _make_api(config.resolve(args.server, args.token)).rename_product(
            args.product_id, name)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if name:
        return _emit(args, out, "product %s named %r" % (args.product_id, name))
    return _emit(args, out, "product %s name cleared" % args.product_id)


def cmd_rollout_rename(args: argparse.Namespace) -> int:
    """Set (or --clear) a rollout's display name -- same label rules as releases."""
    name = "" if args.clear else args.name
    try:
        out = _make_api(config.resolve(args.server, args.token)).rename_rollout(
            args.rollout_id, name)
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if name:
        return _emit(args, out, "rollout %s named %r" % (args.rollout_id, name))
    return _emit(args, out, "rollout %s name cleared" % args.rollout_id)


def cmd_advisories(args: argparse.Namespace) -> int:
    """Read or trigger CVE scans of the SBOMs the fleet still runs."""
    try:
        api = _make_api(config.resolve(args.server, args.token))
        if args.action == "scan":
            out = api.scan_advisories(args.release_id)
            lines = ["scanned %d release(s): %d finding(s), %d new"
                     % (out["releases_scanned"], out["findings"], len(out["new"]))]
            for f in out["new"]:
                lines.append("  NEW %s  %s  %s %s" % (f["vuln_id"], f.get("severity", "?"),
                                                      f["component"], f.get("version", "")))
            return _emit(args, out, *lines)
        print(json.dumps(api.advisories(args.release_id, active_only=not args.all,
                                        limit=args.limit, offset=args.offset,
                                        sort=args.sort, direction=args.dir), indent=2))
        return 0
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code


def cmd_release_manifest(args: argparse.Namespace) -> int:
    """The signed manifest as published -- what a device actually verifies."""
    try:
        data = _make_api(config.resolve(args.server, args.token)).release_manifest(
            args.release_id)
        out = Path(args.output or "manifest.bin")
        config.write_private(out, data)
        return _emit(args, {"saved": str(out), "bytes": len(data)},
                     "saved %s (%d bytes)" % (out, len(data)))
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code


def cmd_release_artifact(args: argparse.Namespace) -> int:
    """Download one artifact by the filename the manifest declares."""
    try:
        data = _make_api(config.resolve(args.server, args.token)).release_artifact(
            args.release_id, args.filename)
        out = Path(args.output or args.filename)
        config.write_private(out, data)
        return _emit(args, {"saved": str(out), "bytes": len(data)},
                     "saved %s (%d bytes)" % (out, len(data)))
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code


def cmd_release_sbom(args: argparse.Namespace) -> int:
    """The release's SBOM, to stdout (pipeable into a scanner) or -o FILE."""
    try:
        data = _make_api(config.resolve(args.server, args.token)).release_sbom(args.release_id)
        if args.output:
            config.write_private(Path(args.output), data)
            return _emit(args, {"saved": args.output, "bytes": len(data)},
                         "saved %s (%d bytes)" % (args.output, len(data)))
        sys.stdout.write(data.decode("utf-8"))
        return 0
    except ClientError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code


def cmd_activity(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.activity(limit=args.limit, action_not=args.action_not))


def cmd_installs(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.installs(days=args.days, product_id=args.product_id))


def cmd_fleet(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.fleet(args.product_id, cohort=args.cohort,
                                            totals=args.totals))


def cmd_product_show(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.product(args.product_id))


def cmd_products(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.products(limit=args.limit, offset=args.offset,
                                                sort=args.sort, direction=args.dir))


def cmd_devices(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.devices(args.product_id, cohort=args.cohort,
                                               limit=args.limit, offset=args.offset,
                                               sort=args.sort, direction=args.dir,
                                               q=args.q, cohort_not=args.cohort_not,
                                               version=args.running_version,
                                               older_than_release=args.older_than_release,
                                               fell_back=args.fell_back, unconfirmed=args.unconfirmed,
                                               not_seen_since=args.not_seen_since,
                                               seen_since=args.seen_since,
                                               behind=args.behind,
                                               up_to_date=args.up_to_date,
                                               installed_on=args.installed_on,
                                               failed_on=args.failed_on))


def cmd_releases(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.releases(args.product_id, limit=args.limit,
                                                offset=args.offset, sort=args.sort,
                                                direction=args.dir))


def cmd_rollouts(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.list_rollouts(args.product_id, limit=args.limit,
                                                     offset=args.offset, state=args.state,
                                                     cohort=args.cohort, sort=args.sort,
                                                     direction=args.dir,
                                                     release_id=args.release_id,
                                                     pause_reason=args.pause_reason))


def cmd_audit(args: argparse.Namespace) -> int:
    return _read(args, lambda api: api.audit(args.since, entity_id=args.entity_id,
                                             limit=args.limit, offset=args.offset,
                                             sort=args.sort, direction=args.dir,
                                             action_not=args.action_not, action=args.action,
                                             account_id=args.account_id,
                                             all_accounts=args.all))
