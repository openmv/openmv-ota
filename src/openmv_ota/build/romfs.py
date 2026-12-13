"""Build a ROMFS image per project target: compile, convert, pack, (OTA) sign."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from openmv_ota.ota import geometry
from openmv_ota.project import load_project
from openmv_ota.project.config import derive_product_id
from openmv_ota.project.errors import ProjectError
from openmv_ota.project.outdir import output_dir
from openmv_ota.project.project import COPROCESSOR_APP, ProjectPaths
from openmv_ota.romfs import boards as boards_mod
from openmv_ota.romfs.builder import build_image

from .compile import mpy
from .compile.models import MODEL_SUFFIXES, ModelContext, convert_model
from .errors import BuildError
from .staging import iter_files, stage_app


PUBLISH_SEQ_MAX = 1 << 48      # the publish counter a build signs is below this
PUBLISH_SEQ_JUMP = 1 << 32     # ...and no more than this above the last one the project saw


def _check_publish_seq_jump(project: Path, seq: int) -> None:
    """Refuse a counter far above the last one the server handed this project, then keep it.

    The bound below 2**48 stops a counter that ends the fleet's updates at once; it does not
    stop a server walking the fleet up the range, or one that hands out 2**47. An honest
    server's counter moves by one a build, plus whatever the account's other projects and
    machines took in between: 2**32 is 136 years of a publish a second, so a step past it is
    not one. The project's ledger keeps the highest seen (it is committed, so a fresh clone
    starts from the team's)."""
    from openmv_ota.project import ledger
    last = ledger.last_publish_seq(project)
    if seq - last > PUBLISH_SEQ_JUMP:
        raise BuildError("the server's publish counter is %d, %d above the last one this project "
                         "was given (%d); a counter jumps by one a build, so this build will not "
                         "sign it (it is signed into the release, and cameras take nothing below "
                         "it afterwards)" % (seq, seq - last, last), exit_code=2)
    ledger.record_publish_seq(project, seq)


def checked_publish_seq(publish_seq, project: Path | None = None) -> int:
    """``publish_seq`` (None for a project that takes none) as the counter a build signs.
    With ``project``, also no jump from the last one it was given (see _check_publish_seq_jump).

    It comes from the update server and is signed into the release: a camera that confirms
    the release takes nothing below it, ever. A server that answered with a number near the
    top of the range would end the fleet's updates for good, so the top of the range is not
    taken: 2**48 is 280 thousand years of a publish a second."""
    seq = 0 if publish_seq is None else publish_seq
    if not isinstance(seq, int) or isinstance(seq, bool) or not 0 <= seq < PUBLISH_SEQ_MAX:
        raise BuildError("the server's publish counter is %r, which is not a counter this "
                         "build will sign (it is signed into the release, and cameras take "
                         "nothing below it afterwards)" % (publish_seq,), exit_code=2)
    if project is not None and publish_seq is not None:
        _check_publish_seq_jump(Path(project), seq)
    return seq


@dataclass
class _OtaSigner:
    """The project-wide signing context for OTA builds (resolved once)."""

    app_version: str
    payload_version: int
    vendor: str
    key_id: int
    sig_alg: int        # COSE id
    alg: object         # AlgSpec
    backend: object     # a Signer (encrypted PEM / PKCS#11 / KMS / custom)
    publish_seq: int = 0
    """The account's publish counter for this build. 0 unless the project opts in --
    only a platform building for PRODUCT_ID 0 cameras needs one."""
    certificate: bytes = b""
    """The signing key's packed certificate (keys/trusted_keys.json ``cert``): what the trailer
    carries so a camera that embeds only the roots trusts this key."""
    built: int = 0
    """When this build is: one time for every trailer it signs (see :func:`_built_now`)."""


def _key_backend(p, key_id: int, *, require_role: str, key_passphrase_file=None,
                 allow_dev_key: bool = False):
    """The trusted key ``key_id`` (which must have role ``require_role``, not be revoked and
    carry a certificate) and a ``Signer`` for it: ``(entry, alg, backend)``. What every
    signing build resolves first -- an image's trailer, a manifest, the boot stub's footer."""
    from openmv_ota.ota import algorithm_for, read_trusted_keys
    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.signer import build_signer
    from openmv_ota.project.backends import read_backends
    from openmv_ota.project.passphrase import resolve_passphrase

    try:
        trusted = read_trusted_keys(ProjectPaths(p.root).trusted_keys)
    except OtaError as e:
        raise BuildError(str(e), exit_code=1) from None
    entry = next((k for k in trusted if k.key_id == key_id), None)
    if entry is None:
        raise BuildError("key 0x%04x is not in keys/trusted_keys.json" % key_id, exit_code=1)
    if entry.role != require_role:
        raise BuildError("key 0x%04x is a %s key, not a %s key"
                         % (key_id, entry.role, require_role), exit_code=1)
    if entry.revoked:
        hint = ("; run `openmv-ota project keys rotate` to move to the next key"
                if require_role == "ota" else "")
        raise BuildError("%s key 0x%04x is revoked%s" % (require_role, key_id, hint), exit_code=1)
    alg = algorithm_for(entry.alg)
    provider = lambda: resolve_passphrase(p.root, passphrase_file=key_passphrase_file)  # noqa: E731
    try:
        backend = build_signer(entry, alg, private_keys_dir=ProjectPaths(p.root).private_keys_dir,
                               backend=read_backends(p.root).get(key_id), passphrase_provider=provider)
    except (OtaError, ProjectError) as e:
        raise BuildError(str(e), exit_code=1) from None
    # the signer's key must be the one the devices trust -- catches a wrong/stale PEM, a swapped
    # token, or a mis-mapped KMS key before it signs a release nothing can install.
    if backend.public_point_hex() != entry.pubkey:
        raise BuildError("key 0x%04x: the signer's public key does not match "
                         "keys/trusted_keys.json (wrong key material?)" % key_id, exit_code=1)
    if backend.is_dev_key and not allow_dev_key:
        raise BuildError(
            "refusing to sign a production image with a dev signing key (0x%04x); use a real "
            "encrypted key, or pass --allow-dev-key for a throwaway build" % key_id, exit_code=1)
    if not backend.certificate:
        raise BuildError("key 0x%04x has no certificate in keys/trusted_keys.json; a camera "
                         "trusts a signing key only through its root-signed certificate"
                         % key_id, exit_code=1)
    return entry, alg, backend


def _load_signer(p, app_dir: Path, key_id: int, *, require_role: str,
                 key_passphrase_file=None, allow_dev_key: bool = False) -> _OtaSigner:
    """Resolve a signing context: the app version from
    ``app/settings.json``, plus the trusted key ``key_id`` (which must have role
    ``require_role`` and not be revoked) and a ``Signer`` for it. Shared by ``build
    romfs`` (the OTA signing key) and ``build factory-romfs`` (a factory key)."""
    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.version import encode_app_version

    settings_path = app_dir / "settings.json"
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise BuildError("OTA build needs a readable %s: %s" % (settings_path, e),
                         exit_code=1) from None
    app_version = settings.get("app_version")
    if not app_version:
        raise BuildError("%s is missing app_version" % settings_path, exit_code=1)
    try:
        payload_version = encode_app_version(app_version)
    except OtaError as e:
        raise BuildError(str(e), exit_code=1) from None
    entry, alg, backend = _key_backend(p, key_id, require_role=require_role,
                                       key_passphrase_file=key_passphrase_file,
                                       allow_dev_key=allow_dev_key)
    return _OtaSigner(app_version, payload_version,
                      str(settings.get("vendor", "")), key_id, entry.alg, alg, backend,
                      certificate=backend.certificate, built=_built_now())


def _warn_product_id_collisions(config) -> None:
    """Warn if two different boards were given the same product_id - the cross-flash
    guard can't tell them apart. Auto-assigned ids are distinct, so this only fires
    on a manual edit. (product_id 0 is "unset" and skipped.)"""
    seen: dict[int, str] = {}
    for name, ov in config.overrides.items():
        bid = int(ov.get("product_id", 0))
        if bid == 0:
            continue
        if bid in seen:
            print("warning: product_id %d is shared by %s and %s; the cross-flash guard "
                  "can't tell them apart - give each board a distinct product_id"
                  % (bid, seen[bid], name), file=sys.stderr)
        else:
            seen[bid] = name


def _read_settings(app_dir: Path) -> dict:
    """Best-effort read of ``app/settings.json`` (app_version, vendor). Returns ``{}``
    when absent or unreadable - a non-OTA build doesn't require it; the OTA path
    validates it strictly via :func:`_load_ota_signer`."""
    try:
        return json.loads((app_dir / "settings.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _build_system_info(p, t, app_version, vendor: str, dev: bool = False) -> dict:
    """The derived system/identity info for a target. Written into the ROMFS as
    ``system.json`` (read by the app, OTA or not) and mirrored verbatim into the OTA
    trailer's metadata (so host tools can read it without a ROMFS reader). Composed
    from the lock (provenance) + config (per-board identity); never user-edited.
    ``product_id`` comes from the config when pinned (OTA projects pin it explicitly,
    so it's frozen for the cross-flash guard) and is otherwise auto-derived so even
    a non-OTA image carries a stable product id. ``board_name`` defaults to the
    product name."""
    override = p.config.overrides.get(t.name, {})
    product = p.config.name
    bid = override.get("product_id")
    product_id = int(bid) if bid is not None else derive_product_id(product, t.name)
    return {
        "product": product,
        "board": t.name,
        "product_id": product_id,
        "account_id": p.config.account_id,
        "dev": dev,     # signed with a throwaway --dev key -> visibility flag, never a gate
        "board_name": str(override.get("board_name") or product),
        "app_version": app_version,
        "vendor": vendor,
        "ota": p.config.ota,
        "firmware": {
            "version": p.lock.firmware.get("version"),
            "commit": p.lock.firmware.get("commit"),
        },
        "micropython": p.lock.micropython.get("version"),
        "toolchain": {
            "mpy_cross": p.lock.toolchain.get("mpy_cross", {}).get("version"),
            "vela": p.lock.toolchain.get("vela", {}).get("version"),
            "stedgeai": p.lock.toolchain.get("stedgeai", {}).get("version"),
            "sdk": p.lock.sdk.get("version"),
        },
    }


def _built_now() -> int:
    """When this image is built: what the camera that runs it takes as the earliest its
    clock can read. ``SOURCE_DATE_EPOCH`` names it for a build that has to be repeatable."""
    import os
    import time
    now = int(time.time())
    named = os.environ.get("SOURCE_DATE_EPOCH")
    if named is None:
        return now
    # A camera will not set its clock earlier than this by NTP: a time that has not come
    # yet would hold every camera that installs the image ahead of the real one.
    if not named.isascii() or not named.isdigit() or not 0 < int(named) <= now + 86400:
        raise BuildError("SOURCE_DATE_EPOCH is %r: not a time up to now (Unix seconds)" % named,
                         exit_code=1)
    return int(named)


def _build_trailer(signer: _OtaSigner, p, body: bytes, system_info: dict,
                   components=()) -> bytes:
    """Build + sign the complete trailer for ``body`` (the filesystem image) and its
    ``components`` (see :func:`_pack_firmware`), returning the packed bytes (the signed
    region, the signature, the crc32). Every field is final and calculated, so the trailer
    is a self-contained, verifiable artifact. The device writes these bytes to the slot's
    last erase block; the 0xFF that fills the rest of that block comes from the erase, not
    from this file."""
    from openmv_ota.ota import Trailer, pack_trailer, signed_region

    trailer = Trailer(
        body_size=len(body),
        meta=system_info,
        product_id=int(system_info["product_id"]),
        publish_seq=signer.publish_seq,
        payload_version=signer.payload_version,
        built=signer.built,
        body_sha256=hashlib.sha256(body).digest(),
        certificate=signer.certificate,
        components=list(components),
        **stub_settings(p.root, system_info["board"]),
    )
    trailer.signature = signer.backend.sign(signed_region(trailer))
    return pack_trailer(trailer)


_SETTING = r"(?m)^%s\s*=\s*([A-Za-z0-9_]+)"


def _module_setting(path: Path, name: str):
    """A top-level ``NAME = <literal>`` in a device module, as int/bool/None, or None when the
    module or the line is missing. Read as text, never executed: these are the user's modules."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(_SETTING % re.escape(name), text)
    if m is None:
        return None
    value = m.group(1)
    if value in ("True", "False"):
        return value == "True"
    try:
        return int(value, 0)
    except ValueError:
        return None


# The shortest stub watchdog the build accepts. boot.py takes it over within about a second of
# the stub's jump on the bench boards (openmv_wdt.STUB_TIMEOUT_MS), and one boot step may run
# a couple of seconds more unfed: a shorter window resets healthy boots.
STUB_TIMEOUT_MIN_MS = 5000


def stub_settings(root: Path, board: str | None = None) -> dict:
    """The boot stub's resources, from the project's device modules -- the one place a
    project configures them. ``openmv_log`` (``ENABLED``, ``UART``, ``BAUD``) picks the stub's
    debug UART; ``openmv_wdt`` (``STUB_WDT_ID``, ``STUB_TIMEOUT_MS``) the watchdog it arms
    before jumping. Ids are the firmware's ``machine.UART``/``machine.WDT`` numbering. Anything
    unset or disabled leaves the trailer's field 0, which the stub reads as "none".

    For ``board``, the watchdog is checked against what the board's stub can arm: a board
    without a stub gets none (the project's other boards may still want one), and an id other
    than 0 or a timeout outside ``STUB_TIMEOUT_MIN_MS`` and the board's ``wdt_max_ms`` is
    refused."""
    device = Path(root) / "device"
    log = device / "openmv_log.py"
    wdt = device / "openmv_wdt.py"
    uart = _module_setting(log, "UART")
    baud = _module_setting(log, "BAUD")
    uart_on = _module_setting(log, "ENABLED") is True and isinstance(uart, int) and \
        not isinstance(uart, bool) and isinstance(baud, int) and baud > 0
    wdt_id = _module_setting(wdt, "STUB_WDT_ID")
    timeout = _module_setting(wdt, "STUB_TIMEOUT_MS")
    wdt_on = isinstance(wdt_id, int) and not isinstance(wdt_id, bool) and \
        isinstance(timeout, int) and timeout > 0
    if wdt_on and board is not None:
        stub = boards_mod.get_board(board).stub
        if stub is None:
            wdt_on = False
        elif wdt_id != 0:
            raise BuildError("device/openmv_wdt.py: STUB_WDT_ID = %d, but %s's boot stub arms "
                             "watchdog 0 only" % (wdt_id, board), exit_code=1)
        elif not STUB_TIMEOUT_MIN_MS <= timeout <= stub.wdt_max_ms:
            raise BuildError("device/openmv_wdt.py: STUB_TIMEOUT_MS = %d, but %s's boot stub "
                             "takes %d to %d ms" % (timeout, board, STUB_TIMEOUT_MIN_MS,
                                                    stub.wdt_max_ms), exit_code=1)
    return {
        "uart_en": 1 if uart_on else 0,
        "uart_id": uart if uart_on else 0,
        "baud": baud if uart_on else 0,
        "wdt_en": 1 if wdt_on else 0,
        "wdt_id": wdt_id if wdt_on else 0,
        "wdt_timeout_ms": timeout if wdt_on else 0,
    }


def _pack_firmware(p, t, out_dir: Path, body: bytes) -> tuple[bytes, list]:
    """The slot image for ``body``: on a board with a boot stub, the filesystem image followed
    by the firmware it carries, LZMA-compressed, as a component the stub installs; elsewhere
    ``body`` unchanged and no components. The firmware is the one ``build firmware`` wrote to
    ``out_dir`` -- the image is what a camera runs, platform and app together, so a release
    without its firmware is not a release. Refuses a firmware that would not fit the stub's
    install window, before anything is signed."""
    from openmv_ota.ota import components
    from openmv_ota.romfs.boards import coprocessor_image_name, firmware_image_name, get_board

    stub = get_board(t.name).stub
    if stub is None or t.role != "main":        # a coprocessor romfs is plain: no firmware in it
        return body, []
    built: list = []                            # the records of what is packed: one build's
    firmware = _build_product(p, t, out_dir, firmware_image_name(t.name), built)
    if len(firmware) > stub.firmware_max:
        raise BuildError("%s firmware is %d bytes but the boot stub's window holds %d (%d over)"
                         % (t.name, len(firmware), stub.firmware_max,
                            len(firmware) - stub.firmware_max), exit_code=1)
    blobs = [(stub.firmware_dest, firmware)]
    if stub.text2_dest is not None:
        # The second text region `build firmware` relinked into the board's spare sector: its
        # own component, since it has its own destination. Empty when nothing was moved.
        text2 = _build_product(p, t, out_dir, "%s-firmware-text2.bin" % _target_name(t), built)
        if len(text2) > stub.text2_max:
            raise BuildError("%s second text region is %d bytes but its sector holds %d (%d over)"
                             % (t.name, len(text2), stub.text2_max, len(text2) - stub.text2_max),
                             exit_code=1)
        if text2:
            blobs.append((stub.text2_dest, text2))
    if stub.coproc_dest is not None:
        # The second core's image (the AE3's M55_HE): its own partition, so its own component.
        coproc = _build_product(p, t, out_dir, coprocessor_image_name(t.name), built)
        if len(coproc) > stub.coproc_max:
            raise BuildError("%s coprocessor firmware is %d bytes but its window holds %d (%d over)"
                             % (t.name, len(coproc), stub.coproc_max, len(coproc) - stub.coproc_max),
                             exit_code=1)
        blobs.append((stub.coproc_dest, coproc))
    from . import provenance
    provenance.one_build(built)
    return components.append(body, blobs)


def _build_product(p, t, out_dir: Path, fname: str, built: list) -> bytes:
    """A file `build firmware` on this machine wrote to this build's output dir, from the commits
    the lock pins (see :mod:`.provenance`); it is signed into the image, so a binary found there
    any other way is refused, and the one packed is named with its sha256. Only the output dir
    is looked in: a romfs build sent elsewhere with --output packed the project's build/ when
    that dir had none, which no output line said."""
    from . import provenance

    path = out_dir / fname
    try:
        data = path.read_bytes()
    except OSError:
        raise BuildError("%s not found: a %s image carries the firmware its boot stub installs"
                         " -- run `openmv-ota build firmware%s` first"
                         % (path, t.name, "" if out_dir == p.root / "build" else
                            " -o %s" % out_dir), exit_code=1) from None
    entry = provenance.check(path, data, p.lock, p.root)
    built.append(entry)
    print("note: %s packs %s (sha256 %s)" % (t.name, path, entry["sha256"]), file=sys.stderr)
    return data


def _signer_epoch(signer: _OtaSigner) -> int:
    """The signing key's certificate epoch: what a factory image seeds the camera's epoch floor
    with, so a camera never accepts a key retired before it was even provisioned."""
    from openmv_ota.ota import certificate as certificate_mod
    return certificate_mod.parse(signer.certificate).epoch


def _capacity(project, target) -> tuple[int, str]:
    """The usable image budget for a target and the name of what bounds it. A *main*
    OTA partition gets a slot less its four control sectors -- half the partition under
    A/B, all of it under SINGLE; a coprocessor partition is always a plain romfs that fills
    the whole partition.

    MODE-AWARE, because ``front_size`` is an A/B concept. In SINGLE mode there is no
    front/back split and ``front_size`` is 0, so the A/B arithmetic returned a NEGATIVE
    capacity -- OPENMV2 reported "the OTA slot holds -16384" and every image was over budget
    by construction, which is to say `build romfs` could not produce an image for any
    one-erase-sector board. Those are exactly the boards SINGLE exists for."""
    if project.config.ota and target.role == "main":
        if geometry.derive_mode(target.partition_size, target.erase_size) == geometry.SINGLE:
            return (geometry.single_body_capacity(target.partition_size, target.erase_size),
                    "OTA slot (single image)")
        return target.front_size - geometry.slot_overhead(target.erase_size), "OTA slot"
    return target.partition_size, "ROMFS partition"


@dataclass
class BuildResult:
    target: str
    partition_index: int
    output: Path                   # <board>-romfs.img (non-OTA) or <board>-romfs.zip bundle (OTA)
    size: int
    capacity: int
    bound: str = "ROMFS partition"  # what capacity measures (partition, or OTA slot)
    ota: bool = False              # output is a signed .zip bundle
    build_dir: Path | None = None  # set when --keep-build-dir


def build_romfs(
    project: str | Path,
    *,
    app: str | Path | None = None,
    output: str | Path | None = None,
    boards: list[str] | None = None,
    compile_py: bool = True,
    convert_models: bool = True,
    mpy_extra: list[str] | None = None,
    vela_extra: list[str] | None = None,
    stedgeai_extra: list[str] | None = None,
    vela_optimise: str = "Performance",
    stedgeai_optimization: int = 3,
    firmware: str | Path | None = None,
    allow_oversize: bool = False,
    keep_build_dir: bool = False,
    key_passphrase_file: str | Path | None = None,
    allow_dev_key: bool = False,
    publish_seq: int | None = None,
) -> list[BuildResult]:
    project = Path(project)
    try:
        p = load_project(project, firmware=firmware)  # verify=True: refuses on drift
    except ProjectError as e:
        raise BuildError(str(e), exit_code=e.exit_code) from None

    app_dir = Path(app) if app else project / "app"
    copro_dir = project / COPROCESSOR_APP
    out_dir = output_dir(project, output, BuildError)
    if p.config.ota:
        _warn_stale_device_lib(p)
    _warn_product_id_collisions(p.config)

    targets = _select_targets(p.targets, boards)
    if not targets:
        raise BuildError("no matching targets in this project")

    mpy_cmd = mpy.resolve_mpy_cross(p) if compile_py else None
    ota_signer = (_load_signer(p, app_dir, p.config.signing_key_id, require_role="ota",
                               key_passphrase_file=key_passphrase_file, allow_dev_key=allow_dev_key)
                  if p.config.ota else None)
    if ota_signer is not None:
        # The counter goes on the signer that signs the trailer, which is this one.
        ota_signer.publish_seq = checked_publish_seq(publish_seq, project)
        app_version, vendor = ota_signer.app_version, ota_signer.vendor
    else:
        settings = _read_settings(app_dir)
        app_version, vendor = settings.get("app_version"), str(settings.get("vendor", ""))

    ctx = ModelContext(
        sdk_home=p.sdk_home, vela_path=p.vela_path, stedgeai_path=p.stedgeai_path,
        vela_optimise=vela_optimise, stedgeai_optimization=stedgeai_optimization,
        vela_extra=list(vela_extra or []), stedgeai_extra=list(stedgeai_extra or []),
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    mains = [t for t in targets if t.role == "main"]
    coprocs = [t for t in targets if t.role != "main"]
    results = []
    # Coprocessors first: their plain romfs (built from app-coprocessor/) is what the
    # following main build nests into the runtime lib for sync() to write at runtime.
    for t in coprocs:
        results.append(_coprocessor_one(
            p, t, copro_dir, out_dir, ctx, mpy_cmd,
            convert_models=convert_models, mpy_extra=list(mpy_extra or []),
            allow_oversize=allow_oversize, keep_build_dir=keep_build_dir))
    for t in mains:
        if p.config.ota:
            _refuse_dropped_calls(app_dir, t.name)
            _refuse_dropped_imports(app_dir, t.name)
        inject = _runtime_inject(out_dir, t.name, [c for c in coprocs if c.name == t.name])
        results.append(_build_one(
            p, t, app_dir, out_dir, ctx, mpy_cmd, ota_signer, app_version, vendor,
            convert_models=convert_models, mpy_extra=list(mpy_extra or []),
            allow_oversize=allow_oversize, keep_build_dir=keep_build_dir, inject=inject))
    return results


def _refuse_dropped_imports(app_dir: Path, board: str) -> None:
    """Refuse an app that imports a module this board's OTA firmware does not freeze, and does
    not ship one of its own in ``app/lib/``.

    ``build firmware`` leaves some of the board's frozen drivers out (``ota_frozen_drops`` --
    the OpenMV Cam M4's ``rtsp``, ``mqtt`` and the add-on drivers) so the firmware fits. An app
    that needs one carries it in ``app/lib/``; one that imports it without would fail only on
    the camera, with an ImportError. Parsed, not grepped: a comment or a string that names the
    module is not an import."""
    import ast

    dropped = set(boards_mod.get_board(board).ota_frozen_drops.values())
    lib = app_dir / "lib"
    missing = {m for m in dropped
               if not any((lib / n).exists() for n in (m + ".py", m + ".mpy", m))}
    if not missing or not app_dir.is_dir():
        return
    hits: list[str] = []
    for f in sorted(app_dir.rglob("*.py")):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            continue                     # mpy-cross reports an unreadable or broken file
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top in missing:
                    hits.append("%s:%d: %s" % (f.relative_to(app_dir).as_posix(), node.lineno, top))
    if hits:
        raise BuildError(
            "%s's OTA firmware does not freeze %s -- left out so the firmware fits -- but the "
            "app imports it:\n  %s\nShip it in app/lib/: copy it from the firmware tree's "
            "scripts/libraries/" % (board, " or ".join(sorted({h.rsplit(": ", 1)[1] for h in hits})),
                                     "\n  ".join(hits)),
            exit_code=1)


def _refuse_dropped_calls(app_dir: Path, board: str) -> None:
    """Refuse an app that calls an image method this board's OTA firmware does not carry.

    ``build firmware`` turns some imlib features off on a board whose flash cannot hold an
    OTA firmware with them (``ota_firmware_drops`` in the board table -- the OpenMV Cam H7
    loses ``find_barcodes()`` and ``find_datamatrices()``, the H7 Plus
    ``find_datamatrices()``, the M4 ``lens_corr()``). A call to one of them would
    only fail on the camera, as an AttributeError at the moment the frame arrives; here it
    is a build error that names the file and line. Tokenized rather than grepped, so a
    mention in a comment or a string is not a call. What is refused is the method being
    looked up on an object (``img.lens_corr(...)``, or ``f = img.lens_corr``: the lookup is
    what raises on the camera). The app's own function of that name is not the image
    method, and neither is an attribute it assigns (``cfg.lens_corr = 1.8``). A line that
    ends in ``# openmv-ota: allow`` is let through: an app shared between boards that
    guards the call (``hasattr``, or by board) knows what it is doing."""
    import tokenize

    dropped = boards_mod.get_board(board).ota_firmware_drops
    if not dropped or not app_dir.is_dir():
        return
    methods = {m for names in dropped.values() for m in names.split()}   # one define, maybe several
    hits: list[str] = []
    for f in sorted(app_dir.rglob("*.py")):
        try:
            with tokenize.open(f) as fh:
                toks = list(tokenize.generate_tokens(fh.readline))
        except (OSError, SyntaxError, UnicodeDecodeError, tokenize.TokenError):
            continue                     # mpy-cross reports an unreadable or broken file
        allowed = {t.start[0] for t in toks
                   if t.type == tokenize.COMMENT and "openmv-ota: allow" in t.string}
        for i, tok in enumerate(toks[1:-1], 1):
            prev, nxt = toks[i - 1], toks[i + 1]
            if tok.type == tokenize.NAME and tok.string in methods \
                    and prev.type == tokenize.OP and prev.string == "." \
                    and not (nxt.type == tokenize.OP and nxt.string == "=") \
                    and tok.start[0] not in allowed:
                hits.append("%s:%d: %s()" % (f.relative_to(app_dir).as_posix(),
                                             tok.start[0], tok.string))
    if hits:
        raise BuildError(
            "%s's OTA firmware does not carry %s -- they are turned off so the firmware fits "
            "its flash -- but the app calls them:\n  %s"
            % (board, " or ".join("%s()" % m for m in sorted(methods)), "\n  ".join(hits))
            + "\n(a call the app guards itself: end the line with  # openmv-ota: allow)",
            exit_code=1)


def _select_targets(targets, boards):
    sel = list(targets)
    if boards:
        sel = [t for t in sel if t.name in boards]
    for t in sel:
        _reject_unsupported(t.name)
    return sel


def _reject_unsupported(name: str) -> None:
    """Refuse a retired board with its graceful message (the firmware crashes at boot)."""
    reason = boards_mod.unsupported_reason(name)
    if reason:
        raise BuildError("board %r is no longer supported: %s" % (name, reason), exit_code=1)


def _target_name(t) -> str:
    """Output basename. The main partition keeps the bare board name; a coprocessor
    partition is suffixed with its role (e.g. ``OPENMV_AE3-coprocessor``)."""
    return t.name if t.role == "main" else "%s-%s" % (t.name, t.role)


_DEVICE_LIB = Path(__file__).parent / "device" / "openmv_ota"


def _warn_stale_device_lib(p) -> None:
    """Warn when the project's scaffolded ``app/lib/openmv_ota`` differs from this
    tool's bundled device lib. The lib is the user's to edit -- but when the
    difference is a STALE SCAFFOLD (the tool moved; the copy did not), the device
    runs old code while everything else is new. On the bench that mismatch cost
    three debugging cycles before anyone thought to compare the copies."""
    lib = Path(p.root) / "app" / "lib" / "openmv_ota"
    if not lib.is_dir():
        return
    stale = [str(src.relative_to(_DEVICE_LIB))
             for src in sorted(_DEVICE_LIB.rglob("*.py"))
             if (lib / src.relative_to(_DEVICE_LIB)).exists()
             and (lib / src.relative_to(_DEVICE_LIB)).read_bytes() != src.read_bytes()]
    if stale:
        print("warning: app/lib/openmv_ota differs from this tool's bundled device lib "
              "(%s). Yours to edit on purpose -- but if this is a stale scaffold, "
              "`openmv-ota project lib update` brings it up to date." % ", ".join(stale),
              file=sys.stderr)


def _rollback_key(system_info: dict, signer) -> int:
    """What a camera running this image orders by -- the mirror of ``boot.rollback_key``.

    A ``product_id`` of 0 turns the cross-flash guard off, so such a camera can be moved
    between product lines and two products' version numbers say nothing about each other;
    it orders by the account's publish counter instead. Every other camera orders by the
    payload version, as it always has."""
    if int(system_info["product_id"]) == 0:
        return int(getattr(signer, "publish_seq", 0) or 0)
    return signer.payload_version


def _check_product_id(p, t, system_info: dict) -> None:
    """A product_id of 0 has to be something someone MEANT.

    It turns the device's cross-flash guard off for the life of the camera -- firmware is
    not replaced over the air, so the id baked in at manufacture is the one it has forever
    -- and that is a real capability, not an oversight: it is how stock hardware becomes a
    customer's unit after it ships. The same arrangement is what `platform` describes, and
    those cameras order their images by the account's publish counter, which only a
    platform project allocates. So the two go together, and 0 without it is a mistake the
    build refuses rather than warns about."""
    if system_info["product_id"] != 0:
        return
    if not p.config.platform:
        raise BuildError(
            "%s has product_id 0, which turns the cross-flash guard off for the life of "
            "every camera built from it -- firmware is not replaced over the air, so that "
            "id is permanent. Set a real product_id under [targets.%s], or set `platform = "
            "true` under [ota] if you meant it: a fleet whose cameras move between product "
            "lines." % (t.name, t.name), exit_code=1)
    print("note: %s builds with product_id 0 -- the cross-flash guard is off and these "
          "cameras order images by the account's publish counter" % t.name, file=sys.stderr)


def _build_body(p, t, app_dir, ctx, mpy_cmd, app_version, vendor, *, convert_models, mpy_extra,
                inject=None, dev=False):
    """Stage + compile + convert + system.json + pack. Returns ``(body, system_info,
    tmp_dir)``; the caller is responsible for removing ``tmp_dir``. ``inject(stage)``,
    if given, runs right after staging (before compile) -- used by a main build to nest
    the coprocessor romfs into the staged runtime lib."""
    tmp = Path(tempfile.mkdtemp(prefix="openmv-ota-build-"))
    stage = stage_app(app_dir, tmp / "app")
    if inject is not None:
        inject(stage)

    if mpy_cmd is not None:
        for src in iter_files(stage, (".py",)):
            # The OTA installer ships in the runtime lib's data/ as *source*: install()
            # reads + exec()s it into RAM (it can't run from the slot it's erasing), so
            # it must survive as .py, not be compiled to .mpy.
            if src.parent.name == "data" and src.parent.parent.name == "openmv_ota":
                continue
            # The app entry point must survive as main.py: the firmware auto-runs it with
            # pyexec_file_if_exists("main.py") from the mounted slot (cwd = the romfs), and
            # that looks for main.py by name -- a compiled main.mpy would never launch, so
            # the app (and its OTA confirm) would never run on a real boot.
            if src.parent == stage and src.name == "main.py":
                continue
            mpy.compile_py(mpy_cmd, t.mpy_args + mpy_extra, src, src.with_suffix(".mpy"))
            src.unlink()

    if convert_models and t.npu:
        for model in iter_files(stage, MODEL_SUFFIXES):
            data = convert_model(t, ctx, model)
            if data is not None:
                model.write_bytes(data)

    # The read-only system.json (board identity + provenance) goes into the staged
    # app, so every image - OTA or not - carries it at /rom/system.json.
    system_info = _build_system_info(p, t, app_version, vendor, dev=dev)
    (stage / "system.json").write_text(
        json.dumps(system_info, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    body = build_image(str(stage), t.alignment_rules)
    return body, system_info, tmp


def _partition_name(t) -> str:
    """Human name of a target's partition (e.g. 'High Efficiency Core')."""
    return boards_mod.get_board(t.name).partition(t.partition_index).name


def _runtime_inject(out_dir, board, copro_targets):
    """An ``inject(stage)`` for a *main* build: nest the board's coprocessor romfs into
    the staged runtime lib (``lib/openmv_ota/data/``) and write its sync() manifest, or
    strip that ``data/`` when the board has no coprocessor (so the on-device sync()
    finds nothing -- important when one app/ serves both a coprocessor and a plain
    board). A no-op for a non-OTA project (no runtime lib staged)."""
    def inject(stage):
        lib = stage / "lib" / "openmv_ota"
        if not lib.is_dir():
            return                                   # not an OTA project
        data = lib / "data"
        installer = data / "installer.py"
        if installer.exists():
            # The installer ships as SOURCE (exec'd into RAM on-device), so its repo
            # comments would otherwise ship too -- ~70% of the file. Strip at pack
            # time: same code, a third of the flash and install-time RAM.
            from .pystrip import strip_python_source
            installer.write_text(strip_python_source(installer.read_text(encoding="utf-8")),
                                 encoding="utf-8")
        if boards_mod.get_board(board).ota_runtime_drops_network:
            # This board's firmware has no `ssl`, so the runtime's polling stack can never
            # run on it. Ship it and the bytecode still costs heap at import -- which on the
            # F427 is the whole margin (it installs a ~31 KB image with ~650 bytes spare, and
            # losing that leaves the romfs erased and the board with no app). Cut it.
            from .pystrip import drop_network_runtime
            init = lib / "__init__.py"
            before = init.read_text(encoding="utf-8")
            init.write_text(drop_network_runtime(before), encoding="utf-8")
        if not copro_targets:
            # Plain board: drop only the coprocessor resource (nothing to sync) -- keep
            # installer.py, which every OTA image needs (the trust store rides in the
            # firmware; a data/ca.pem here is a project's deliberate override).
            (data / "coprocessor.romfs").unlink(missing_ok=True)
            (data / "resources.json").unlink(missing_ok=True)
            return
        data.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out_dir / ("%s-coprocessor-romfs.img" % board), data / "coprocessor.romfs")
        entries = [{"file": "coprocessor.romfs", "handler": "partition",
                    "partition": c.partition_index, "name": _partition_name(c)}
                   for c in copro_targets]
        (data / "resources.json").write_text(json.dumps(entries, indent=2) + "\n",
                                             encoding="utf-8")
    return inject


def _coprocessor_one(p, t, copro_dir, out_dir, ctx, mpy_cmd, *,
                     convert_models, mpy_extra, allow_oversize, keep_build_dir) -> BuildResult:
    """A coprocessor partition is never OTA: build a plain romfs that fills the whole
    partition, from ``app-coprocessor/`` (its own version/vendor, no signing). This is
    the image the main core writes into the helper core's slot."""
    settings = _read_settings(copro_dir)
    return _build_one(
        p, t, copro_dir, out_dir, ctx, mpy_cmd, None,
        settings.get("app_version"), str(settings.get("vendor", "")),
        convert_models=convert_models, mpy_extra=mpy_extra,
        allow_oversize=allow_oversize, keep_build_dir=keep_build_dir)


def _build_one(p, t, app_dir, out_dir, ctx, mpy_cmd, ota_signer, app_version, vendor, *,
               convert_models, mpy_extra, allow_oversize, keep_build_dir, inject=None) -> BuildResult:
    body, system_info, tmp = _build_body(p, t, app_dir, ctx, mpy_cmd, app_version, vendor,
                                         convert_models=convert_models, mpy_extra=mpy_extra,
                                         inject=inject,
                                         dev=bool(ota_signer and ota_signer.backend.is_dev_key))
    try:
        capacity, bound = _capacity(p, t)
        # The slot image: the filesystem, plus the firmware on a board with a boot stub.
        image, comps = _pack_firmware(p, t, out_dir, body) if ota_signer is not None else (body, [])
        if len(image) > capacity and not allow_oversize:
            raise BuildError(
                "%s image is %d bytes but the %s holds %d (%d over); pass --allow-oversize"
                % (t.name, len(image), bound, capacity, len(image) - capacity), exit_code=1)

        name = _target_name(t)
        if ota_signer is not None:
            from openmv_ota.ota import bundle
            _check_product_id(p, t, system_info)
            trailer_bytes = _build_trailer(ota_signer, p, body, system_info, comps)
            out_path = out_dir / (name + "-romfs.zip")  # image + trailer, one file
            bundle.write_bundle(out_path, image, trailer_bytes)
        else:
            out_path = out_dir / (name + "-romfs.img")  # just the ROMFS body
            out_path.write_bytes(body)

        return BuildResult(t.name, t.partition_index, out_path, len(body), capacity,
                           bound=bound, ota=ota_signer is not None,
                           build_dir=tmp if keep_build_dir else None)
    finally:
        if not keep_build_dir:
            shutil.rmtree(tmp, ignore_errors=True)


# --- provisioning image (both slots, factory-signed) ------------------------

def build_factory_romfs(
    project: str | Path,
    *,
    app: str | Path | None = None,
    output: str | Path | None = None,
    boards: list[str] | None = None,
    compile_py: bool = True,
    convert_models: bool = True,
    mpy_extra: list[str] | None = None,
    vela_extra: list[str] | None = None,
    stedgeai_extra: list[str] | None = None,
    vela_optimise: str = "Performance",
    stedgeai_optimization: int = 3,
    firmware: str | Path | None = None,
    factory_key: int | None = None,
    keep_build_dir: bool = False,
    no_account: bool = False,
    key_passphrase_file: str | Path | None = None,
    allow_dev_key: bool = False,
    publish_seq: int | None = None,
) -> list[BuildResult]:
    """Compose the PROVISIONING ROMFS partition image per target -- the image flashed at
    manufacture. Under A/B that is the SAME factory-signed image written into both slots with
    different install counters, so the device is fallback-capable from its first boot; under
    single-image it is one slot spanning the partition. One ``<board>-factory-romfs.img`` per
    main partition. Coprocessor partitions have no slot/trial concept, so they get the same
    plain ``<board>-coprocessor-romfs.img`` as a regular build -- the image the main core
    writes into the helper slot.

    ``no_account`` silences the accountless warning. It used to be a required opt-out, because
    the golden slot was permanent and an accountless golden was baked for the life of the
    device; with both slots updatable an account can be introduced by a later release."""
    from openmv_ota.ota.keys import FACTORY_KEY_ID_BASE

    project = Path(project)
    try:
        p = load_project(project, firmware=firmware)
    except ProjectError as e:
        raise BuildError(str(e), exit_code=e.exit_code) from None
    if not p.config.ota:
        raise BuildError("factory-romfs needs an OTA project (create with "
                         "`openmv-ota project new --ota`)", exit_code=1)
    if p.config.platform and not publish_seq:
        # The factory image SEEDS the floor a camera orders by. For a platform camera that is
        # the publish counter: signed as 0 it seeded a floor of 0, and a camera fresh from the
        # line took any release the account had ever published, the oldest included.
        raise BuildError(
            "this project sets `platform`, so the factory image takes the account's next "
            "publish counter from the server -- log in (`openmv-ota client login`) and build "
            "again. It is the floor a new camera starts from: without one, nothing the "
            "account ever published is too old for it.", exit_code=1)
    if not p.config.account_id and not no_account:
        # v1 made this an ERROR because the golden slot was permanent: an accountless golden
        # was burned for the life of the device and would strand it on fallback. Under A/B no
        # slot is permanent -- both are updatable, and an account can be introduced by a later
        # release -- so the hard gate is no longer honest. It stays a loud warning, because
        # shipping without an account is still a decision worth making deliberately.
        print("warning: no account_id set. Both slots are updatable, so this can be fixed by a "
              "later release, but every device you ship until then is accountless. Set "
              "[product].account_id in openmv-ota.toml, or pass --no-account to silence this.",
              file=sys.stderr)

    app_dir = Path(app) if app else project / "app"
    copro_dir = project / COPROCESSOR_APP
    out_dir = output_dir(project, output, BuildError)
    _warn_product_id_collisions(p.config)

    targets = _select_targets(p.targets, boards)
    if not targets:
        raise BuildError("no matching targets in this project")

    mpy_cmd = mpy.resolve_mpy_cross(p) if compile_py else None
    key_id = factory_key if factory_key is not None else FACTORY_KEY_ID_BASE
    signer = _load_signer(p, app_dir, key_id, require_role="factory",
                          key_passphrase_file=key_passphrase_file, allow_dev_key=allow_dev_key)
    signer.publish_seq = checked_publish_seq(publish_seq, project)
    ctx = ModelContext(
        sdk_home=p.sdk_home, vela_path=p.vela_path, stedgeai_path=p.stedgeai_path,
        vela_optimise=vela_optimise, stedgeai_optimization=stedgeai_optimization,
        vela_extra=list(vela_extra or []), stedgeai_extra=list(stedgeai_extra or []),
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    mains = [t for t in targets if t.role == "main"]
    coprocs = [t for t in targets if t.role != "main"]
    results = []
    for t in coprocs:  # plain romfs first; the main factory image nests it (same bytes)
        results.append(_coprocessor_one(
            p, t, copro_dir, out_dir, ctx, mpy_cmd,
            convert_models=convert_models, mpy_extra=list(mpy_extra or []),
            allow_oversize=False, keep_build_dir=keep_build_dir))
    main_names = {t.name for t in mains}
    for t in mains:
        inject = _runtime_inject(out_dir, t.name, [c for c in coprocs if c.name == t.name])
        results.append(_factory_one(
            p, t, app_dir, out_dir, ctx, mpy_cmd, signer,
            signer.app_version, signer.vendor, convert_models=convert_models,
            mpy_extra=list(mpy_extra or []), keep_build_dir=keep_build_dir, inject=inject,
            key_passphrase_file=key_passphrase_file))
    _record_goldens(p.root, [r for r in results if r.target in main_names], signer)
    return results


def _record_goldens(root: Path, results, signer) -> None:
    """Record each main board's factory image in the ledger so ``build ota-romfs`` can
    resolve a default delta base automatically (the factory image, which a device keeps
    until its updates overwrite it)."""
    from openmv_ota.project import ledger

    for r in results:
        rel = r.output.relative_to(root) if _under(r.output, root) else r.output
        ledger.record_golden(
            root, r.target, version=signer.app_version,
            payload_version=signer.payload_version,
            sha256=hashlib.sha256(r.output.read_bytes()).hexdigest(), path=str(rel))


def _under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _compose_slot(body: bytes, pad: int, status_sector: bytes,
                  trailer_bytes: bytes, block: int, slot_size: int) -> bytes:
    """One slot: ``body || 0xFF pad || status || trailer`` == slot_size
    (the two control sectors are the last two blocks)."""
    trailer_block = trailer_bytes + b"\xff" * (block - len(trailer_bytes))
    slot = body + b"\xff" * pad + status_sector + trailer_block
    if len(slot) != slot_size:       # an explicit check: `assert` vanishes under python -O
        raise ValueError("composed slot is %d bytes, not %d" % (len(slot), slot_size))
    return slot


def provision_slots(partition_size: int, erase_size: int, single_image: bool = False):
    """The slots a provisioning image lays down, in image order: ``[(size, counter), ...]``.

    A/B writes the SAME image into both slots with different install counters, so a device is
    fallback-capable from its very first boot rather than after its first successful update.
    Slot A gets the higher counter, which makes it the one that boots and makes B the target of
    the first update -- decided by exactly the rule that decides every later update, not by a
    factory-only special case. SINGLE lays down one slot spanning the partition."""
    mode = geometry.resolve_mode(partition_size, erase_size, single_image)
    if mode == geometry.SINGLE:
        return [(partition_size, 1)]
    slot = geometry.front_size(partition_size, erase_size)
    return [(slot, 2), (slot, 1)]        # EQUAL sizes: one OTA image must fit either slot


def _factory_one(p, t, app_dir, out_dir, ctx, mpy_cmd, signer, app_version, vendor, *,
                 convert_models, mpy_extra, keep_build_dir, inject=None,
                 key_passphrase_file=None) -> BuildResult:
    from openmv_ota.ota import status

    body, system_info, tmp = _build_body(p, t, app_dir, ctx, mpy_cmd, app_version, vendor,
                                         convert_models=convert_models, mpy_extra=mpy_extra,
                                         inject=inject, dev=signer.backend.is_dev_key)
    try:
        # CONTROL sectors are always control_block()-sized (4 KiB), never the erase
        # block: on a one-big-sector board (an F427's 128 KiB internal sectors) sizing
        # them to the erase block composed 4x128 KiB of "control" into a 128 KiB slot.
        # Invisible on external-NOR boards, whose erase block IS 4 KiB.
        block = geometry.control_block()
        overhead = geometry.slot_overhead(t.erase_size)
        slots = provision_slots(t.partition_size, t.erase_size, p.config.single_image)
        smallest = min(size for size, _counter in slots) - overhead
        image, comps = _pack_firmware(p, t, out_dir, body)  # the slot carries the firmware
        if len(image) > smallest:   # the smaller slot bounds it
            raise BuildError(
                "%s image is %d bytes but a slot holds %d (%d over)"
                % (t.name, len(image), smallest, len(image) - smallest), exit_code=1)
        _check_product_id(p, t, system_info)
        # Both slots ship CONFIRMED: they have nothing to prove, having never been trialed.
        # There is no golden shape and no golden slot -- the difference between the two is one
        # number, the install counter, and after the first update they are just two images with
        # two counters. That is the whole point of dropping the factory special case: the device
        # runs one code path from provisioning onward.
        factory = b""
        for size, counter in slots:
            pad = size - overhead - len(image)
            # the status sector ships CONFIRMED + the counter + the anti-rollback floor
            # seeded at what the factory image orders by (the device can never be
            # downgraded below it; confirm() raises it as updates are kept)
            factory += _compose_slot(
                image, pad,
                status.build_status_sector(block, pending=False, tried=False, confirmed=True,
                                           counter=counter, stride=t.control_stride,
                                           floor_key=_rollback_key(system_info, signer),
                                           epoch=_signer_epoch(signer)),
                _build_trailer(signer, p, body, system_info, comps), block, size)

        name = _target_name(t)
        out_path = out_dir / (name + "-factory-romfs.img")
        out_path.write_bytes(factory)

        # THE PUBLISHABLE FORM OF THE FACTORY BYTES -- build/factory/<board>-ota.img.gz +
        # a manifest signed with the same factory key. A factory-fresh fleet's first delta
        # base is exactly this body, and the server-driven base machinery (`client release
        # bases --fleet`) only knows STORED RELEASES -- so publish this pair right after
        # manufacture (`client release publish . -b <board> -o build/factory`) and the fleet's
        # first OTA can be a delta. Rendered here from the very bytes just composed, so
        # the published base can never drift from the flashed one.

        from openmv_ota.ota.manifest import Manifest, pack_manifest, signed_region
        from openmv_ota.ota.trailer import parse_trailer

        pub_dir = out_dir / "factory"
        pub_dir.mkdir(parents=True, exist_ok=True)
        size0, _counter0 = slots[0]
        pad0 = size0 - overhead - len(image)
        trailer0 = _build_trailer(signer, p, body, system_info, comps)
        dl = _compose_slot(image, pad0, b"\xff" * block, trailer0, block, size0)
        wbits = _image_wbits(t.name, size0 == t.partition_size)
        gz = _gz(dl, wbits)
        img_path = pub_dir / (name + "-ota.img.gz")
        img_path.write_bytes(gz)
        reps = [{"format": "full", "url": img_path.name, "size": len(gz)}]
        if wbits:
            reps[0]["wbits"] = wbits
        # Published like any other release, so encrypted like any other release: these
        # are the bytes a factory-fresh fleet's first delta is built against, and they
        # sit in the same bucket behind the same URL as everything else.
        _encrypt_rep(reps[0], gz, img_path, _payload_keys_for(p, t.name, key_passphrase_file),
                     **_release_sealing(p, name))
        m = Manifest(body=_manifest_body(p, parse_trailer(trailer0), dl, reps),
                     certificate=signer.certificate, sig_alg=signer.sig_alg)
        m.signature = signer.backend.sign(signed_region(m))
        (pub_dir / (name + "-manifest.bin")).write_bytes(pack_manifest(m))

        return BuildResult(t.name, t.partition_index, out_path, len(body), smallest,
                           bound="factory slot", ota=True,
                           build_dir=tmp if keep_build_dir else None)
    finally:
        if not keep_build_dir:
            shutil.rmtree(tmp, ignore_errors=True)


def _gzip_small(data: bytes, wbits: int) -> bytes:
    """A gzip container holding a deflate stream with a SMALL window (2**wbits), for
    small-heap devices: DeflateIO's inflate window is 2**wbits bytes of RAM, and the
    default 32 KiB (wbits 15) does not fit a classic's ~40 KB heap. The gzip header
    does not carry the window size, so the manifest records ``wbits`` and the
    installer passes it through. Any host gzip reads this fine (a smaller window is
    always valid); ``mtime=0`` for reproducibility, like gzip.compress."""
    import struct
    import zlib
    co = zlib.compressobj(9, zlib.DEFLATED, -wbits)
    deflated = co.compress(data) + co.flush()
    return (b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff" + deflated
            + struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data) & 0xFFFFFFFF))


# --- OTA download image (the gzipped slot-sized image a server hosts) --------

SINGLE_WBITS = 10     # 1 KiB inflate window. A classic's heap after the app + runtime lib has
#                        ~13 KB free in holes, none large: on the OpenMV Cam M7 4 KiB fitted by
#                        ~100 bytes, then 2 KiB by 8 blocks -- its largest hole at the window's
#                        allocation was 2176 bytes, and 1984 once the device library grew by a
#                        few dozen bytes (MemoryError before the erase, every run). 1 KiB fits
#                        any of four holes there. It costs the M7's image 6% (56.8 -> 60.3 KB).


def _image_wbits(board: str, single: bool) -> int | None:
    """The inflate window (2**wbits) a board's images and deltas are compressed for, or None
    for deflate's default 32 KiB: SINGLE_WBITS on a single-image board, else the board's
    ``inflate_wbits``. The Nicla Vision's: 4 KiB. Its heap has 250 KB free at install time
    and still, now and then, no 32 KiB run -- DeflateIO's window then failed to allocate
    (MemoryError allocating 32768 bytes, both attempts) and the install fell back to the
    other slot. 4 KiB cost its 2 MiB image 0.5% and its deltas some tens of bytes."""
    return SINGLE_WBITS if single else boards_mod.get_board(board).inflate_wbits


def _gz(data: bytes, wbits: int | None) -> bytes:
    """``data`` gzipped for an inflate window of 2**wbits (None: the default 32 KiB)."""
    if wbits:
        return _gzip_small(data, wbits)
    import gzip
    return gzip.compress(data, mtime=0)                # mtime=0: reproducible artifact


@dataclass
class OtaImageResult:
    target: str
    partition_index: int
    output: Path        # <board>-ota.img.gz
    image_size: int     # the full slot-sized image (uncompressed)
    gz_size: int        # the gzipped artifact actually written
    wbits: int | None = None   # small inflate window used (SINGLE mode); None = default 32 KiB


def build_ota_image(
    project: str | Path,
    *,
    output: str | Path | None = None,
    boards: list[str] | None = None,
    firmware: str | Path | None = None,
) -> list[OtaImageResult]:
    """Assemble the gzipped slot-sized OTA *download* image(s) from already-built
    bundles -- the artifact a server (e.g. Cloudflare R2) hosts for the device
    ``install()`` to stream in. For each OTA main target it reads the
    ``<board>-romfs.zip`` bundle, lays the body + signed trailer into a full slot-sized
    image (blank control sectors -- the installer stamps the counter and arms PENDING last,
    after verifying the write), gzips it, and writes ``<board>-ota.img.gz``. ONE image serves
    either slot, which is why the two A/B slots are built the same size. The gzip collapses the slot's
    0xFF gap to almost nothing, so the artifact is ~body-sized regardless of slot size.

    The signed body+trailer (the bundle) stay the source of truth; this image is a pure,
    regenerable rendering of them for one slot geometry. Run ``build romfs`` first."""

    from openmv_ota.ota import bundle
    from openmv_ota.ota.errors import OtaError

    project = Path(project)
    try:
        p = load_project(project, firmware=firmware)
    except ProjectError as e:
        raise BuildError(str(e), exit_code=e.exit_code) from None
    if not p.config.ota:
        raise BuildError("ota-image needs an OTA project (create with "
                         "`openmv-ota project new --ota`)", exit_code=1)

    out_dir = output_dir(project, output, BuildError)
    targets = [t for t in _select_targets(p.targets, boards) if t.role == "main"]
    if not targets:
        raise BuildError("no matching main targets in this project")

    results = []
    for t in targets:
        bundle_path = out_dir / (_target_name(t) + "-romfs.zip")
        if not bundle_path.exists():
            raise BuildError("%s not found - run `openmv-ota build romfs` first"
                             % bundle_path, exit_code=1)
        try:
            body, trailer_bytes = bundle.read_bundle(bundle_path)
        except OtaError as e:
            raise BuildError(str(e), exit_code=1) from None

        # MODE-AWARE, like _capacity(): front_size is an A/B concept and is 0 in
        # SINGLE mode, where the one slot spans the partition. The control block is
        # always 4 KiB (see the factory composer).
        block = geometry.control_block()
        if geometry.resolve_mode(t.partition_size, t.erase_size,
                                 p.config.single_image) == geometry.SINGLE:
            slot_size = t.partition_size
        else:
            slot_size = t.front_size
        slot_cap = slot_size - geometry.slot_overhead(t.erase_size)
        if len(body) > slot_cap:
            raise BuildError(
                "%s body is %d bytes but a slot holds %d (rebuild within capacity)"
                % (t.name, len(body), slot_cap), exit_code=1)

        # A full slot, the status sector blank (0xFF): the installer writes this 1:1, then
        # seeds the carried floor, stamps the install counter and arms PENDING. The floor is
        # device state, carried forward from what the device already had -- an image cannot
        # know it.
        image = _compose_slot(body, slot_cap - len(body), b"\xff" * block,
                              trailer_bytes, block, slot_size)
        # A small-heap board's images use a small inflate window (_image_wbits), recorded in
        # the manifest so the device allocates the same.
        wbits = _image_wbits(t.name, slot_size == t.partition_size)
        gz = _gz(image, wbits)
        out_path = out_dir / (_target_name(t) + "-ota.img.gz")
        out_path.write_bytes(gz)
        results.append(OtaImageResult(t.name, t.partition_index, out_path,
                                      len(image), len(gz), wbits=wbits))
    return results


# --- signed update manifest (the descriptor the device fetches first) --------

@dataclass
class OtaManifestResult:
    target: str
    partition_index: int
    output: Path        # <board>-manifest.bin
    manifest_size: int
    key_id: int


@dataclass
class OtaDeltaResult:
    output: Path        # <name>.delta.gz
    patch_size: int     # the raw OCDL patch
    gz_size: int        # the gzipped artifact written
    target_size: int    # the reconstructed image size


def _gunzip(data: bytes, path: Path) -> bytes:
    """``data``, read from ``path``, inflated to a bound (see :mod:`openmv_ota.ota.gunzip`)."""
    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.gunzip import gunzip
    try:
        return gunzip(data)
    except OtaError as e:
        raise BuildError("%s: %s" % (path, e), exit_code=1) from None


def _read_maybe_gz(path: Path) -> bytes:
    """Read an image file, transparently gunzipping a ``.gz`` (or gzip-magic) file."""
    data = path.read_bytes()
    if path.suffix == ".gz" or data[:2] == b"\x1f\x8b":
        return _gunzip(data, path)
    return data


def _delta_bytes(base_bytes: bytes, target_bytes: bytes) -> bytes:
    """make_delta + self-check (the patch must reconstruct ``target`` exactly), raising
    BuildError on failure. Shared by ``build_delta`` and ``build_ota_romfs``."""
    from openmv_ota.ota.delta import apply_delta, make_delta
    from openmv_ota.ota.errors import OtaError

    patch = make_delta(base_bytes, target_bytes)
    try:
        if apply_delta(base_bytes, patch) != target_bytes:
            raise BuildError("delta self-check failed: patch does not reconstruct target",
                             exit_code=1)
    except OtaError as e:
        raise BuildError("delta self-check failed: %s" % e, exit_code=1) from None
    return patch


def build_delta(base: str | Path, target: str | Path,
                output: str | Path) -> OtaDeltaResult:
    """Build a gzipped OCDL delta that reconstructs ``target`` from ``base`` (each a raw or
    ``.gz`` image). ``base`` is the image the device is running -- slot B's bytes (the second
    half of its ``factory-romfs.img``); ``target`` is the new slot image (the new
    ``ota.img.gz``). Self-checked: the patch is applied back and must reproduce ``target``
    exactly before it's written, so a published delta always reconstructs its image."""
    import gzip

    target_bytes = _read_maybe_gz(Path(target))
    patch = _delta_bytes(_read_maybe_gz(Path(base)), target_bytes)
    gz = gzip.compress(patch, mtime=0)
    out = Path(output)
    out.write_bytes(gz)
    return OtaDeltaResult(out, len(patch), len(gz), len(target_bytes))


# What a device downloads is ciphertext (see openmv_ota.ota.payload). The plaintext
# artifact stays on the build machine -- `build manifest` reads it, and the maker
# built it from their own source anyway -- and the ".enc" beside it is the one that
# is published. Naming it apart from the .gz keeps a file that is not a gzip from
# being called one, and makes a second `build manifest` run encrypt the image again
# rather than encrypt its own ciphertext.
ENC_SUFFIX = ".enc"


def _payload_keys_for(p, board: str, key_passphrase_file) -> dict:
    """This board's payload keys -- the ones its firmware was built with."""
    from openmv_ota.project import passphrase as passphrase_mod
    from openmv_ota.project import payload_keys as payload_mod

    try:
        phrase, _ = passphrase_mod.resolve_passphrase(p.root, passphrase_file=key_passphrase_file)
        private = ProjectPaths(p.root).private_keys_dir
        payload_mod.ensure_boards(private, [board], phrase)
        return payload_mod.read(private, phrase)[board]
    except ProjectError as e:
        raise BuildError(str(e), exit_code=e.exit_code) from None


def _release_sealing(p, release: str) -> dict:
    """For a project encrypted for each camera, one release's ``content_key`` and its seal to
    keykeeper (``encrypt_artifact`` keyword arguments, shared by every representation of the
    release); for any other project, nothing. Sealed with the account and every desk key the
    project has: keykeeper wraps the key only for cameras those desks registered to it."""
    if not p.config.per_camera_encryption:
        return {}
    from openmv_ota.ota import lockbox, payload
    from openmv_ota.project import desk_keys, keykeeper_pins

    try:
        gen = keykeeper_pins.sealing_generation(p.root, p.config.keykeeper_pin)
        desks = [e.to_dict() for e in desk_keys.read(p.root)]
        key = payload.new_key()
        sealed = lockbox.seal_release(key, account=p.config.account_id, desks=desks,
                                      keykeeper_public=gen.seal, key_id=gen.key_id,
                                      release=release)
    except ProjectError as e:
        raise BuildError(str(e), exit_code=e.exit_code) from None
    except lockbox.LockboxError as e:
        raise BuildError("per-camera encryption: %s" % e, exit_code=1) from None
    return {"content_key": key, "sealed": sealed}


def _encrypt_rep(rep: dict, data: bytes, path: Path, board_keys: dict, **sealing) -> Path:
    """Encrypt one representation's artifact in place in the manifest: write the
    ciphertext beside the plaintext, and point the (about to be signed) rep at it.

    ``size`` becomes the ciphertext's, because that is what a device downloads and
    what it is choosing the cheapest transport by. The plaintext length lives in the
    ``enc`` block, which is how the device knows where the artifact ends."""
    from openmv_ota.ota import payload

    ciphertext, enc = payload.encrypt_artifact(data, board_keys, **sealing)
    out = path.with_name(path.name + ENC_SUFFIX)
    out.write_bytes(ciphertext)
    rep["url"] = rep["url"] + ENC_SUFFIX
    rep["size"] = len(ciphertext)
    rep["enc"] = enc
    return out


def _manifest_body(p, tr, image: bytes, reps: list[dict]) -> dict:
    """The manifest's signed body dict for ``image`` (the decompressed download image),
    identity bound from its trailer ``tr``. Shared by ``build_manifest`` and the factory
    build's publishable pair, so the two can never drift on a field."""
    from openmv_ota.ota import slot_crypt
    from openmv_ota.ota.manifest import SCHEMA
    from openmv_ota.ota.version import decode_app_version

    return {
        "schema": SCHEMA,
        "product_id": tr.product_id,
        "account_id": tr.meta.get("account_id", ""),   # rides in the trailer's JSON meta, not the binary header
        "dev": tr.meta.get("dev", False),              # dev-signed provenance (visibility only)
        "product": tr.meta.get("product", p.config.name),
        "version": decode_app_version(tr.payload_version),
        "payload_version": tr.payload_version,
        # From the trailer, so the manifest cannot disagree with the image it describes.
        # The installer vets from HERE -- before it has ever seen a trailer -- so the number
        # a PRODUCT_ID 0 camera orders by has to be in both.
        "publish_seq": tr.publish_seq,
        "min_platform_version": 0,   # a v4 slot carries its own firmware; nothing to require
        # The oldest boot stub that can install this image (0 = no stub involved). A stub never
        # updates itself, so the fleet carries mixed versions forever: the server declines to
        # offer this release to a camera whose stub is older, and the camera refuses it before
        # any download if offered anyway -- the same number the stub itself checks on boot.
        "min_stub": tr.min_stub,
        "size": len(image),
        "sha256": hashlib.sha256(image).hexdigest(),
        # The slot cipher's inputs, on a board whose stub keeps the slots encrypted: the
        # installer derives the keystream from these before the first body byte is written
        # (the trailer, which also names them, arrives last). Harmless to every other board.
        "trailer_sha256": slot_crypt.trailer_sha256(tr).hex(),
        "crypt_size": slot_crypt.crypt_size(tr),
        "representations": reps,
    }


def build_manifest(
    project: str | Path,
    *,
    url_base: str | None = None,
    output: str | Path | None = None,
    app: str | Path | None = None,
    boards: list[str] | None = None,
    firmware: str | Path | None = None,
    deltas: list | None = None,
    key_passphrase_file: str | Path | None = None,
    allow_dev_key: bool = False,
) -> list[OtaManifestResult]:
    """Build + sign an update manifest per OTA main target from the already-built
    ``<board>-ota.img.gz`` artifacts -- the descriptor a device's ``install()`` fetches
    *before* it downloads/erases. Each manifest names the reconstructed image's size +
    sha256 and the representations that produce it (the full image; an ``ocdl`` delta when
    ``delta`` is given), and binds product_id / payload_version / min_platform from the image's
    own signed trailer. A manifest may carry SEVERAL deltas, one per base version -- the
    device picks the one whose base matches the release it is running, which under A/B varies
    across a fleet mid-rollout. Signed with the project's OTA key, exactly like the image.
    Representation URLs are **relative filenames by default** (resolved on-device against the
    manifest's own URL, so the signed manifest is host-portable); pass ``url_base`` (an
    absolute ``https://`` dir) to pin absolute URLs instead. The image must be rendered
    first (``build ota-romfs`` does that, then calls here). Pass ``deltas`` (a list of
    ``(path, base_version, base_body_sha256)``) to add delta reps -- the base sha names the
    exact bytes the patch applies against, and the device refuses a delta without it."""
    from openmv_ota.ota import bundle
    from openmv_ota.ota.delta import target_size as delta_target_size
    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.manifest import DELTA_FORMAT, Manifest, pack_manifest, signed_region
    from openmv_ota.ota.trailer import parse_trailer
    from openmv_ota.ota.version import encode_app_version

    if url_base and not url_base.startswith("https://"):
        raise BuildError("manifest --url-base must be an absolute https:// URL", exit_code=1)
    delta_list = list(deltas or [])
    _base = url_base.rstrip("/") if url_base else None

    def _rep_url(name):
        return ("%s/%s" % (_base, name)) if _base else name

    project = Path(project)
    try:
        p = load_project(project, firmware=firmware)
    except ProjectError as e:
        raise BuildError(str(e), exit_code=e.exit_code) from None
    if not p.config.ota:
        raise BuildError("manifest needs an OTA project (create with "
                         "`openmv-ota project new --ota`)", exit_code=1)

    app_dir = Path(app) if app else project / "app"
    signer = _load_signer(p, app_dir, p.config.signing_key_id, require_role="ota",
                          key_passphrase_file=key_passphrase_file, allow_dev_key=allow_dev_key)

    out_dir = output_dir(project, output, BuildError)
    targets = [t for t in _select_targets(p.targets, boards) if t.role == "main"]
    if not targets:
        raise BuildError("no matching main targets in this project")
    if delta_list and len(targets) > 1:
        raise BuildError("manifest --delta applies to one board - select it with --board",
                         exit_code=1)

    results = []
    for t in targets:
        name = _target_name(t)
        img_path = out_dir / (name + "-ota.img.gz")
        if not img_path.exists():
            raise BuildError("%s not found - run `openmv-ota build ota-romfs` first"
                             % img_path, exit_code=1)
        image = _gunzip(img_path.read_bytes(), img_path)

        try:
            _body, trailer_bytes = bundle.read_bundle(out_dir / (name + "-romfs.zip"))
            tr = parse_trailer(trailer_bytes)
        except OtaError as e:
            raise BuildError(str(e), exit_code=1) from None

        board_keys = _payload_keys_for(p, t.name, key_passphrase_file)
        reps = [{"format": "full", "url": _rep_url(img_path.name),
                 "size": img_path.stat().st_size}]
        sealing = _release_sealing(p, name)      # one key for every representation
        _encrypt_rep(reps[0], img_path.read_bytes(), img_path, board_keys, **sealing)
        # A small-heap device inflates with a SMALL window (the renderer compressed with
        # the same one -- see _image_wbits); the signed manifest is how the device learns
        # the size, since a gzip header does not carry it.
        wbits = _image_wbits(t.name, geometry.resolve_mode(
            t.partition_size, t.erase_size, p.config.single_image) == geometry.SINGLE)
        if wbits:
            reps[0]["wbits"] = wbits
        for entry in delta_list:
            delta_path, base_version, base_body_sha = Path(entry[0]), entry[1], entry[2]
            patch = _read_maybe_gz(delta_path)
            try:
                if delta_target_size(patch) != len(image):
                    raise BuildError("delta reconstructs %d bytes but the image is %d "
                                     "(rebuild the delta against this image)"
                                     % (delta_target_size(patch), len(image)), exit_code=1)
            except OtaError as e:
                raise BuildError("bad delta: %s" % e, exit_code=1) from None
            if wbits:
                # `build delta` does not know the board, so the window is set here: the
                # delta is written again for it, and its rep says so.
                delta_path.write_bytes(_gz(patch, wbits))
            rep = {"format": DELTA_FORMAT,
                   "url": _rep_url(delta_path.name),
                   "size": delta_path.stat().st_size,
                   "base_payload_version": encode_app_version(base_version),
                   # the base's trailer body_sha256: the device applies this delta
                   # only when its RUNNING slot carries these exact bytes (version
                   # alone stopped being an identity when --allow-republish arrived)
                   "base_body_sha256": base_body_sha}
            if wbits:
                rep["wbits"] = wbits
            # A delta is a diff of two images: it leaks the parts that changed, which is
            # most of what an attacker wanted from the image. Encrypted like the image.
            _encrypt_rep(rep, delta_path.read_bytes(), delta_path, board_keys, **sealing)
            reps.append(rep)

        body = _manifest_body(p, tr, image, reps)
        # The signing key's certificate rides in the manifest, as it does in the trailer, so a
        # camera that embeds only the roots trusts the manifest the same way.
        m = Manifest(body=body, certificate=signer.certificate, sig_alg=signer.sig_alg)
        m.signature = signer.backend.sign(signed_region(m))
        raw = pack_manifest(m)
        out_path = out_dir / (name + "-manifest.bin")
        out_path.write_bytes(raw)
        results.append(OtaManifestResult(t.name, t.partition_index, out_path,
                                         len(raw), signer.key_id))
    return results


# --- the one cloud-publish verb: image + (optional delta) + signed manifest ---

@dataclass
class OtaRomfsResult:
    target: str
    partition_index: int
    image: Path             # <board>-ota.img.gz
    deltas: list           # <board>-ota.delta-<base>.gz, one per base version (may be empty)
    manifest: Path          # <board>-manifest.bin
    key_id: int


def build_ota_romfs(
    project: str | Path,
    *,
    delta_from: str | Path | None = None,
    output: str | Path | None = None,
    app: str | Path | None = None,
    boards: list[str] | None = None,
    compile_py: bool = True,
    convert_models: bool = True,
    mpy_extra: list[str] | None = None,
    vela_extra: list[str] | None = None,
    stedgeai_extra: list[str] | None = None,
    vela_optimise: str = "Performance",
    stedgeai_optimization: int = 3,
    firmware: str | Path | None = None,
    allow_republish: bool = False,
    key_passphrase_file: str | Path | None = None,
    allow_dev_key: bool = False,
    publish_seq: int | None = None,
) -> list[OtaRomfsResult]:
    """Produce the complete **cloud-published** OTA set per main board, from app source in
    one shot (like ``build factory-romfs``): compile + sign the romfs bundle, render the
    gzipped full FRONT-slot image, sign a manifest, and add one delta + ``ocdl``
    representation per base. The bases default to the factory golden (recorded by ``build
    factory-romfs``) plus the last ``_LOCAL_BASES`` releases built here (each build keeps a copy
    of its image under ``<out>/releases/``); pass ``delta_from`` to name them explicitly (a
    ``<board>-factory-romfs.img``, a previous ``-ota.img.gz``, or a directory of them). A board
    with no base gets image + manifest only. The golden is validated (board + older version) and the release
    is recorded -- a non-increasing version is refused unless ``allow_republish``.

    ``publish_seq`` is the account's publish counter, required when the project sets
    ``platform`` and ignored otherwise. It is passed in rather than fetched here: this
    module builds, and taking a number is a call to the server. ``openmv-ota build
    ota-romfs`` allocates it.

    Representation URLs are **relative filenames** -- artifacts are published together and the
    device resolves them against the manifest's own URL, so the signed manifest is
    host-portable (no host baked in). A dynamic update server that serves blobs from a
    different origin sets absolute URLs itself via :func:`build_manifest`'s ``url_base``."""
    import gzip

    from openmv_ota.ota.version import decode_app_version

    project = Path(project)
    try:
        p = load_project(project, firmware=firmware)
    except ProjectError as e:
        raise BuildError(str(e), exit_code=e.exit_code) from None
    if not p.config.ota:
        raise BuildError("ota-romfs needs an OTA project (create with "
                         "`openmv-ota project new --ota`)", exit_code=1)
    if p.config.platform and not publish_seq:
        raise BuildError(
            "this project sets `platform`, so every build takes the account's next publish "
            "counter from the server -- log in (`openmv-ota client login`) and build again. "
            "Cameras built with product_id 0 order their images by that counter, so a build "
            "without one cannot be installed over anything.", exit_code=1)
    out_dir = output_dir(project, output, BuildError)
    targets = [t for t in _select_targets(p.targets, boards) if t.role == "main"]
    if not targets:
        raise BuildError("no matching main targets in this project")

    delta_dirs: list[Path] = []
    delta_files: list[Path] = []
    if delta_from is not None:
        entries = delta_from if isinstance(delta_from, (list, tuple)) else [delta_from]
        for entry in entries:
            dp = Path(entry)
            if dp.is_dir():
                delta_dirs.append(dp)
            elif len(targets) > 1:
                raise BuildError("--delta-from a single file needs one board (--board); pass "
                                 "a directory of <board>-factory-romfs.img for several",
                                 exit_code=1)
            else:
                delta_files.append(dp)

    from openmv_ota.project import ledger
    app_dir = Path(app) if app else project / "app"
    signer = _load_signer(p, app_dir, p.config.signing_key_id, require_role="ota",
                          key_passphrase_file=key_passphrase_file, allow_dev_key=allow_dev_key)
    publish_seq = checked_publish_seq(publish_seq, project)
    new_pv = signer.payload_version

    # 1) compile + sign the romfs bundle, then render the download image(s) from it.
    build_romfs(project, app=app, output=output, boards=boards, compile_py=compile_py,
                convert_models=convert_models, mpy_extra=mpy_extra, vela_extra=vela_extra,
                stedgeai_extra=stedgeai_extra, vela_optimise=vela_optimise,
                stedgeai_optimization=stedgeai_optimization, firmware=firmware,
                key_passphrase_file=key_passphrase_file, allow_dev_key=allow_dev_key,
                publish_seq=publish_seq)
    build_ota_image(project, output=output, boards=boards, firmware=firmware)

    results = []
    for t in targets:
        name = _target_name(t)
        img_path = out_dir / (name + "-ota.img.gz")
        image = _gunzip(img_path.read_bytes(), img_path)

        last = ledger.last_release(project, name)                   # #6 anti-rollback
        if last and new_pv <= last["payload_version"] and not allow_republish:
            raise BuildError(
                "%s: version %s is not newer than the last published %s -- refusing to "
                "republish/downgrade (pass --allow-republish to override)"
                % (name, signer.app_version, last["version"]), exit_code=1)

        # ONE DELTA PER BASE. The device picks by exact base match, so a release that ships
        # only a delta-from-provisioning reaches nobody who has already updated -- which under
        # A/B is everybody, because the base is whatever release the device is running.
        deltas = []
        seen_bases = set()
        for base_path, from_dir in _resolve_bases(project, name, delta_from,
                                                   delta_files, delta_dirs):
            base_body, base_tr = _base_slot(base_path, t.erase_size)
            bid = _product_id_for(p, t)
            if bid and base_tr.product_id and base_tr.product_id != bid:
                raise BuildError("%s: delta base %s is for product_id %d, not this board's %d"
                                 % (name, base_path, base_tr.product_id, bid), exit_code=1)
            if base_tr.payload_version >= new_pv:
                if from_dir:
                    # a directory is a collection (release bases --fleet downloads the
                    # current release too); only what is genuinely older patches
                    print("note: %s: skipping base %s (version %s is not older than %s)"
                          % (name, base_path.name,
                             decode_app_version(base_tr.payload_version),
                             signer.app_version), file=sys.stderr)
                    continue
                raise BuildError(
                    "%s: delta base %s is version %s, not older than this release %s (deltas "
                    "go old -> new)" % (name, base_path,
                                        decode_app_version(base_tr.payload_version),
                                        signer.app_version), exit_code=1)
            base_version = decode_app_version(base_tr.payload_version)
            if base_version in seen_bases:      # two files for one version -> one rep
                continue
            seen_bases.add(base_version)
            # The base is the BODY REGION only; the target is the full slot image. That
            # asymmetry is the fix for the per-device control sectors -- no delta op can
            # reference them, so the reconstruction is identical on every device.
            patch = _delta_bytes(base_body, image)
            delta_path = out_dir / ("%s-ota.delta-%s.gz" % (name, base_version))
            delta_path.write_bytes(gzip.compress(patch, mtime=0))
            deltas.append((delta_path, base_version, base_tr.body_sha256.hex()))

        [mres] = build_manifest(project, output=output, app=app,
                                boards=[name], firmware=firmware,
                                deltas=deltas,
                                key_passphrase_file=key_passphrase_file, allow_dev_key=allow_dev_key)
        kept = _keep_release_image(img_path, out_dir, name, signer.app_version)
        ledger.record_release(project, name, version=signer.app_version, payload_version=new_pv,
                              sha256=hashlib.sha256(image).hexdigest(), key_id=mres.key_id,
                              path=str(kept.relative_to(project) if _under(kept, project)
                                       else kept))
        _prune_release_images(project, out_dir, name)
        results.append(OtaRomfsResult(t.name, t.partition_index, img_path,
                                      [d for d, _v, _sha in deltas],
                                      mres.output, mres.key_id))
    return results


def _resolve_bases(project, name, delta_from, delta_files, delta_dirs) -> list[Path]:
    """Every image to build a delta against, or ``[]`` (-> full image only).

    Explicit ``--delta-from`` wins and is REPEATABLE, because under A/B one base is not
    enough: a device's delta base is the release it is *running*, so a fleet mid-rollout is
    spread across several versions and a single base reaches only the devices still on it.
    Each entry is a provisioning image, a previous release's ``-ota.img.gz``, or a directory
    holding the per-board file. With none given, the bases are the ledger's recorded
    provisioning image plus the images of the last ``_LOCAL_BASES`` releases built here.
    A directory-sourced base that is NOT older than this release is SKIPPED with a note
    rather than an error: `client release bases --fleet` legitimately downloads the
    current release too, and a directory is a collection, not a claim. An explicitly
    named file stays an error -- naming it is a claim."""
    if delta_from is not None or delta_files or delta_dirs:
        out = []
        for f in delta_files:
            out.append((f, False))
        for d in delta_dirs:
            # A directory contributes the board's provisioning image AND any bases pulled back
            # from the server by `client release bases` (<board>-base-<version>.img.gz). Matching a
            # fixed pattern rather than "every file here" keeps an output directory full of
            # unrelated artifacts from being fed to the delta builder.
            found = sorted(d.glob(name + "-base-*.img.gz"))
            fac = d / (name + "-factory-romfs.img")
            if fac.exists():
                found.append(fac)
            if found:
                out.extend((f, True) for f in found)
            else:
                print("warning: no delta base for %s in %s - skipping that directory"
                      % (name, d), file=sys.stderr)
        if not out:
            print("warning: no delta base for %s - full image only" % name, file=sys.stderr)
        return out
    from openmv_ota.project import ledger
    out = []
    g = ledger.golden_for(project, name)
    if g is not None:
        path = Path(project) / g["path"]
        if not path.is_file():
            print("warning: %s's recorded provisioning image is missing at %s - no delta for "
                  "factory-fresh devices (keep your factory images)" % (name, path),
                  file=sys.stderr)
        elif _ledger_sha(path, gz=False) != g.get("sha256"):
            print("warning: %s at %s is not the provisioning image the ledger recorded - no "
                  "delta for factory-fresh devices" % (name, path), file=sys.stderr)
        else:
            out.append((path, False))
    # ...and the releases built here before this one. A device patches against the release it
    # is RUNNING, so a default that bases only on the factory image gave every device that had
    # already updated the full image on every release after (measured: an AE3 fleet on 1.3.0 and
    # 1.4.x re-downloading the whole image while the release shipped one delta, from 1.0.0).
    # Collections, like a --delta-from directory: one that is not older is skipped with a note.
    out.extend((p, True) for p in _recent_release_images(project, name))
    return out


# How many of the releases built before this one the default (no --delta-from) patches against,
# on top of the factory image: the versions a fleet is most likely to be running. Older devices
# take the full image; `client release bases --fleet` covers a fleet exactly.
_LOCAL_BASES = 3
_RELEASES_DIR = "releases"   # under the build output: <board>-ota-<version>.img.gz, one per release


def _recent_release_images(project, name) -> list[Path]:
    """The kept images of the last ``_LOCAL_BASES`` distinct versions built for ``name``, newest
    first, that still exist. A missing copy (a cleaned build dir, another checkout) is skipped
    silently -- it only costs those devices a full image."""
    from openmv_ota.project import ledger
    seen, out = set(), []
    for rel in reversed(ledger.releases(project, name)):
        v = rel["version"]
        if v in seen or len(seen) >= _LOCAL_BASES:
            continue
        seen.add(v)
        p = rel.get("path")
        if not p or not (Path(project) / p).is_file():
            continue
        if _ledger_sha(Path(project) / p, gz=True) != rel.get("sha256"):
            print("warning: %s is not the %s image the ledger recorded - not a delta base"
                  % (Path(project) / p, v), file=sys.stderr)
            continue
        out.append(Path(project) / p)
    return out


def _ledger_sha(path: Path, *, gz: bool) -> str:
    """The sha256 the ledger keeps for the image at ``path`` (of the inflated image, for a kept
    release's ``.gz``), or ``""`` for a file that is not one. The ledger is committed, so its
    paths are whatever was committed; a base is used only when it is the file the ledger names
    -- not one planted at that path, or rebuilt since, which would make a delta the cameras
    refuse. Bounded like any image: a path naming something endless reads no further."""
    from openmv_ota.ota.gunzip import IMAGE_MAX
    try:
        with path.open("rb") as f:
            data = f.read(IMAGE_MAX + 1)
        if len(data) > IMAGE_MAX:
            return ""
        return hashlib.sha256(_gunzip(data, path) if gz else data).hexdigest()
    except (OSError, BuildError):
        return ""


def _keep_release_image(img_path: Path, out_dir: Path, name: str, version: str) -> Path:
    """Copy this release's image to ``<out>/releases/`` under its version, so the NEXT build can
    delta against it: ``<board>-ota.img.gz`` itself is overwritten by every build."""
    keep = out_dir / _RELEASES_DIR / ("%s-ota-%s.img.gz" % (name, version))
    keep.parent.mkdir(parents=True, exist_ok=True)
    keep.write_bytes(img_path.read_bytes())
    return keep


def _prune_release_images(project, out_dir: Path, name: str) -> None:
    """Delete kept images no default build will base on again (older than the last
    ``_LOCAL_BASES`` versions), so the build dir does not grow by an image per release."""
    keep = {p.resolve() for p in _recent_release_images(project, name)}
    for f in (out_dir / _RELEASES_DIR).glob(name + "-ota-*.img.gz"):
        if f.resolve() not in keep:
            f.unlink()


def _base_slot(path: Path, erase_size: int):
    """``(body_region_bytes, trailer)`` for a delta base image.

    Accepts both shapes a base can take: a **provisioning image** (two slots -- take the
    second, they are identical bar the install counter) and a **single slot image**, i.e. a
    previous release's ``-ota.img.gz``. Which it is, is read from the image rather than from
    the filename, so publishing "a delta from last release" needs no new flag.

    Returns the BODY REGION only. The control sectors are excluded deliberately and that is
    the whole point of this function -- see ``geometry.delta_base_len``."""
    from openmv_ota.ota import partition
    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.trailer import parse_trailer

    raw = _read_maybe_gz(path)
    try:
        found = partition.slots(raw)
        if not found:
            raise OtaError("no signed trailer")
        # two slots -> a provisioning image, and its slots are equal-sized
        _label, _body, trailer_bytes = found[-1]
        slot_size = len(raw) // 2 if len(found) == 2 else len(raw)
        start = slot_size if len(found) == 2 else 0
        return (raw[start:start + geometry.delta_base_len(slot_size, erase_size)],
                parse_trailer(trailer_bytes))
    except OtaError as e:
        raise BuildError("%s is not a usable delta base: %s" % (path, e),
                         exit_code=1) from None


def _product_id_for(p, t) -> int:
    ov = p.config.overrides.get(t.name, {})
    bid = ov.get("product_id")
    return int(bid) if bid is not None else derive_product_id(p.config.name, t.name)
