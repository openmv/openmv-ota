"""Build firmware per project board: invoke the openmv ``make`` build, and for an
OTA project inject a frozen ``boot.py`` via a wrapper manifest.

``build firmware`` runs the firmware's own build (``make TARGET=<board>``) in the
pegged checkout, so the result is byte-for-byte what the firmware repo produces.
For a non-OTA project that is the whole job. For an OTA project it additionally:

* freezes the OTA ``boot.py`` (``device/boot.py``) plus a generated
  ``_ota_config.py`` (trusted keys + geometry + ids), by pointing
  ``FROZEN_MANIFEST`` at a wrapper manifest that includes the board's own manifest
  and freezes both -- nothing is copied into or edited in the firmware tree; and
* drops the ECDSA verify C module (``device/ecdsa_verify.c``) into the firmware's
  ``modules/`` dir so the openmv build auto-compiles it, removing it again after.

The build is **clean by default**: a stale ``build/<board>`` tree fails at link
with a misleading ``__cyg_profile_func_enter`` error (imlib is compiled with
``-finstrument-functions``), unrelated to anything we inject. ``--incremental``
skips the clean for fast iteration when the tree is known good.

Before the board build we build the host ``mpy-cross`` on its own (see
``_ensure_mpy_cross``) when the tree hasn't already: the board build would build
it as a side effect, but the openmv Makefile exports the board's ARM ``CFLAGS``,
which leak into that host sub-build and break a from-scratch ``mpy-cross`` -- so a
clean checkout could never build firmware without this step.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from openmv_ota.project import load_project
from openmv_ota.project.errors import ProjectError
from openmv_ota.project.outdir import check_path, output_dir
from openmv_ota.project.project import CLOUD_ROOTS, ProjectPaths
from openmv_ota.romfs.boards import get_board

from . import carry
from .errors import BuildError

MAKE = "make"

# The device sources the OTA firmware build freezes / compiles in.
_DEVICE_DIR = Path(__file__).parent / "device"
_BOOT_PY = _DEVICE_DIR / "boot.py"
# Editable device modules frozen alongside boot.py: the logger, the watchdog helper,
# and the clock (openmv_rtc, which reads BUILD_TIME out of the generated _ota_config).
# The project's device/<name> copy is preferred; the bundled build/device/<name> default
# is the fallback.
_FROZEN_DEVICE_MODULES = ("openmv_log.py", "openmv_wdt.py", "openmv_rtc.py",
                          # RECOVERY. These three exist so a device with NO usable romfs can
                          # still update itself: the settings parser, the flow, and the
                          # installer -- which normally ships in the romfs and is exec'd into
                          # RAM, but cannot be when the romfs is the thing that is gone.
                          "openmv_netcfg.py", "openmv_recovery.py")
# ...of which these two are network-only: recovery brings up a network and checks in. A board
# with none (`ota_runtime_drops_network`, the OpenMV Cam M4) can never run them, and they cost
# the flash it doesn't have -- the M4 overflowed FLASH_TEXT by 560 bytes once recovery learned
# to sign. Built without them, boot.py halts visibly on a lost image instead.
_NETWORK_ONLY_MODULES = ("openmv_netcfg.py", "openmv_recovery.py")
_VERIFY_C = _DEVICE_DIR / "ecdsa_verify.c"
_KEY_PACKAGE = _DEVICE_DIR / "openmv_se"      # the camera's keys, frozen per board
_VERIFY_MODULE = "ecdsa_verify.c"        # dropped into the firmware's modules/ dir
_KEY_STORE_C = _DEVICE_DIR / "key_store.c"
_KEY_STORE_MODULE = "key_store.c"        # likewise, on a board that keeps its own keys
_FLASH_CRYPT_C = _DEVICE_DIR / "flash_crypt.c"
_SLOT_ENGINE_MODULE = "openmv_slot_engine.py"   # frozen where the firmware keys the engine
_FLASH_CRYPT_MODULE = "flash_crypt.c"    # likewise, on a board whose stub keeps the slots encrypted
_STUB_WDT_C = _DEVICE_DIR / "stub_wdt.c"
_STUB_WDT_MODULE = "stub_wdt.c"          # likewise, on a board with a boot stub
_LOCKDOWN_C = _DEVICE_DIR / "lockdown_mod.c"
_LOCKDOWN_MODULE = "lockdown_mod.c"      # likewise, on a board whose firmware links the lockdown

# The OTA installer verifies its download's TLS against a PEM CA bundle. micropython used to
# build mbedtls DER-only, so an OTA build pointed it at a patched copy of the per-port config;
# since micropython 8356e67 (2026-08-13) PEM parsing is on in the common config for every board
# that builds mbedtls, so there is nothing to patch. A firmware older than that is refused by
# project.py's requirement check, which says so, rather than being silently patched here.

# mbedtls speed options micropython's common config leaves off. Without them an AE3 TLS 1.2
# handshake with certificate verification took ~17 s -- past the ~10-15 s Cloudflare (in front
# of the hosted server) allows a client to stall mid-handshake, so every update download
# failed -- and ~1.9 s with them. Generic-C bignum (no MBEDTLS_HAVE_ASM: the Cortex-M UMAAL
# multiply-accumulate) and the slow NIST curve reduction are the cost; X25519, Cloudflare's
# preferred key exchange, was not built at all. Proposed upstream to micropython; until a
# firmware's own config defines them, an OTA build adds them on every board that does TLS
# updates -- a main-role OTA board whose port builds mbedtls. That includes the 1792 KB
# stm32 parts (Nicla, Portenta, Giga): they reach the same Cloudflare edge, and on their
# Cortex-M7 the UMAAL assembly is as available as on the M55/N6. Once the firmware defines
# them all, nothing is injected and this falls away by itself.
_MBEDTLS_SPEED = ("MBEDTLS_HAVE_ASM", "MBEDTLS_ECP_NIST_OPTIM",
                  "MBEDTLS_ECP_DP_CURVE25519_ENABLED")
_MBEDTLS_PORT_CONFIG = "mbedtls/mbedtls_config_port.h"     # micropython's default, per port


@dataclass
class FirmwareResult:
    board: str
    outputs: list[Path] = field(default_factory=list)  # collected firmware image(s)
    ota: bool = False                                   # boot.py was injected
    build_dir: Path | None = None                       # wrapper temp dir, when kept


def build_firmware(
    project: str | Path,
    *,
    output: str | Path | None = None,
    boards: list[str] | None = None,
    firmware: str | Path | None = None,
    jobs: int | None = None,
    incremental: bool = False,
    keep_build_dir: bool = False,
    key_passphrase_file: str | Path | None = None,
    allow_dev_key: bool = False,
) -> list[FirmwareResult]:
    project = Path(project)
    _restore_carried(project, firmware)
    try:
        p = load_project(project, firmware=firmware)  # verify=True: refuses on drift
    except ProjectError as e:
        raise BuildError(str(e), exit_code=e.exit_code) from None

    out_dir = output_dir(project, output, BuildError)
    names = _select_boards(p.targets, boards)
    if not names:
        raise BuildError("no matching boards in this project")
    for name in names:                               # a retired board crashes at boot
        from .romfs import _reject_unsupported
        _reject_unsupported(name)

    repo = p.firmware_path
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = _payload_keys(p, names, key_passphrase_file)
    with _sigterm_unwinds():
        return [
            _build_one(p, repo, name, out_dir, jobs=jobs, incremental=incremental,
                       keep_build_dir=keep_build_dir, payload_keys=payload.get(name, {}),
                       key_passphrase_file=key_passphrase_file, allow_dev_key=allow_dev_key)
            for name in names
        ]


def _restore_carried(project: Path, firmware) -> None:
    """Reverse the carried fixes an interrupted OTA build left in the firmware checkout, before
    the clean check that would otherwise refuse it (see :mod:`.carry`)."""
    try:
        repo = load_project(project, firmware=firmware, verify=False).firmware_path
    except ProjectError:
        return                                  # the verified load says what is wrong
    for name in carry.restore(repo):
        print("restored the firmware checkout: an interrupted build left %s applied" % name,
              file=sys.stderr)


def _raise_exit(signum, _frame):
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def _sigterm_unwinds():
    """A SIGTERM during the build unwinds it like Ctrl-C, through every ``finally``: the
    modules dropped into the firmware tree and the carried fixes are taken out again instead
    of left for the next build's clean check to refuse."""
    try:
        old = signal.signal(signal.SIGTERM, _raise_exit)
    except ValueError:                          # not the main thread: signals are not ours
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, old)


def _payload_keys(p, names: list[str], key_passphrase_file) -> dict[str, dict[int, bytes]]:
    """``{board: {key_id: key}}`` for the boards being built -- the constants this
    firmware will be able to decrypt payloads with.

    A board added to the project after it was created has no key yet; it gets one
    here rather than failing the build, because adding a board is a normal edit and
    should not be a key ceremony. Non-OTA projects have no payload keys at all, and nor do
    projects encrypted for each camera: their cameras open each release with a lockbox made
    for them alone, so no firmware holds a key that opens the fleet's updates."""
    if not p.config.ota or p.config.per_camera_encryption:
        return {}
    from openmv_ota.project import passphrase as passphrase_mod
    from openmv_ota.project import payload_keys as payload_mod

    try:
        phrase, _ = passphrase_mod.resolve_passphrase(p.root, passphrase_file=key_passphrase_file)
        private = ProjectPaths(p.root).private_keys_dir
        payload_mod.ensure_boards(private, names, phrase)
        return payload_mod.read(private, phrase)
    except ProjectError as e:
        raise BuildError(str(e), exit_code=e.exit_code) from None


def _select_boards(targets, boards: list[str] | None) -> list[str]:
    """Firmware is per-board (not per-partition): the unique board names, sorted,
    filtered to ``boards`` when given."""
    names: list[str] = []
    for t in targets:
        if t.name not in names and (not boards or t.name in boards):
            names.append(t.name)
    return sorted(names)


_INPUTS_STAMP = ".openmv-ota-inputs"   # under build/<TARGET>/: a digest of what make cannot see


def _inputs_digest(tmp: Path | None, build_args: list[str], extra: list[Path | None]) -> str:
    """One hash over everything this tool feeds a build that ``make`` does not track: the
    make variables it adds (minus ``-j``), every file under the wrapper dir (the frozen
    manifest, the board overlay with its relinked origins and dropped defines) and the
    modules it drops into the firmware tree. Paths under ``tmp`` are random per build, so
    they hash as ``<tmp>``; the CONTENT is what matters."""
    h = hashlib.sha256()
    for a in sorted(build_args):
        if a.startswith("-j"):
            continue
        if tmp is not None:
            a = a.replace(tmp.as_posix(), "<tmp>")
        h.update(a.encode())
        h.update(b"\0")
    if tmp is not None:
        for f in sorted(x for x in tmp.rglob("*") if x.is_file()):
            h.update(f.relative_to(tmp).as_posix().encode())
            h.update(b"\0")
            h.update(f.read_bytes())
            h.update(b"\0")
    for f in extra:
        if f is not None:
            h.update(f.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


def _stale_inputs(repo: Path, name: str, digest: str) -> bool:
    """True when the last build of ``name`` recorded DIFFERENT inputs than this one. A tree
    that make considers up to date is wrong when the overlay changed under it: an
    ``--incremental`` build after a board stopped dropping a decoder (or gained a stub
    relink) kept the objects compiled with the old ``imlib_config.h``. No stamp (a tree from
    before this check) means nothing is known, and ``--incremental`` keeps its word."""
    try:
        return (repo / "build" / name / _INPUTS_STAMP).read_text().strip() != digest
    except OSError:
        return False


def _record_inputs(repo: Path, name: str, digest: str) -> None:
    bdir = repo / "build" / name
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / _INPUTS_STAMP).write_text(digest + "\n")


def _build_one(p, repo: Path, name: str, out_dir: Path, *, jobs, incremental,
               keep_build_dir, payload_keys=None, key_passphrase_file=None,
               allow_dev_key=False) -> FirmwareResult:
    ota = p.config.ota
    tmp: Path | None = None
    cmod: Path | None = None
    kmod: Path | None = None
    xmod: Path | None = None
    wmod: Path | None = None
    lmod: Path | None = None
    lockdown_wraps: list[str] = []     # the device lockdown's wrapped symbols, when it applies
    carried: list = []
    toc_signer: Path | None = None     # a private toolkit copy holding the AE3 TOC's signing key
    # A link where the build writes in the firmware tree takes the write where it points: the
    # generated _ota_config.py with the payload keys, and the frozen modules make compiles it
    # into. The tree's build/ is git-ignored, so the clean check does not see a link there.
    for rel in ("build/" + name, "build/openmv-ota-" + name, "lib/micropython/mpy-cross/build",
                "modules/" + _VERIFY_MODULE, "modules/" + _KEY_STORE_MODULE,
                "modules/" + _FLASH_CRYPT_MODULE, "modules/" + _STUB_WDT_MODULE,
                "modules/" + _LOCKDOWN_MODULE):
        check_path(repo, rel, BuildError)
    try:
        build_args = ["TARGET=%s" % name, "-j%d" % (jobs or os.cpu_count() or 1)]
        if ota:
            tmp = _write_wrapper_manifest(p, repo, name, payload_keys or {})
            build_args.append("FROZEN_MANIFEST=%s" % (tmp / "manifest.py").as_posix())
            overlay = _board_overlay(repo, name, tmp)
            if overlay is not None:
                _bootloader_checks_stub(p, repo, name, overlay, tmp, jobs)
                _bootloader_gates_dfu(p, name, overlay, tmp, jobs)
                _bootloader_keeps_keys(name, overlay)
                _bootloader_rewritable(p, name, overlay)
                lockdown_wraps = _firmware_lockdown(p, repo, name, overlay, tmp, jobs)
                if lockdown_wraps:         # the firmware's link redirects these to the lockdown
                    build_args.append("OMV_OTA_EXTRA_LDFLAGS=" + " ".join(
                        "-Wl,--wrap=%s" % w for w in lockdown_wraps))
                build_args.append("OMV_BOARD_CONFIG_DIR=%s/" % overlay.as_posix())
                genlink = _gen_linker_for_overlay(repo, tmp)
                if genlink is not None:
                    build_args.append("GENLINK=%s" % genlink)
            cmod = _install_verify_module(repo)
            kmod = _install_key_store_module(repo, name)
            xmod = _install_crypt_module(repo, name)
            wmod = _install_stub_wdt_module(repo, name)
            lmod = _install_lockdown_module(repo, bool(lockdown_wraps))
            speed = _mbedtls_speed_arg(p, repo, name, tmp)
            if speed is not None:
                build_args.append(speed)
            toc_config = _alif_signed_toc_config(p, repo, name, overlay, tmp)
            if toc_config is not None:
                build_args.append("ALIF_TOC_CONFIG=%s" % toc_config.as_posix())
                toc_signer = _alif_toc_signer(p, repo, name, key_passphrase_file)
                _alif_open_firewall(name, toc_signer, overlay or repo / "boards" / name, toc_config)
        if ota:
            carried = carry.apply(repo)
        digest = _inputs_digest(tmp, build_args, [cmod, kmod, xmod, wmod, lmod] + [f for _, f in carried])
        with _sdk_gcc_first(p.sdk_home):
            if not incremental or _stale_inputs(repo, name, digest):
                _run_make(repo, ["TARGET=%s" % name, "clean"])
            _ensure_mpy_cross(repo)
            # The signing toolkit's path is random and its key is not an input: it stays out
            # of the digest, so a signed build is as incremental as any other.
            _run_make(repo, build_args
                      + (["ALIF_TOOLS=%s" % toc_signer.as_posix()] if toc_signer else []))
        _record_inputs(repo, name, digest)
        layout = get_board(name).stub
        if ota and layout is not None and layout.text2_dest is not None:
            _relink_text2(repo, name, build_args, layout, p.sdk_home)
        if ota and layout is not None:
            _check_stub_link(repo, name, layout)
        if ota:
            _check_dfu_gate_links(repo, name)
            _check_lockdown_links(repo, name, lockdown_wraps)
        outputs = _collect_outputs(repo, name, out_dir)
        if ota:
            _sign_bootloader_for_rom(p, repo, name, out_dir, key_passphrase_file)
        if toc_signer is not None:
            _check_alif_signed_toc(p, name, out_dir)
        outputs += _alif_signatures(p, name, out_dir, key_passphrase_file,
                                    signed=toc_signer is not None)
        outputs += _copy_wifi_blobs(repo, name, out_dir)
        from . import stub as stub_mod                  # a stub board's firmware ships with its stub
        outputs += stub_mod.build_for_firmware(p, name, out_dir, jobs,
                                               key_passphrase_file=key_passphrase_file,
                                               allow_dev_key=allow_dev_key)
        if ota:                                         # an RT board's flashloader checks it
            from . import sbl
            outputs += sbl.build_for_firmware(p, name, out_dir, jobs,
                                              key_passphrase_file=key_passphrase_file)
        # What `build romfs` and `flash` will trust, once the whole board has built: a run that
        # fails part way (its stub, say) leaves what it wrote unrecorded, and so refused.
        from . import provenance
        for out in outputs:
            provenance.record(out, p.lock, p.root, digest)
        return FirmwareResult(name, outputs, ota=ota,
                              build_dir=tmp if (ota and keep_build_dir) else None)
    finally:
        carry.unapply(repo, carried)               # restore the firmware tree
        for mod in (cmod, kmod, xmod, wmod, lmod):
            if mod is not None:
                mod.unlink(missing_ok=True)
        if toc_signer is not None:
            shutil.rmtree(toc_signer.parent, ignore_errors=True)


def _mbedtls_speed_arg(p, repo: Path, name: str, tmp: Path) -> str | None:
    """A make ``MBEDTLS_CONFIG_FILE=`` override adding the missing :data:`_MBEDTLS_SPEED`
    options, or None: the board does no TLS updates (a coprocessor core, or a port built
    without mbedtls), or the firmware's own mbedtls config already defines them all
    (upstream took them -- nothing left to add).

    A wrapper header, not a patched copy: it includes the port's config unchanged and only
    then adds the options, so the firmware source is never touched and any port works."""
    b = p.board(name)
    if b.role != "main" or not b.mbedtls:
        return None
    port = _board_port(repo, name)
    mpy = repo / "lib" / "micropython"
    text = ""
    for cfg in (mpy / "extmod" / "mbedtls" / "mbedtls_config_common.h",
                mpy / "ports" / (port or "") / "mbedtls" / "mbedtls_config_port.h"):
        try:
            text += cfg.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    missing = [d for d in _MBEDTLS_SPEED if not re.search(r"(?m)^\s*#define\s+%s\b" % d, text)]
    if not missing:
        return None
    header = tmp / "mbedtls_config_openmv_ota.h"
    header.write_text(
        "// Generated by `openmv-ota build firmware`: the port's own mbedtls config, plus the\n"
        "// speed options it leaves off (see openmv_ota/build/firmware.py, _MBEDTLS_SPEED).\n"
        '#include "%s"\n' % _MBEDTLS_PORT_CONFIG
        + "".join("#ifndef %s\n#define %s\n#endif\n" % (d, d) for d in missing),
        encoding="utf-8")
    return 'MBEDTLS_CONFIG_FILE=\\"%s\\"' % header.as_posix()


# Ports that build one firmware per CPU core from the same frozen manifest, and the names
# their `$(MCU_CORE)` path variable takes. Only the main core runs OTA.
_MULTI_CORE_PORTS = ("alif",)
_MAIN_CORE, _HELPER_CORE = "hp", "he"


def _per_core_freeze(repo: Path, board: str) -> bool:
    """Whether this board's port builds several cores from one manifest, so the frozen set
    has to be chosen per core rather than baked into every core it builds."""
    return _board_port(repo, board) in _MULTI_CORE_PORTS


def _board_port(repo: Path, board: str) -> str | None:
    """The micropython port (stm32 / alif / mimxrt) a board builds on, from its
    ``boards/<board>/board_config.mk`` (``PORT=...``)."""
    try:
        text = (repo / "boards" / board / "board_config.mk").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"(?m)^\s*PORT\s*=\s*(\w+)", text)
    return m.group(1) if m else None
def _write_wrapper_manifest(p, repo: Path, name: str,
                            payload_keys: dict[int, bytes]) -> Path:
    """A directory holding the OTA ``boot.py``, its generated ``_ota_config.py``, and a
    wrapper ``manifest.py`` that includes the board's own manifest and freezes both.

    It is ``build/openmv-ota-<board>/`` in the firmware tree, rewritten on every build, and
    never a fresh temp dir: the objects' dependency files name the board headers in it, so
    a path that changed between builds is a header make cannot find, and ``--incremental``
    would stop on "No rule to make target". ``make clean`` removes only ``build/<board>/``,
    which is what a clean build wants."""
    tmp = repo / "build" / ("openmv-ota-" + name)
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    # On a multi-core board only the MAIN core does OTA. The helper core has no mbedtls,
    # never verifies a signature and is never updated on its own (its partition is a plain
    # romfs the main core writes), so freezing boot.py, the installer and the rest into it
    # costs ~25 KB of a core that has none to spare -- the AE3's M55_HE overflowed its
    # FLASH_TEXT by 480 bytes carrying an 18 KB installer it cannot run. `mods` is the
    # directory the modules go in, and on such a port the manifest freezes
    # `$(MCU_CORE)` -- a path variable the port sets per core -- so the main core gets the
    # directory with the modules and the helper core gets an empty one.
    # The editable device modules go in a directory of their own there (``dev``), frozen
    # without opt=3: the tool's modules are frozen as one directory at opt=3, and the project's
    # own code keeps its line numbers and asserts (see `owned` below).
    mods, core_split = tmp, _per_core_freeze(repo, name)
    dev = tmp
    if core_split:
        mods = tmp / _MAIN_CORE
        mods.mkdir()
        (tmp / _HELPER_CORE).mkdir()
        dev = tmp / "dev" / _MAIN_CORE
        dev.mkdir(parents=True)
        (tmp / "dev" / _HELPER_CORE).mkdir()
    shutil.copy2(_BOOT_PY, mods / "boot.py")
    (mods / "_ota_config.py").write_text(_render_ota_config(p, name, payload_keys),
                                         encoding="utf-8")
    # What this tool writes itself is frozen at opt=3, which keeps no line numbers: ~2 KB of the
    # installer alone, and the OpenMV Cam M4 and H7 ran out of FLASH_TEXT without it. None of it
    # relies on an assert, which opt=3 also drops (pinned by a test); a traceback out of it names
    # the function, not the line. The editable device modules are the project's own code, and
    # keep theirs.
    owned = 'freeze("%s", "%s", opt=3)\n'
    freezes = [owned % (mods.as_posix(), "boot.py"), owned % (mods.as_posix(), "_ota_config.py")]
    # Editable device modules (logger + watchdog) frozen so boot.py / the installer / the
    # app share them; prefer the project's copy (frozen as it is), fall back to the bundled
    # default (the tool's, at opt=3).
    networked = not get_board(name).ota_runtime_drops_network
    projects = {}                                  # module -> the project's own copy, read
    tools = [("boot.py", _BOOT_PY)]                # what this tool freezes that calls into them
    for mod in _FROZEN_DEVICE_MODULES:
        if mod in _NETWORK_ONLY_MODULES and not networked:
            continue
        src = p.root / "device" / mod
        if src.exists() or src.is_symlink():
            projects[mod] = _project_bytes(p, "device/" + mod, "device/" + mod)
            dev.joinpath(mod).write_bytes(projects[mod])
            freezes.append('freeze("%s", "%s")\n' % (dev.as_posix(), mod))
        else:
            # No copy of the project's: the module is this tool's own, frozen at opt=3 like the
            # rest of what it writes (the clock, the settings parser and recovery, ~720 bytes of
            # line numbers; the OpenMV Cam H7 was 16 bytes over without them, 2026-12-18).
            shutil.copy2(_DEVICE_DIR / mod, mods / mod)
            tools.append((mod, _DEVICE_DIR / mod))
            freezes.append(owned % (mods.as_posix(), mod))
    # The module boot.py makes the camera's flash key with, and keys the slot cipher's engine
    # (the AE3) or reads the booted slot into RAM (the H7 Plus, the Pure Thermal). Nowhere
    # else: the OpenMV Cam M4 and M7 overflowed FLASH_TEXT by 184 and 376 bytes carrying it
    # inside boot.py.
    if _firmware_makes_key(name):
        shutil.copy2(_DEVICE_DIR / _SLOT_ENGINE_MODULE, mods / _SLOT_ENGINE_MODULE)
        freezes.append(owned % (mods.as_posix(), _SLOT_ENGINE_MODULE))
    # The installer, frozen as `openmv_installer`. It is the SAME source the romfs ships and
    # openmv_ota.install() exec's into RAM -- one implementation, so a fix cannot land on the
    # normal path and miss the recovery one. The romfs copy stays: on a healthy device it is
    # OTA-updatable, while this one is the floor that a bad update cannot erase.
    shutil.copy2(_DEVICE_DIR / "openmv_ota" / "data" / "installer.py", mods / "openmv_installer.py")
    freezes.append(owned % (mods.as_posix(), "openmv_installer.py"))
    tools.append(("openmv_installer.py", mods / "openmv_installer.py"))
    if _firmware_makes_key(name):
        tools.append((_SLOT_ENGINE_MODULE, mods / _SLOT_ENGINE_MODULE))
    # The camera's keys (openmv_se): frozen, not in the romfs, so recovery -- which runs
    # precisely when the romfs is gone -- signs its check-ins and opens its updates too.
    for rel in _stage_key_package(mods, name):
        freezes.append(owned % (mods.as_posix(), rel))
        tools.append((rel, mods / rel))
    _check_device_modules(projects, tools)
    if core_split:
        # Two freezes of per-core directories replace the per-file list: for the main core
        # `$(MCU_CORE)` names the directories holding every module above -- the tool's at
        # opt=3 (about 3 KB of the AE3's main core, which had none to spare), the editable
        # ones at their own -- and for the helper core the empty ones beside them.
        freezes = ['freeze("%s/$(MCU_CORE)", opt=3)\n' % tmp.as_posix(),
                   'freeze("%s/dev/$(MCU_CORE)")\n' % tmp.as_posix()]
    board_manifest = _board_manifest(repo, name, tmp)
    (tmp / "manifest.py").write_text(
        'include("%s")\n' % board_manifest.as_posix() + "".join(freezes),
        encoding="utf-8")
    return tmp


def _board_manifest(repo: Path, name: str, tmp: Path) -> Path:
    """The board's own manifest, or -- on a board with ``ota_frozen_drops`` -- a copy beside the
    wrapper with those modules' ``freeze()`` lines commented out, so they are left out of the
    OTA firmware (the OpenMV Cam M4's frozen drivers, once the firmware's TrueType text grew its
    font code 9 KB past the 832 KB code region). The firmware tree is not touched. A copy can
    only stand in for a manifest that names its files through the port's path variables
    (``$(OMV_LIB_DIR)``, ``$(MPY_DIR)``) or absolute paths: a relative path would resolve against
    the copy's directory, so such a manifest is refused rather than built wrong."""
    src = repo / "boards" / name / "manifest.py"
    drops = get_board(name).ota_frozen_drops
    if not drops:
        return src
    try:
        text = src.read_text(encoding="utf-8")
    except OSError:
        raise BuildError("boards/%s/manifest.py not found in the firmware checkout; the OTA "
                         "firmware build needs it to leave out %s"
                         % (name, ", ".join(sorted(drops))), exit_code=2) from None
    if re.search(r'(?m)^[ \t]*(include|freeze|module|package|require)\s*\(\s*"(?![$/])', text):
        raise BuildError("boards/%s/manifest.py names a path relative to its own directory, which "
                         "a copy cannot keep; the OTA firmware build cannot leave out %s"
                         % (name, ", ".join(sorted(drops))), exit_code=2)
    for file in drops:
        text, n = re.subn(r'(?m)^([ \t]*freeze\s*\(\s*"[^"]*"\s*,\s*"%s"\s*\).*)$' % re.escape(file),
                          r"# \1  # left out by openmv-ota: the OTA firmware has no room", text)
        if not n:
            raise BuildError("boards/%s/manifest.py does not freeze %s, which the OTA firmware "
                             "build leaves out on this board -- the firmware changed under the "
                             "board table" % (name, file), exit_code=2)
    out = tmp / "board_manifest.py"
    out.write_text(text, encoding="utf-8")
    return out


def _board_overlay(repo: Path, name: str, tmp: Path) -> Path | None:
    """A copy of ``boards/<name>/`` under ``tmp`` with the imlib features this board's OTA
    firmware drops turned off, for the build to change what else it must there
    (:func:`_bootloader_keeps_keys`), or None when it changes nothing.

    An OTA firmware carries what a stock one does not -- the frozen boot.py, the recovery
    installer, mbedtls PEM parsing -- and on a board with no room for it (the OpenMV Cam
    H7's 1664 KB FLASH_TEXT overflows by ~41 KB) something has to give. The board table
    names what: the decoders with the least overlap with an OTA product, as a
    ``{define: image method}`` map. The firmware tree is never edited: the Makefile takes
    the board directory from ``OMV_BOARD_CONFIG_DIR`` (a plain ``:=`` assignment, so the
    command line wins), and the overlay is that directory with the defines commented out
    of ``imlib_config.h``. ``build romfs`` refuses an app that calls a dropped method
    (:func:`openmv_ota.build.romfs._refuse_dropped_calls`), so the mismatch is a build
    error and not a NameError in the field."""
    board = get_board(name)
    drops, stub = board.ota_firmware_drops, board.stub
    if (not drops and stub is None and not board.ota_firmware_small_tflm
            and _keys_in_flash(name) is None):
        return None
    src = repo / "boards" / name
    overlay = tmp / "board"
    shutil.copytree(src, overlay)
    if board.ota_firmware_small_tflm:
        # The firmware's own switch for a board short of flash: the TFLM op resolver without
        # the comparison ops, SelectV2 and SquaredDifference. A later `=` in the board's
        # makefile wins, and a firmware from before the switch ignores it.
        mk = overlay / "board_config.mk"
        mk.write_text(mk.read_text(encoding="utf-8")
                      + "\n# openmv-ota: the full TFLM op set does not fit an OTA firmware "
                      "on this board.\nMICROPY_PY_ML_TFLM_SMALL = 1\n", encoding="utf-8")
    if stub is not None:
        _relink_for_stub(overlay, name, stub)
        if _firmware_keys_engine(name):
            mk = overlay / "board_config.mk"
            mk.write_text(mk.read_text(encoding="utf-8")
                          + "\n# openmv-ota: /flash reads go through the slot cipher's module "
                          "(modules/flash_crypt.c).\n"
                          "ifeq ($(MCU_CORE),M55_HP)\nLIBS += %s\nendif\n" % _ALIF_READ_WRAP,
                          encoding="utf-8")
    if not drops:
        return overlay
    cfg = overlay / "imlib_config.h"
    try:
        text = cfg.read_text(encoding="utf-8")
    except OSError:
        raise BuildError("boards/%s/imlib_config.h not found in the firmware checkout; the "
                         "OTA firmware build needs it to turn off %s"
                         % (name, ", ".join(sorted(drops))), exit_code=2) from None
    for define, method in drops.items():
        text, n = re.subn(r"(?m)^[ \t]*#define[ \t]+%s\b.*$" % re.escape(define),
                          "// #define %s  // dropped by openmv-ota: %s() does not fit an OTA "
                          "firmware on this board" % (define, method), text)
        if not n and re.search(r"(?m)^[ \t]*//[ \t]*#define[ \t]+%s\b" % re.escape(define), text):
            continue                     # the firmware already ships it off on this board
        if not n:
            raise BuildError("boards/%s/imlib_config.h does not define %s, which the OTA "
                             "firmware build expects to turn off -- the board table and the "
                             "firmware disagree" % (name, define), exit_code=2)
    cfg.write_text(text, encoding="utf-8")
    return overlay


_FLASH_MAP = 0x70000000        # where the N6 maps its flash part: the DFU partitions are offsets in it
_DFU_TABLE = re.compile(r"OMV_BOOT_DFU_PARTITIONS\[\]\s*=\s*\{.*?\n\};", re.S)
_DFU_RANGE = re.compile(r"(\.start\s*=\s*)(0x[0-9A-Fa-f]+)(\s*,\s*\.limit\s*=\s*)(0x[0-9A-Fa-f]+)")


def _keys_in_flash(name: str) -> int | None:
    """Where a board that keeps the camera's private keys in its own flash has them."""
    se = get_board(name).secure_element
    return se["key_area"] if se and se["chip"] == "soft" else None


def _bootloader_keeps_keys(name: str, overlay: Path) -> None:
    """Have the bootloader this build makes not read the camera's private keys out over USB.

    A DFU upload of a partition gives the host whatever is in it, with no probe and nothing to
    unlock, and on a board that keeps its keys in flash they are the last 4 KiB of the
    bootloader's own: end that partition where they begin. The firmware tree is not edited: the
    partitions are in the overlay's ``boot_config.h``."""
    key_area = _keys_in_flash(name)
    cfg = overlay / "boot_config.h"
    if key_area is None or not cfg.is_file():        # (a tree from before the bootloader had one)
        return
    text = cfg.read_text(encoding="utf-8")
    table = _DFU_TABLE.search(text)
    if table is None:
        raise BuildError("%s: no DFU partitions in boot_config.h: whether the bootloader gives out "
                         "the camera's private keys over USB cannot be told" % name, exit_code=2)

    def end_at_the_keys(m):
        start, limit = int(m[2], 16), int(m[4], 16)
        for at in (key_area, key_area - _FLASH_MAP):
            if start <= at < limit:
                return "%s%s%s0x%08X" % (m[1], m[2], m[3], at)
        return m[0]
    cfg.write_text(text[:table.start()] + _DFU_RANGE.sub(end_at_the_keys, table[0])
                   + text[table.end():], encoding="utf-8")


def _bootloader_rewritable(p, name: str, overlay: Path) -> None:
    """On a board whose project has a boot ROM key table, have the bootloader this build makes
    take a new one over DFU. Only then: the ROM of a closed chip runs one the table signs and
    nothing else, so what is written there is checked before it runs. It runs from RAM, so it
    can be written under itself. (Its partition ends before the camera's keys:
    :func:`_bootloader_keeps_keys`.)"""
    from openmv_ota.project import secure_boot
    try:
        if name not in secure_boot.SCHEMES or secure_boot.read(p.root, name) is None:
            return
    except ProjectError as e:
        raise BuildError("%s: %s" % (name, e)) from None
    cfg = overlay / "boot_config.h"
    text, n = re.subn(r"(\.rdonly\s*=\s*)1(\s*,\s*\.start\s*=\s*0x0+\s*,)", r"\g<1>0\2",
                      cfg.read_text(encoding="utf-8"))
    if n != 1:
        raise BuildError("%s: boot_config.h has no read-only DFU partition at the start of the flash: "
                         "the firmware tree's bootloader is not the one this openmv-ota knows how to "
                         "update over USB" % name, exit_code=2)
    cfg.write_text(text, encoding="utf-8")


def _sign_bootloader_for_rom(p, repo: Path, name: str, out_dir: Path, key_passphrase_file) -> None:
    """On a board whose project has a boot ROM key table (``project keys rom create``), put a
    bootloader signed with ROM key 0 in place of the one the firmware tree's build headed for
    the ROM unsigned: the one a fused chip runs. A project without a table keeps the tree's."""
    from openmv_ota.flash.errors import FlashError
    from openmv_ota.flash.tools import find_signing_tool
    from openmv_ota.project import secure_boot

    from . import stub as stub_mod
    if name not in secure_boot.SCHEMES:              # the RT's is signed with HAB (build.sbl)
        return
    try:
        if secure_boot.read(p.root, name) is None:
            return
        tool = find_signing_tool(p.sdk_home)
        cross = stub_mod._cross_compile(p.sdk_home)
        secure_boot.sign_bootloader(p.root, name, repo / "build" / name / "bin" / "bootloader.elf",
                                    out_dir / ("%s-bootloader.bin" % name), tool=tool,
                                    objcopy=(cross or "arm-none-eabi-") + "objcopy",
                                    key_passphrase_file=key_passphrase_file)
    except (ProjectError, FlashError) as e:
        raise BuildError("%s: %s" % (name, e)) from None
    except (OSError, subprocess.CalledProcessError) as e:
        raise BuildError("%s: signing the bootloader for the boot ROM failed: %s" % (name, e)) from None


def _alif_signed_toc_config(p, repo: Path, name: str, overlay: Path | None, tmp: Path) -> Path | None:
    """On an Alif board whose project has secure boot keys (``project keys rom create``), the
    firmware tree's TOC config with every entry the SE takes signed, written under ``tmp`` for
    ``ALIF_TOC_CONFIG``; None otherwise. The tree keeps the config in the board directory (the
    overlay's copy, when there is one), or, before that, in ``ports/alif``.

    A provisioned SE runs signed entries only, so the DEVICE entry is signed as the bootloader's
    is: its firewall rules are what lets the cores reach their memory there. The ``deferred``
    entries are left out: the SE skips them, the firmware starts the HE core by address, and an
    update replaces the images they name, which no signature in the TOC can follow."""
    from openmv_ota.project import alif_keys
    if not alif_keys.is_alif_board(name):
        return None
    try:
        if alif_keys.read(p.root, name) is None:
            return None
    except ProjectError as e:
        raise BuildError("%s: %s" % (name, e)) from None
    for src in ((overlay or repo / "boards" / name) / "alif_cfg.json",
                repo / "ports" / "alif" / "alif_cfg.json"):
        if src.exists():
            break
    else:
        raise BuildError("%s: no alif_cfg.json in boards/%s or ports/alif of the firmware checkout: "
                         "the TOC the SE boots cannot be signed" % (name, name), exit_code=2)
    try:
        cfg = json.loads(src.read_text(encoding="utf-8"))
        cfg = {k: {**e, "signed": True} for k, e in cfg.items()
               if "deferred" not in e.get("flags", ())}
        cfg["DEVICE"]["binary"], cfg["HP_BOOT"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise BuildError("%s: %s has no DEVICE and HP_BOOT entries to sign (%s)" % (name, src, e),
                         exit_code=2) from None
    out = tmp / "alif_cfg.json"
    out.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return out


def _alif_toc_signer(p, repo: Path, name: str, key_passphrase_file) -> Path:
    """A private copy of the firmware tree's Alif toolkit that signs with the project's content
    key, for ``ALIF_TOOLS``; the build removes it when it ends."""
    from openmv_ota.project import alif_keys
    toolkit = repo / "tools" / "alif" / "toolkit"
    if not (toolkit / "app-gen-toc.py").exists():
        raise BuildError("%s: no Alif toolkit at %s: the TOC the SE boots cannot be signed"
                         % (name, toolkit), exit_code=2)
    work = Path(tempfile.mkdtemp(prefix="openmv-ota-alif-"))
    try:
        return alif_keys.toolkit_with_keys(p.root, name, toolkit, work / "toolkit",
                                           key_passphrase_file=key_passphrase_file)
    except ProjectError as e:
        shutil.rmtree(work, ignore_errors=True)
        raise BuildError("%s: %s" % (name, e)) from None


def _alif_open_firewall(name: str, toolkit: Path, board_dir: Path, toc_config: Path) -> None:
    """Give the TOC's device config the firewall rules a provisioned chip runs on.

    Once the SE is provisioned the chip's firewall is on and closed, and a core reaches only what
    the TOC's DEVICE entry opens; openmv's AE3 config opens nothing, which nobody notices on a
    chip that is not provisioned. The rules are the ones Alif ships for this (the toolkit's
    ``app-device-config.json``: every master, all of the SRAMs and peripherals), which is what
    a chip that is not provisioned allows; the SE's own regions stay its own. Written into the
    private toolkit copy ``toolkit``. A board directory with a device config of its own (the
    firmware's TOC rule takes that one) must have rules in it."""
    configs = toolkit / "build" / "config"
    default, own = configs / "app-device-config.json", board_dir / "app-device-config.json"
    try:
        if own.exists():
            if not _firewall_rules(json.loads(own.read_text(encoding="utf-8"))):
                raise BuildError("%s: %s has no firewall rules: a camera provisioned with it could "
                                 "not reach its own memory" % (name, own), exit_code=2)
            return
        target = configs / json.loads(toc_config.read_text(encoding="utf-8"))["DEVICE"]["binary"]
        device = json.loads(target.read_text(encoding="utf-8"))
        if _firewall_rules(device):
            return
        opened = json.loads(default.read_text(encoding="utf-8"))
        if not _firewall_rules(opened):
            raise ValueError("%s has no firewall rules" % default.name)
        device["firewall"] = opened["firewall"]
        target.write_text(json.dumps(device, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise BuildError("%s: no firewall rules for the TOC's device config: %s" % (name, e),
                         exit_code=2) from None


def _firewall_rules(device: dict) -> list:
    """The firewall components an Alif device config sets up."""
    return device.get("firewall", {}).get("firewall_components", [])


def _check_alif_signed_toc(p, name: str, out_dir: Path) -> None:
    """Refuse a TOC the toolkit did not sign with the project's keys over this bootloader."""
    from openmv_ota.project import alif_keys
    try:
        toc = (out_dir / ("%s-firmware_pad.toc" % name)).read_bytes()
        boot = (out_dir / ("%s-bootloader.bin" % name)).read_bytes()
    except OSError as e:
        raise BuildError("%s: the signed TOC or its bootloader is missing: %s" % (name, e)) from None
    try:
        alif_keys.check_signed_toc(toc, hashlib.sha256(boot).digest(), alif_keys.require(p.root, name))
    except ProjectError as e:
        raise BuildError("%s: %s" % (name, e)) from None


def _alif_signatures(p, name: str, out_dir: Path, key_passphrase_file, *, signed: bool) -> list[Path]:
    """The signatures ``flash bootloader`` sends an AE3's SE with the images it writes over the
    SE-UART, one beside each (a project with Alif keys). A provisioned SE writes nothing without
    them, and the SE-UART is the way back for a camera whose TOC no longer boots. Made here, where
    the content key is, so that a flash needs no key. Without keys, what an earlier build left is
    removed."""
    from openmv_ota.flash import alif
    from openmv_ota.flash.targets import flash_config
    from openmv_ota.project import alif_keys
    if not alif_keys.is_alif_board(name):
        return []
    images = {out_dir / ("%s-%s" % (name, i["file"])): i
              for i in flash_config(name).raw["bootloader"]["images"]}
    for image in images:
        alif.signature_path(image).unlink(missing_ok=True)
    if not signed:
        return []
    try:
        keys = alif_keys.require(p.root, name)
        content = alif_keys.content_key(p.root, name, key_passphrase_file=key_passphrase_file)
    except ProjectError as e:
        raise BuildError("%s: %s" % (name, e)) from None
    out = []
    for image, i in images.items():
        data = bytes(alif.KEY_AREA_SIZE) if i["file"] == alif.KEY_AREA else image.read_bytes()
        sig = alif.signature_path(image)
        sig.write_bytes(alif_keys.mram_signature(keys, content, alif.padded(data), int(i["addr"], 16)))
        out.append(sig)
    return out


def _define_int(path: Path, name: str) -> int | None:
    """The integer a ``#define`` in ``path`` gives ``name`` (``0x..``, decimal, in parentheses or
    with a ``U``), or None when the file or the define is missing."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"(?m)^[ \t]*#define[ \t]+%s[ \t]+\(?(0[xX][0-9A-Fa-f]+|\d+)[uU]?\)?"
                  % re.escape(name), text)
    return int(m.group(1), 0) if m else None


def _bootloader_checks_stub(p, repo: Path, name: str, overlay: Path, tmp: Path, jobs) -> None:
    """Have the bootloader this build makes check the boot stub before it jumps to it, on a
    board whose stub config says how (:func:`openmv_ota.build.stub.boot_magic`).

    The check (``stub/common/boot_verify.c``) is built with the project's roots into ``tmp``;
    the overlay's ``board_config.h`` adds it to the bootloader's link (only the bootloader's
    link script defines both ``BOOTLOADER`` and ``LINKER_SCRIPT``), and its ``board_config.mk``
    turns the bootloader's jump target into a call to it. The firmware tree is not edited. On a
    chip with a secure boot key the bootloader then runs only a stub sealed under the project's
    roots, and asks for DFU otherwise -- with the tree's own request, which must be the one the
    check was written for. It also gives out nothing over DFU there: the object answers an
    upload, and passes it on to the bootloader's own answer, which the overlay's
    ``boot_config.h`` renames, only on an open chip. A tree that answers some other way does not
    link."""
    from . import stub as stub_mod
    magic = stub_mod.boot_magic(name)
    if magic is None:
        return
    tree = (_define_int(overlay / "boot_config.h", "OMV_BOOT_MAGIC_ADDR"),
            _define_int(repo / "boot" / "include" / "header.h", "OMV_BOOT_MAGIC_VALUE"))
    if tree != magic:
        shown = ["0x%08x" % v if v is not None else "nothing" for v in tree]
        raise BuildError("the %s bootloader in this firmware checkout asks for DFU with %s at %s "
                         "(boot_config.h, boot/include/header.h), but the boot stub's check was "
                         "written for 0x%08x at 0x%08x: a bootloader that cannot ask for DFU "
                         "would loop on a stub it refuses. Update openmv-ota, or build an "
                         "openmv release it supports." % (name, shown[1], shown[0], magic[1], magic[0]),
                         exit_code=2)
    obj = stub_mod.build_boot_verify(p, name, tmp / "boot_verify.o", jobs)
    header = tmp / "omv_ota_boot.h"
    header.write_text("// openmv-ota: the bootloader's check of the boot stub (boot_verify.o).\n"
                      "#include <stdint.h>\nuint32_t omv_ota_boot_check(void);\n", encoding="utf-8")
    mk = overlay / "board_config.mk"
    mk.write_text(mk.read_text(encoding="utf-8")
                  + "\n# openmv-ota: the bootloader checks the boot stub before it jumps to it "
                  "(stub/common/boot_verify.c,\n# linked from board_config.h).\n"
                  "OMV_BOOT_CFLAGS += -include %s -UOMV_BOOT_JUMP "
                  "'-DOMV_BOOT_JUMP=(omv_ota_boot_check())'\n" % header.as_posix(),
                  encoding="utf-8")
    h = overlay / "board_config.h"
    h.write_text(h.read_text(encoding="utf-8")
                 + "\n// openmv-ota: the bootloader's check of the boot stub, in its link only (once:\n"
                 "// the link script includes this file more than once).\n"
                 "#if defined(LINKER_SCRIPT) && defined(BOOTLOADER) && !defined(OMV_OTA_BOOT_CHECK)\n"
                 "#define OMV_OTA_BOOT_CHECK\nINPUT(%s)\n#endif\n" % obj.as_posix(), encoding="utf-8")
    c = overlay / "boot_config.h"
    c.write_text(c.read_text(encoding="utf-8")
                 + "\n// openmv-ota: a DFU upload goes to boot_verify.o first, which refuses it on a "
                 "closed chip.\n#define tud_dfu_upload_cb omv_ota_tree_upload\n", encoding="utf-8")


def _bootloader_gates_dfu(p, name: str, overlay: Path, tmp: Path, jobs) -> None:
    """On a board with no stub (``STUB_BOOT_GATE``: the OpenMV Cam M4), have the bootloader this
    build makes take no DFU download and give out no upload on a closed chip
    (``stub/common/boot_gate.c``). Nothing checks what its DFU writes before the bootloader runs
    it, so a closed one writes nothing. The object takes TinyUSB's two DFU callbacks, and the
    overlay's ``boot_config.h`` renames the bootloader's own, which it calls on an open chip
    only; the overlay's ``board_config.h`` adds it to the bootloader's link alone. The firmware
    tree is not edited."""
    from . import stub as stub_mod
    if not stub_mod.boot_gate(name):
        return
    c = overlay / "boot_config.h"
    if not c.is_file():
        raise BuildError("%s: no boot_config.h in the firmware tree's board: its bootloader's DFU "
                         "cannot be gated, and a locked camera would take any firmware over USB"
                         % name, exit_code=2)
    obj = stub_mod.build_boot_gate(p, name, tmp / "boot_gate.o", jobs)
    h = overlay / "board_config.h"
    h.write_text(h.read_text(encoding="utf-8")
                 + "\n// openmv-ota: the bootloader's DFU gate, in its link only (once: the link\n"
                 "// script includes this file more than once).\n"
                 "#if defined(LINKER_SCRIPT) && defined(BOOTLOADER) && !defined(OMV_OTA_BOOT_GATE)\n"
                 "#define OMV_OTA_BOOT_GATE\nINPUT(%s)\n#endif\n" % obj.as_posix(), encoding="utf-8")
    c.write_text(c.read_text(encoding="utf-8")
                 + "\n// openmv-ota: DFU goes to boot_gate.o first, which refuses it on a closed chip.\n"
                 "#define tud_dfu_download_cb omv_ota_tree_download\n"
                 "#define tud_dfu_upload_cb omv_ota_tree_upload\n", encoding="utf-8")


def _firmware_lockdown(p, repo: Path, name: str, overlay: Path, tmp: Path, jobs) -> list[str]:
    """Have the firmware this build makes refuse, on a locked camera, the USB paths that could
    change what it runs: the REPL, and the IDE protocol's channel writes/ioctls/exec (script
    injection) -- the device lockdown (``stub/common/lockdown.c`` carries the design note).

    The lockdown is a relocatable object the stub's build makes with the port's secure boot
    read (the one the stub itself decides "closed" with), pulled into the FIRMWARE's link by the
    overlay's ``board_config.h`` (``INPUT``, on the firmware's linker script only: the
    bootloader's defines ``BOOTLOADER``) and wired by ``--wrap`` flags on the firmware's link,
    which the tree takes through its ``OMV_OTA_EXTRA_LDFLAGS`` hook (``firmware_carry/openmv/``
    carries that hook until openmv has it). On an open camera every wrapper calls straight
    through, so dev cameras are unchanged. Returns the wrapped symbols, for the link check
    (:func:`_check_lockdown_links`); empty when the lockdown does not apply to this board -- no
    boot stub (and no bootloader gate: the M4 has the lockdown without a stub), or a port that
    cannot read its fuses with no ``[ota].lockdown`` to force it."""
    from . import stub as stub_mod
    if get_board(name).stub is None and not stub_mod.boot_gate(name):
        return []
    obj = stub_mod.build_lockdown(p, name, tmp / "lockdown.o", jobs)
    if obj is None:                                  # no fuse read on this port, nothing forced
        return []
    h = overlay / "board_config.h"
    h.write_text(h.read_text(encoding="utf-8")
                 + "\n// openmv-ota: the device lockdown, in the firmware's link only (once: the link\n"
                 "// script includes this file more than once; the bootloader's defines BOOTLOADER).\n"
                 "#if defined(LINKER_SCRIPT) && !defined(BOOTLOADER) && !defined(OMV_OTA_LOCKDOWN)\n"
                 "#define OMV_OTA_LOCKDOWN\nINPUT(%s)\n#endif\n" % obj.as_posix(), encoding="utf-8")
    return list(stub_mod.LOCKDOWN_WRAPS)


def _check_lockdown_links(repo: Path, name: str, wraps: list[str]) -> None:
    """After the build, make sure the device lockdown really sits in the firmware's path.

    The wrappers guard something only if the firmware's calls were redirected to them -- what
    ``--wrap`` does, and it needs the ``OMV_OTA_EXTRA_LDFLAGS`` hook in the firmware's port
    makefile. A tree without the hook still links: the flags are simply never seen, nothing
    references the object's wrappers, ``--gc-sections`` drops them, and a locked camera keeps its
    REPL. So every wrapper's symbol must survive into the final ELF, which with sections
    garbage-collected means something called it. The names live in the ELF's string table, so a
    byte scan sees them without a toolchain ``nm``. Nothing to check when the lockdown did not
    apply, or when the build left no ELF."""
    if not wraps:
        return
    bdir = repo / "build" / name / "bin"
    elf = next((e for e in (bdir / "firmware_M55_HP.elf", bdir / "firmware.elf") if e.is_file()),
               None)
    if elf is None:
        return
    data = elf.read_bytes()
    missing = [w for w in wraps if ("__wrap_%s" % w).encode() not in data]
    if missing:
        raise BuildError("%s: the device lockdown is not in the firmware's path -- %s did not "
                         "survive the link, so nothing calls it: the firmware's link did not take "
                         "the --wrap flags (the tree lacks the OMV_OTA_EXTRA_LDFLAGS hook that "
                         "firmware_carry/openmv/lockdown-ldflags-hook.patch adds, or its port "
                         "makefile sets LDFLAGS after it). A locked camera would keep its REPL."
                         % (name, ", ".join("__wrap_" + m for m in missing)), exit_code=1)


_FLASH_ORIGIN_RE = re.compile(
    r"(?m)^([ \t]*#define[ \t]+OMV_FLASH(_[A-Z0-9]+)?_ORIGIN[ \t]+)(0[xX][0-9A-Fa-f]+|[0-9]+)\b")


def _flash_length_re(infix: str):
    """The LENGTH define that pairs with an ``OMV_FLASH<infix>_ORIGIN`` define."""
    return re.compile(r"(?m)^([ \t]*#define[ \t]+OMV_FLASH%s_LENGTH[ \t]+)\S+" % re.escape(infix))


def _relink_for_stub(overlay: Path, name: str, stub) -> None:
    """Move the firmware up to the boot stub's destination in the overlaid board config.

    On a board with a boot stub the stub takes the start of the firmware area and the
    firmware runs from ``stub.firmware_dest``, with ``stub.firmware_max`` bytes to grow into.
    The firmware is position-dependent, so it has to be linked there: the origin defines in
    ``board_config.h`` (``OMV_FLASH_TXT_ORIGIN`` on the stm32 boards, ``OMV_FLASH_ORIGIN`` on
    the alif ones, where each core has its own, ``OMV_FLASH_APP_ORIGIN`` *and*
    ``OMV_FLASH_TXT_ORIGIN`` on the mimxrt ones, whose image is a header block and then the
    text) and ``OMV_FIRM_ADDR`` in ``board_config.mk``. The origin to move is found by VALUE:
    the firmware's image starts today exactly where the stub goes. Every other
    ``OMV_FLASH*_ORIGIN`` that lies inside the stub's span (origin up to the destination)
    is a sub-region of that image and moves with it, keeping its offset; each one's LENGTH
    define (the one with the same name) becomes the window's size from there, so every
    region ends where the firmware window ends. The config must agree with the board table
    or the stub would jump into the wrong place, so one that does not is a build error, not
    a guess.

    The bootloader is built from this same config and jumps to ``OMV_FIRM_ADDR``: a -U/-D
    pair appended to the port's ``OMV_BOOT_CFLAGS`` keeps that jump at the stub's origin."""
    h = overlay / "board_config.h"
    try:
        text = h.read_text(encoding="utf-8")
    except OSError:
        raise BuildError("boards/%s/board_config.h not found in the firmware checkout; the "
                         "OTA firmware build relinks it for the boot stub" % name,
                         exit_code=2) from None
    hits = [m for m in _FLASH_ORIGIN_RE.finditer(text)
            if stub.origin <= int(m.group(3), 0) < stub.firmware_dest]
    if sum(1 for m in hits if int(m.group(3), 0) == stub.origin) != 1:
        raise BuildError("boards/%s/board_config.h does not place the firmware text at 0x%08X "
                         "exactly once (an OMV_FLASH_TXT_ORIGIN / OMV_FLASH_APP_ORIGIN / "
                         "OMV_FLASH_ORIGIN define), which the boot stub's relink expects -- the "
                         "board table and the firmware disagree" % (name, stub.origin), exit_code=2)
    # With a second text region the build's own link only measures: it gets the two regions'
    # combined length so an oversize firmware still links (and maps), and the relink that
    # follows puts FLASH_TEXT back to the window's true size (_patch_linker_script).
    span = stub.firmware_max + (stub.text2_max if stub.text2_dest is not None else 0)
    delta = stub.firmware_dest - stub.origin
    edits: list[tuple[int, int, str]] = []
    for m in hits:
        value, infix = int(m.group(3), 0), m.group(2) or ""
        length = _flash_length_re(infix).search(text, m.end())
        if length is None:
            raise BuildError("boards/%s/board_config.h has no OMV_FLASH%s_LENGTH define after "
                             "OMV_FLASH%s_ORIGIN, which the boot stub's relink expects -- the board "
                             "table and the firmware disagree" % (name, infix, infix), exit_code=2)
        size = span - (value - stub.origin)
        edits.append((m.start(3), m.end(3), "0x%08X" % (value + delta)))
        edits.append((length.start(), length.end(), length.group(1)
                      + ("%dK" % (size // 1024) if size % 1024 == 0 else "0x%X" % size)))
    if len({e[0] for e in edits}) != len(edits):
        raise BuildError("boards/%s/board_config.h pairs two origins with one OMV_FLASH*_LENGTH "
                         "define, which the boot stub's relink cannot move -- the board table and "
                         "the firmware disagree" % name, exit_code=2)
    new_h = text
    for s, e, rep in sorted(edits, reverse=True):       # from the end: offsets stay valid
        new_h = new_h[:s] + rep + new_h[e:]
    mk = overlay / "board_config.mk"
    try:
        text = mk.read_text(encoding="utf-8")
    except OSError:
        raise BuildError("boards/%s/board_config.mk not found in the firmware checkout; the "
                         "OTA firmware build relinks it for the boot stub" % name,
                         exit_code=2) from None
    text, n_addr = re.subn(r"(?m)^(OMV_FIRM_ADDR[ \t]*[:?]?=[ \t]*)\S+",
                           r"\g<1>0x%08X" % stub.firmware_dest, text)
    if n_addr != 1:
        raise BuildError("boards/%s/board_config.mk does not set OMV_FIRM_ADDR once, which the "
                         "boot stub's relink expects -- the board table and the firmware "
                         "disagree" % name, exit_code=2)
    if not text.endswith("\n"):
        text += "\n"
    text += ("\n# openmv-ota: the firmware moved up behind the boot stub (OMV_FIRM_ADDR above). The\n"
             "# bootloader built from this same config must keep jumping to the stub, at the start\n"
             "# of the firmware area; this pair overrides the port's -DOMV_BOOT_JUMP=$(OMV_FIRM_ADDR).\n"
             "OMV_BOOT_CFLAGS += -UOMV_BOOT_JUMP -DOMV_BOOT_JUMP=0x%08X\n" % stub.origin)
    # Both files checked before either is written: a refusal leaves the overlay as it was.
    h.write_text(new_h, encoding="utf-8")
    mk.write_text(text, encoding="utf-8")


def _module_names(text: bytes) -> set[str] | None:
    """The names ``import mod`` gives ``mod.<name>`` access to: what the module's top level
    defines, inside its ``if``/``try`` blocks too, and what a function makes ``global``. None
    when that cannot be told -- a module that does not parse (mpy-cross reports it, with its
    line) or that star-imports."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    names: set[str] = set()

    def top(body):
        for st in body:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(st.name)
            elif isinstance(st, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor,
                                 ast.With, ast.AsyncWith)):
                targets = (st.targets if isinstance(st, ast.Assign) else
                           [i.optional_vars for i in st.items if i.optional_vars is not None]
                           if isinstance(st, (ast.With, ast.AsyncWith)) else [st.target])
                for t in targets:
                    names.update(n.id for n in ast.walk(t) if isinstance(n, ast.Name))
            elif isinstance(st, (ast.Import, ast.ImportFrom)):
                for a in st.names:
                    if a.name == "*":
                        return False
                    names.add(a.asname or a.name.split(".")[0])
            for field_ in ("body", "orelse", "finalbody"):
                if not isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                        and isinstance(getattr(st, field_, None), list):
                    if top(getattr(st, field_)) is False:
                        return False
            for h in getattr(st, "handlers", []):
                if top(h.body) is False:
                    return False
        return True

    if top(tree.body) is False:
        return None
    for n in ast.walk(tree):
        if isinstance(n, ast.Global):
            names.update(n.names)
    return names


def _module_calls(text: bytes, modules) -> dict[str, set[str]]:
    """What a module of this tool reaches in each of ``modules``: ``mod.<name>`` through any
    name it imported ``mod`` as, and ``from mod import <name>``. A name it first asks
    ``hasattr(mod, ...)`` about is one it can do without, and is left out."""
    tree = ast.parse(text)
    alias: dict[str, str] = {}
    out: dict[str, set[str]] = {}
    optional: set[tuple[str, str]] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name in modules:
                    alias[a.asname or a.name] = a.name
        elif isinstance(n, ast.ImportFrom) and n.module in modules:
            out.setdefault(n.module, set()).update(a.name for a in n.names if a.name != "*")
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in alias:
            out.setdefault(alias[n.value.id], set()).add(n.attr)
        elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "hasattr"
              and len(n.args) == 2 and isinstance(n.args[0], ast.Name) and n.args[0].id in alias
              and isinstance(n.args[1], ast.Constant) and isinstance(n.args[1].value, str)):
            optional.add((alias[n.args[0].id], n.args[1].value))
    return {m: {x for x in v if (m, x) not in optional} for m, v in out.items()}


def _check_device_modules(projects: dict, tools: list) -> None:
    """Refuse a firmware whose own modules call into a device module the project keeps an older
    copy of. ``device/openmv_wdt.py`` and ``device/openmv_log.py`` are the project's files, frozen
    next to this tool's ``boot.py`` and installer, and nothing brought them forward with the
    tool: a project made with openmv-ota 1.0.13 built under 1.0.14 froze a ``openmv_wdt`` with
    no ``stub_running()`` beside a ``boot.py`` that calls it, and every boot of that firmware
    stopped on an AttributeError before the factory keys window opened. The project's own edits
    stay its own: only a name this tool's code calls and the copy lacks refuses the build."""
    if not projects:
        return
    defined = {mod[:-3]: _module_names(text) for mod, text in projects.items()}
    defined = {m: v for m, v in defined.items() if v is not None}
    gaps = []
    for caller, path in tools:
        for mod, wanted in sorted(_module_calls(Path(path).read_bytes(), defined).items()):
            for attr in sorted(wanted - defined[mod]):
                gaps.append((mod, attr, caller))
    if not gaps:
        return
    from openmv_ota import __version__
    one = len({m for m, _, _ in gaps}) == 1
    raise BuildError(
        "%s. The project's cop%s older than openmv-ota %s's, and the firmware would stop on "
        "an AttributeError at boot: `openmv-ota project lib update` brings %s up to date and "
        "keeps your settings (ENABLED, UART, ...)."
        % ("; ".join("device/%s.py has no %s, which %s uses" % g for g in gaps),
           "y is" if one else "ies are", __version__, "it" if one else "them"),
        exit_code=1)


def _project_bytes(p, rel: str, what: str) -> bytes:
    """A file of the PROJECT that goes into the firmware, read. Inside the project and not
    through a link: what is read here is frozen into an image that leaves the build machine,
    and a checked-out project is not a reason to trust where its paths lead -- an ``[ota].ca``
    of ``/proc/self/environ``, or a ``device/openmv_log.py`` linked to a credentials file,
    put the build machine's secrets in the firmware."""
    root = Path(p.root).resolve()
    path = Path(p.root) / rel
    resolved = path.resolve()
    if Path(rel).is_absolute() or resolved != root / Path(rel) or not resolved.is_relative_to(root):
        raise BuildError("%s (%r) must be a file inside the project, not a link and not a path "
                         "out of it" % (what, rel), exit_code=1)
    if resolved.is_dir():                         # a bare IsADirectoryError, before
        raise BuildError("%s (%r) is a directory, not a file" % (what, rel), exit_code=1)
    return resolved.read_bytes()


_PEM_CERT = re.compile(rb"-----BEGIN CERTIFICATE-----\r?\n.*?-----END CERTIFICATE-----", re.S)


def _pem_bundle(p, rel: str, what: str) -> bytes:
    """A project file that is a PEM certificate bundle, read (see :func:`_project_bytes`): its
    certificates, and nothing around them.

    mbedtls reads a bundle's ``BEGIN CERTIFICATE`` blocks and passes over the rest, so a
    bundle's text (its header, each root's name and fingerprint) would be frozen into the
    firmware for nothing: 1.9 KB of the hosted cloud's roots, which the OpenMV Cam H7 Plus's
    OTA firmware overflowed by 796 bytes with (2026-12-29), and ~58 KB of the public bundle."""
    certs = _PEM_CERT.findall(_project_bytes(p, rel, what))
    if not certs:
        raise BuildError("%s (%r) does not look like a PEM certificate bundle" % (what, rel),
                         exit_code=1)
    return b"\n".join(certs) + b"\n"


def _recovery_ca(p, t) -> bytes:
    """The TLS anchors baked into the firmware, read at build time: ``_ota_config.CA_PEM``.

    This is the device's ONE frozen trust store -- recovery uses it, and so does the runtime
    (``openmv_ota.builtin_ca()``) -- so it is paid for once, read straight out of flash, and is
    there even when the romfs is gone. Recovery runs exactly then, so on a board that verifies
    it must hold real anchors: an empty CA_PEM there leaves TLS with nothing to verify against.

    ``[ota].ca`` when set (``project new`` points it at ``certs/root.pem``: the hosted OpenMV
    Cloud's roots by default, or ``--ca``'s file) -- on every board, including the ones below.
    With it unset, a board flagged ``tls_verify: false`` (the discontinued M4/M7/H7) gets an
    EMPTY CA_PEM and connects unverified (:func:`_tls_verify_stamp` says so to the device). A
    board whose firmware has the room (``recovery_ca_bundle`` in boards.json) freezes the
    project's full public bundle -- ``certs/ca.pem``, scaffolded at ``project new``. A board
    without the room (the ~186 KB bundle overflows FLASH_TEXT on the 1792 KB parts) refuses
    rather than ship a recovery that cannot connect."""
    rel = (p.config.ca or "").strip()
    if rel:
        try:
            return _pem_bundle(p, rel, "ota.ca")
        except OSError as e:
            raise BuildError("ota.ca %r is not readable: %s" % (rel, e)) from None
    if not t.tls_verify:
        return b""
    if t.recovery_ca_bundle:
        bundle = p.root / "certs" / "ca.pem"
        try:
            return _pem_bundle(p, "certs/ca.pem", "the project's CA bundle")
        except OSError as e:
            raise BuildError(
                "%s: [ota].ca is unset and the project's CA bundle (%s) is not readable: %s\n"
                "recovery needs TLS anchors in the firmware -- restore the bundle "
                "(re-run `project new`) or point [ota].ca at your server's root(s)."
                % (t.name, bundle, e)) from None
    raise BuildError(
        "%s: [ota].ca is unset, and this board's firmware cannot hold the public CA "
        "bundle (~186 KB overflows its flash budget).\n"
        "Recovery needs TLS anchors in the firmware: point [ota].ca at a PEM holding the "
        "root(s) your server's certificate chains to -- for the hosted OpenMV Cloud, a copy "
        "of openmv_ota/data/%s (what `project new` scaffolds as certs/root.pem)."
        % (t.name, CLOUD_ROOTS.name))


def _tls_verify_stamp(p, t) -> bool:
    """``_ota_config.TLS_VERIFY``: False only where :func:`_recovery_ca` froze no anchors on
    purpose -- a ``tls_verify: false`` board with ``[ota].ca`` unset. Everything else stamps
    True, including such a board when the project opts in with ``[ota].ca``. The device reads it
    only when it has no anchors, and a firmware without the stamp counts as True."""
    return bool((p.config.ca or "").strip()) or t.tls_verify


def _stub_record_addr(name: str) -> int | None:
    """Where this board's boot stub keeps its install record (``StubLayout.record_addr``,
    ``docs/design/firmware-updates.md``), or None on a board without a stub."""
    stub = get_board(name).stub
    return stub.record_addr if stub is not None else None


def _slot_crypt(name: str) -> bool:
    """Whether this board's boot stub keeps the ROMFS slots ciphertext at rest
    (``StubLayout.encrypted``), so the installer must write its slot through the cipher."""
    stub = get_board(name).stub
    return stub is not None and stub.slot_crypt


def _firmware_keys_engine(name: str) -> bool:
    """Whether this board's FIRMWARE keys and switches on the slot cipher's engine (the AE3:
    the key goes in through a service the stub does not carry), so boot.py needs
    ``openmv_slot_engine``."""
    return _slot_crypt(name) and _stub_port(name) == "alif"


def _firmware_makes_key(name: str) -> bool:
    """Whether the flash key is the camera's own, made by the FIRMWARE on its first boot and
    kept in the key area (``StubLayout.slots_encrypted``: the AE3, and the STM32H743 boards
    with no engine), so boot.py needs ``openmv_slot_engine`` and the ``flash_crypt`` module
    the key area's address."""
    stub = get_board(name).stub
    return stub is not None and stub.slots_encrypted


def _slot_crypt_base(name: str) -> int | None:
    """The flash address of the ROMFS partition's first byte, on an encrypting board whose
    partition the firmware reaches as a block device (the RT1062): the slot cipher's keystream
    runs on flash addresses, and a block device has none to give the installer. None where
    the partition is memory-mapped (the installer takes the address of the map), and on a
    board that does not encrypt."""
    if not _slot_crypt(name):
        return None
    from openmv_ota.flash.targets import flash_config

    blhost = flash_config(name).raw.get("blhost")
    return int(blhost["romfs_addr"], 16) if blhost else None


def _cloud_stamp(name: str) -> tuple[str | None, str | None]:
    """``(_ota_config.CLOUD, _ota_config.LIVE_FRAMESIZE)`` for board ``name``: its boards.json
    cloud level and Live frame-size cap (None where it has none)."""
    b = get_board(name)
    return b.cloud, b.live_framesize


def _render_ota_config(p, name: str, payload_keys: dict[int, bytes]) -> str:
    """Generate ``_ota_config.py`` -- the build-time constants the frozen ``boot.py``
    reads: the partition geometry, this device's ``product_id`` + the running firmware's
    platform version (both exactly as the romfs build stamps them into trailers), and
    the trusted public keys (revoked keys are dropped, so the device stops trusting
    them after this firmware update)."""
    from openmv_ota.ota import geometry
    from openmv_ota.ota.keys import read_root_keys
    from openmv_ota.project.config import derive_product_id
    from openmv_ota.project.project import ProjectPaths

    t = p.board(name)
    override = p.config.overrides.get(name, {})
    bid = override.get("product_id")
    product_id = int(bid) if bid is not None else derive_product_id(p.config.name, name)

    # THE CAMERA'S TRUST: the roots, and only the roots. boot.py verifies a slot's certificate
    # against these and the slot's signature against the certified key; the installer does the
    # same with the certificate an update manifest carries. So a new signing key needs no
    # firmware change, and no key table of the firmware's can go stale.
    roots = "".join("    %d: %r,\n" % (r.root_id, bytes.fromhex(r.pubkey))
                    for r in read_root_keys(ProjectPaths(p.root).root_keys))
    # The PAYLOAD keys, which are SECRET -- unlike the trusted set above, which is
    # public and committed. They are here, in the firmware, and deliberately not in
    # the romfs: the romfs is the thing being downloaded, so a key inside it would
    # be a key anyone who can reach the artifact already has. Reading them out of a
    # frozen module means reading the flash off a board.
    payload = "".join("    %d: %r,\n" % (kid, key) for kid, key in sorted(payload_keys.items()))
    return (
        "# Generated by `openmv-ota build firmware` -- do not edit.\n"
        "# Build-time constants the frozen boot.py reads.\n"
        "PARTITION_SIZE = %d\n" % t.partition_size
        + "FRONT_SIZE = %d\n" % t.front_size
        + "CONTROL_STRIDE = %d\n" % t.control_stride
        + "CONTROL_BLOCK = %d\n" % geometry.control_block(t.erase_size)  # NOT the erase block:
        #   the device only ever uses this for control-sector OFFSETS, and it gets the real
        #   erase size from the runtime (rom_ioctl(6)). Stamping the erase block here is what
        #   let the two meanings blur -- see geometry.control_block.
        
        + "PRODUCT_ID = %d\n" % product_id
        + "ACCOUNT_ID = %r\n" % p.config.account_id
        # The board name system.json carries, for recovery's check-in: with no image there is
        # no system.json, and the server's registration gate keys on (board, device id).
        + "BOARD = %r\n" % name
        # THE MODE THE DEVICE IS BUILT FOR. Derived from geometry (A/B wherever two slots fit),
        # honouring the project's single_image opt-out. boot.py needs it to know whether there is a
        # second slot to fall back to at all -- on a SINGLE board a failed trial means recovery,
        # not a reboot into the other half.
        + "MODE = %r\n" % geometry.resolve_mode(t.partition_size, t.erase_size,
                                                single_image=p.config.single_image)
        # BOOTS A TRIAL GETS TO CONFIRM ITSELF. Default 3; the costs are lopsided (a FALSE
        # rejection costs a full re-download the server then offers again, while an extra
        # attempt on a genuinely bad image costs one reboot), which is the whole argument for
        # more than one. It stays small and configurable because retries only help a failure
        # that self-resets: a HANG now hangs N times instead of once. 1 reproduces v1 exactly.
        + "MAX_ATTEMPTS = %d\n" % p.config.max_attempts
        # THE BOOT STUB'S INSTALL RECORD, on a board that has a stub: the last 4 KiB of the
        # firmware area (just past the install window). boot.py mounts the slot it names.
        + "STUB_RECORD_ADDR = %r\n" % _stub_record_addr(name)
        # THE SLOT CIPHER, on a board whose stub keeps the ROMFS slots encrypted: the installer
        # writes the other slot as ciphertext (the flash_crypt module, keyed by the chip).
        + "SLOT_CRYPT = %r\n" % _slot_crypt(name)
        + "SLOT_CRYPT_BASE = %r\n" % _slot_crypt_base(name)
        # RECOVERY CONFIG -- in the FIRMWARE, deliberately, not the romfs. A device whose image is
        # gone still needs both of these to reach the server, which is exactly when recovery runs;
        # keeping them in the app is what made recovery impossible in v1. CA_PEM is empty only
        # where TLS_VERIFY is False (see _recovery_ca), and it is the only frozen copy: the
        # runtime reads it too.
        + "SERVER_URL = %r\n" % p.config.server_url
        + "CA_PEM = %r\n" % _recovery_ca(p, t)
        + "TLS_VERIFY = %r\n" % _tls_verify_stamp(p, t)
        # WHAT THIS BOARD DOES ON THE HOSTED CLOUD (boards.json `cloud`), so the device SDK
        # never starts what the board cannot carry: "no-live" builds no relay stream, and
        # "ota-only" no datalake sinks either. None = a board with no level. LIVE_FRAMESIZE is
        # the Live frame-size cap a "full" board downscales to (None elsewhere).
        + "CLOUD = %r\nLIVE_FRAMESIZE = %r\n" % _cloud_stamp(name)
        + "PLATFORM_VERSION = %d\n" % int(p.lock.firmware.get("version_code", 0))
        + "BUILD_TIME = %d\n" % _build_time(p)
        + "ROOT_KEYS = {\n%s}\n" % roots
        + "PAYLOAD_KEYS = {\n%s}\n" % payload
    )


def _build_time(p) -> int:
    """The clock floor for ``openmv_rtc``: Unix seconds for the lock's
    ``generated_at``. A device's clock cannot legitimately read earlier than
    this, which is how the firmware detects a dead or unset RTC without a
    network round trip.

    Taken from the LOCK rather than the wall clock at build time, so a build
    stays reproducible: the same lock yields the same firmware. 0 if the lock
    predates the field or cannot be parsed -- openmv_rtc then reports the clock
    untrusted rather than trusting a floor it doesn't have."""
    stamp = getattr(p.lock, "generated_at", "") or ""
    try:
        from datetime import datetime, timezone
        return int(datetime.fromisoformat(
            stamp.replace("Z", "+00:00")).replace(tzinfo=timezone.utc).timestamp())
    except (ValueError, TypeError):
        return 0


def _install_verify_module(repo: Path) -> Path | None:
    """Drop the ECDSA verify C module into the firmware's ``modules/`` dir so the
    openmv build auto-compiles it (it globs ``modules/*.c``). Returns the installed
    path for the caller to remove after the build, or None if a file is already
    there (left intact rather than clobbered)."""
    dst = repo / "modules" / _VERIFY_MODULE
    if dst.exists():
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_VERIFY_C, dst)
    return dst


def _stage_key_package(mods: Path, name: str) -> list[str]:
    """Write this board's key package into ``mods/openmv_se/`` -- the shared ``__init__``, the
    one module for its key home (the chip's driver, or ``soft`` for its key area), and its
    wiring as ``board.py`` -- and return the files to freeze, relative to ``mods``. Nothing on
    a board with no keys. Every other driver would be dead flash on this board."""
    from openmv_ota.romfs.boards import load_boards

    board = load_boards().get(name)
    se = board.secure_element if board else None
    if se is None:
        return []
    pkg = mods / _KEY_PACKAGE.name
    pkg.mkdir()
    # trust.py (signed check-ins, lockboxes) unless the board has no room for it: the M4
    stems = ["__init__", se["chip"]] + (["trust"] if se.get("trust", True) else [])
    for stem in stems:
        shutil.copy2(_KEY_PACKAGE / ("%s.py" % stem), pkg / ("%s.py" % stem))
    if se["chip"] == "soft":                        # the board's key area: no wiring
        wiring = ("# Generated by `openmv-ota build` for %s -- this board keeps its own keys.\n"
                  "from .soft import SecureElement  # noqa: F401\nBUS = None\n" % name)
    else:
        wiring = ("# Generated by `openmv-ota build` for %s -- this board's secure element.\n"
                  "from .%s import SecureElement  # noqa: F401\n"
                  "BUS = %d\nADDR = 0x%02x\nENABLE = %r\nFREQ = %d\nRECOVER = %r\n"
                  % (name, se["chip"], se["bus"], se["addr"], se["enable"], se["freq"],
                     se.get("recover")))
    (pkg / "board.py").write_text(wiring, encoding="utf-8")
    return ["%s/%s.py" % (pkg.name, stem) for stem in stems + ["board"]]


def _soft_key_store(name: str) -> dict | None:
    """The board's key area (``secure_element`` chip ``soft`` in boards.json), or None."""
    from openmv_ota.romfs.boards import load_boards

    board = load_boards().get(name)
    se = board.secure_element if board else None
    return se if se and se["chip"] == "soft" else None


def _install_key_store_module(repo: Path, name: str) -> Path | None:
    """On a board that keeps its own keys, drop the key-store C module into the firmware's
    ``modules/`` dir with the board's key-area address defined at its top -- board data, so
    the C knows only how to program its port's flash, never where. Returns the installed path
    for the caller to remove after the build; None on any other board, or if a file is
    already there (left intact rather than clobbered)."""
    se = _soft_key_store(name)
    dst = repo / "modules" / _KEY_STORE_MODULE
    if se is None or dst.exists():
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    # Where the firmware makes the camera's flash key, a key record binds it (key_store.bind).
    bind = "#define OMV_FLASH_KEY_BIND (1)\n" if _firmware_makes_key(name) else ""
    dst.write_text("// Added by `openmv-ota build firmware`: %s's key area (boards.json).\n"
                   "#define OMV_KEY_AREA_ADDR (0x%08XUL)\n%s\n" % (name, se["key_area"], bind)
                   + _KEY_STORE_C.read_text(encoding="utf-8"), encoding="utf-8")
    return dst


# The engine's stream cipher in software, per stub port: what the firmware's module is built on.
_CRYPT_STREAMS = {"stm32": "ports/stm32/mce_stream", "mimxrt": "ports/mimxrt/bee_stream",
                  "alif": "ports/alif/ecb_slot"}
# The link-time wrap the Alif module needs: its engine deciphers every read of the flash
# part's memory map, so the one function /flash and the USB drive read through is replaced
# by the module's (flash_crypt.c). LIBS is the one variable of the port's link line a board
# config can still add to (the port assigns LDFLAGS after including it).
_ALIF_READ_WRAP = "-Wl,--wrap=ospi_flash_read"


def _stub_port(name: str) -> str:
    """The stub port a board builds with: ``PORT`` in its ``boards/<name>/board.mk``."""
    from . import stub as stub_mod

    text = (stub_mod.STUB_DIR / "boards" / name / "board.mk").read_text(encoding="utf-8")
    m = re.search(r"(?m)^PORT\s*:=\s*(\S+)", text)
    if m is None or m.group(1) not in _CRYPT_STREAMS:
        raise BuildError("%s: no slot cipher for the stub port %r"
                         % (name, m.group(1) if m else None), exit_code=1)
    return m.group(1)


def _flash_crypt_sources(name: str = "OPENMV_N6") -> str:
    """The ``flash_crypt`` module as one C file: the stub's AES-128 and the board's
    engine-stream sources (``lib/aes``, ``ports/stm32/mce_stream``,
    ``ports/mimxrt/bee_stream`` or ``ports/alif/ecb_slot``) pasted above the module, their
    local includes dropped, so the firmware build's ``modules/*.c`` glob compiles exactly the
    cipher the stub programs with -- one copy of that code, in the stub tree. Where the key
    is the camera's own (:func:`_firmware_makes_key`) the stub's reader of it comes too."""
    from . import stub as stub_mod

    stream = _CRYPT_STREAMS[_stub_port(name)]
    own_key = _firmware_makes_key(name)
    local = ('#include "aes128.h"', '#include "mce_stream.h"', '#include "bee_stream.h"',
             '#include "ecb_slot.h"', '#include "flash_key.h"')
    files = ["lib/aes/aes128.h", "lib/aes/aes128.c"]
    if own_key:
        files += ["lib/aes/flash_key.h", "lib/aes/flash_key.c"]
    files += [stream + ".h", stream + ".c"]
    parts = []
    for rel in files:
        text = (stub_mod.STUB_DIR / rel).read_text(encoding="utf-8")
        parts.append("".join(line for line in text.splitlines(keepends=True)
                             if not line.startswith(local)))
    text = _FLASH_CRYPT_C.read_text(encoding="utf-8")
    parts.append("".join(line for line in text.splitlines(keepends=True)
                         if not line.startswith(local)))
    head = "// Generated by `openmv-ota build firmware`: the stub's cipher sources, then the module.\n"
    if own_key:
        # Where the camera keeps its own flash key, which the module reads (boards.json).
        se = _soft_key_store(name)
        if se is None:
            raise BuildError("%s: its slot cipher keeps the camera's key in the key area, and "
                             "the board table gives it none" % name, exit_code=1)
        head += "#define OMV_KEY_AREA_ADDR (0x%08XUL)\n" % se["key_area"]
    return head + "\n".join(parts)


def _install_crypt_module(repo: Path, name: str) -> Path | None:
    """On a board whose stub keeps the ROMFS slots encrypted, drop the ``flash_crypt`` C module
    (the installer's slot cipher) into the firmware's ``modules/`` dir. Returns the installed
    path for the caller to remove after the build; None on any other board, or if a file is
    already there (left intact rather than clobbered)."""
    stub = get_board(name).stub
    dst = repo / "modules" / _FLASH_CRYPT_MODULE
    if stub is None or not stub.slot_crypt or dst.exists():
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(_flash_crypt_sources(name), encoding="utf-8")
    return dst


def _install_stub_wdt_module(repo: Path, name: str) -> Path | None:
    """On a board with a boot stub, drop the ``stub_wdt`` C module (the firmware's view of the
    watchdog the stub arms) into the firmware's ``modules/`` dir. Returns the installed path
    for the caller to remove after the build; None on any other board, or if a file is already
    there (left intact rather than clobbered)."""
    dst = repo / "modules" / _STUB_WDT_MODULE
    if get_board(name).stub is None or dst.exists():
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_STUB_WDT_C, dst)
    return dst


def _install_lockdown_module(repo: Path, linked: bool) -> Path | None:
    """Where the firmware links the device lockdown (``linked``), drop the ``lockdown`` C module
    (``lockdown.closed()``: the lockdown's own answer, for the frozen Python) into the
    firmware's ``modules/`` dir. Returns the installed path for the caller to remove after the
    build; None where there is no lockdown, or if a file is already there (left intact)."""
    dst = repo / "modules" / _LOCKDOWN_MODULE
    if not linked or dst.exists():
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_LOCKDOWN_C, dst)
    return dst


# openmv's tools/gen_linker.py, before it read OMV_BOARD_CONFIG_DIR (the line the fix replaces).
_GENLINK_STOCK = 'board_dir = f"boards/{args.board}"'
_GENLINK_FIXED = ('board_dir = os.environ.get("OMV_BOARD_CONFIG_DIR", "").rstrip("/") '
                  'or f"boards/{args.board}"')


def _gen_linker_for_overlay(repo: Path, tmp: Path) -> str | None:
    """The linker-script generator the build runs, as a ``GENLINK`` value (a path from the
    firmware's ``tools/``), when the firmware's own one would ignore the overlay; None when it
    reads it already.

    The overlay moves the board's flash origin, and the Makefile exports
    ``OMV_BOARD_CONFIG_DIR`` to every step of the build -- but openmv's ``tools/gen_linker.py``
    read ``boards/<board>/board_config.h`` regardless, so the firmware linked at the stock
    origin (see :func:`_check_stub_link`). Until the checkout carries the fix, the build runs
    a copy with it, written in the wrapper directory: the firmware tree is not edited, and the
    Makefile's ``GENLINK`` is a plain ``:=``, so the command line wins. A checkout that has the
    fix runs its own, and so does one whose generator this does not recognize -- a branch can
    carry a fix of its own (a ``--board-dir`` argument the port passes, on the H7 Plus's WINC
    branch): what the build links is checked after it (:func:`_check_stub_link`), so a
    generator that still ignores the overlay is refused there, on what it actually did."""
    src = repo / "tools" / "gen_linker.py"
    if not src.is_file():
        return None                         # no generated linker scripts: nothing to carry
    text = src.read_text(encoding="utf-8")
    if ("OMV_BOARD_CONFIG_DIR" in text or text.count(_GENLINK_STOCK) != 1
            or "\nimport os\n" not in text):
        return None                         # its own, fixed or not: the link check judges
    dst = tmp / "gen_linker.py"
    dst.write_text(text.replace(_GENLINK_STOCK, _GENLINK_FIXED), encoding="utf-8")
    return os.path.relpath(dst, repo / "tools")


def _lowest_flash_address(elf: Path, lo: int, hi: int) -> int | None:
    """The lowest address an allocated section of a 32-bit little-endian ELF starts at in
    ``[lo, hi)``, or None when none does."""
    data = elf.read_bytes()
    shoff, = struct.unpack_from("<I", data, 32)
    shentsize, shnum = struct.unpack_from("<HH", data, 46)
    starts = []
    for i in range(shnum):
        _name, _type, flags, addr, _offset, size = struct.unpack_from("<6I", data, shoff + i * shentsize)
        if flags & 0x2 and size and lo <= addr < hi:          # SHF_ALLOC
            starts.append(addr)
    return min(starts, default=None)


def _check_stub_link(repo: Path, name: str, stub) -> None:
    """A stub board's firmware is written at the stub's destination, so it has to be linked
    there. The overlay moves the board's flash origin, but openmv's ``tools/gen_linker.py``
    builds the linker script from ``boards/<board>/board_config.h`` unless it reads
    ``OMV_BOARD_CONFIG_DIR``: the firmware then links at the stock origin, every address in
    it is off by the stub's size, and the stub jumps into the wrong bytes -- the camera never
    starts. Refused here, before anything can flash it. A build that left no ELF has nothing
    to check."""
    bdir = repo / "build" / name / "bin"
    elf = next((e for e in (bdir / "firmware_M55_HP.elf", bdir / "firmware.elf") if e.is_file()),
               None)
    if elf is None:
        return
    low = _lowest_flash_address(elf, stub.origin, stub.firmware_dest + stub.firmware_max)
    if low is not None and low != stub.firmware_dest:
        raise BuildError("%s: the OTA firmware is linked at 0x%08X, but the boot stub runs it from "
                         "0x%08X: flashed, the camera would not start. Its linker script did not "
                         "follow the OTA build's board overlay (OMV_BOARD_CONFIG_DIR) -- the "
                         "firmware's build no longer generates it the way this tool expects"
                         % (name, low, stub.firmware_dest), exit_code=1)


def _check_dfu_gate_links(repo: Path, name: str) -> None:
    """On a board whose bootloader gates DFU uploads -- the read block, where a closed chip
    reads nothing back over USB -- make sure the gate still sits in the DFU stack's path.

    The gate is ``boot_verify.o``'s strong ``tud_dfu_upload_cb``; the overlay renames the tree's
    own upload callback to ``omv_ota_tree_upload`` (a ``#define`` in ``boot_config.h``) so
    TinyUSB's weak call binds to the gate and the real reader is reached only through it
    (:func:`_bootloader_checks_stub`). That holds only while the rename does not reach TinyUSB's
    own translation unit: ``dfu_device.c`` does not include ``boot_config.h`` today, so its
    callback is still named ``tud_dfu_upload_cb``. If a firmware tree force-included
    ``boot_config.h`` there, TinyUSB's callback would be the renamed reader, the gate would be
    dead code, and a locked camera would hand its flash back over USB. Caught here, after the
    build: TinyUSB's ``dfu_device`` object must still carry ``tud_dfu_upload_cb`` and never the
    renamed reader. The symbol names live in the object's string table, so a byte scan sees
    them without a toolchain ``nm``."""
    from . import stub as stub_mod
    gated = ["upload"] + (["download"] if stub_mod.boot_gate(name) else [])
    if stub_mod.boot_magic(name) is None and len(gated) == 1:   # no DFU gate on this bootloader
        return
    objs = list((repo / "build" / name / "boot").rglob("dfu_device.o"))
    if not objs:                                 # no TinyUSB DFU class in the bootloader: nothing to gate
        return
    for obj in objs:
        data = obj.read_bytes()
        for op in gated:
            if b"omv_ota_tree_" + op.encode() in data:
                raise BuildError(
                    "%s: the bootloader's DFU %s gate is bypassed -- TinyUSB's %s carries the "
                    "renamed callback (omv_ota_tree_%s), so a DFU %s reaches the camera's flash "
                    "without the closed-chip check. boot_config.h's rename leaked into TinyUSB's "
                    "translation unit (a force-include?); a locked camera would answer it over "
                    "USB. The gate must stay the object's tud_dfu_%s_cb."
                    % (name, op, obj.name, op, op, op), exit_code=1)
            if b"tud_dfu_%s_cb" % op.encode() not in data:
                raise BuildError(
                    "%s: TinyUSB's %s does not reference tud_dfu_%s_cb, the callback the DFU "
                    "gate takes -- the firmware tree's DFU stack is not the one this openmv-ota "
                    "knows how to gate" % (name, obj.name, op), exit_code=1)


def _check_bootloader_room(name: str, boot: Path) -> None:
    """A bootloader that grows into the board's key area is refused: its keys sit at the end
    of the boot partition, and flashing such a bootloader would overwrite them."""
    se = _soft_key_store(name)
    if se is not None and boot.stat().st_size > se["bootloader_max"]:
        raise BuildError("the %s bootloader is %d bytes, but must stay within %d: past that is "
                         "the board's key area (0x%08X), which flashing it would overwrite"
                         % (name, boot.stat().st_size, se["bootloader_max"], se["key_area"]),
                         exit_code=1)


# --- a second text region ------------------------------------------------------------------
#
# The STM32H7 boards have a 128 KiB flash sector the bootloader jumps past and nothing uses
# (0x08020000, the internal filesystem's, which every OTA board keeps on its QSPI part).
# Behind the stub the firmware window is one sector smaller than the stock firmware was
# linked for, so the firmware gets that sector back as a second text region: after the
# build's own link, the tool reads the linker map, packs whole objects (text + rodata) into
# the sector biggest-first, re-runs the build's link command with the same linker script
# plus a FLASH_TEXT2 region and an output section that claims them, and cuts the ELF in two.
# The firmware tree is never edited: the build's generated script is patched in the build
# directory and the link command is the one `make -n` prints.

TEXT2_SECTION = ".text2"
TEXT2_MARGIN = 2048                 # alignment slack the packer leaves in the region
TEXT2_RELINKS = 4                   # link attempts before the fit is declared impossible
TEXT2_STEP = 64                     # extra slack given back per attempt: moving N bytes frees
                                    # less than N in the main window (alignment padding)
TEXT2_IMAGE = "firmware_text2.bin"  # beside firmware.bin -> <board>-firmware-text2.bin

_MAP_INPUT = re.compile(r"^ (\.(?:text|rodata)(?:\.\S*)?)(?:\s+0x([0-9a-fA-F]+)\s+0x([0-9a-fA-F]+)\s+(\S.*))?$")
# A merged string section (`.rodata.<fn>.str1.4`): ld prints the FIRST contributor with the
# whole merged pool's size (one Portenta object read as 94 KiB of a 58-byte section) and
# then the input's own size on a "(size before relaxing)" line. The own size is what moves
# with the object, so it replaces the pool size. (The frozen bytecode's strings are ~45 KiB
# on the Nicla: leaving merged sections out undercounted it as badly as the pool overcounted.)
_MAP_BEFORE_RELAX = re.compile(r"^\s+0x([0-9a-fA-F]+)\s+\(size before relaxing\)\s*$")
_MAP_CONT = re.compile(r"^\s+0x([0-9a-fA-F]+)\s+0x([0-9a-fA-F]+)\s+(\S.*)$")
_LD_ARCHIVE = re.compile(r"^(.*\.a)\((.+)\)$")


def _make_output(repo: Path, args: list[str]) -> str:
    try:
        return subprocess.run([MAKE, *args], cwd=str(repo), check=True, capture_output=True,
                              text=True).stdout
    except FileNotFoundError:
        raise BuildError("make not found - a firmware build toolchain is required",
                         exit_code=1) from None
    except subprocess.CalledProcessError as e:
        raise BuildError("make -n failed (make %s): exit %d" % (" ".join(args), e.returncode),
                         exit_code=1) from None


def _run_cmd(repo: Path, argv: list[str], env: dict | None) -> None:
    try:
        subprocess.run(argv, cwd=str(repo), check=True, env=env)
    except FileNotFoundError:
        raise BuildError("%s not found - the firmware's toolchain is required" % argv[0],
                         exit_code=1) from None
    except subprocess.CalledProcessError as e:
        raise BuildError("firmware relink failed (%s): exit %d" % (" ".join(argv[:3]), e.returncode),
                         exit_code=1) from None


_LD_OVERFLOW = re.compile(r"region `([A-Za-z0-9_]+)' overflowed by (\d+) bytes")


def _run_link(repo: Path, argv: list[str], env: dict | None) -> dict[str, int]:
    """Run a link, echoing its output. Returns ``{}`` on success, or ``{region: bytes}`` for
    every region ld reports as overflowed when that is why it failed; any other failure (or a
    missing toolchain) is a :class:`BuildError` like :func:`_run_cmd`."""
    try:
        r = subprocess.run(argv, cwd=str(repo), env=env, capture_output=True, text=True)
    except FileNotFoundError:
        raise BuildError("%s not found - the firmware's toolchain is required" % argv[0],
                         exit_code=1) from None
    sys.stdout.write(r.stdout)
    sys.stderr.write(r.stderr)
    if r.returncode == 0:
        return {}
    over = {m.group(1): int(m.group(2)) for m in _LD_OVERFLOW.finditer(r.stderr)}
    if not over:
        raise BuildError("firmware relink failed (%s): exit %d" % (" ".join(argv[:3]), r.returncode),
                         exit_code=1)
    return over


def _link_command(repo: Path, name: str, build_args: list[str]) -> list[str]:
    """The firmware's final link, as its Makefile runs it: the `make -n` line that writes
    ``firmware.elf`` through a ``-Wl,-T`` linker script. Anything else means the firmware's
    build changed shape and the relink would be guessing, so it is refused."""
    for line in _make_output(repo, ["-n", *build_args]).splitlines():
        if " -o " in line and "firmware.elf" in line and "-Wl,-T" in line:
            return shlex.split(line)
    raise BuildError("%s: could not find the firmware link command in `make -n` (a line writing "
                     "firmware.elf with a -Wl,-T linker script) -- the firmware's build changed "
                     "shape, so the second text region cannot be relinked" % name, exit_code=2)


def _map_text_objects(map_text: str) -> dict[str, int]:
    """``{object: bytes}`` each object contributes to the ``.text`` output section (its text and
    rodata input sections, after dead-code removal, a merged string section at its own size), from a
    GNU ld map. An archive member reads ``lib.a(member.o)``, as the map writes it. Both line
    shapes are read: a short section name with its address/size/object on the same line, a
    long one with them on the next."""
    sizes: dict[str, int] = {}
    in_text = False
    pending = False
    last: tuple[str, int] | None = None          # the input section just counted, for a relax line
    for line in map_text.splitlines():
        if line and not line[0].isspace():
            in_text = line.split()[0] == ".text" if line.split() else False
            pending = False
            last = None
            continue
        if not in_text:
            continue
        r = _MAP_BEFORE_RELAX.match(line)
        if r:
            if last is not None:
                obj, counted = last
                sizes[obj] += int(r.group(1), 16) - counted
            last = None
            continue
        m = _MAP_INPUT.match(line)
        if m:
            last = None
            if m.group(2) is None:
                pending = True
                continue
            obj, n = m.group(4).strip(), int(m.group(3), 16)
            sizes[obj] = sizes.get(obj, 0) + n
            last = (obj, n)
            pending = False
            continue
        if pending:
            c = _MAP_CONT.match(line)
            if c:
                obj, n = c.group(3).strip(), int(c.group(2), 16)
                sizes[obj] = sizes.get(obj, 0) + n
                last = (obj, n)
            pending = False
            continue
        last = None
    return sizes


def _pack_text2(sizes: dict[str, int], budget: int, prefer=(), exclude=()) -> list[str]:
    """The objects that go in the second region: ``prefer`` patterns first (in order), then
    first-fit decreasing over the rest, whole objects only, never a startup object (the vector
    table's and the clock bring-up's) or an ``exclude`` match. Deterministic: ties by name."""
    def movable(obj):
        base = obj.rsplit("/", 1)[-1]
        return not (base.startswith("startup_") or base.startswith("system_stm32")
                    or any(x in obj for x in exclude))
    order = []
    for pat in prefer:
        order += sorted((o for o in sizes if pat in o and o not in order), key=lambda o: (-sizes[o], o))
    order += sorted((o for o in sizes if o not in order), key=lambda o: (-sizes[o], o))
    chosen, used = [], 0
    for obj in order:
        n = sizes[obj]
        if n <= 0 or not movable(obj) or used + n > budget:
            continue
        chosen.append(obj)
        used += n
    return chosen


def _ld_pattern(obj: str) -> str:
    """An input-section pattern for an object as the map names it: a plain path as is, an
    archive member as ``archive:member``."""
    m = _LD_ARCHIVE.match(obj)
    return "%s:%s" % (m.group(1), m.group(2)) if m else obj


def _patch_linker_script(text: str, dest: int, length: int, objects: list[str],
                         main_length: int | None = None) -> str:
    """The build's generated linker script plus the second region: ``FLASH_TEXT2`` after
    ``FLASH_TEXT`` in MEMORY (and ``FLASH_TEXT`` back to ``main_length``, the window's true
    size, where the measuring link was given more), and a ``.text2`` output section ahead of
    ``.text`` that claims the chosen objects' text and rodata (input sections go to the first
    rule that matches). A script without those two anchors is refused rather than guessed at."""
    mem = re.search(r"(?m)^([ \t]*)FLASH_TEXT[ \t]*\(rx\)[ \t]*:[^\n]*$", text)
    sec = re.search(r"(?m)^[ \t]*\.text[ \t]*:[^\n]*$", text)
    if mem is None or sec is None:
        raise BuildError("the firmware's linker script has no FLASH_TEXT region or .text section "
                         "where the second text region expects them -- cannot relink", exit_code=2)
    main = mem.group(0)
    if main_length is not None:
        main, n = re.subn(r"LENGTH[ \t]*=[ \t]*[^,\s}]+", "LENGTH = 0x%X" % main_length, main, count=1)
        if n != 1:
            raise BuildError("the firmware's linker script spells FLASH_TEXT without a LENGTH -- "
                             "cannot relink", exit_code=2)
    region = "\n%sFLASH_TEXT2 (rx)  : ORIGIN = 0x%08X, LENGTH = 0x%X" % (mem.group(1), dest, length)
    text = text[:mem.start()] + main + region + text[mem.end():]
    sec = re.search(r"(?m)^[ \t]*\.text[ \t]*:[^\n]*$", text)
    rules = "".join("    %s(.text .text.* .rodata .rodata.*)\n" % _ld_pattern(o) for o in objects)
    section = ("  /* openmv-ota: the second text region, packed by `build firmware` */\n"
               "  %s : ALIGN(4)\n  {\n%s  } >FLASH_TEXT2\n\n" % (TEXT2_SECTION, rules))
    return text[:sec.start()] + section + text[sec.start():]


def _relink_text2(repo: Path, name: str, build_args: list[str], layout, sdk_home) -> None:
    """Relink the firmware the build just produced with a second text region and split the
    ELF into ``firmware.bin`` (the main window) and ``firmware_text2.bin`` (the region)."""
    cmd = _link_command(repo, name, build_args)
    lds = next((a[len("-Wl,-T"):] for a in cmd if a.startswith("-Wl,-T")), None)
    mapf = next((a[len("-Wl,-Map="):] for a in cmd if a.startswith("-Wl,-Map=")), None)
    if lds is None or mapf is None or "-o" not in cmd:
        raise BuildError("%s: the firmware link command names no linker script, map or output "
                         "-- cannot relink the second text region" % name, exit_code=2)
    lds_path, map_path = repo / lds, repo / mapf
    elf = repo / cmd[cmd.index("-o") + 1]
    map_text = map_path.read_text(encoding="utf-8", errors="replace")
    # Keep the measuring link's map beside the final one: the relink overwrites it, and the
    # choice below can only be checked against what it was made from.
    map_path.with_name(map_path.stem + "_measure" + map_path.suffix).write_text(map_text, encoding="utf-8")
    sizes = _map_text_objects(map_text)
    env = None
    gcc = _sdk_gcc_bin(sdk_home)
    if gcc is not None:                                 # the Makefile put the SDK on its own PATH
        env = dict(os.environ, PATH="%s%s%s" % (gcc, os.pathsep, os.environ.get("PATH", "")))
    patched = lds_path.with_name(lds_path.stem + "_text2" + lds_path.suffix)
    script = lds_path.read_text(encoding="utf-8")
    # The packer leaves TEXT2_MARGIN of the region to alignment it cannot see in the map. When
    # the main window still overflows by less than that margin, the firmware does fit: pack
    # again with the margin shrunk by the shortfall (plus a step, since the bytes an object
    # takes with it come back minus padding) and let the linker judge. Every attempt is a
    # real link, so the second region can never silently overfill -- ld refuses it.
    margin = TEXT2_MARGIN
    for attempt in range(TEXT2_RELINKS):
        chosen = _pack_text2(sizes, layout.text2_max - margin,
                             layout.text2_prefer, layout.text2_exclude)
        moved = sum(sizes[o] for o in chosen)
        print("%s: second text region plan: %d objects, %d of %d bytes: %s"
              % (name, len(chosen), moved, layout.text2_max,
                 ", ".join("%s=%d" % (o.rsplit("/", 1)[-1], sizes[o]) for o in chosen)))
        patched.write_text(_patch_linker_script(script, layout.text2_dest, layout.text2_max,
                                                chosen, main_length=layout.firmware_max),
                           encoding="utf-8")
        relink = [("-Wl,-T%s" % patched) if a.startswith("-Wl,-T") else a for a in cmd]
        over = _run_link(repo, relink, env)
        if not over:
            break
        short = over.get("FLASH_TEXT", 0)
        if set(over) != {"FLASH_TEXT"} or short + TEXT2_STEP >= margin or attempt == TEXT2_RELINKS - 1:
            raise BuildError("%s: the firmware does not fit its window even with the second text "
                             "region (%s); drop something from the board's build"
                             % (name, ", ".join("%s over by %d bytes" % kv for kv in sorted(over.items()))),
                             exit_code=1)
        margin -= short + TEXT2_STEP
        print("%s: FLASH_TEXT short by %d bytes -- repacking the second region with %d bytes of slack"
              % (name, short, margin))
    objcopy = re.sub(r"gcc$", "objcopy", cmd[0])
    _run_cmd(repo, [objcopy, "-Obinary", "--remove-section=%s" % TEXT2_SECTION, str(elf),
                    str(elf.with_name("firmware.bin"))], env)
    _run_cmd(repo, [objcopy, "-Obinary", "--only-section=%s" % TEXT2_SECTION, str(elf),
                    str(elf.with_name(TEXT2_IMAGE))], env)
    biggest = ", ".join(o.rsplit("/", 1)[-1] for o in chosen[:4])
    print("%s: second text region at 0x%08X holds %d objects, %d of %d bytes (%s%s)"
          % (name, layout.text2_dest, len(chosen), moved, layout.text2_max, biggest,
             ", ..." if len(chosen) > 4 else ""))


def _collect_outputs(repo: Path, name: str, out_dir: Path) -> list[Path]:
    """Copy the firmware image(s) the build produced into ``out_dir``. Both ports
    name their images ``firmware*.bin`` in ``build/<board>/bin``: stm32 emits a
    single ``firmware.bin``; Alif emits a per-core ``firmware_M55_HP.bin`` /
    ``firmware_M55_HE.bin``. The bootloader-combined ``openmv.bin`` and the unpadded
    ``firmware.toc`` are deliberately not collected (the AE3's padded ``firmware_pad.toc``,
    written alongside its bootloader, is)."""
    bdir = repo / "build" / name / "bin"
    collected: list[Path] = []
    for src in sorted(bdir.glob("firmware*.bin")):
        # firmware.bin -> <board>-firmware.bin;
        # firmware_M55_HP.bin -> <board>-firmware-M55_HP.bin.
        suffix = src.stem[len("firmware"):].lstrip("_")
        dst_name = "%s-firmware-%s.bin" % (name, suffix) if suffix \
            else "%s-firmware.bin" % name
        collected.append(_copy(src, out_dir / dst_name))
    if not collected:
        raise BuildError("firmware build produced no image for %s (looked for "
                         "firmware*.bin in %s)" % (name, bdir), exit_code=1)
    boot = bdir / "bootloader.bin"
    if boot.exists():                              # the OpenMV bootloader (STM32/N6 ports);
        _check_bootloader_room(name, boot)
        collected.append(_copy(boot, out_dir / ("%s-bootloader.bin" % name)))   # `flash bootloader`
    toc = bdir / "firmware_pad.toc"
    if toc.exists():                               # AE3: the padded TOC written with the SBL
        collected.append(_copy(toc, out_dir / ("%s-firmware_pad.toc" % name)))  # bootloader
    return collected


def _copy_wifi_blobs(repo: Path, name: str, out_dir: Path) -> list[Path]:
    """Copy a board's flash-time wifi/bt blobs (the Arduino CYW4343 firmware) out of the
    firmware tree alongside its image, so the output dir is a self-contained, version-matched
    flashable set -- the blob is pinned to the exact firmware just built, not whatever the
    checkout holds at flash time. A no-op for boards that don't bundle any."""
    from openmv_ota.romfs.boards import load_boards

    board = load_boards().get(name)
    flash = board.flash if board else None
    if not flash or not flash.get("wifi"):
        return []
    src_dir = repo / flash["wifi_dir"]
    copied = []
    for w in flash["wifi"]:
        src = src_dir / w["file"]
        if not src.exists():
            raise BuildError("wifi blob %s not found in the firmware tree (expected at %s)"
                             % (w["file"], src), exit_code=1)
        copied.append(_copy(src, out_dir / w["file"]))
    return copied


def _copy(src: Path, dst: Path) -> Path:
    shutil.copy2(src, dst)
    return dst


def _ensure_mpy_cross(repo: Path) -> None:
    """Build the host ``mpy-cross`` on its own if the firmware tree hasn't yet.

    ``make TARGET=<board>`` builds ``mpy-cross`` as a side effect, but the openmv
    Makefile ``export``s the board's ARM ``CFLAGS``, which leak into that host
    sub-build and make a *from-scratch* ``mpy-cross`` fail to compile -- the host
    compiler rejects ``-mcpu=cortex-m7`` and friends. Building it here in its own
    ``make`` invocation, where no board CFLAGS are in scope, sidesteps the leak; the
    board build then reuses the binary instead of rebuilding it. A tree that already
    has ``mpy-cross`` built (or that isn't micropython-based) is left untouched.
    """
    mpy_dir = repo / "lib" / "micropython" / "mpy-cross"
    if not mpy_dir.is_dir() or (mpy_dir / "build" / "mpy-cross").exists():
        return
    # Strip compiler-flag vars so nothing in our environment leaks into this host
    # build either (the board-CFLAGS leak above is the openmv Makefile's doing, but
    # an inherited CFLAGS would break it just the same).
    env = {k: v for k, v in os.environ.items()
           if k not in ("CFLAGS", "CXXFLAGS", "CPPFLAGS")}
    try:
        subprocess.run([MAKE, "-C", str(mpy_dir)], check=True, env=env)
    except FileNotFoundError:
        raise BuildError("make not found - a firmware build toolchain is required",
                         exit_code=1) from None
    except subprocess.CalledProcessError as e:
        raise BuildError("mpy-cross build failed (make -C %s): exit %d"
                         % (mpy_dir, e.returncode), exit_code=1) from None


def _sdk_gcc_bin(sdk_home) -> Path | None:
    """The SDK's ``gcc/bin`` when the project names an SDK that has one, else None."""
    if sdk_home is None:
        return None
    gcc = Path(sdk_home) / "gcc" / "bin"
    return gcc if gcc.is_dir() else None


@contextlib.contextmanager
def _sdk_gcc_first(sdk_home):
    """Put the SDK's gcc at the head of ``PATH`` for the make calls inside.

    The firmware Makefile does this itself (``export PATH := $(SDK_DIR)/gcc/bin:...``), but
    GNU make before 4.4 does not hand an exported variable to ``$(shell)``, and the tree's
    toolchain check asks ``$(shell arm-none-eabi-gcc -dumpversion)``: on a host whose own
    PATH has another arm gcc, a Cortex-M55 build dies on that gcc's version before the SDK's
    is ever used. Nothing changes when the project names no SDK gcc."""
    gcc = _sdk_gcc_bin(sdk_home)
    if gcc is None:
        yield
        return
    old = os.environ.get("PATH")
    os.environ["PATH"] = "%s%s%s" % (gcc, os.pathsep, old or "")
    try:
        yield
    finally:
        if old is None:
            del os.environ["PATH"]
        else:
            os.environ["PATH"] = old


def _run_make(repo: Path, args: list[str]) -> None:
    try:
        subprocess.run([MAKE, *args], cwd=str(repo), check=True)
    except FileNotFoundError:
        raise BuildError("make not found - a firmware build toolchain is required",
                         exit_code=1) from None
    except subprocess.CalledProcessError as e:
        raise BuildError("firmware build failed (make %s): exit %d"
                         % (" ".join(args), e.returncode), exit_code=1) from None
