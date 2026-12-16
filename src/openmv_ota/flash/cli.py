"""CLI handlers for the ``openmv-ota flash`` command group.

    firmware   flash the firmware image (both cores on the AE3 -- they're inseparable)
    romfs      flash the app romfs image
    factory    flash the manufacturing program: firmware + the dual-slot factory image
               (i.MX: through the resident bootloader; --provision for a blank board)
    bootloader flash the bootloader (board must be in system ROM DFU, entered by hand)
    erase      erase the onboard filesystem (the user disk)
    register   register a connected camera's keys to your account (claim it), no flashing
    list       list connected boards and the state (running / bootloader / recovery) each is in

One board at a time (the connected device); ``--dry-run`` prints the dfu-util commands
without running them.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import flash as flash_mod
from . import imx, tools
from .errors import FlashError


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("project", nargs="?", default=".", help="project directory (default: .)")
    p.add_argument("-b", "--board", required=True, metavar="NAME",
                   help="the board to flash (the connected device)")
    p.add_argument("-o", "--output", help="artifact dir (default: <project>/build)")
    p.add_argument("--dfu-util", help="path to dfu-util (default: SDK's, else PATH)")
    p.add_argument("--sdk-home", help="SDK home to find the flash tools under "
                   "(dfu-util in bin/, sdphost/blhost in python/bin/)")
    p.add_argument("--no-reset", dest="reset", action="store_false",
                   help="don't reset (reboot) the board after flashing (dfu boards)")
    p.add_argument("--in-bootloader", dest="enter_bootloader", action="store_false",
                   help="the board is already in its bootloader; skip detecting + resetting "
                        "the running camera (i.MX: wait up to 60 s for the resident SBL)")
    p.add_argument("--serial", metavar="SN",
                   help="USB serial number of the camera to flash (when several are attached)")
    p.add_argument("--mpremote", help="path to mpremote (default: python -m mpremote)")
    p.add_argument("--dry-run", action="store_true",
                   help="print the dfu-util commands without running them")


def register(flash_parser: argparse.ArgumentParser):
    sub = flash_parser.add_subparsers(dest="_subcommand")

    p_fw = sub.add_parser("firmware", help="flash the firmware image")
    _add_common(p_fw)
    p_fw.set_defaults(func=cmd_firmware, _command="flash firmware")

    p_ro = sub.add_parser("romfs", help="flash the app romfs image")
    _add_common(p_ro)
    p_ro.set_defaults(func=cmd_romfs, _command="flash romfs")

    p_fa = sub.add_parser("factory", help="flash firmware + the dual-slot factory image")
    _add_common(p_fa)
    p_fa.add_argument("--provision", action="store_true",
                      help="i.MX only: provision a BLANK board over the ROM serial download "
                           "(SBL boot jumper) -- flash-config block, secure bootloader, boot "
                           "e-fuse, firmware and romfs. Without it, factory goes through the "
                           "resident bootloader every shipped camera has")
    p_fa.add_argument("--no-register", dest="register", action="store_false",
                      help="don't register the camera's keys with the server (a bench with no "
                           "server: the camera then can't check in until it is registered)")
    p_fa.add_argument("--desk", metavar="LABEL",
                      help="the desk key to register with (default: the newest usable one)")
    p_fa.add_argument("--server", help="server to register with (default: the project's)")
    p_fa.add_argument("--token", help="a register-scope token (default: client config)")
    p_fa.add_argument("--key-passphrase-file",
                      help="file holding the project passphrase (unlocks the desk key)")
    p_fa.set_defaults(func=cmd_factory, _command="flash factory")

    p_rg = sub.add_parser("register", help="register a connected camera's keys to your account "
                                           "(claim it) without flashing")
    p_rg.add_argument("project", nargs="?", default=".", help="project directory (default: .)")
    p_rg.add_argument("-b", "--board", required=True, metavar="NAME",
                      help="the board (the connected camera)")
    p_rg.add_argument("--serial", metavar="SN",
                      help="USB serial number of the camera (when several are attached)")
    p_rg.add_argument("--desk", metavar="LABEL",
                      help="the desk key to register with (default: the newest usable one)")
    p_rg.add_argument("--server", help="server to register with (default: the project's)")
    p_rg.add_argument("--token", help="a register-scope token (default: client config)")
    p_rg.add_argument("--key-passphrase-file",
                      help="file holding the project passphrase (unlocks the desk key)")
    p_rg.set_defaults(func=cmd_register, _command="flash register", dry_run=False)

    p_bl = sub.add_parser("bootloader", help="flash the bootloader (board in system ROM DFU)")
    _add_common(p_bl)
    p_bl.add_argument("--resident", action="store_true",
                      help="i.MX RT, and an N6 with boot ROM keys: write the project's bootloader "
                           "(build firmware's) through the running one, with no jumper")
    p_bl.set_defaults(func=cmd_bootloader, _command="flash bootloader")

    p_er = sub.add_parser("erase", help="erase the onboard filesystem (the user disk)")
    _add_common(p_er)
    p_er.add_argument("--romfs", action="store_true",
                      help="erase the whole OTA romfs region (both slots) instead of the user "
                           "disk, so no slot is bootable and the firmware's recovery runs (imx boards only)")
    p_er.set_defaults(func=cmd_erase, _command="flash erase")

    p_rd = sub.add_parser("read", help="read a partition back from the flash part, as stored "
                                       "(imx boards only)")
    _add_common(p_rd)
    p_rd.add_argument("--part", required=True, choices=imx.READ_PARTS,
                      help="the partition to read: the firmware area, or both romfs slots")
    p_rd.add_argument("--to", required=True, metavar="FILE", help="the file to write the bytes to")
    p_rd.set_defaults(func=cmd_read, _command="flash read")

    p_ld = sub.add_parser("lockdown", help="close a camera's boot chain with fuses, one step at "
                                           "a time (OPENMV_N6, OPENMV_RT1060): status, hash, close; "
                                           "on OPENMV_AE3, its Secure Enclave's provisioning: "
                                           "status, rehearse, close; on OPENMV4P, OPENMVPT and "
                                           "OPENMV2, readout protection: status, close, open")
    p_ld.add_argument("project", nargs="?", default=".", help="project directory (default: .)")
    p_ld.add_argument("-b", "--board", required=True, metavar="NAME",
                      help="the board (OPENMV_N6, OPENMV_RT1060, OPENMV_AE3, OPENMV4P, OPENMVPT, OPENMV2)")
    p_ld.add_argument("--step", required=True,
                      choices=("status", "hash", "rehearse", "close", "open"),
                      help="status: read only. hash: burn the ROM key table's hash (fuse words "
                           "160-167). rehearse (AE3): send the Secure Enclave its provisioning "
                           "package in TEST_MODE, which burns nothing. close: make the boot ROM "
                           "enforce it (on the AE3: burn HBK1 and the SE life cycle; on the "
                           "STM32H7 and the M4: readout protection level 1). open: their level 1 "
                           "back to 0 from the ROM's DFU, which erases the whole camera")
    p_ld.add_argument("--confirm", metavar="UID",
                      help="the camera's unique id, as --step status prints it: what a burning "
                           "step needs, because nothing burned comes back (--step open: erase)")
    p_ld.add_argument("--dfu-util", help="path to dfu-util, for --step open (default: SDK's, else PATH)")
    p_ld.add_argument("--sdk-home", help="SDK home to find dfu-util under, for --step open")
    p_ld.add_argument("--serial", metavar="SN",
                      help="USB serial number of the camera (when several are attached)")
    p_ld.add_argument("--mpremote", help="path to mpremote (default: python -m mpremote)")
    p_ld.set_defaults(func=cmd_lockdown, _command="flash lockdown")

    p_ls = sub.add_parser("list", help="list connected boards and the state each is in")
    p_ls.add_argument("project", nargs="?", default=".",
                      help="project directory whose SDK tools to use (default: .; outside a "
                           "project, the newest ~/openmv-sdk-*)")
    p_ls.add_argument("--dfu-util", help="path to dfu-util (default: SDK's, else PATH)")
    p_ls.add_argument("--sdk-home", help="SDK home to find the flash tools under")
    p_ls.add_argument("--json", action="store_true", help="machine-readable output")
    p_ls.set_defaults(func=cmd_list, _command="flash list")
    return sub


def _sdk_home(args: argparse.Namespace) -> Path | None:
    """``--sdk-home``, else the PROJECT's SDK -- resolved the way a build resolves it (``[sdk].home``
    in openmv-ota.local.toml, else ``~/openmv-sdk-<SDK_VERSION>``). Only the flag used to count,
    so a project made with ``--install-sdk`` (local home left empty) never found the SDK's own
    dfu-util/blhost and fell back to PATH: "dfu-util not found" with the tool sitting in
    ~/openmv-sdk-<ver>/bin."""
    if args.sdk_home:
        return Path(args.sdk_home)
    project = getattr(args, "project", None)        # `flash list` has no project
    if project is None:
        return None
    from openmv_ota.project.project import project_sdk_home
    return project_sdk_home(project)


def _report(args: argparse.Namespace, steps) -> int:
    for s in steps:
        if args.dry_run:
            print("would run: %s" % " ".join(s.argv))
        elif getattr(s, "alt", None) is not None:          # a dfu step
            print("Flashed %s -> alt %d (%s)" % (s.file.name, s.alt, args.board))
        else:                                              # an imx step
            print("%s (%s)" % (s.label, args.board))
    return 0


def cmd_register(args: argparse.Namespace) -> int:
    """Register (claim) a camera that is already flashed: the same key exchange `flash factory`
    ends with, and the same desk-signed upload. The camera answers only while it boots its factory
    image -- one that has installed an update must be flashed again with `flash factory`."""
    try:
        registrar = _Registrar(args)
        registrar.check()
        steps = flash_mod.provision_keys(board=args.board, serial=args.serial,
                                         registrar=registrar, running=True)
    except FlashError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return _report(args, steps)


def cmd_firmware(args: argparse.Namespace) -> int:
    try:
        steps = flash_mod.flash_firmware(
            args.project, board=args.board, output=args.output, dfu_util=args.dfu_util,
            sdk_home=_sdk_home(args), reset=args.reset, enter_bootloader=args.enter_bootloader,
            serial=args.serial, mpremote=args.mpremote,
            dry_run=args.dry_run)
    except FlashError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return _report(args, steps)


def cmd_romfs(args: argparse.Namespace) -> int:
    try:
        steps = flash_mod.flash_romfs(
            args.project, board=args.board, output=args.output, dfu_util=args.dfu_util,
            sdk_home=_sdk_home(args), reset=args.reset, enter_bootloader=args.enter_bootloader,
            serial=args.serial, mpremote=args.mpremote, dry_run=args.dry_run)
    except FlashError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return _report(args, steps)


class _Registrar:
    """Registers a camera's keys with the server: a record signed by the project's desk key,
    uploaded with a register-scope token. Everything it needs is checked BEFORE anything is
    flashed (:meth:`check`), so a desk that isn't set up fails at once, not after a camera has
    been written and booted."""

    def __init__(self, args):
        self.args = args
        self.root = Path(args.project)

    def _fail(self, e):
        raise FlashError("can't register cameras from this desk: %s" % e) from None

    def check(self) -> None:
        from openmv_ota.client import config as client_config
        from openmv_ota.client.errors import ClientError
        from openmv_ota.project import desk_keys
        from openmv_ota.project.config import CONFIG_NAME, load_config
        from openmv_ota.project.errors import ProjectError
        try:
            cfg = load_config(self.root / CONFIG_NAME)
            self.account = cfg.account_id
            self.entry = desk_keys.current(self.root, self.args.desk)
            self.client_cfg = client_config.resolve(self.args.server or cfg.server_url or None,
                                                    self.args.token)
            saved = client_config.load()
            if saved and saved.token == self.client_cfg.token and not self.args.server \
                    and self.client_cfg.server_url != saved.server_url.rstrip("/"):
                # the project may be one someone else made: the token `client login` saved
                # for one server is not sent to another because a project's config names it
                # (a token given for this run, by flag or environment, is the user's call)
                raise ClientError("this project's server is %s and the saved token is for %s: "
                                  "pass --server or --token to say which is meant"
                                  % (self.client_cfg.server_url, saved.server_url))
        except (ProjectError, ClientError) as e:
            self._fail(e)

    def __call__(self, board, device_id, identity, exchange):
        from datetime import datetime, timezone

        from openmv_ota.client.api import Api
        from openmv_ota.client.errors import ClientError
        from openmv_ota.ota import registration as reg
        from openmv_ota.ota.errors import OtaError
        from openmv_ota.project import desk_keys
        from openmv_ota.project.errors import ProjectError
        from openmv_ota.project.passphrase import resolve_passphrase
        try:
            signer = desk_keys.signer(self.root, self.entry, passphrase_provider=lambda: (
                resolve_passphrase(self.root, passphrase_file=self.args.key_passphrase_file)))
            record = reg.build(account=self.account, device_id="%s:%s" % (board, device_id),
                               board=board, identity=identity, exchange=exchange,
                               desk=self.entry.key_id, issued=datetime.now(timezone.utc))
            return Api(self.client_cfg).register_device(record, reg.sign(record, signer))
        except (ProjectError, ClientError, OtaError) as e:
            self._fail(e)


def cmd_factory(args: argparse.Namespace) -> int:
    try:
        registrar = _Registrar(args) if args.register else None
        if registrar is not None and not args.dry_run:
            registrar.check()
        steps = flash_mod.flash_factory(
            args.project, board=args.board, output=args.output, dfu_util=args.dfu_util,
            sdk_home=_sdk_home(args), reset=args.reset, enter_bootloader=args.enter_bootloader,
            serial=args.serial, mpremote=args.mpremote, provision=args.provision,
            dry_run=args.dry_run)
        _report(args, steps)
        steps = flash_mod.provision_keys(board=args.board, serial=args.serial,
                                         dry_run=args.dry_run, registrar=registrar)
    except FlashError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return _report(args, steps)


def _list_sdk_home(args: argparse.Namespace) -> Path | None:
    """The SDK ``flash list`` scans with: the one ``flash factory`` would use (``--sdk-home``, else
    the project's), else -- run outside a project, or the project's SDK is not installed -- the
    newest installed ``~/openmv-sdk-*``. Without that, `flash list` warned "dfu-util not found"
    on a machine whose only dfu-util is the SDK's, while `flash factory` found it."""
    home = _sdk_home(args)
    if home is not None and (args.sdk_home or (home / "bin" / "dfu-util").exists()):
        return home
    return tools.installed_sdk_home() or home


def cmd_list(args: argparse.Namespace) -> int:
    try:
        devices = flash_mod.scan_devices(dfu_util=args.dfu_util, sdk_home=_list_sdk_home(args))
    except FlashError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    if args.json:
        import json
        print(json.dumps([{"board": d.board, "state": d.state, "where": d.where,
                           "serial": d.serial} for d in devices]))
    elif not devices:
        print("no boards found")
    else:
        for d in devices:
            print("%-20s %-10s %-18s %s" % (d.board, d.state, d.where, d.serial or "-"))
    return 0


def cmd_erase(args: argparse.Namespace) -> int:
    try:
        steps = flash_mod.flash_erase(
            args.project, board=args.board, dfu_util=args.dfu_util, sdk_home=_sdk_home(args),
            reset=args.reset, enter_bootloader=args.enter_bootloader, serial=args.serial,
            mpremote=args.mpremote, romfs=args.romfs, dry_run=args.dry_run)
    except FlashError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return _report(args, steps)


def cmd_read(args: argparse.Namespace) -> int:
    try:
        steps = flash_mod.flash_read(
            args.project, board=args.board, part=args.part, file=args.to,
            sdk_home=_sdk_home(args), enter_bootloader=args.enter_bootloader, serial=args.serial,
            mpremote=args.mpremote, dry_run=args.dry_run)
    except FlashError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return _report(args, steps)


def cmd_lockdown(args: argparse.Namespace) -> int:
    from . import lockdown
    try:
        return lockdown.run(Path(args.project), args.board, args.step, serial=args.serial,
                            mpremote=args.mpremote, confirm=args.confirm,
                            dfu_util=args.dfu_util, sdk_home=_sdk_home(args))
    except FlashError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code


def cmd_bootloader(args: argparse.Namespace) -> int:
    try:
        steps = flash_mod.flash_bootloader(
            args.project, board=args.board, output=args.output, dfu_util=args.dfu_util,
            sdk_home=_sdk_home(args), serial=args.serial, dry_run=args.dry_run,
            resident=args.resident, mpremote=args.mpremote,
            enter_bootloader=args.enter_bootloader)
    except FlashError as e:
        print("error: %s" % e, file=sys.stderr)
        return e.exit_code
    return _report(args, steps)
