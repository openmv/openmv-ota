"""CLI handlers for the ``openmv-ota project`` command group.

    new      peg a project to a local firmware checkout
    setup    reconstruct the pinned checkout + SDK from the committed lock
    show     print the resolved snapshot
    status   check the lock against the current checkout (drift)
    sync     re-resolve and rewrite the lock
    lib      the camera libraries the project was made with, against this version's
    keys     OTA signing-key status / rotation / revocation
    history  the project's append-only operations history
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import history
from . import lock as lock_mod
from . import project as proj
from .errors import ProjectError


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _path(value: str | None) -> Path | None:
    return Path(value) if value else None


def register(project_parser: argparse.ArgumentParser):
    sub = project_parser.add_subparsers(dest="_subcommand")

    p_new = sub.add_parser("new", help="peg a project to a local firmware checkout")
    p_new.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_new.add_argument("-f", "--firmware", required=True, help="local OpenMV checkout path")
    p_new.add_argument("-b", "--board", action="append", required=True, metavar="NAME",
                       help="target board (repeatable)")
    p_new.add_argument("--product", help="product name (defaults to the directory name)")
    p_new.add_argument("--vendor", help="vendor name")
    p_new.add_argument("--sdk-home", help="SDK install dir (default ~/openmv-sdk-<SDK_VERSION>)")
    p_new.add_argument("--install-sdk", action="store_true", help="download + install the SDK if missing")
    p_new.add_argument("--allow-dirty", action="store_true", help="don't warn on a dirty checkout")
    p_new.add_argument("--ota", action="store_true",
                       help="over-the-air project: two A/B slots per partition (one slot, "
                            "single-image, where a partition cannot hold two)")
    p_new.add_argument("--watchdog", action="store_true",
                       help="with --ota: arm the camera's watchdog (device/openmv_wdt.py's "
                            "ENABLED on, and an app/main.py that feeds it), so a camera that "
                            "stalls resets instead of hanging until someone power-cycles it")
    p_new.add_argument("--ca", metavar="PEM",
                       help="TLS roots the device trusts for OTA downloads (a PEM file, copied "
                            "into the project as certs/ and frozen into the firmware). Unset: "
                            "the public bundle where every board's firmware fits it (~186 KB; "
                            "N6, AE3, RT1060), else the hosted OpenMV Cloud's roots (a few KB) "
                            "as certs/root.pem -- self-hosting, pass your server's root here")
    p_new.add_argument("--sig-alg", choices=("ES256", "ES384", "ES512"), default="ES256",
                       help="OTA signature algorithm (default ES256 / P-256)")
    p_new.add_argument("--ota-keys", type=int, default=32, metavar="N",
                       help="OTA rotation-pool size to provision (default 32)")
    p_new.add_argument("--factory-keys", type=int, default=8, metavar="N",
                       help="factory-key reserve to provision, one per site (default 8)")
    p_new.add_argument("--force", action="store_true",
                       help="overwrite an existing project's files (its signing keys are kept)")
    p_new.add_argument("--new-keys", action="store_true",
                       help="with --force --ota: replace the project's roots and signing keys. "
                            "Cameras that trust the old ones can then no longer be updated")
    p_new.add_argument("--key-passphrase-file", metavar="FILE",
                       help="passphrase (from a file, else a confirmed prompt on a terminal) to "
                            "encrypt the signing keys at rest; keys "
                            "are never stored plaintext")
    p_new.add_argument("--dev", action="store_true",
                       help="throwaway dev keys: a random cached passphrase (keys/.dev-passphrase), "
                            "no passphrase to manage -- the production build rail refuses these")
    p_new.add_argument("--keys-from", metavar="PROJECT",
                       help="share another project's signing and payload keys instead of minting "
                            "a fresh set. Needed when cameras move between products (a fleet built "
                            "with product_id 0): a camera verifies against the keys in its "
                            "FIRMWARE, which is never replaced over the air, so every project it "
                            "can be moved between has to sign with the same ones")
    p_new.set_defaults(func=cmd_new, _command="project new")

    p_setup = sub.add_parser("setup", help="reconstruct the pinned checkout + SDK")
    p_setup.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_setup.add_argument("--cache", help="clone cache dir (default: $OPENMV_OTA_CACHE / platform)")
    p_setup.add_argument("--sdk-home", help="SDK install dir override")
    p_setup.add_argument("--no-install-sdk", dest="install_sdk", action="store_false",
                         default=True, help="don't download + install the SDK after cloning")
    p_setup.set_defaults(func=cmd_setup, _command="project setup")

    p_show = sub.add_parser("show", help="print the resolved snapshot")
    p_show.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_show.add_argument("--json", action="store_true", help="dump the raw lock JSON")
    p_show.set_defaults(func=cmd_show, _command="project show")

    p_status = sub.add_parser("status", help="check the lock against the current checkout")
    p_status.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_status.add_argument("-f", "--firmware", help="checkout path override")
    p_status.add_argument("-q", "--quiet", action="store_true", help="exit code only")
    p_status.set_defaults(func=cmd_status, _command="project status")

    p_verify = sub.add_parser("verify", help="fail if the firmware no longer matches the lock")
    p_verify.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_verify.add_argument("-f", "--firmware", help="checkout path override")
    p_verify.set_defaults(func=cmd_verify, _command="project verify")

    p_sync = sub.add_parser("sync", help="re-resolve and rewrite the lock")
    p_sync.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_sync.add_argument("-f", "--firmware", help="checkout path override")
    p_sync.add_argument("--sdk-home", help="SDK install dir override")
    p_sync.add_argument("--install-sdk", action="store_true", help="download + install the SDK if missing")
    p_sync.add_argument("--allow-dirty", action="store_true", help="don't warn on a dirty checkout")
    p_sync.set_defaults(func=cmd_sync, _command="project sync")

    p_lib = sub.add_parser("lib", help="the camera libraries the project was made with, "
                           "against this openmv-ota's: status / update")
    lib_sub = p_lib.add_subparsers(dest="_lib_subcommand")
    p_ls = lib_sub.add_parser("status", help="list the library files that differ from this "
                              "version's (exit 1 if any do)")
    p_ls.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_ls.add_argument("-q", "--quiet", action="store_true", help="exit code only")
    p_ls.set_defaults(func=cmd_lib_status, _command="project lib status")
    p_lu = lib_sub.add_parser("update", help="replace them with this version's, keeping your "
                              "device/ settings and a copy of each file replaced")
    p_lu.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_lu.set_defaults(func=cmd_lib_update, _command="project lib update")

    p_keys = sub.add_parser("keys", help="OTA signing-key status / rotation / revocation")
    keys_sub = p_keys.add_subparsers(dest="_keys_action", required=True)

    p_ks = keys_sub.add_parser("status", help="show the signing key + pool usage")
    p_ks.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_ks.set_defaults(func=cmd_keys_status, _command="project keys status")

    p_kr = keys_sub.add_parser("rotate", help="advance to the next OTA signing key")
    p_kr.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kr.set_defaults(func=cmd_keys_rotate, _command="project keys rotate")

    p_krev = keys_sub.add_parser("revoke", help="mark a compromised key revoked (reversible)")
    p_krev.add_argument("key_id", type=lambda s: int(s, 0), help="key id (e.g. 0x0100 or 256)")
    p_krev.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_krev.set_defaults(func=cmd_keys_revoke, _command="project keys revoke")

    p_kret = keys_sub.add_parser("retire", help="make cameras refuse the revoked keys: the "
                                                "next release moves them to a new epoch")
    p_kret.add_argument("--key-passphrase-file", help="file holding the project passphrase")
    p_kret.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kret.set_defaults(func=cmd_keys_retire, _command="project keys retire")

    p_kadd = keys_sub.add_parser("add", help="mint more signing keys, certified by root 0: "
                                             "cameras accept them as they are")
    p_kadd.add_argument("--ota-keys", type=int, default=0, metavar="N",
                        help="OTA keys to add (default: 0)")
    p_kadd.add_argument("--factory-keys", type=int, default=0, metavar="N",
                        help="factory keys to add (default: 0)")
    p_kadd.add_argument("--backend", choices=["pkcs11", "aws-kms", "gcp-kms", "azure-kms"],
                        help="make the keys inside this external backend (default: encrypted "
                             "PEMs in keys/private)")
    p_kadd.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", dest="settings",
                        help="a backend config field (repeatable); with --backend")
    p_kadd.add_argument("--key-passphrase-file", metavar="FILE",
                        help="file holding the project passphrase")
    p_kadd.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kadd.set_defaults(func=cmd_keys_add, _command="project keys add")

    p_kun = keys_sub.add_parser("unrevoke", help="clear a key's revoked flag")
    p_kun.add_argument("key_id", type=lambda s: int(s, 0), help="key id (e.g. 0x0100 or 256)")
    p_kun.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kun.set_defaults(func=cmd_keys_unrevoke, _command="project keys unrevoke")

    p_kd = keys_sub.add_parser("desk", help="desk keys: what registers cameras at a bench or "
                                            "factory station")
    kd_sub = p_kd.add_subparsers(dest="_desk_action", required=True)
    p_kdc = kd_sub.add_parser("create", help="make a key for a desk (expires in --days)")
    p_kdc.add_argument("label", help="which desk, e.g. bench-1 or factory-a")
    p_kdc.add_argument("--days", type=int, default=90, help="days until it expires (default 90)")
    p_kdc.add_argument("--key-passphrase-file", help="file holding the project passphrase")
    p_kdc.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kdc.set_defaults(func=cmd_desk_create, _command="project keys desk create")
    p_kdl = kd_sub.add_parser("list", help="list the desk keys")
    p_kdl.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kdl.set_defaults(func=cmd_desk_list, _command="project keys desk list")
    p_kdr = kd_sub.add_parser("renew", help="push a desk key's expiry out --days from now")
    p_kdr.add_argument("key_id", type=int, help="desk key id")
    p_kdr.add_argument("--days", type=int, default=90, help="days from now (default 90)")
    p_kdr.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kdr.set_defaults(func=cmd_desk_renew, _command="project keys desk renew")
    p_kdv = kd_sub.add_parser("revoke", help="stop trusting a desk key, at once and for good")
    p_kdv.add_argument("key_id", type=int, help="desk key id")
    p_kdv.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kdv.set_defaults(func=cmd_desk_revoke, _command="project keys desk revoke")
    p_kdp = kd_sub.add_parser("push", help="send the desk keys (public halves + certificates) "
                                           "to the server")
    p_kdp.add_argument("--server", help="server URL (default: client config)")
    p_kdp.add_argument("--token", help="a manage token (default: client config)")
    p_kdp.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kdp.set_defaults(func=cmd_desk_push, _command="project keys desk push")
    p_kdy = kd_sub.add_parser("certify", help="certify desk keys made before the project had "
                                              "an issuer")
    p_kdy.add_argument("--key-passphrase-file", help="file holding the project passphrase")
    p_kdy.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kdy.set_defaults(func=cmd_desk_certify, _command="project keys desk certify")

    p_ki = keys_sub.add_parser("issuer", help="the issuer key: certified once by root 0, it "
                                              "certifies every desk key")
    ki_sub = p_ki.add_subparsers(dest="_issuer_action", required=True)
    p_kic = ki_sub.add_parser("create", help="make the issuer (needs keys/private/root-0.pem)")
    p_kic.add_argument("--key-passphrase-file", help="file holding the project passphrase")
    p_kic.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kic.set_defaults(func=cmd_issuer_create, _command="project keys issuer create", replace=False)
    p_kir = ki_sub.add_parser("replace", help="a new issuer in place of the current one")
    p_kir.add_argument("--key-passphrase-file", help="file holding the project passphrase")
    p_kir.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kir.set_defaults(func=cmd_issuer_create, _command="project keys issuer replace", replace=True)
    p_kiv = ki_sub.add_parser("revoke", help="stop the server trusting an issuer this one "
                                             "replaced, and the desk keys it certified")
    p_kiv.add_argument("key_id", type=int, help="issuer key id (`issuer show` lists them)")
    p_kiv.add_argument("--server", help="server URL (default: client config)")
    p_kiv.add_argument("--token", help="a manage token (default: client config)")
    p_kiv.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kiv.set_defaults(func=cmd_issuer_revoke, _command="project keys issuer revoke")
    p_kis = ki_sub.add_parser("show", help="the issuer's id, key and certificate")
    p_kis.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kis.set_defaults(func=cmd_issuer_show, _command="project keys issuer show")

    p_krom = keys_sub.add_parser("rom", help="the boot ROM's keys: what a fused chip checks the "
                                             "bootloader against (OPENMV_N6: eight P-256 keys; "
                                             "OPENMV_RT1060: a HAB PKI of four SRKs; OPENMV_AE3: "
                                             "the Alif SE's RSA-3072 chain)")
    krom_sub = p_krom.add_subparsers(dest="_rom_action", required=True)
    p_kromc = krom_sub.add_parser("create", help="make the board's ROM keys -- once: a chip fused "
                                                 "with them trusts them for good")
    p_kromc.add_argument("-b", "--board", required=True, help="the board (OPENMV_N6, OPENMV_RT1060, OPENMV_AE3)")
    p_kromc.add_argument("--key-passphrase-file", help="file holding the project passphrase")
    p_kromc.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kromc.set_defaults(func=cmd_rom_create, _command="project keys rom create")
    p_kromi = krom_sub.add_parser("import", help="adopt keys made elsewhere: eight private keys as "
                                                 "ST's tools lay them out (privateKey00.pem..07), "
                                                 "nxpcrypto's HAB PKI tree (crts/, keys/), or "
                                                 "Alif's toolkit layout (utils/key/, cert/)")
    p_kromi.add_argument("-b", "--board", required=True, help="the board (OPENMV_N6, OPENMV_RT1060, OPENMV_AE3)")
    p_kromi.add_argument("--from", dest="source", required=True,
                         help="directory holding privateKey00.pem .. privateKey07.pem (N6), "
                              "the PKI tree (RT1060), or the Alif toolkit's keys (AE3)")
    p_kromi.add_argument("--password-file",
                         help="file holding the password those keys are encrypted under (the N6's "
                              "always are; an RT1060 tree's may not be; an AE3's default to the "
                              "toolkit's own utils/key/oem_keys_pass.pwd)")
    p_kromi.add_argument("--key-passphrase-file", help="file holding the project passphrase")
    p_kromi.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kromi.set_defaults(func=cmd_rom_import, _command="project keys rom import")
    p_kroms = krom_sub.add_parser("show", help="the keys' hashes, the hash the fuses hold, and the "
                                               "fuse words a lockdown burns")
    p_kroms.add_argument("-b", "--board", required=True, help="the board (OPENMV_N6, OPENMV_RT1060, OPENMV_AE3)")
    p_kroms.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kroms.set_defaults(func=cmd_rom_show, _command="project keys rom show")

    p_kro = keys_sub.add_parser("roots", help="the account's pinned roots on the server: what "
                                              "every desk key must chain to")
    kro_sub = p_kro.add_subparsers(dest="_roots_action", required=True)
    p_krp = kro_sub.add_parser("push", help="pin the account to this project's roots (set once)")
    p_krp.add_argument("--server", help="server URL (default: client config)")
    p_krp.add_argument("--token", help="a manage token (default: client config)")
    p_krp.add_argument("--rotation-key", metavar="PEM",
                       help="replace roots the account already has: a PEM of one of its CURRENT "
                            "roots, which signs the statement (its id comes from the file name, "
                            "root-<id>.pem)")
    p_krp.add_argument("--key-passphrase-file", help="file holding the passphrase of --rotation-key")
    p_krp.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_krp.set_defaults(func=cmd_roots_push, _command="project keys roots push")
    p_krs = kro_sub.add_parser("show", help="the account's pinned roots, against this project's")
    p_krs.add_argument("--server", help="server URL (default: client config)")
    p_krs.add_argument("--token", help="an observe token (default: client config)")
    p_krs.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_krs.set_defaults(func=cmd_roots_show, _command="project keys roots show")

    p_kk = keys_sub.add_parser("keykeeper", help="keykeeper's keys: what releases encrypted "
                                                 "for each camera are sealed to")
    kk_sub = p_kk.add_subparsers(dest="_keykeeper_action", required=True)
    p_kks = kk_sub.add_parser("sync", help="fetch keykeeper's chain from the server and verify "
                                           "it from this project's pin")
    p_kks.add_argument("--server", help="server URL (default: client config)")
    p_kks.add_argument("--token", help="an API token (default: client config)")
    p_kks.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kks.set_defaults(func=cmd_keykeeper_sync, _command="project keys keykeeper sync")

    p_kb = keys_sub.add_parser("backup",
                               help="archive the private keys (already encrypted at rest) to one file")
    p_kb.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kb.set_defaults(func=cmd_keys_backup, _command="project keys backup")

    p_krs = keys_sub.add_parser("restore", help="restore private keys from a backup archive")
    p_krs.add_argument("backup", help="the keys-backup.bin file")
    p_krs.add_argument("--key-passphrase-file", metavar="FILE",
                       help="file holding the project passphrase (every key is opened with it "
                            "before any is written)")
    p_krs.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_krs.set_defaults(func=cmd_keys_restore, _command="project keys restore")

    p_krw = keys_sub.add_parser("rewrap", help="re-encrypt private keys written at fewer KDF "
                                               "rounds than the tool writes now (pre-2026-11)")
    p_krw.add_argument("--key-passphrase-file", metavar="FILE",
                       help="file holding the project passphrase (the keys stay under it)")
    p_krw.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_krw.set_defaults(func=cmd_keys_rewrap, _command="project keys rewrap")

    p_kbk = keys_sub.add_parser("backend",
                                help="inspect / configure external signing backends (HSM, KMS)")
    kbk_sub = p_kbk.add_subparsers(dest="_backend_action", required=True)

    p_kbs = kbk_sub.add_parser("show", help="list each key's signing backend")
    p_kbs.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kbs.set_defaults(func=cmd_keys_backend_show, _command="project keys backend show")

    p_kbc = kbk_sub.add_parser("configure",
                               help="point a trusted key at an external backend (bring your own key)")
    p_kbc.add_argument("key_id", type=lambda s: int(s, 0), help="key id (e.g. 0x0100 or 256)")
    p_kbc.add_argument("--backend", required=True,
                       choices=["encrypted-pem", "pkcs11", "aws-kms", "gcp-kms", "azure-kms",
                                "custom"],
                       help="backend tag")
    p_kbc.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", dest="settings",
                       help="a backend record field (repeatable), e.g. --set uri=arn:aws:...")
    p_kbc.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kbc.set_defaults(func=cmd_keys_backend_configure, _command="project keys backend configure")

    p_kbp = kbk_sub.add_parser("provision",
                               help="generate a fresh key set inside an external backend (re-keys)")
    p_kbp.add_argument("--backend", required=True,
                       choices=["pkcs11", "aws-kms", "gcp-kms", "azure-kms"], help="backend tag")
    p_kbp.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", dest="settings",
                       help="a backend config field (repeatable), e.g. --set token_label=openmv")
    p_kbp.add_argument("--ota-keys", type=int, default=4, metavar="N",
                       help="OTA keys to mint (default: 4 — external keys are often billable)")
    p_kbp.add_argument("--factory-keys", type=int, default=1, metavar="N",
                       help="factory keys to mint (default: 1)")
    p_kbp.add_argument("--key-passphrase-file", metavar="FILE",
                       help="file holding the project passphrase (unlocks the root key that "
                            "certifies the new keys)")
    p_kbp.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_kbp.set_defaults(func=cmd_keys_backend_provision, _command="project keys backend provision")

    p_hist = sub.add_parser("history", help="print the project's operations history")
    p_hist.add_argument("dir", nargs="?", default=".", help="project directory (default: .)")
    p_hist.add_argument("-n", "--limit", type=int, default=0,
                        help="show only the most recent N events (default: all)")
    p_hist.set_defaults(func=cmd_history, _command="project history")

    return sub


def _warn(warnings: list[str]) -> None:
    for w in warnings:
        print("warning: %s" % w, file=sys.stderr)


def _read_passphrase(path: str) -> str:
    try:
        pw = Path(path).read_text(encoding="utf-8").strip()
    except OSError as e:
        raise ProjectError("can't read passphrase file %s: %s" % (path, e)) from None
    if not pw:
        raise ProjectError("passphrase file %s is empty" % path)
    return pw


def cmd_keys_backup(args: argparse.Namespace) -> int:
    try:
        out = proj.backup_private_keys(args.dir, on_kept=lambda kept: print(
            "The backup it replaces holds other keys: kept as %s" % kept))
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    history.record(args.dir, "keys-backup", file=out.name)
    print("Wrote key backup: %s (the PEMs inside stay encrypted at rest)" % out)
    print("  MOVE IT OFF THIS MACHINE (a vault / offline drive) — a backup sitting next to "
          "the keys doesn't survive a lost laptop.")
    return 0


def cmd_keys_restore(args: argparse.Namespace) -> int:
    try:
        try:
            blob = Path(args.backup).read_bytes()
        except OSError as e:
            raise ProjectError("can't read backup %s: %s" % (args.backup, e)) from None
        from .passphrase import resolve_passphrase
        names, skipped = proj.restore_private_keys(
            args.dir, blob, lambda: resolve_passphrase(
                args.dir, passphrase_file=args.key_passphrase_file)[0])
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    history.record(args.dir, "keys-restore", count=len(names))
    print("Restored %d private key(s), each opened and checked against this project's public "
          "keys: %s" % (len(names), ", ".join(names)))
    if skipped:
        print("Not restored (this project records no such key): %s" % ", ".join(skipped))
    return 0


def cmd_keys_rewrap(args: argparse.Namespace) -> int:
    from openmv_ota.ota.keys import KDF_ROUNDS

    from . import keys as keys_mod
    from . import passphrase as passphrase_mod
    from .outdir import check_project
    kept = []
    try:
        check_project(args.dir)
        if not keys_mod.weak_key_files(Path(args.dir)):
            print("Every private key in keys/private is already at %d PBKDF2 rounds." % KDF_ROUNDS)
            return 0
        phrase, _ = passphrase_mod.resolve_passphrase(
            args.dir, passphrase_file=args.key_passphrase_file)
        names = keys_mod.rewrap_keys(Path(args.dir), phrase)
        backup = None
        if not passphrase_mod.dev_passphrase_path(args.dir).exists():
            backup = proj.backup_private_keys(args.dir, on_kept=kept.append, passphrase=phrase)
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    history.record(args.dir, "keys-rewrap", count=len(names))
    print("Re-encrypted %d private key(s) at %d PBKDF2 rounds, under the same passphrase: %s"
          % (len(names), KDF_ROUNDS, ", ".join(names)))
    if backup is not None:
        print("Rewrote %s with them. Replace every copy of the old backup you moved off this "
              "machine: it holds these keys at the old rounds." % backup)
    for k in kept:
        print("The backup it replaces holds other keys: kept as %s" % k)
    return 0


def _parse_settings(pairs: list[str]) -> dict:
    record: dict = {}
    for pair in pairs:
        if "=" not in pair:
            raise ProjectError("--set expects KEY=VALUE, got %r" % pair)
        key, _, value = pair.partition("=")
        record[key.strip()] = value
    return record


def cmd_keys_backend_show(args: argparse.Namespace) -> int:
    from . import keys as keys_mod
    try:
        rows = keys_mod.backend_summary(Path(args.dir))
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    print("%-8s  %-8s  %s" % ("key_id", "role", "backend"))
    for key_id, role, backend in rows:
        print("0x%04x    %-8s  %s" % (key_id, role, backend))
    return 0


def cmd_keys_backend_configure(args: argparse.Namespace) -> int:
    from . import keys as keys_mod
    try:
        record = {"backend": args.backend, **_parse_settings(args.settings)}
        keys_mod.set_backend(Path(args.dir), args.key_id, record)
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    history.record(args.dir, "keys-backend-configure", key_id=args.key_id, backend=args.backend)
    print("Key 0x%04x now signs via the %s backend (keys/backends.json). The build verifies its "
          "public key matches keys/trusted_keys.json." % (args.key_id, args.backend))
    return 0


def cmd_keys_backend_provision(args: argparse.Namespace) -> int:
    from openmv_ota.ota import signer
    from openmv_ota.ota.errors import OtaError

    from . import keys as keys_mod
    try:
        record = {"backend": args.backend, **_parse_settings(args.settings)}
        provisioner = signer.build_provisioner(record)
        signing = keys_mod.provision_backend(
            Path(args.dir), provisioner, n_factory=args.factory_keys, n_ota=args.ota_keys,
            key_passphrase_file=args.key_passphrase_file)
    except (ProjectError, OtaError) as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    history.record(args.dir, "keys-backend-provision", backend=args.backend,
                   factory=args.factory_keys, ota=args.ota_keys)
    print("Provisioned %d factory + %d ota keys in the %s backend -> keys/trusted_keys.json + "
          "keys/backends.json (no private key on disk). Now signing with 0x%04x."
          % (args.factory_keys, args.ota_keys, args.backend, signing))
    print("The new keys are certified by the project's root, one epoch above the keys they "
          "replace: cameras accept them as they are, and refuse every earlier key and image "
          "once they confirm a release signed by one. Commit both files.")
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    events = history.read(args.dir)
    if args.limit > 0:
        events = events[-args.limit:]
    if not events:
        print("no recorded operations (nothing built/signed yet, or no project here)")
        return 0
    for e in events:
        detail = "  ".join("%s=%s" % (k, e[k]) for k in sorted(e)
                           if k not in ("ts", "action"))
        print("%s  %-18s %s" % (e.get("ts", "?"), e.get("action", "?"), detail))
    return 0


def _new_key_passphrase(args: argparse.Namespace) -> str | None:
    """The passphrase `new --ota` encrypts the fresh key set under: the file when given,
    else a double-checked interactive prompt on a terminal. Never the environment -- an
    invisible source has no place at the moment the future key supply is sealed. Returns
    None when there is nothing to resolve (non-OTA, --dev, or no TTY -- the API then
    raises its explicit file-or-dev error)."""
    if args.key_passphrase_file:
        return _read_passphrase(args.key_passphrase_file)
    if args.ota and not args.dev and sys.stdin.isatty():  # pragma: no cover  (TTY-gated; the prompt itself is unit-tested)
        from .passphrase import prompt_new_passphrase  # pragma: no cover
        return prompt_new_passphrase()  # pragma: no cover
    return None


def cmd_new(args: argparse.Namespace) -> int:
    from openmv_ota.ota.algorithms import ES256, ES384, ES512

    sig_alg = {"ES256": ES256, "ES384": ES384, "ES512": ES512}[args.sig_alg]
    kept_keys = not args.new_keys and not args.keys_from and \
        (Path(args.dir) / "keys" / "trusted_keys.json").exists()
    try:
        lock, warnings = proj.create_project(
            Path(args.dir),
            firmware=Path(args.firmware),
            boards=args.board,
            product=args.product,
            vendor=args.vendor,
            sdk_home_override=_path(args.sdk_home),
            install_sdk=args.install_sdk,
            allow_dirty=args.allow_dirty,
            force=args.force,
            new_keys=args.new_keys,
            ota=args.ota,
            sig_alg=sig_alg,
            ca=args.ca,
            ota_keys=args.ota_keys,
            factory_keys=args.factory_keys,
            keys_from=Path(args.keys_from) if args.keys_from else None,
            now=_now(),
            key_passphrase=_new_key_passphrase(args),
            dev=args.dev,
            watchdog=args.watchdog,
        )
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    _warn(warnings)
    history.record(args.dir, "project-new", when=_now(), boards=args.board, ota=args.ota)
    if args.watchdog:
        print("Watchdog on: device/openmv_wdt.py has ENABLED = True (built into the firmware), "
              "and app/main.py arms it after setup and feeds it every 20 ms.")
    print("Created project in %s" % args.dir)
    print("Scaffolded app/ (main.py, settings.json with your app version).")
    if any(rb.get("role") == "coprocessor" for rb in lock.targets.get("resolved", [])):
        print("Scaffolded app-coprocessor/ for the helper core (plain romfs, written "
              "by the main core).")
    if args.ota:
        if kept_keys:
            print("Kept the project's signing keys (keys/trusted_keys.json).")
        else:
            print("Provisioned %d factory + %d ota keys -> keys/trusted_keys.json "
                  "(private keys gitignored in keys/private/)"
                  % (args.factory_keys, args.ota_keys))
        if not args.dev:                        # dev keys are disposable; backup is refused
            try:
                out = proj.backup_private_keys(args.dir, on_kept=lambda kept: print(
                    "The backup of the keys these replace is kept as %s -- the fleet that "
                    "trusts them can be updated only with those" % kept))
                history.record(args.dir, "keys-backup", file=out.name)
                print("Wrote a key backup: %s — MOVE IT OFF THIS MACHINE (a vault / offline "
                      "drive). Without the private keys you can never update this fleet "
                      "again." % out)
            except (ProjectError, OSError) as e:   # the project IS created -- don't fail it
                print("warning: key backup skipped (%s); run `openmv-ota project keys "
                      "backup` manually" % e, file=sys.stderr)
        print("Next: review [targets.*] in openmv-ota.toml (board_name, the "
              "auto-assigned product_id), and set your app version in app/settings.json.")
    _print_summary(lock)
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    try:
        repo = proj.setup_project(
            Path(args.dir),
            cache_override=args.cache,
            sdk_home_override=_path(args.sdk_home),
            install_sdk=args.install_sdk,
        )
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    print("Firmware ready at %s" % repo)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    paths = proj.ProjectPaths(Path(args.dir))
    try:
        locked = lock_mod.read(paths.lock)
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if args.json:
        print(json.dumps(locked.to_dict(), indent=2))
        return 0
    _print_summary(locked)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    try:
        changes = proj.status_project(Path(args.dir), firmware=_path(args.firmware), now=_now())
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if not changes:
        if not args.quiet:
            print("in sync")
        return 0
    if not args.quiet:
        print("drift detected:")
        for c in changes:
            print("  %s" % c)
    return 1


def _lib_version() -> str:
    from openmv_ota import __version__
    return __version__


def cmd_lib_status(args: argparse.Namespace) -> int:
    from . import libs
    try:
        out = [f for f in libs.status(args.dir) if f.state != "current"]
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if not out:
        if not args.quiet:
            print("The camera libraries are openmv-ota %s's." % _lib_version())
        return 0
    if not args.quiet:
        print("%d camera library file%s differ%s from openmv-ota %s's:"
              % (len(out), "" if len(out) == 1 else "s", "s" if len(out) == 1 else "",
                 _lib_version()))
        for f in out:
            print("  %-8s %s" % (f.state, f.path))
        print("`openmv-ota project lib update` brings them up to date.")
    return 1


def cmd_lib_update(args: argparse.Namespace) -> int:
    from . import libs
    try:
        done, backup = libs.update(args.dir)
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if not done:
        print("The camera libraries are openmv-ota %s's already." % _lib_version())
        return 0
    history.record(args.dir, "lib-update", version=_lib_version(), files=len(done))
    print("Brought %d camera library file%s up to openmv-ota %s's:"
          % (len(done), "" if len(done) == 1 else "s", _lib_version()))
    for f in done:
        print("  %-8s %s" % ("added" if f.state == "missing" else "replaced", f.path))
        for name, mine, default in f.kept:
            print("           kept your %s = %s (this version's: %s)" % (name, mine, default))
    if backup is not None:
        print("The files replaced are in %s." % backup)
    if any(f.path.startswith("app/") for f in done):
        print("app/lib reaches your cameras with the next release (`build romfs`, then publish).")
    if any(f.path.startswith("device/") for f in done):
        print("device/ is frozen into the firmware: `build firmware` and release it to send it.")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    try:
        problems = proj.verify_locked(Path(args.dir), firmware=_path(args.firmware))
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if not problems:
        print("verified: firmware matches the lock")
        return 0
    print("verification failed:", file=sys.stderr)
    for p in problems:
        print("  - %s" % p, file=sys.stderr)
    return 1


def cmd_sync(args: argparse.Namespace) -> int:
    try:
        lock, warnings = proj.sync_project(
            Path(args.dir),
            firmware=_path(args.firmware),
            sdk_home_override=_path(args.sdk_home),
            install_sdk=args.install_sdk,
            allow_dirty=args.allow_dirty,
            now=_now(),
        )
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    _warn(warnings)
    print("Re-locked %s" % args.dir)
    _print_summary(lock)
    return 0


def cmd_keys_status(args: argparse.Namespace) -> int:
    from . import keys as keys_mod
    try:
        st = keys_mod.key_status(Path(args.dir))
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    flag = "  (REVOKED - rotate before building)" if st.signer_revoked else ""
    print("signing key:  ota 0x%04x  (#%d of %d, %s)%s"
          % (st.signing_key_id, st.used + 1, len(st.ota_ids), st.alg_name, flag))
    print("ota pool:     %d used, %d remaining, %d revoked"
          % (st.used, st.remaining, st.revoked))
    print("factory keys: %d" % len(st.factory_ids))
    print("epoch:        %d%s" % (st.epoch, "  (%d revoked key(s) cameras still accept: "
                                  "`project keys retire`)" % st.unretired if st.unretired else ""))
    print("private keys: %d of %d present on this machine%s"
          % (st.private_present, st.private_total,
             "  (%d at the old KDF rounds: `project keys rewrap`)" % st.weak if st.weak else ""))
    return 0


def cmd_keys_rotate(args: argparse.Namespace) -> int:
    from . import keys as keys_mod
    try:
        old, new, warnings = keys_mod.rotate_signing_key(Path(args.dir))
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    _warn(warnings)
    history.record(args.dir, "keys-rotate", old=old, new=new)
    print("Rotated OTA signing key: 0x%04x -> 0x%04x" % (old, new))
    print("Commit openmv-ota.toml to record the rotation.")
    return 0


def _desk_error(fn):
    """Run a desk-key or keykeeper command, turning a project or client error into its message."""
    from openmv_ota.client.errors import ClientError
    try:
        return fn()
    except (ProjectError, ClientError) as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code


def cmd_desk_create(args: argparse.Namespace) -> int:
    from . import desk_keys
    from .passphrase import resolve_passphrase

    def run():
        phrase, _ = resolve_passphrase(args.dir, passphrase_file=args.key_passphrase_file)
        e = desk_keys.create(args.dir, args.label, phrase, days=args.days)
        history.record(args.dir, "desk-key-create", key_id=e.key_id, label=e.label)
        print("Desk key %d for %r, expires %s." % (e.key_id, e.label, e.expires))
        if e.certified:
            print("  Commit keys/desk_keys.json, then `openmv-ota project keys desk push` so the")
            print("  server accepts the cameras this desk registers.")
        else:
            print("  UNCERTIFIED: this project has no issuer key, and the server takes no desk")
            print("  key without one. `openmv-ota project keys issuer create` (needs root-0.pem)")
            print("  then `openmv-ota project keys desk certify`, then `desk push`.")
        return 0
    return _desk_error(run)


def cmd_desk_certify(args: argparse.Namespace) -> int:
    from . import desk_keys
    from .passphrase import resolve_passphrase

    def run():
        phrase, _ = resolve_passphrase(args.dir, passphrase_file=args.key_passphrase_file)
        done = desk_keys.certify(args.dir, phrase)
        for e in done:
            history.record(args.dir, "desk-key-certify", key_id=e.key_id, label=e.label)
        if done:
            print("Certified %d desk key%s: %s. Commit keys/desk_keys.json, then "
                  "`openmv-ota project keys desk push`."
                  % (len(done), "" if len(done) == 1 else "s", ", ".join(e.label for e in done)))
        else:
            print("Every live desk key is certified already.")
        return 0
    return _desk_error(run)


def cmd_desk_list(args: argparse.Namespace) -> int:
    from . import desk_keys

    def run():
        keys = desk_keys.read(args.dir)
        if not keys:
            print("No desk keys -- `openmv-ota project keys desk create <label>` makes one.")
        for e in keys:
            state = "revoked" if e.revoked else "expires %s" % e.expires
            if not e.revoked and not e.certified:
                state += "  UNCERTIFIED (`project keys desk certify`)"
            print("%3d  %-20s  %s  %s" % (e.key_id, e.label, state, e.pubkey[:16] + "..."))
        return 0
    return _desk_error(run)


def cmd_desk_renew(args: argparse.Namespace) -> int:
    from . import desk_keys

    def run():
        e = desk_keys.renew(args.dir, args.key_id, days=args.days)
        history.record(args.dir, "desk-key-renew", key_id=e.key_id, expires=e.expires)
        print("Desk key %d now expires %s. Push it: `openmv-ota project keys desk push`."
              % (e.key_id, e.expires))
        return 0
    return _desk_error(run)


def cmd_desk_revoke(args: argparse.Namespace) -> int:
    from . import desk_keys

    def run():
        e = desk_keys.revoke(args.dir, args.key_id)
        history.record(args.dir, "desk-key-revoke", key_id=e.key_id)
        print("Revoked desk key %d (%s). Push it now: `openmv-ota project keys desk push` --"
              % (e.key_id, e.label))
        print("  the server keeps accepting it until it knows. Cameras it registered must be")
        print("  registered again from another desk.")
        return 0
    return _desk_error(run)


def cmd_desk_push(args: argparse.Namespace) -> int:
    from openmv_ota.client import config as client_config
    from openmv_ota.client.api import Api

    from . import desk_keys

    def run():
        keys = desk_keys.read(args.dir)
        live = [e for e in keys if not e.revoked]
        if any(not e.certified for e in live):
            raise ProjectError("desk key(s) %s are not certified, and the server takes no desk "
                               "key without its chain: `openmv-ota project keys desk certify` "
                               "first (`issuer create` before that, if the project has none)"
                               % ", ".join(repr(e.label) for e in live if not e.certified))
        # a revoked key the server never took (made before the issuer) has nothing to revoke
        send = [e for e in keys if e.certified]
        api = Api(client_config.resolve(args.server, args.token))
        for e in send:
            api.put_desk_key(e)
        print("Pushed %d desk key%s." % (len(send), "" if len(send) == 1 else "s"))
        return 0
    return _desk_error(run)


def cmd_issuer_create(args: argparse.Namespace) -> int:
    from . import issuer as issuer_mod
    from .passphrase import resolve_passphrase

    def run():
        phrase, _ = resolve_passphrase(args.dir, passphrase_file=args.key_passphrase_file)
        e = (issuer_mod.replace if args.replace else issuer_mod.create)(args.dir, phrase)
        history.record(args.dir, "issuer-replace" if args.replace else "issuer-create",
                       key_id=e.key_id)
        print("Issuer key %d, certified by root 0. Commit keys/issuer.json." % e.key_id)
        if args.replace:
            print("  Desk keys keep the certificates they have; new desks chain through this one.")
        return 0
    return _desk_error(run)


def cmd_issuer_show(args: argparse.Namespace) -> int:
    from . import issuer as issuer_mod

    def run():
        e = issuer_mod.read(args.dir)
        if e is None:
            print("No issuer key -- `openmv-ota project keys issuer create` makes one.")
            return 0
        print("Issuer key %d, created %s%s" % (e.key_id, e.created,
                                             (", backend %s" % e.backend.get("backend"))
                                             if e.backend else ""))
        print("  key   %s" % e.pubkey)
        print("  cert  %s" % e.cert)
        for r in e.retired:
            print("Replaced issuer %d%s" % (r["key_id"], ", revoked" if r["revoked"] else
                                            " (`project keys issuer revoke %d` if it may have "
                                            "leaked)" % r["key_id"]))
        return 0
    return _desk_error(run)


def cmd_issuer_revoke(args: argparse.Namespace) -> int:
    from openmv_ota.client import config as client_config
    from openmv_ota.client.api import Api

    from . import issuer as issuer_mod

    def run():
        cert = issuer_mod.to_revoke(args.dir, args.key_id)
        got = Api(client_config.resolve(args.server, args.token)).revoke_issuer(cert)
        desks = issuer_mod.revoke(args.dir, args.key_id)
        history.record(args.dir, "issuer-revoke", key_id=args.key_id)
        print("Revoked issuer %d: the server takes no desk key it certifies." % args.key_id)
        ids = sorted({*got.get("desk_keys", ()), *(e.key_id for e in desks)})
        if ids:
            print("  Desk key%s %s register%s no camera from now on; cameras they registered stay "
                  "registered." % ("" if len(ids) == 1 else "s", ", ".join(map(str, ids)),
                                   "s" if len(ids) == 1 else ""))
        return 0
    return _desk_error(run)


def _spsdk_tool(dir_, name: str) -> str:
    """An SPSDK tool from the project's SDK, else PATH."""
    from openmv_ota.flash.errors import FlashError
    from openmv_ota.flash.tools import find_spsdk
    from .project import project_sdk_home
    try:
        return find_spsdk(name, project_sdk_home(dir_))
    except FlashError as e:
        raise ProjectError(str(e)) from None


def cmd_rom_create(args: argparse.Namespace) -> int:
    from . import alif_keys, hab_keys, secure_boot

    def run():
        if alif_keys.is_alif_board(args.board):
            k = alif_keys.create(Path(args.dir), args.board,
                                 key_passphrase_file=args.key_passphrase_file)
            history.record(args.dir, "rom-keys-create", board=args.board, table_hash=k.hbk1.hex())
            _print_alif_kept(args.board, k, "made")
            return 0
        if hab_keys.is_hab_board(args.board):
            k = hab_keys.create(Path(args.dir), args.board, nxpcrypto=_spsdk_tool(args.dir, "nxpcrypto"),
                                key_passphrase_file=args.key_passphrase_file)
            history.record(args.dir, "rom-keys-create", board=args.board,
                           table_hash=k.srk_hash.hex())
            print("HAB keys for %s: %d SRKs, SRK hash %s."
                  % (args.board, hab_keys.SRK_COUNT, k.srk_hash.hex()))
            print("  Commit keys/secure_boot/%s.json. keys/private/hab-%s-*.pem go in the key backup:"
                  % (args.board, args.board))
            print("  a chip fused with these keys runs only a bootloader they sign.")
            print("  `build firmware` signs the %s bootloader with SRK %d's keys from now on."
                  % (args.board, hab_keys.ACTIVE))
            return 0
        t = secure_boot.create(Path(args.dir), args.board,
                               key_passphrase_file=args.key_passphrase_file)
        history.record(args.dir, "rom-keys-create", board=args.board,
                       table_hash=t.table_hash.hex())
        print("Boot ROM key table for %s: %d keys, table hash %s."
              % (args.board, secure_boot.KEY_COUNT, t.table_hash.hex()))
        print("  Commit keys/secure_boot/%s.json. keys/private/rom-%s-*.pem go in the key backup:"
              % (args.board, args.board))
        print("  a chip fused with this table runs only a bootloader they sign.")
        print("  `build firmware` signs the %s bootloader with ROM key 0 from now on." % args.board)
        return 0
    return _desk_error(run)


def cmd_rom_import(args: argparse.Namespace) -> int:
    from . import alif_keys, hab_keys, secure_boot

    def run():
        password = None
        if args.password_file:
            try:
                password = Path(args.password_file).read_text(encoding="utf-8").strip()
            except OSError as e:
                raise ProjectError("--password-file: %s" % e) from None
        if alif_keys.is_alif_board(args.board):
            k = alif_keys.import_keys(Path(args.dir), args.board, Path(args.source), password,
                                      key_passphrase_file=args.key_passphrase_file)
            history.record(args.dir, "rom-keys-import", board=args.board, table_hash=k.hbk1.hex())
            _print_alif_kept(args.board, k, "imported")
            return 0
        if hab_keys.is_hab_board(args.board):
            k = hab_keys.import_keys(Path(args.dir), args.board, Path(args.source), password,
                                     nxpcrypto=_spsdk_tool(args.dir, "nxpcrypto"),
                                     key_passphrase_file=args.key_passphrase_file)
            history.record(args.dir, "rom-keys-import", board=args.board,
                           table_hash=k.srk_hash.hex())
            print("HAB keys for %s imported: %d SRKs, SRK hash %s."
                  % (args.board, hab_keys.SRK_COUNT, k.srk_hash.hex()))
            print("  Commit keys/secure_boot/%s.json; the keys are now under the project passphrase."
                  % args.board)
            return 0
        if password is None:
            raise ProjectError("--password-file: the N6 keys are encrypted; name the file that "
                               "holds their password")
        t = secure_boot.import_keys(Path(args.dir), args.board, Path(args.source), password,
                                    key_passphrase_file=args.key_passphrase_file)
        history.record(args.dir, "rom-keys-import", board=args.board,
                       table_hash=t.table_hash.hex())
        print("Boot ROM key table for %s imported: %d keys, table hash %s."
              % (args.board, secure_boot.KEY_COUNT, t.table_hash.hex()))
        print("  Commit keys/secure_boot/%s.json; the keys are now under the project passphrase."
              % args.board)
        return 0
    return _desk_error(run)


def cmd_rom_show(args: argparse.Namespace) -> int:
    from . import alif_keys, hab_keys, secure_boot

    def run():
        if alif_keys.is_alif_board(args.board):
            k = alif_keys.read(Path(args.dir), args.board)
            if k is None:
                print("No Alif secure boot keys for %s -- `openmv-ota project keys rom create -b %s` "
                      "makes them." % (args.board, args.board))
                return 0
            print("Alif secure boot keys for %s (%s), signing with the content key"
                  % (k.board, k.scheme))
            for name in alif_keys.KEYS:
                print("  %-8s %s" % (name, alif_keys.key_hash(k.key(name)).hex()))
            print("  HBK1     %s  (what provisioning burns)" % k.hbk1.hex())
            return 0
        if hab_keys.is_hab_board(args.board):
            k = hab_keys.read(Path(args.dir), args.board)
            if k is None:
                print("No HAB keys for %s -- `openmv-ota project keys rom create -b %s` makes them."
                      % (args.board, args.board))
                return 0
            print("HAB keys for %s (%s), signing SRK %d" % (k.board, k.scheme, hab_keys.ACTIVE))
            for i, h in enumerate(k.hashes):
                print("  SRK %d  %s" % (i, h.hex()))
            print("  SRK hash    %s" % k.srk_hash.hex())
            print("  fuse words  " + "  ".join("0x%02x=0x%08x" % (w, v) for w, v in k.otp.items()))
            return 0
        t = secure_boot.read(Path(args.dir), args.board)
        if t is None:
            print("No boot ROM key table for %s -- `openmv-ota project keys rom create -b %s` "
                  "makes one." % (args.board, args.board))
            return 0
        print("Boot ROM key table for %s (%s), signing key %d" % (t.board, t.scheme, secure_boot.ACTIVE))
        for i, h in enumerate(t.hashes):
            print("  key %d  %s" % (i, h.hex()))
        print("  table hash  %s" % t.table_hash.hex())
        print("  fuse words  " + "  ".join("%d=0x%08x" % (w, v) for w, v in t.otp.items()))
        return 0
    return _desk_error(run)


def _print_alif_kept(board: str, k, how: str) -> None:
    print("Alif secure boot keys for %s %s: root, secure boot and content keys, HBK1 %s."
          % (board, how, k.hbk1.hex()))
    print("  Commit keys/secure_boot/%s.json. keys/private/alif-%s-*.pem go in the key backup:"
          % (board, board))
    print("  a chip provisioned with these keys runs only a TOC they sign.")
    print("  `build firmware` signs the %s bootloader's TOC entry with the content key from now on."
          % board)


def _project_roots(root):
    from openmv_ota.ota.keys import read_root_keys
    from .project import ProjectPaths
    return [{"root_id": r.root_id, "pubkey": r.pubkey}
            for r in read_root_keys(ProjectPaths(Path(root)).root_keys)]


def cmd_roots_push(args: argparse.Namespace) -> int:
    from openmv_ota.client import config as client_config
    from openmv_ota.client.api import Api
    from openmv_ota.ota import account_roots as ar
    from openmv_ota.ota.errors import OtaError

    def run():
        try:
            roots = _project_roots(args.dir)
        except OtaError as e:
            raise ProjectError(str(e)) from None
        api = Api(client_config.resolve(args.server, args.token))
        statement = None
        if args.rotation_key:
            from openmv_ota.ota.algorithms import ES256, algorithm_for
            from openmv_ota.ota.keys import load_private_key_pem
            from openmv_ota.ota.signer import LocalSigner
            from .config import load_config
            from .passphrase import resolve_passphrase
            from .project import ProjectPaths
            pem = Path(args.rotation_key)
            try:
                root_id = int(pem.stem.split("-", 1)[1])
            except (IndexError, ValueError):
                raise ProjectError("--rotation-key must be named root-<id>.pem (the id of the "
                                   "current root that signs the statement)") from None
            phrase, _ = resolve_passphrase(args.dir, passphrase_file=args.key_passphrase_file)
            try:
                key = load_private_key_pem(pem.read_bytes(), phrase)
            except OSError:
                raise ProjectError("cannot read %s" % pem) from None
            except OtaError as e:
                raise ProjectError(str(e)) from None
            account = load_config(ProjectPaths(Path(args.dir)).config).account_id
            if not account:
                raise ProjectError("a rotation statement names the account it is for: set "
                                   "[product] account_id in openmv-ota.toml first")
            statement = ar.sign_statement(account, roots,
                                          LocalSigner(key, root_id, ES256, algorithm_for(ES256)))
        got = api.put_roots(roots, statement)
        print("%s the account to %d root%s%s." % (
            "Re-pinned" if got.get("replaced") else "Pinned", len(roots),
            "" if len(roots) == 1 else "s",
            " (statement signed by root %d)" % statement["signed_by"] if statement else ""))
        return 0
    return _desk_error(run)


def cmd_roots_show(args: argparse.Namespace) -> int:
    from openmv_ota.client import config as client_config
    from openmv_ota.client.api import Api
    from openmv_ota.ota.errors import OtaError

    def run():
        try:
            mine = {r["root_id"]: r["pubkey"] for r in _project_roots(args.dir)}
        except OtaError as e:
            raise ProjectError(str(e)) from None
        api = Api(client_config.resolve(args.server, args.token))
        theirs = {r["root_id"]: r["pubkey"] for r in api.roots()}
        if not theirs:
            print("The account has no pinned roots -- `openmv-ota project keys roots push`.")
            return 1
        for root_id in sorted(set(mine) | set(theirs)):
            a, b = mine.get(root_id), theirs.get(root_id)
            state = "match" if a == b else ("not on the server" if b is None
                                            else "not in this project" if a is None
                                            else "DIFFER")
            print("root %d  %s  %s..." % (root_id, state, (b or a)[:16]))
        return 0 if mine == theirs else 1
    return _desk_error(run)


def cmd_keykeeper_sync(args: argparse.Namespace) -> int:
    from openmv_ota.client import config as client_config
    from openmv_ota.client.api import Api

    from . import keykeeper_pins
    from .config import CONFIG_NAME, load_config

    def run():
        cfg = load_config(Path(args.dir) / CONFIG_NAME)
        api_cfg = client_config.resolve(args.server, args.token)
        chain = Api(api_cfg).keykeeper_chain()
        gens = keykeeper_pins.sync(args.dir, cfg.keykeeper_pin, chain,
                                   server_url=api_cfg.server_url)
        print("Keykeeper chain verified: generations %d-%d; releases seal to the one in effect."
              % (gens[0].key_id, gens[-1].key_id))
        print("  Commit %s." % keykeeper_pins.path_for(args.dir).relative_to(args.dir))
        return 0
    return _desk_error(run)


def cmd_keys_revoke(args: argparse.Namespace) -> int:
    from . import keys as keys_mod
    try:
        key, changed, is_signer = keys_mod.revoke_key(Path(args.dir), args.key_id)
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if not changed:
        print("Key 0x%04x is already revoked." % key.key_id)
        return 0
    history.record(args.dir, "keys-revoke", key_id=key.key_id, role=key.role)
    print("Revoked key 0x%04x (%s)." % (key.key_id, key.role))
    print("  This project no longer signs with it. Cameras still accept it until")
    print("  `openmv-ota project keys retire` and the release after. Commit keys/trusted_keys.json.")
    print("  Undo with: openmv-ota project keys unrevoke 0x%04x" % key.key_id)
    if is_signer:
        print("warning: this was the current signing key - run "
              "`openmv-ota project keys rotate` before building.", file=sys.stderr)
    return 0


def cmd_keys_retire(args: argparse.Namespace) -> int:
    from . import keys as keys_mod
    try:
        epoch, retired = keys_mod.retire_revoked(Path(args.dir),
                                                 key_passphrase_file=args.key_passphrase_file)
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    history.record(args.dir, "keys-retire", epoch=epoch, key_ids=retired)
    print("Retired %s: releases are signed at epoch %d from now on."
          % (", ".join("0x%04x" % k for k in retired), epoch))
    print("  A camera refuses the retired keys, and every image signed before this, once it")
    print("  confirms a release built after it: rebuild and publish one. Until then nothing")
    print("  on a camera changes. This cannot be undone. Commit keys/trusted_keys.json.")
    return 0


def cmd_keys_add(args: argparse.Namespace) -> int:
    from openmv_ota.ota import signer
    from openmv_ota.ota.errors import OtaError

    from . import keys as keys_mod
    try:
        if args.settings and not args.backend:
            raise ProjectError("--set configures a backend: give --backend with it")
        provisioner = (signer.build_provisioner(
            {"backend": args.backend, **_parse_settings(args.settings)})
            if args.backend else None)
        added = keys_mod.add_keys(
            Path(args.dir), n_ota=args.ota_keys, n_factory=args.factory_keys,
            provisioner=provisioner, key_passphrase_file=args.key_passphrase_file)
    except (ProjectError, OtaError) as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    history.record(args.dir, "keys-add", key_ids=added, backend=args.backend or "encrypted-pem")
    print("Added %s (%s)." % (", ".join("0x%04x" % k for k in added),
                              "in the %s backend" % args.backend if args.backend
                              else "encrypted PEMs in keys/private"))
    print("  Root 0 certified them at the project's epoch, so cameras accept them as they are.")
    print("  The signing key has not moved: `project keys rotate` reaches the new OTA keys.")
    print("  Commit keys/trusted_keys.json%s%s"
          % (" and keys/backends.json." if args.backend else ".",
             "" if args.backend else " Back the new private keys up: `project keys backup`."))
    return 0


def cmd_keys_unrevoke(args: argparse.Namespace) -> int:
    from . import keys as keys_mod
    try:
        key, changed = keys_mod.unrevoke_key(Path(args.dir), args.key_id)
    except ProjectError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if changed:
        history.record(args.dir, "keys-unrevoke", key_id=key.key_id, role=key.role)
        print("Unrevoked key 0x%04x (%s). Commit keys/trusted_keys.json." % (key.key_id, key.role))
    else:
        print("Key 0x%04x is not revoked." % key.key_id)
    return 0


def _print_summary(lock: lock_mod.Lock) -> None:
    fw = lock.firmware
    mp = lock.micropython
    tc = lock.toolchain
    dirty = " (dirty)" if fw.get("dirty") else ""
    branch = fw.get("branch") or "detached"
    print("  mode:        %s" % ("OTA (A/B slots; single-image where a partition holds one)"
                                 if lock.ota else "no OTA (the image fills the partition)"))
    print("  firmware:    %s  commit %s%s" % (fw.get("version"), (fw.get("commit") or "")[:12], dirty))
    print("               branch %s  describe %s" % (branch, fw.get("describe")))
    print("  micropython: %s  (.mpy abi %s.%s)"
          % (mp.get("version"), mp.get("mpy_abi_version"), mp.get("mpy_sub_version")))
    print("  sdk:         %s" % lock.sdk.get("version"))
    print("  toolchain:   mpy-cross %s, vela %s, stedgeai %s"
          % (tc.get("mpy_cross", {}).get("version"),
             tc.get("vela", {}).get("version"),
             tc.get("stedgeai", {}).get("version")))
    for rb in lock.targets.get("resolved", []):
        npu = rb.get("npu") or "-"
        role = rb.get("role", "main")
        # The main partition shows its OTA front-slot size; a coprocessor partition is
        # a plain romfs (no slots), so front size doesn't apply.
        geom = ("front %s" % rb.get("front_size") if role == "main"
                else "plain romfs (slaved)")
        print("  %-18s part[%d] %-11s %s  %s  npu %s  (%s)"
              % (rb.get("name"), rb.get("partition_index"), role, rb.get("partition_size"),
                 geom, npu, rb.get("geometry_source")))
