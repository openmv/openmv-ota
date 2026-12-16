"""Project orchestration: create, load, resolve the snapshot, diff, and setup."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import secrets
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from openmv_ota import __version__
from openmv_ota.ota import geometry
from openmv_ota.ota.algorithms import ES256, algorithm_for
from openmv_ota.ota.keys import write_private
from openmv_ota.romfs import boards as boards_mod

from . import (
    cache,
    config as config_mod,
    gitrepo,
    lock as lock_mod,
    passphrase as passphrase_mod,
    payload_keys,
    sdk_install,
)
from .config import LOCAL_NAME, OtaConfig
from .errors import ProjectError
from .outdir import check_project
from .resolve import firmware as fw_res
from .resolve import micropython as mp_res
from .resolve import sdk as sdk_res
from .resolve.board import ResolvedBoard, resolve_board
from .resolve.submodules import resolve_submodules

GENERATED_BY = "openmv-ota %s" % __version__

# The CA root bundle the device verifies OTA download TLS against, fetched fresh when
# an OTA project is created (the curl/Mozilla bundle). No offline fallback: creating an
# OTA project needs network anyway (the SDK), and a stale vendored snapshot would rot.
CA_BUNDLE_URL = "https://curl.se/ca/cacert.pem"

# The project folder holding a coprocessor core's app (a slaved second partition,
# e.g. AE3's M55_HE). Built as a plain romfs and written by the main core.
COPROCESSOR_APP = "app-coprocessor"

_GITIGNORE = """\
# openmv-ota: machine-local settings (never commit)
openmv-ota.local.toml

# private signing material
keys/*.pem
keys/*.key
keys/private/
keys/.dev-passphrase
keys-backup.bin

# build artefacts
build/
releases/*.bin
"""


@dataclass(frozen=True)
class ProjectPaths:
    root: Path

    @property
    def config(self) -> Path:
        return self.root / config_mod.CONFIG_NAME

    @property
    def lock(self) -> Path:
        return self.root / lock_mod.LOCK_NAME

    @property
    def local(self) -> Path:
        return self.root / LOCAL_NAME

    @property
    def gitignore(self) -> Path:
        return self.root / ".gitignore"

    @property
    def readme(self) -> Path:
        return self.root / "README.md"

    @property
    def trusted_keys(self) -> Path:
        return self.root / "keys" / "trusted_keys.json"

    @property
    def root_keys(self) -> Path:
        return self.root / "keys" / "root_keys.json"

    @property
    def private_keys_dir(self) -> Path:
        return self.root / "keys" / "private"

    @property
    def app_dir(self) -> Path:
        return self.root / "app"

    @property
    def app_settings(self) -> Path:
        return self.root / "app" / "settings.json"

    @property
    def coprocessor_app_dir(self) -> Path:
        return self.root / COPROCESSOR_APP


# --- snapshot resolution ----------------------------------------------------

def resolve_snapshot(
    repo: Path,
    config: OtaConfig,
    *,
    sdk_home_override: Path | None,
    config_digest: str,
    now: str,
) -> tuple[lock_mod.Lock, list[str]]:
    """Resolve a full lock from the firmware checkout. Does not enforce SDK
    presence (callers do that for new/sync via :func:`ensure_sdk`)."""
    if not gitrepo.is_git_repo(repo):
        raise ProjectError("not a git repository: %s" % repo)

    ver = fw_res.resolve_firmware_version(repo)
    mp = mp_res.resolve_micropython(repo)
    sdk_info = sdk_res.resolve_sdk(repo, sdk_home_override)
    vela = sdk_res.resolve_vela(sdk_info.home)
    stedgeai = sdk_res.resolve_stedgeai(sdk_info.home)
    mpy_cross = sdk_res.resolve_mpy_cross(repo, mp)

    warnings: list[str] = []
    resolved: list[dict] = []
    for name in config.boards:
        override = config.overrides.get(name, {})
        try:
            bcfg = boards_mod.get_board(name)
        except KeyError as e:
            raise ProjectError(str(e)) from None
        if bcfg.unsupported:                         # a retired board -- can't be a target
            raise ProjectError("board %r is no longer supported: %s"
                               % (name, bcfg.unsupported), exit_code=1)
        # Every partition the board declares is a target -- there is nothing to
        # configure per partition: a coprocessor partition is slaved to the main one
        # (the main core owns it), so the tool always builds them all. A
        # ``partition_size`` override only makes sense for the main OTA partition.
        for part in bcfg.partitions:
            per = ({k: v for k, v in override.items() if k in ("partition_size",)}
                   if part.role == "main" else {})
            rb, w = resolve_board(repo, name, part.index, per)
            warnings.extend(w)
            resolved.append(asdict(rb))
    resolved.sort(key=lambda r: (r["name"], r["partition_index"]))

    lock = lock_mod.Lock(
        generated_by=GENERATED_BY,
        generated_at=now,
        config_digest=config_digest,
        ota=config.ota,
        firmware={
            "version": ver.string,
            "version_parts": {"major": ver.major, "minor": ver.minor, "patch": ver.patch},
            "version_code": ver.code,
            "remote": gitrepo.remote_url(repo),
            "commit": gitrepo.head_commit(repo),
            "branch": gitrepo.current_branch(repo),
            "describe": gitrepo.describe(repo),
            "dirty": gitrepo.is_dirty(repo),
        },
        micropython={
            "commit": gitrepo.head_commit(repo / mp_res.MICROPYTHON_SUBPATH),
            "version": mp.version,
            "prerelease": mp.prerelease,
            "mpy_abi_version": mp.mpy_abi_version,
            "mpy_sub_version": mp.mpy_sub_version,
        },
        sdk={"version": sdk_info.declared_version},
        toolchain={
            "mpy_cross": {"version": mpy_cross.version, "mpy_abi_version": mp.mpy_abi_version},
            "vela": {"version": vela.version, "found": vela.found},
            "stedgeai": {"version": stedgeai.version, "found": stedgeai.found},
        },
        submodules=resolve_submodules(repo),
        targets={"boards": list(config.boards), "resolved": resolved},
    )
    return lock, warnings


def ensure_sdk(repo: Path, override: Path | None, install_sdk: bool) -> sdk_res.SdkInfo:
    """Verify the SDK is installed and matches; optionally download + install it.

    The install is pure Python (download + verify + extract; see
    :mod:`openmv_ota.project.sdk_install`), so it needs no ``make`` -- which matters
    because the SDK it installs is what *provides* ``make`` for the firmware build."""
    info = sdk_res.resolve_sdk(repo, override)
    if info.installed and info.stamp_matches:
        return info
    if not install_sdk:
        if not info.installed:
            raise ProjectError(
                "OpenMV SDK %s not installed at %s; pass --install-sdk to download it "
                "(or --sdk-home to point at an existing install)."
                % (info.declared_version, info.home)
            )
        raise ProjectError(
            "OpenMV SDK at %s is version %s but the firmware wants %s; reinstall "
            "or pass --install-sdk." % (info.home, info.stamp_version, info.declared_version)
        )
    sdk_install.install_sdk(info.declared_version, info.home)
    info = sdk_res.resolve_sdk(repo, override)
    if not (info.installed and info.stamp_matches):
        raise ProjectError("SDK still not correct at %s after install" % info.home, exit_code=1)
    return info


# Per-board override keys that are pure identity (not firmware-resolved geometry):
# editing them must not invalidate the lock, so they're excluded from the digest and
# read straight from the config by the build.
_IDENTITY_OVERRIDE_KEYS = ("product_id", "board_name")


def _app_only_warnings(lock: lock_mod.Lock) -> list[str]:
    """One warning per board whose releases carry the app alone (no boot stub: the
    discontinued M4/M7/H7). A warning and not a refusal: the board works, it just does less,
    and the same line is written into the scaffolded config above the boards list."""
    out = []
    for rb in lock.targets.get("resolved", []):
        if rb.get("role", "main") != "main":
            continue
        cap = boards_mod.update_capability(rb["name"])
        if cap is not None and not cap.firmware:
            out.append("%s takes app-only updates (%s): its firmware never updates over the "
                       "air" % (rb["name"], boards_mod.capability_line(rb["name"])))
    return out


def _ensure_ota_capable(lock: lock_mod.Lock) -> None:
    """Raise if any resolved target's ROMFS partition cannot host OTA **in any mode**.

    A partition too small for two slots is no longer disqualifying: it builds in
    single-image mode instead (one slot, no fallback — see ``geometry.derive_mode``). What
    remains disqualifying is a partition with no room for an image even then, which is pure
    arithmetic and cannot be worked around."""
    bad = [rb for rb in lock.targets.get("resolved", [])
           if rb.get("role", "main") == "main"
           and geometry.derive_mode(rb["partition_size"], rb["erase_size"]) is None]
    if not bad:
        return
    lines = [
        "%s (partition %d): %d-byte ROMFS, %d-byte erase block -> the %d-byte control area "
        "alone does not fit"
        % (rb["name"], rb["partition_index"], rb["partition_size"], rb["erase_size"],
           geometry.slot_overhead(rb["erase_size"]))
        for rb in bad
    ]
    raise ProjectError(
        "not OTA-capable: the ROMFS partition has no room for an image plus its control "
        "sectors, in either mode:\n  - " + "\n  - ".join(lines)
        + "\nBuild without --ota (a single image that fills the partition).", exit_code=1)


def _ensure_ota_mbedtls(lock: lock_mod.Lock) -> None:
    """Raise if any target board's firmware is built without mbedtls. The device OTA
    ``boot.py`` verifies image signatures with an mbedtls-backed C module, so a board
    that doesn't compile mbedtls can't run OTA -- e.g. the QEMU/FVP emulator boards
    (MPS2/MPS3), which build with ``MICROPY_SSL_MBEDTLS = 0``."""
    bad = sorted({rb["name"] for rb in lock.targets.get("resolved", [])
                  if not rb.get("mbedtls", True)})
    if not bad:
        return
    raise ProjectError(
        "not OTA-capable: %s build firmware without mbedtls, which the OTA boot.py "
        "needs to verify image signatures on-device. Build without --ota (a single "
        "image that fills the partition)." % ", ".join(bad), exit_code=1)


# What the OTA tooling needs from the firmware's micropython. These four landed upstream
# (micropython 57a7b25, which openmv master pins), so the tooling no longer CARRIES them:
# it used to cherry-pick pinned SHAs into lib/micropython, which broke the moment a merged
# PR branch was garbage-collected and `project new` died with "fatal: bad object". What is
# left is the part that was always the useful half -- saying plainly which feature a
# too-old firmware is missing, rather than building against it and failing on a camera.
_FW_REQUIREMENTS = (
    {
        "pr": "19348",
        "summary": "ranged romfs erase",
        "why": ("the OTA installer's incremental FRONT erase -- without it a whole-slot erase "
                "stalls USB and faults partway through on a large XIP slot (the N6's 12 MiB XSPI)"),
        "sentinel_path": "extmod/vfs.h",
        "sentinel": "MP_VFS_ROM_IOCTL_GET_MIN_PREPARE",
        "required": True,
    },
    {
        "pr": "8356e67",                # a commit, not a PR: it landed straight on master
        "summary": "PEM parsing in the common mbedtls config",
        "why": ("the OTA installer verifies its download's TLS against a PEM CA bundle; without "
                "this, mbedtls is built DER-only and the handshake cannot load the roots"),
        "sentinel_path": "extmod/mbedtls/mbedtls_config_common.h",
        "sentinel": "MBEDTLS_PEM_PARSE_C",
        "required": True,
    },
    {
        "pr": "19350",
        "summary": "STM32 WWDG watchdog",
        "why": ("the deep-sleep-safe windowed watchdog (machine.WDT('WWDG')) the opt-in "
                "openmv_wdt uses on stm32/N6 -- the default IWDG keeps counting through deep sleep"),
        "sentinel_path": "ports/stm32/machine_wdt.c",
        "sentinel": "machine_wwdt",
        "required": False,
    },
    {
        "pr": "19084",
        "summary": "machine.mem_backup (alif watchdog prereq)",
        "why": "the backup registers the AE3's watchdog reset-cause reporting reads",
        "sentinel_path": "ports/alif/mpconfigport.h",
        "sentinel": "MICROPY_PY_MACHINE_MEM_BACKUP",
        "required": False,
    },
    {
        "pr": "19399",
        "summary": "ALIF watchdog",
        "why": "machine.WDT on the AE3, which the opt-in openmv_wdt uses there",
        "sentinel_path": "ports/alif/machine_wdt.c",
        "sentinel": None,       # a NEW file -> its existence is the sentinel
        "required": False,
    },
)


def _feature_ref(feat: dict) -> str:
    """How to name the change upstream: a PR number, or a bare commit for one that landed
    straight on master."""
    ref = feat["pr"]
    return "micropython#" + ref if ref.isdigit() else "micropython " + ref


def _feature_present(mpy: Path, feat: dict) -> bool:
    """Whether this micropython already has the feature -- the file exists, and (when the
    feature adds to an existing file) contains its marker."""
    path = mpy / feat["sentinel_path"]
    if not path.exists():
        return False
    if feat["sentinel"] is None:
        return True
    try:
        return feat["sentinel"] in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _check_ota_firmware_support(repo: Path) -> None:
    """Refuse a firmware whose micropython lacks a feature the OTA installer NEEDS, and name
    the opt-in ones it lacks rather than letting them go missing quietly.

    Called before the lock is snapshotted. A firmware this tooling does not recognise (no
    version header, no micropython tree) is left alone."""
    try:
        fw_res.resolve_firmware_version(repo)
    except ProjectError:
        return                                       # no version header -> not a tree we manage
    mpy = repo / mp_res.MICROPYTHON_SUBPATH
    if not (mpy / "extmod" / "vfs.h").exists():
        return                                       # not a micropython tree we recognise
    for feat in _FW_REQUIREMENTS:
        if _feature_present(mpy, feat):
            continue
        if feat["required"]:
            raise ProjectError(
                "this firmware's micropython lacks %s (%s), which the OTA installer needs -- %s. "
                "Move the firmware pin forward; everything on this list has been upstream since "
                "2026-08-13." % (_feature_ref(feat), feat["summary"], feat["why"]), exit_code=1)
        print("note: this firmware's micropython lacks %s (%s) -- %s. It stays unavailable until "
              "the firmware pin moves forward."
              % (_feature_ref(feat), feat["summary"], feat["why"]))


def _digest(config: OtaConfig) -> str:
    """Digest the *firmware-relevant* config — the fields that, if changed, would
    invalidate the resolved lock. Excludes release/identity state (``version``,
    ``product_id``, ``board_name``), metadata (name/vendor), and cosmetic edits, so
    setting a product id or bumping the version never trips drift."""
    geometry = {
        board: {k: v for k, v in ov.items() if k not in _IDENTITY_OVERRIDE_KEYS}
        for board, ov in config.overrides.items()
    }
    geometry = {board: ov for board, ov in geometry.items() if ov}  # drop now-empty entries
    relevant = {"boards": config.boards, "overrides": geometry, "ota": config.ota}
    blob = json.dumps(relevant, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


# --- create -----------------------------------------------------------------

def create_project(
    root: Path,
    *,
    firmware: Path,
    boards: list[str],
    product: str | None,
    vendor: str | None,
    sdk_home_override: Path | None,
    install_sdk: bool,
    allow_dirty: bool,
    force: bool,
    now: str,
    ota: bool = False,
    ca: str | None = None,
    sig_alg: int = ES256,
    ota_keys: int = 32,
    factory_keys: int = 8,
    app_version: str = "1.0.0",
    key_passphrase: str | None = None,
    dev: bool = False,
    keys_from: Path | None = None,
    new_keys: bool = False,
    watchdog: bool = False,
) -> tuple[lock_mod.Lock, list[str]]:
    repo = firmware.expanduser().resolve()
    if not gitrepo.is_git_repo(repo):
        raise ProjectError("not a git repository: %s" % repo)

    paths = ProjectPaths(root)
    root.mkdir(parents=True, exist_ok=True)
    check_project(paths.root)        # --force on a directory someone else made: before a write
    keep_keys = False
    if new_keys and not ota:
        raise ProjectError("--new-keys replaces an OTA project's signing keys: it goes with "
                           "--ota", exit_code=1)
    if watchdog and not ota:
        raise ProjectError("--watchdog arms the OTA app's watchdog: it goes with --ota",
                           exit_code=1)
    if not ota and paths.trusted_keys.exists():
        # rewritten without [ota], the config forgets which key signs, and the keys stay
        raise ProjectError("%s holds signing keys: this is an OTA project -- pass --ota"
                           % paths.trusted_keys.parent, exit_code=1)
    if paths.config.exists() and not force:
        raise ProjectError("%s already exists; use --force" % paths.config.name, exit_code=1)

    config_mod.validate_boards(boards)
    name = product or root.resolve().name

    ensure_sdk(repo, sdk_home_override, install_sdk)

    # An OTA project's firmware must carry the ranged romfs erase the installer needs -- checked
    # before resolve_snapshot below, so a firmware that cannot run the installer is refused here
    # rather than discovered on a camera.
    if ota:
        _check_ota_firmware_support(repo)

    warnings: list[str] = []
    provisioned = None

    ca_rel = None
    if ota and ca:
        ca_rel = _install_ca(paths, ca)
    elif ota and _boards_without_bundle(boards):
        ca_rel = _install_cloud_roots(paths)
    cloud = ota and not ca and ca_rel is not None
    config_text = config_mod.render_config(
        name, vendor, boards, ota=ota, signing_key_id=None, ca=ca_rel, cloud_roots=cloud,
    )
    # Parse the rendered text so the digest/resolve see exactly what lands on disk
    # (incl. the scaffolded per-board sections) — otherwise `verify` would see drift.
    config = config_mod.parse_config(config_text, name)
    digest = _digest(config)
    lock, w = resolve_snapshot(
        repo, config, sdk_home_override=sdk_home_override, config_digest=digest, now=now,
    )
    warnings += w
    if config.ota:
        # Capability first, keys second: a board that can't host OTA at all should say
        # so, not complain about key passphrases (and no keys get generated for it).
        _ensure_ota_capable(lock)  # fail before writing anything for an impossible board
        _ensure_ota_mbedtls(lock)
        warnings += _app_only_warnings(lock)
        # THE KEYS A PROJECT HAS ARE KEPT. `--force` rewrites a project's files; replacing
        # its roots and signing keys ends every update to a fleet that trusts them, and is
        # asked for by name (`--new-keys`), not as a side effect of rewriting a config.
        keep_keys = keys_from is None and paths.trusted_keys.exists() and not new_keys
        if keys_from is None and paths.trusted_keys.exists() and new_keys:
            warnings.append(
                "this regenerates the signing keys; devices already in the field trust the "
                "OLD keys and will REJECT updates signed by the new ones (you'd have to "
                "re-flash them). Only do this for a fresh fleet -- back up the old keys first")
        if keep_keys:
            try:
                signing_key_id = config_mod.load_config(paths.config).signing_key_id
            except ProjectError:
                signing_key_id = None
            if signing_key_id is None:
                raise ProjectError(
                    "%s holds signing keys, and no project config says which one is current: "
                    "restore the config, or pass --new-keys to replace the keys (a fleet that "
                    "trusts them can then no longer be updated)" % paths.trusted_keys.parent,
                    exit_code=1)
        if keys_from is not None:
            # Checked before anything else touches the source, so "that is not a project
            # with keys" is the error rather than one about its passphrase file.
            _shared_key_source(keys_from)
            if paths.trusted_keys.exists() and not new_keys and \
                    Path(keys_from).expanduser().resolve() != paths.root.resolve():
                raise ProjectError(
                    "%s already holds signing keys: taking another project's replaces them, and "
                    "a fleet that trusts them can then no longer be updated -- pass --new-keys "
                    "to do that" % paths.trusted_keys.parent, exit_code=1)
        if dev and keys_from is not None:
            # Shared keys stay encrypted under the passphrase they were minted with, so a
            # throwaway one would produce PEMs this project cannot open. Take the source's.
            src_dev = passphrase_mod.dev_passphrase_path(Path(keys_from).expanduser().resolve())
            if not src_dev.exists():
                raise ProjectError(
                    "--dev --keys-from needs the source project to be a dev project too "
                    "(no cached passphrase at %s); pass --key-passphrase-file instead"
                    % src_dev, exit_code=1)
            key_passphrase = src_dev.read_text().strip()
        elif keep_keys:
            pass                                     # nothing is minted: no passphrase to take
        elif dev:
            key_passphrase = secrets.token_hex(16)   # random throwaway passphrase, cached in-project
        elif not key_passphrase:
            raise ProjectError(
                "an OTA project's signing keys are encrypted -- pass --key-passphrase-file, or "
                "--dev for a throwaway key (which the production build rail then refuses)",
                exit_code=1)
        if keys_from is not None:
            signing_key_id, w = _adopt_keys(paths, keys_from, boards, key_passphrase)
        elif keep_keys:
            w = []
        else:
            provisioned, w = _provision_keys(sig_alg, factory_keys, ota_keys, key_passphrase)
            signing_key_id = provisioned.signing_key_id
        warnings += w
        # Re-render with the real signing key id. Key identity is digest-neutral (rotation
        # updates it in place via set_signing_key_id without invalidating the lock), so the
        # digest/lock resolved above still match the final on-disk config.
        config_text = config_mod.render_config(
            name, vendor, boards, ota=ota, signing_key_id=signing_key_id, ca=ca_rel,
            cloud_roots=cloud,
        )
        config = config_mod.parse_config(config_text, name)
    if lock.firmware["dirty"] and not allow_dirty:
        warnings.append("firmware checkout is dirty; the pinned commit does not "
                        "fully capture the build. Commit or pass --allow-dirty.")

    paths.config.write_text(config_text, encoding="utf-8")
    lock_mod.write(paths.lock, lock)
    if provisioned is not None:
        _write_keys(paths, provisioned)
        # The issuer: the helper root 0 certifies once, here, so desk keys can be certified
        # later without the root leaving the drawer -- see project/issuer.
        from . import issuer as issuer_mod
        issuer_mod.replace(paths.root, key_passphrase)      # fresh keys, fresh issuer (--force)
        # The payload keys, minted in the same breath as the signing keys and for the
        # same reason: a project should arrive with confidentiality rather than with a
        # decision about it. One per board target -- see project/payload_keys.
        payload_keys.mint(paths.private_keys_dir, boards, key_passphrase)
    if config.ota and dev and not keep_keys:
        # Cached whether the keys were minted here or adopted -- an adopted project signs
        # with the SOURCE's passphrase, and the build resolver has to find it either way.
        dp = passphrase_mod.dev_passphrase_path(root)
        write_private(dp, key_passphrase.encode("utf-8"))
    _scaffold_app(paths, app_version, config.ota, vendor, watchdog)  # starter app/ (cloud-wired for OTA)
    if _boards_have_coprocessor(boards):  # a slaved second core (e.g. AE3's M55_HE)
        _scaffold_coprocessor(paths, app_version)
    if config.ota:  # the device OTA runtime lib (status/confirm/sync) for the app to use
        _scaffold_runtime_lib(paths, boards, bundle=not (config.ca or "").strip()
                              and _boards_with_bundle(boards))
        _scaffold_device_files(paths, watchdog)
        _scaffold_compliance(paths)   # CRA/RED fill-in templates -- per-product paperwork
    _scaffold_license(paths, vendor or name)   # proprietary default; replace freely
    _write_local(paths, repo, sdk_home_override)
    paths.gitignore.write_text(_GITIGNORE, encoding="utf-8")
    paths.readme.write_text(_readme(name), encoding="utf-8")
    return lock, warnings


OTA_KEYS_WARN_FLOOR = 4


def _shared_key_source(keys_from) -> ProjectPaths:
    """The project ``--keys-from`` names, or a refusal that says what was looked for."""
    src = ProjectPaths(Path(keys_from).expanduser().resolve())
    if not src.trusted_keys.exists() or not src.root_keys.exists():
        raise ProjectError("no key set at %s (looked for %s)"
                           % (src.root, src.trusted_keys.name), exit_code=1)
    for d in (src.trusted_keys.parent, src.private_keys_dir):
        if d.is_symlink():
            raise ProjectError("%s is a link: --keys-from takes only a project's own keys" % d,
                               exit_code=1)
    return src


def _source_bytes(path: Path) -> bytes:
    """A ``--keys-from`` source file's bytes, when it is a regular file of the source's own. The
    copy followed links: a source whose ``root_keys.json`` named an SSH key or a cloud
    credential put that file in this project's ``keys/``, which is committed."""
    if path.is_symlink() or not path.is_file():
        raise ProjectError("%s is a link, or not a file: --keys-from copies only a project's "
                           "own key files" % path, exit_code=1)
    return path.read_bytes()


def _adopt_keys(paths: ProjectPaths, source: Path, boards: list[str],
                passphrase: str) -> tuple[int, list[str]]:
    """Take another project's trust material instead of minting fresh, returning
    ``(signing_key_id, warnings)``.

    A camera verifies an image against the trusted keys baked into its FIRMWARE, and
    decrypts a payload with the payload keys beside them. Firmware is not replaced over
    the air, so those are the keys that camera has for its whole life. A fleet whose
    cameras move between products -- stock hardware that becomes some customer's unit
    after it ships -- therefore needs every one of those projects to share one key set:
    mint a fresh set per project and a camera built from one cannot install an image
    built from another, which is discovered on the first claim rather than here.

    So this copies, and copies everything: the public trusted set, the encrypted private
    PEMs, and the payload keys. The PEMs are encrypted at rest, so the passphrase has to
    be the SOURCE project's -- checked here, because the alternative is a build that fails
    much later with an error about a key file rather than about the decision that made it
    unreadable."""
    src = _shared_key_source(source)
    if src.root == paths.root:
        raise ProjectError("--keys-from cannot be this project", exit_code=1)

    from openmv_ota.ota.keys import read_trusted_keys

    trusted, roots = _source_bytes(src.trusted_keys), _source_bytes(src.root_keys)
    entries = [k for k in read_trusted_keys(src.trusted_keys) if not k.revoked]
    ota_ids = [k.key_id for k in entries if k.role == "ota"]
    if not ota_ids:
        raise ProjectError("%s has no usable OTA signing key to share" % src.root, exit_code=1)

    paths.trusted_keys.parent.mkdir(parents=True, exist_ok=True)
    paths.trusted_keys.write_bytes(trusted)
    paths.root_keys.write_bytes(roots)                         # the same roots: one fleet
    from . import issuer as issuer_mod
    src_issuer = issuer_mod.path_for(src.root)
    if src_issuer.exists():                                    # and the same issuer: one chain
        issuer_mod.path_for(paths.root).write_bytes(_source_bytes(src_issuer))
    paths.private_keys_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for pem in sorted(src.private_keys_dir.glob("*.pem")):
        write_private(paths.private_keys_dir / pem.name, _source_bytes(pem))
        copied += 1
    if not copied:
        raise ProjectError(
            "%s has no private keys to share -- its trusted set is public material only, "
            "and a project that cannot sign cannot publish" % src.root, exit_code=1)

    warnings: list[str] = []
    src_payload = payload_keys.path_for(src.private_keys_dir)
    if src_payload.exists():
        write_private(payload_keys.path_for(paths.private_keys_dir), _source_bytes(src_payload))
        try:
            added = payload_keys.ensure_boards(paths.private_keys_dir, boards, passphrase)
        except ProjectError as e:
            raise ProjectError(
                "the key passphrase does not open %s's payload keys (%s). Shared keys stay "
                "encrypted with the passphrase they were minted under, so this project has "
                "to use the same one." % (src.root.name, e), exit_code=1) from None
        if added:
            warnings.append(
                "minted payload keys for board(s) %s, which %s does not build for; the "
                "signing keys are shared unchanged" % (", ".join(added), src.root.name))
    else:
        payload_keys.mint(paths.private_keys_dir, boards, passphrase)
        warnings.append("%s has no payload keys, so this project minted its own -- published "
                        "artifacts will not be decryptable by cameras built from it"
                        % src.root.name)

    # The lowest live OTA id, the same rule a fresh provision uses, so a shared project
    # signs with the same key as the one it inherited from rather than a sibling.
    return min(ota_ids), warnings


def _provision_keys(sig_alg: int, factory_keys: int, ota_keys: int, passphrase: str):
    """Generate the OTA project's key set (raises on a missing factory key)."""
    if factory_keys < 1:
        raise ProjectError(
            "an OTA project needs at least one factory key (--factory-keys 0 leaves no "
            "way to sign the factory image)", exit_code=1,
        )
    from openmv_ota.ota.keys import provision_key_set

    prov = provision_key_set(algorithm_for(sig_alg), n_factory=factory_keys, n_ota=ota_keys,
                             passphrase=passphrase)
    warnings: list[str] = []
    if ota_keys < OTA_KEYS_WARN_FLOOR:
        warnings.append(
            "--ota-keys %d is a very small rotation pool (the default is 32)" % ota_keys
        )
    return prov, warnings


def _write_keys(paths: ProjectPaths, provisioned) -> None:
    """Write the committed public sets (roots + certified signing keys) and the gitignored
    private PEMs. The root PEMs land beside the others; keeping them offline is the
    operator's job (``project keys backup`` archives them with the rest)."""
    from openmv_ota.ota.keys import root_pem_name, write_root_keys, write_trusted_keys

    paths.trusted_keys.parent.mkdir(parents=True, exist_ok=True)
    write_trusted_keys(paths.trusted_keys, provisioned.trusted)
    write_root_keys(paths.root_keys, provisioned.roots)
    paths.private_keys_dir.mkdir(parents=True, exist_ok=True)
    role_by_id = {k.key_id: k.role for k in provisioned.trusted}
    for key_id, pem in provisioned.private_pems.items():
        pem_path = paths.private_keys_dir / ("%s-%04x.pem" % (role_by_id[key_id], key_id))
        write_private(pem_path, pem)
    for root_id, pem in provisioned.root_pems.items():
        write_private(paths.private_keys_dir / root_pem_name(root_id), pem)


KEY_BACKUP_NAME = "keys-backup.bin"


def _same_keys(old: bytes, pems: dict[str, bytes], passphrase: str) -> bool:
    """Whether the backup ``old`` holds the keys ``pems`` does, however each is encrypted: the
    same files, and each PEM opening under ``passphrase`` to the same key."""
    from cryptography.hazmat.primitives import serialization

    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.keys import load_private_key_pem

    from . import keybackup

    def plain(pem):
        return load_private_key_pem(pem, passphrase).private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())
    try:
        files = keybackup.unpack_keys(old)
        return set(files) == set(pems) and all(
            data == pems[name] or (name.endswith(".pem") and plain(data) == plain(pems[name]))
            for name, data in files.items())
    except (ProjectError, OtaError):
        return False


def backup_private_keys(root: str | Path, on_kept=None, passphrase: str | None = None) -> Path:
    """Archive every private key file (already encrypted at rest) to
    ``<root>/keys-backup.bin`` -- the operator then moves it off-machine. Raises
    ``ProjectError`` if there are no private keys, or for a ``--dev`` project (its cached
    throwaway passphrase sits beside the keys, so a copy is effectively plaintext -- and dev
    keys are disposable anyway).

    That is the signing PEMs **and the payload keys**. They fail differently and both
    fail terminally: without the signing key you cannot sign an update the fleet will
    accept, and without the board key you cannot encrypt one the fleet can read.

    A backup never replaces a different one. `project new --force --new-keys` makes new keys,
    and the backup of the old ones is then the only way left to update the fleet that trusts
    them: it moves into ``keys/private/`` (which every project's git ignores) as
    ``keys-backup-<time>.bin``, and ``on_kept`` is told where.

    Given the ``passphrase``, a backup of the same keys encrypted differently is replaced, not
    kept: after ``keys rewrap`` the old one is those keys at 2048 rounds, and a copy of it kept
    beside them would undo the rewrap."""
    import os
    import time

    from . import keybackup
    from . import passphrase as passphrase_mod

    check_project(root)              # the keys read, and the archive written, are its own
    if passphrase_mod.dev_passphrase_path(root).exists():
        raise ProjectError(
            "refusing to back up a --dev project's keys: the cached dev passphrase lives "
            "beside them, so a copy is effectively plaintext -- dev keys are disposable, "
            "re-provision instead", exit_code=1)
    pem_dir = ProjectPaths(Path(root)).private_keys_dir
    pems = ({p.name: p.read_bytes() for p in sorted(pem_dir.glob("*.pem"))}
            if pem_dir.exists() else {})
    payload_blob = payload_keys.path_for(pem_dir)
    if payload_blob.exists():
        pems[payload_blob.name] = payload_blob.read_bytes()
    if pem_dir.exists():
        pems.update({p.name: p.read_bytes() for p in sorted(pem_dir.glob("alif-*-assets.bin"))})
    if not pems:
        raise ProjectError("no private keys in %s to back up" % pem_dir, exit_code=1)
    out = Path(root) / KEY_BACKUP_NAME
    blob = keybackup.pack_keys(pems)
    if (out.is_file() and not out.is_symlink() and out.read_bytes() != blob
            and not (passphrase and _same_keys(out.read_bytes(), pems, passphrase))):
        stamp = time.strftime("%Y%m%dT%H%M%S")
        kept = pem_dir / ("keys-backup-%s.bin" % stamp)
        n = 1
        while kept.exists():                 # two in one second: neither is lost
            n += 1
            kept = pem_dir / ("keys-backup-%s-%d.bin" % (stamp, n))
        os.replace(out, kept)
        if on_kept is not None:
            on_kept(kept)
    write_private(out, blob)
    return out


def _recorded_publics(root: str | Path) -> dict[str, str]:
    """The public half the project records for each private key file it can hold, by file
    name: the signing keys and the roots (committed), the issuer and the desk keys."""
    from openmv_ota.ota.keys import read_root_keys, read_trusted_keys, root_pem_name

    from . import desk_keys, issuer

    paths = ProjectPaths(Path(root))
    out = {}
    if paths.trusted_keys.is_file():
        for k in read_trusted_keys(paths.trusted_keys):
            out["%s-%04x.pem" % (k.role, k.key_id)] = k.pubkey
    if paths.root_keys.is_file():
        for r in read_root_keys(paths.root_keys):
            out[root_pem_name(r.root_id)] = r.pubkey
    entry = issuer.read(root)
    if entry is not None:
        out["%s-%04x.pem" % (issuer.ROLE, entry.key_id)] = entry.pubkey
    for d in desk_keys.read(root):
        out["%s-%04x.pem" % (desk_keys.ROLE, d.key_id)] = d.pubkey
    return out


def _recorded_rom_publics(root: str | Path) -> dict[str, bytes]:
    """The public half the project records for each boot ROM key file, by file name, as
    SubjectPublicKeyInfo DER: the N6's table points, the RT1062's HAB certificates and the AE3's
    Alif public keys (``keys/secure_boot/<board>.json``, committed)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from . import alif_keys, hab_keys, secure_boot

    def der(public_key) -> bytes:
        return public_key.public_bytes(serialization.Encoding.DER,
                                       serialization.PublicFormat.SubjectPublicKeyInfo)

    out = {}
    tables = Path(root) / "keys" / "secure_boot"
    for path in sorted(tables.glob("*.json")) if tables.is_dir() else []:
        board = path.stem
        if alif_keys.is_alif_board(board):
            keys = alif_keys.read(root, board)
            for name in alif_keys.KEYS:
                out[alif_keys.private_name(board, name)] = der(keys.key(name))
        elif hab_keys.is_hab_board(board):
            keys = hab_keys.read(root, board)
            for name in hab_keys.KEYS:
                cert = x509.load_pem_x509_certificate(keys.certs[name].encode("ascii"))
                out[hab_keys.private_name(board, name)] = der(cert.public_key())
        elif board in secure_boot.SCHEMES:
            table = secure_boot.read(root, board)
            for i, point in enumerate(table.keys):
                public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(),
                                                                      bytes.fromhex(point))
                out[secure_boot.private_name(board, i)] = der(public)
    return out


def restore_private_keys(root: str | Path, blob: bytes, passphrase) -> tuple[list[str], list[str]]:
    """Unpack a backup ``blob`` and write its files (still encrypted at rest, exactly as
    archived) into the project's private-key dir. Returns ``(restored, skipped)`` file names.
    Raises ``ProjectError`` on a corrupt backup (recovery fails loudly).

    NOTHING IS WRITTEN until every file has been checked: each key opens with the project's
    passphrase (``passphrase()``, asked only once the archive itself has unpacked) and is the
    key the project records under its name (a boot ROM key: its board's table) -- a well-named
    archive of other keys used to overwrite this project's in place. The payload keys are symmetric, so for them opening is
    the check. A key the project records nothing for (an issuer since replaced) is skipped."""
    from openmv_ota.ota.errors import OtaError
    from openmv_ota.ota.keys import load_private_key_pem, public_point_hex

    from . import keybackup

    from cryptography.hazmat.primitives import serialization

    check_project(root)              # a linked keys/ is another project's keys, replaced
    pem_dir = ProjectPaths(Path(root)).private_keys_dir
    pems = keybackup.unpack_keys(blob)
    phrase = passphrase()
    publics = _recorded_publics(root)
    roms = _recorded_rom_publics(root)
    payload_name = payload_keys.path_for(pem_dir).name
    keep, skipped = {}, []
    for name, data in sorted(pems.items()):
        if name == payload_name:
            payload_keys.check(data, phrase)
            keep[name] = data
            continue
        if name.endswith("-assets.bin"):            # the AE3's OEM assets: symmetric, as above
            from . import alif_keys
            alif_keys.read_assets(data, phrase)
            keep[name] = data
            continue
        want, rom = publics.get(name), roms.get(name)
        if want is None and rom is None:
            skipped.append(name)
            continue
        try:
            key = load_private_key_pem(data, phrase)
        except OtaError:
            raise ProjectError("%s in the backup does not open with this project's passphrase; "
                               "nothing restored" % name, exit_code=1) from None
        if rom is not None:
            same = key.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo) == rom
        else:
            same = public_point_hex(key.public_key()) == want
        if not same:
            raise ProjectError("%s in the backup is not the key this project records under that "
                               "name; nothing restored" % name, exit_code=1)
        keep[name] = data
    pem_dir.mkdir(parents=True, exist_ok=True)
    try:
        for name, pem in keep.items():
            write_private(pem_dir / name, pem)
    except OSError as e:
        raise ProjectError("could not restore into %s: %s" % (pem_dir, e), exit_code=1) from None
    return sorted(keep), skipped


_APP_MAIN = """\
# main.py - your OpenMV app. Replace this with your code.
# Your app's version + settings live in settings.json, readable on-device
# (and read at build time to stamp an OTA image's version).
# Put shared modules you import (e.g. helpers.py) in lib/.
import time

while True:
    time.sleep_ms(1000)
"""

# OTA projects get a small, complete cloud app. It is THE SAME app the OpenMV Cloud website's
# Getting started page shows (/start), byte for byte once that page puts its organization's
# server where this has the hosted default, "https://ota.cloud.openmv.io" -- the website's
# tests read this constant out of the ota submodule and compare, so edit both together.
_APP_MAIN_OTA = '''\
# main.py -- your app. Its version + settings live in settings.json; modules go in lib/.
import asyncio
import gc
import logging

import machine
import network
import openmv_ota
from openmv_cloud import csi, datalog, logs

USE_LAN = False                       # True: Ethernet instead of Wi-Fi
WIFI_SSID = "SSID"                    # your Wi-Fi network
WIFI_PASSWORD = "PASSWORD"
CHECK_IN_S = 300                      # how often to check for updates, in seconds

logs.enable()                         # the console on the device page
datalog.enable()                      # telemetry to the datalake (the heap graph)
log = logging.getLogger("app")
VERSION = openmv_ota.identity().get("app_version")


async def bring_up_network():
    while True:                       # a join that fails is never retried by itself: start over
        if USE_LAN:
            nic = network.LAN()
            nic.active(True)
        else:                         # WLAN, or WINC on the H7 Plus Wi-Fi shield
            nic = openmv_ota.wifi(WIFI_SSID, WIFI_PASSWORD)
        for _ in range(150):          # 30 s
            if nic.isconnected():
                return nic
            await asyncio.sleep_ms(200)
        log.warning("network not up after 30 s, joining again")


async def heartbeat():
    count = 0
    while True:
        log.info("app version %s, count %d", VERSION, count)
        count += 1
        await asyncio.sleep(60)       # every log line uploads: once a second was 5 MB a day


async def heap_graph():
    while True:
        used, free = gc.mem_alloc(), gc.mem_free()
        datalog.post("heap", {"used_pct": round(100 * used / (used + free), 1)})
        await asyncio.sleep(5)


async def main():
    await bring_up_network()
    # Your OTA server. recover= runs if check-ins keep failing, so it must recreate the NIC.
    asyncio.create_task(openmv_ota.run("https://ota.cloud.openmv.io", poll_after_s=CHECK_IN_S,
                                       recover=bring_up_network))
    asyncio.create_task(heartbeat())
    asyncio.create_task(heap_graph())
    try:
        cam = csi.CSI()               # the camera, with live video built in
        cam.reset()
        try:
            cam.pixformat(csi.RGB565)
        except RuntimeError:          # mono sensors (HM01B0, HM0360) have no color
            cam.pixformat(csi.GRAYSCALE)
        cam.framesize(csi.QVGA)
        openmv_ota.confirm()          # this version works: keep it (else it rolls back)
        while True:
            await cam.snapshot()
    except Exception as e:            # an app bug must not stop updates: ship the fix OTA
        log.error("app crashed: %r", e)
        if openmv_ota.status().get("trial"):
            machine.reset()           # a new update that crashes: reboot so it rolls back
        await asyncio.Event().wait()  # keep running so the update can land


asyncio.run(main())
'''


# `project new --watchdog`: the same app with the watchdog armed (its firmware is built with
# device/openmv_wdt.py's ENABLED on). The website's Getting started page shows this one too, when
# its watchdog box is ticked -- edit both together, and keep it _APP_MAIN_OTA plus these lines.
_APP_MAIN_OTA_WDT = '''\
# main.py -- your app. Its version + settings live in settings.json; modules go in lib/.
import asyncio
import gc
import logging

import machine
import network
import openmv_ota
import openmv_wdt
from openmv_cloud import csi, datalog, logs

USE_LAN = False                       # True: Ethernet instead of Wi-Fi
WIFI_SSID = "SSID"                    # your Wi-Fi network
WIFI_PASSWORD = "PASSWORD"
CHECK_IN_S = 300                      # how often to check for updates, in seconds

logs.enable()                         # the console on the device page
datalog.enable()                      # telemetry to the datalake (the heap graph)
log = logging.getLogger("app")
VERSION = openmv_ota.identity().get("app_version")


async def bring_up_network():
    while True:                       # a join that fails is never retried by itself: start over
        if USE_LAN:
            nic = network.LAN()
            nic.active(True)
        else:                         # WLAN, or WINC on the H7 Plus Wi-Fi shield
            nic = openmv_ota.wifi(WIFI_SSID, WIFI_PASSWORD)
        for _ in range(150):          # 30 s
            if nic.isconnected():
                return nic
            await asyncio.sleep_ms(200)
        log.warning("network not up after 30 s, joining again")


async def heartbeat():
    count = 0
    while True:
        log.info("app version %s, count %d", VERSION, count)
        count += 1
        await asyncio.sleep(60)       # every log line uploads: once a second was 5 MB a day


async def heap_graph():
    while True:
        with openmv_wdt.relax():      # each walks the whole heap: 64 ms on an N6, past the window
            used, free = gc.mem_alloc(), gc.mem_free()
        datalog.post("heap", {"used_pct": round(100 * used / (used + free), 1)})
        await asyncio.sleep(5)


async def watchdog():                 # armed, a 100 ms stall resets the camera: put a longer
    openmv_wdt.start()                # step of your own in `with openmv_wdt.relax():`
    while True:
        openmv_wdt.feed()
        await asyncio.sleep_ms(20)


async def main():
    await bring_up_network()
    # Your OTA server. recover= runs if check-ins keep failing, so it must recreate the NIC.
    asyncio.create_task(openmv_ota.run("https://ota.cloud.openmv.io", poll_after_s=CHECK_IN_S,
                                       recover=bring_up_network))
    asyncio.create_task(heartbeat())
    asyncio.create_task(heap_graph())
    try:
        cam = csi.CSI()               # the camera, with live video built in
        cam.reset()
        try:
            cam.pixformat(csi.RGB565)
        except RuntimeError:          # mono sensors (HM01B0, HM0360) have no color
            cam.pixformat(csi.GRAYSCALE)
        cam.framesize(csi.QVGA)
        asyncio.create_task(watchdog())   # after the slow setup, which a 100 ms window can't fit
        openmv_ota.confirm()          # this version works: keep it (else it rolls back)
        while True:
            await cam.snapshot()
    except Exception as e:            # an app bug must not stop updates: ship the fix OTA
        log.error("app crashed: %r", e)
        if openmv_ota.status().get("trial"):
            machine.reset()           # a new update that crashes: reboot so it rolls back
        await asyncio.Event().wait()  # keep running so the update can land


asyncio.run(main())
'''


def _scaffold_app(paths: ProjectPaths, app_version: str, ota: bool = False,
                  vendor: str | None = None, watchdog: bool = False) -> None:
    """Scaffold a starter ``app/`` for any project: the user-editable settings file
    (version + vendor), a placeholder ``main.py``, and a ``lib/`` directory for the
    app's own importable modules. Useful for every project — the app reads its own
    settings on-device — and for OTA the build also reads the version from here.
    ``ota`` picks the starter ``main.py``: the cloud-wired one-liner for OTA
    projects, a bare loop otherwise; ``watchdog`` the OTA one that arms the watchdog.
    Existing files are left alone, so re-running ``new --force`` never clobbers the user's
    app."""
    paths.app_dir.mkdir(parents=True, exist_ok=True)
    if not paths.app_settings.exists():
        # --vendor seeds settings.json because settings.json is what the build reads into
        # system.json -- the flag landing only in the toml left the device-visible vendor "".
        settings = {"app_version": app_version, "vendor": vendor or ""}
        paths.app_settings.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    main_py = paths.app_dir / "main.py"
    if not main_py.exists():
        main = (_APP_MAIN_OTA_WDT if watchdog else _APP_MAIN_OTA) if ota else _APP_MAIN
        main_py.write_text(main, encoding="utf-8")
    lib_dir = paths.app_dir / "lib"
    if not lib_dir.exists():
        # A starter directory for the app's own library modules. The .gitkeep keeps
        # the empty dir in git; it is excluded from packed images (DEFAULT_EXCLUDES).
        lib_dir.mkdir(parents=True)
        (lib_dir / ".gitkeep").write_text("", encoding="utf-8")


_COPROCESSOR_MAIN = """\
# main.py - the coprocessor core's app (e.g. the AE3 M55_HE helper core).
# This partition is a *plain* romfs written by the main core; it is never OTA-updated
# on its own. Put its code + models here; `openmv-ota build romfs` packs them into
# <board>-coprocessor-romfs.img automatically (no per-partition config needed).
import time

while True:
    time.sleep_ms(1000)
"""


def _boards_have_coprocessor(boards: list[str]) -> bool:
    """True if any selected board has a coprocessor (slaved second) partition."""
    return any(
        part.role == "coprocessor"
        for name in boards
        for part in boards_mod.get_board(name).partitions
    )


def _scaffold_coprocessor(paths: ProjectPaths, app_version: str) -> None:
    """Scaffold ``app-coprocessor/`` for boards with a slaved second core. It's a plain
    romfs (no OTA), so there's no rollback/version constraint -- just a starter
    ``main.py``, a ``settings.json`` (version + vendor stamped into /rom/system.json),
    and a ``lib/``. Existing files are left alone."""
    d = paths.coprocessor_app_dir
    d.mkdir(parents=True, exist_ok=True)
    settings = d / "settings.json"
    if not settings.exists():
        settings.write_text(
            json.dumps({"app_version": app_version, "vendor": ""}, indent=2) + "\n",
            encoding="utf-8")
    main_py = d / "main.py"
    if not main_py.exists():
        main_py.write_text(_COPROCESSOR_MAIN, encoding="utf-8")
    lib_dir = d / "lib"
    if not lib_dir.exists():
        lib_dir.mkdir(parents=True)
        (lib_dir / ".gitkeep").write_text("", encoding="utf-8")


# The device-side OTA runtime library source (status/confirm/sync), shipped with
# the tool and scaffolded into an OTA project's app/lib/openmv_ota/.
_RUNTIME_LIB_SRC = Path(__file__).resolve().parents[1] / "build" / "device" / "openmv_ota"

# The editable OTA logger, scaffolded to <project>/device/openmv_log.py and frozen as openmv_log
# by `build firmware` (see build/firmware.py).
# Editable device modules scaffolded into <project>/device/ and frozen into the firmware
# (the logger + the watchdog helper); see build/firmware.py.
_DEVICE_SRC_DIR = Path(__file__).resolve().parents[1] / "build" / "device"
_DEVICE_MODULES = ("openmv_log.py", "openmv_wdt.py")


def _coprocessor_partitions(boards: list[str]) -> list[dict]:
    """Distinct coprocessor partitions across the project's boards, as
    ``{"index", "name"}`` -- the targets sync() writes (deduped by index)."""
    out: list[dict] = []
    seen: set[int] = set()
    for name in boards:
        for part in boards_mod.get_board(name).partitions:
            if part.role == "coprocessor" and part.index not in seen:
                seen.add(part.index)
                out.append({"index": part.index, "name": part.name})
    return out


def _empty_romfs() -> bytes:
    """A valid, empty ROMFS image -- the placeholder coprocessor resource the build
    replaces with the real image, so the scaffolded app layout is always valid."""
    import tempfile

    from openmv_ota.romfs.builder import build_image
    with tempfile.TemporaryDirectory() as empty:
        return build_image(empty)


# The hosted OpenMV Cloud's trust anchors (a few KB of self-signed roots), the default
# [ota].ca for boards whose firmware cannot carry the public bundle.
CLOUD_ROOTS = Path(__file__).resolve().parents[1] / "data" / "openmv-cloud-roots.pem"
CLOUD_ROOTS_REL = "certs/root.pem"


def _install_ca(paths: ProjectPaths, src: str) -> str:
    """Copy ``--ca``'s PEM into the project and return its project-relative path.

    Copied rather than referenced so the project stays self-contained: the lock pins a firmware
    tree, and a trust store living outside the project would make two checkouts of the same
    commit build devices that trust different roots."""
    path = Path(src).expanduser()
    try:
        pem = path.read_bytes()
    except OSError as e:
        raise ProjectError("--ca %r is not readable: %s" % (src, e), exit_code=1) from None
    if b"-----BEGIN CERTIFICATE-----" not in pem:
        raise ProjectError("--ca %r does not look like a PEM certificate bundle" % src, exit_code=1)
    out = paths.root / "certs" / path.name
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(pem)
    return out.relative_to(paths.root).as_posix()


def _boards_without_bundle(boards: list[str]) -> list[str]:
    """The VERIFYING boards whose firmware cannot carry the ~186 KB public CA bundle
    (``recovery_ca_bundle`` unset in boards.json: the 1792 KB parts). Recovery needs TLS anchors
    in the firmware, so these boards need a small trust store of their own. A ``tls_verify:
    false`` board (the discontinued M4/M7/H7) is not one: with no ``[ota].ca`` it freezes no
    anchors and connects unverified, so it asks for nothing here."""
    return sorted(b for b in boards
                  if not boards_mod.get_board(b).recovery_ca_bundle
                  and boards_mod.get_board(b).tls_verify)


def _boards_with_bundle(boards: list[str]) -> bool:
    """Whether any board freezes the public bundle when ``[ota].ca`` is unset -- the only reason
    to fetch it. A project of nothing but unverified boards (an H7 alone) has no use for it."""
    return any(boards_mod.get_board(b).recovery_ca_bundle for b in boards)


def _install_cloud_roots(paths: ProjectPaths) -> str:
    """Scaffold ``certs/root.pem`` from the hosted OpenMV Cloud's roots and return its
    project-relative path -- the ``[ota].ca`` for a project with boards that cannot carry the
    public bundle and no ``--ca``. A few KB, so it freezes into any OTA firmware, and the hosted
    cloud works out of the box. A self-hoster replaces the file with their server's root (the
    file and the toml both say so). An existing file is left alone, so a root the user already
    swapped in survives ``new --force``."""
    out = paths.root / CLOUD_ROOTS_REL
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(CLOUD_ROOTS.read_bytes())
    return CLOUD_ROOTS_REL


def _fetch_ca_bundle(url: str = CA_BUNDLE_URL) -> bytes:
    """Download the CA root bundle for the device's OTA TLS trust store. No offline
    fallback -- creating an OTA project requires network access (like the SDK)."""
    import urllib.error
    import urllib.request

    # S310: the URL is the CA_BUNDLE_URL https constant (tests pass their own stub)
    req = urllib.request.Request(url, headers={"User-Agent": "openmv-ota"})  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            data = resp.read()
    except (urllib.error.URLError, OSError) as e:
        raise ProjectError(
            "could not download the CA bundle from %s (%s); creating an OTA project "
            "needs network access" % (url, e), exit_code=1) from None
    if b"BEGIN CERTIFICATE" not in data:
        raise ProjectError("downloaded CA bundle from %s looks invalid" % url, exit_code=1)
    return data


def _scaffold_runtime_lib(paths: ProjectPaths, boards: list[str], bundle: bool) -> None:
    """Scaffold ``app/lib/openmv_ota/`` -- the device OTA runtime helpers
    (status/confirm/sync/install) -- into an OTA project. ``data/`` always gets the
    installer source (shipped uncompiled so ``install()`` can ``exec`` it into RAM). With
    ``bundle`` (no ``[ota].ca``, and a board that freezes it) the public CA bundle is fetched to ``certs/ca.pem``. For coprocessor boards it
    also seeds ``data/coprocessor.romfs`` (a placeholder the build swaps for the real
    image) and ``data/resources.json`` (the sync() manifest). Existing files are left
    alone, so a user's replaced ``ca.pem`` survives ``new --force``."""
    dst = paths.app_dir / "lib" / "openmv_ota"
    dst.mkdir(parents=True, exist_ok=True)
    for src in sorted(_RUNTIME_LIB_SRC.glob("*.py")):
        out = dst / src.name
        if not out.exists():
            out.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    # openmv_cloud: the on-device Cloud SDK package (csi + future wrappers like
    # datalog). Deliberately separate from openmv_ota (the update runtime); same
    # app/lib romfs home, so it stays OTA-updatable -- unlike the frozen
    # top-level survival modules (openmv_log/openmv_wdt).
    cloud_dst = paths.app_dir / "lib" / "openmv_cloud"
    cloud_dst.mkdir(parents=True, exist_ok=True)
    for src in sorted((_RUNTIME_LIB_SRC.parent / "openmv_cloud").glob("*.py")):
        out = cloud_dst / src.name
        if not out.exists():
            out.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    # openmv_backup: state that outlives a reset (backup memory), the app's and the installer's
    # hold record. In the romfs like the SDK: no firmware bytes, and OTA-updatable.
    backup_dst = paths.app_dir / "lib" / "openmv_backup"
    backup_dst.mkdir(parents=True, exist_ok=True)
    for src in sorted((_RUNTIME_LIB_SRC.parent / "openmv_backup").glob("*.py")):
        out = backup_dst / src.name
        if not out.exists():
            out.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    data = dst / "data"
    data.mkdir(exist_ok=True)
    # The PUBLIC bundle lives at certs/ca.pem -- OUTSIDE app/, so it does NOT ship in the
    # romfs. Only a project without [ota].ca gets it, which `new` allows only when every
    # verifying board is flagged recovery_ca_bundle (N6, AE3, RT1060) and one of them is in the
    # project (a tls_verify false board -- M4/M7/H7 -- freezes nothing); `build firmware` freezes it as
    # _ota_config.CA_PEM and BOTH the runtime and recovery read that one frozen copy
    # (openmv_ota.builtin_ca()). Shipping it in the romfs too would pay ~186 KB per slot for
    # bytes the firmware already carries; a project that wants a per-image override adds
    # app/lib/openmv_ota/data/ca.pem, which the runtime prefers when present. It cannot be a
    # universal default: at ~186 KB it overflows FLASH_TEXT on every 1792 KB board -- H7 Plus
    # 106.85%, PureThermal 104.57%, Nicla 101.56% -- so those get a few KB of roots instead.
    if bundle:
        ca = paths.root / "certs" / "ca.pem"
        if not ca.exists():
            ca.parent.mkdir(parents=True, exist_ok=True)
            ca.write_bytes(_fetch_ca_bundle())
    installer = data / "installer.py"
    if not installer.exists():
        installer.write_text(
            (_RUNTIME_LIB_SRC / "data" / "installer.py").read_text(encoding="utf-8"),
            encoding="utf-8")

    copro = _coprocessor_partitions(boards)
    if copro:
        romfs = data / "coprocessor.romfs"
        if not romfs.exists():
            romfs.write_bytes(_empty_romfs())
        manifest = data / "resources.json"
        if not manifest.exists():
            entries = [{"file": "coprocessor.romfs", "handler": "partition",
                        "partition": p["index"], "name": p["name"]} for p in copro]
            manifest.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")


_WDT_OFF = "\nENABLED = False "     # openmv_wdt's master switch, as it ships


def _scaffold_device_files(paths: ProjectPaths, watchdog: bool = False) -> None:
    """Scaffold the editable device modules frozen into the firmware -- the logger
    (``openmv_log``) and the watchdog helper (``openmv_wdt``), both shared by the
    installer and your app and both off until you edit + rebuild; ``watchdog`` turns the
    watchdog's master switch on. Left alone if present."""
    d = paths.root / "device"
    d.mkdir(parents=True, exist_ok=True)
    for name in _DEVICE_MODULES:
        out = d / name
        if not out.exists():
            text = (_DEVICE_SRC_DIR / name).read_text(encoding="utf-8")
            if watchdog and name == "openmv_wdt.py":
                text = text.replace(_WDT_OFF, "\nENABLED = True  ", 1)   # one line: tests
            out.write_text(text, encoding="utf-8")


_COMPLIANCE_SRC_DIR = Path(__file__).resolve().parent / "compliance_templates"


def _scaffold_compliance(paths: ProjectPaths) -> None:
    """Scaffold ``compliance/`` for OTA projects: the CRA/RED fill-in templates
    (conformity checklist, EU DoC, disclosure policy, security.txt), because CRA
    conformity is assessed per product and the customer issues these -- see
    docs/compliance/cra-red-alignment.md for the authoritative mapping they fill
    in against. Copied, not linked, so the project owns its filled-in versions;
    existing files are left alone across ``new --force``."""
    d = paths.root / "compliance"
    d.mkdir(parents=True, exist_ok=True)
    for src in sorted(_COMPLIANCE_SRC_DIR.iterdir()):
        out = d / src.name
        if not out.exists():
            out.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")


_LICENSE_TEMPLATE = """Copyright (c) {year} {holder}. All rights reserved.

PROPRIETARY AND CONFIDENTIAL

This software and all associated files, documentation, and materials (the
"Software") are the proprietary and confidential property of {holder}.

No license, right, or permission -- express or implied -- to use, copy,
reproduce, modify, merge, publish, distribute, sublicense, sell, or create
derivative works of the Software is granted, except under a separate written
agreement signed by {holder}. Unauthorized copying, distribution,
modification, or use of the Software, in whole or in part, by any means, is
strictly prohibited.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE, AND NONINFRINGEMENT. IN NO EVENT SHALL
{holder} BE LIABLE FOR ANY CLAIM, DAMAGES, OR OTHER LIABILITY, WHETHER IN AN
ACTION OF CONTRACT, TORT, OR OTHERWISE, ARISING FROM, OUT OF, OR IN
CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
"""


def _scaffold_license(paths: ProjectPaths, holder: str) -> None:
    """The project's app LICENSE, defaulting to all-rights-reserved proprietary
    (the safe default for a product firmware app). The customer replaces it with
    whatever terms they actually ship under; the SBOM renderer reads whatever is
    there. Never overwritten -- an edited LICENSE is the customer's."""
    from datetime import UTC, datetime

    out = paths.root / "LICENSE"
    if not out.exists():
        out.write_text(_LICENSE_TEMPLATE.format(year=datetime.now(UTC).year,
                                                holder=holder), encoding="utf-8")


def _write_local(paths: ProjectPaths, repo: Path, sdk_home_override: Path | None) -> None:
    paths.local.write_text(config_mod.render_local(repo, sdk_home_override), encoding="utf-8")


def _readme(name: str) -> str:
    return (
        "# %s\n\n"
        "An OpenMV OTA project, pegged to a specific OpenMV firmware commit.\n\n"
        "- `openmv-ota.toml` / `openmv-ota.lock.json` are committed.\n"
        "- `openmv-ota.local.toml` (this machine's firmware path) is gitignored.\n\n"
        "After cloning, run `openmv-ota project setup` to reconstruct the pinned\n"
        "firmware checkout and SDK on your machine.\n" % name
    )


# --- sync -------------------------------------------------------------------

def sync_project(
    root: Path,
    *,
    firmware: Path | None,
    sdk_home_override: Path | None,
    install_sdk: bool,
    allow_dirty: bool,
    now: str,
) -> tuple[lock_mod.Lock, list[str]]:
    paths = ProjectPaths(root)
    config = config_mod.load_config(paths.config)
    repo = _checkout_path(paths, firmware)
    ensure_sdk(repo, sdk_home_override, install_sdk)

    lock, warnings = resolve_snapshot(
        repo, config, sdk_home_override=sdk_home_override,
        config_digest=_digest(config), now=now,
    )
    if config.ota:
        _ensure_ota_capable(lock)
        _ensure_ota_mbedtls(lock)
    if lock.firmware["dirty"] and not allow_dirty:
        warnings.append("firmware checkout is dirty; re-locked anyway.")
    lock_mod.write(paths.lock, lock)
    return lock, warnings


def _current_snapshot(paths: ProjectPaths, firmware: Path | None, now: str = "") -> lock_mod.Lock:
    """Re-resolve the snapshot from the current checkout (``now`` is irrelevant —
    ``generated_at`` is excluded from drift comparison)."""
    config = config_mod.load_config(paths.config)
    repo = _checkout_path(paths, firmware)
    current, _ = resolve_snapshot(
        repo, config, sdk_home_override=_local_sdk_home(paths),
        config_digest=_digest(config), now=now,
    )
    return current


def status_project(root: Path, *, firmware: Path | None, now: str = "") -> list[str]:
    """Return drift descriptions (empty == in sync)."""
    paths = ProjectPaths(root)
    locked = lock_mod.read(paths.lock)
    return lock_mod.drift(locked, _current_snapshot(paths, firmware, now))


def verify_locked(root: Path, *, firmware: Path | None = None) -> list[str]:
    """Return reasons the firmware no longer matches the lock (empty == verified).

    Stricter than ``status``: any drift from the lock **and** a dirty working tree
    are reported, because uncommitted changes are not captured by the pinned
    commit. This is the guarantee that nothing has changed since the project was
    pegged — the gate upper layers run before building images.

    The offenders decide on their own as well: they look where the lock's ``dirty`` does
    not (each submodule by itself, files git ignores, files the index has git not look at,
    replaced objects), and a tree handed over with ``--firmware`` can hide a change from
    `git status` in each of those.
    """
    paths = ProjectPaths(root)
    locked = lock_mod.read(paths.lock)
    current = _current_snapshot(paths, firmware)
    problems = lock_mod.drift(locked, current)
    offenders = gitrepo.dirty_paths(_checkout_path(paths, firmware))
    if current.firmware["dirty"] or offenders:
        problems.insert(0, "firmware checkout is dirty; uncommitted changes are "
                           "not captured by the pinned commit (%s)"
                           % "; ".join(offenders))
    return problems


def _checkout_path(paths: ProjectPaths, firmware: Path | None) -> Path:
    if firmware is not None:
        return firmware.expanduser().resolve()
    local = config_mod.load_local(paths.local)
    if local is None:
        raise ProjectError(
            "no firmware checkout: pass -f/--firmware or run `openmv-ota project setup`"
        )
    return local.firmware_path.expanduser().resolve()


def _local_sdk_home(paths: ProjectPaths) -> Path | None:
    local = config_mod.load_local(paths.local)
    return local.sdk_home if local else None


def _sdk_home(paths: ProjectPaths, repo: Path) -> Path:
    """The SDK a project uses: ``[sdk].home`` in the local file, else (empty, the default
    ``project new`` writes) ``~/openmv-sdk-<SDK_VERSION>`` -- where ``--install-sdk`` puts it."""
    home = _local_sdk_home(paths)
    return home if home is not None else sdk_res.default_sdk_home(sdk_res.read_sdk_version(repo))


def project_sdk_home(root: str | Path) -> Path | None:
    """The project's SDK home, resolved exactly as a build resolves it, or ``None`` when ``root``
    is not a set-up project. For the tools that only need the SDK's binaries (``flash``: dfu-util,
    blhost, sdphost) -- it reads the local file and the checkout's SDK_VERSION, not the lock."""
    paths = ProjectPaths(Path(root))
    try:
        return _sdk_home(paths, _checkout_path(paths, None))
    except ProjectError:
        return None


# --- setup ------------------------------------------------------------------

def setup_project(
    root: Path,
    *,
    cache_override: str | None,
    sdk_home_override: Path | None,
    install_sdk: bool,
) -> Path:
    """Reconstruct the pinned checkout + SDK from the committed lock; write the
    local file. Returns the firmware checkout path."""
    paths = ProjectPaths(root)
    check_project(paths.root)        # the first command run on a project someone else made
    locked = lock_mod.read(paths.lock)
    fw = locked.firmware
    remote, commit = fw.get("remote"), fw.get("commit")
    if not remote or not commit:
        raise ProjectError("lock has no firmware remote/commit to clone from")
    if not (isinstance(remote, str) and isinstance(commit, str)
            and re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", commit)):
        # before it names the cache directory: a path there is a directory of the user's
        raise ProjectError("the lock's firmware commit is not a commit hash: %r" % (commit,))

    dest = cache.firmware_clone_dir(commit, cache_override)
    if not gitrepo.is_git_repo(dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        gitrepo.clone(remote, dest, commit)
    else:
        # The cache directory is named for the locked commit, and a checkout moved since (a
        # `git checkout` in it to try something) was taken as that commit: the build's drift
        # check caught it, long after setup said it was done.
        head = gitrepo.head_commit(dest)
        if head != commit:
            raise ProjectError(
                "the cached checkout %s is at %s, not the locked commit %s: check that commit "
                "out there again (git -C %s checkout %s), or remove the directory"
                % (dest, (head or "?")[:12], commit[:12], dest, commit), exit_code=1)
    gitrepo.submodule_update(dest)

    if install_sdk:
        ensure_sdk(dest, sdk_home_override, install_sdk=True)
        _ensure_mpy_cross(locked.micropython.get("version"))
    _write_local(paths, dest, sdk_home_override)
    return dest


_MPY_VERSION = re.compile(r"[0-9]+(\.[0-9]+){1,3}([a-z0-9.+-]{0,24})?")


def _mpy_cross_installed() -> bool:
    return importlib.util.find_spec("mpy_cross") is not None


def _ensure_mpy_cross(version: str | None) -> None:
    """Best-effort: pip-install the matching mpy-cross unless it is already present.

    A failure (e.g. that version not on PyPI) only warns — the user can build the
    firmware to get mpy-cross, or install it manually.
    """
    if not version or _mpy_cross_installed():
        return
    if not isinstance(version, str) or not _MPY_VERSION.fullmatch(version):
        # The lock file names it, and pip reads a spec with a path in it as a directory
        # to build: `mpy-cross==/../x` ran a build backend out of the project.
        print("warning: the lock file's MicroPython version %r is not a version; not "
              "installing mpy-cross" % (version,), file=sys.stderr)
        return
    try:
        gitrepo.pip_install("mpy-cross==%s" % version)
    except ProjectError as e:
        print("warning: %s; build the firmware or `pip install mpy-cross==%s` to "
              "compile .py files" % (e, version), file=sys.stderr)


# --- load API (the contract upper layers consume) ---------------------------

@dataclass
class LoadedProject:
    root: Path
    config: OtaConfig
    lock: lock_mod.Lock
    firmware_path: Path
    sdk_home: Path

    @property
    def mpy_cross_path(self) -> str | None:
        mp = mp_res.resolve_micropython(self.firmware_path)
        return sdk_res.resolve_mpy_cross(self.firmware_path, mp).path

    @property
    def vela_path(self) -> str | None:
        return sdk_res.resolve_vela(self.sdk_home).path

    @property
    def stedgeai_path(self) -> str | None:
        return sdk_res.resolve_stedgeai(self.sdk_home).path

    @property
    def targets(self) -> list[ResolvedBoard]:
        """Every (board, partition) target, for the build layer to iterate."""
        return [ResolvedBoard(**e) for e in self.lock.targets.get("resolved", [])]

    def board(self, name: str, partition: int = 0) -> ResolvedBoard:
        for entry in self.lock.targets.get("resolved", []):
            if entry["name"] == name and entry["partition_index"] == partition:
                return ResolvedBoard(**entry)
        raise ProjectError(
            "board %r partition %d is not a target of this project" % (name, partition)
        )


def load_project(
    root: str | Path,
    firmware: str | Path | None = None,
    *,
    verify: bool = True,
) -> LoadedProject:
    """Load a project for downstream layers (model compile, build romfs, …).

    By default this **verifies** that the firmware checkout still matches the lock
    and is clean, refusing to load otherwise — so a build can never run against a
    drifted firmware. Pass ``verify=False`` to load without that check (reserved
    for the future firmware-update path).
    """
    paths = ProjectPaths(Path(root))
    fw = Path(firmware) if firmware is not None else None
    if verify:
        problems = verify_locked(paths.root, firmware=fw)
        if problems:
            raise ProjectError(
                "firmware no longer matches the lock; refusing to proceed:\n  - "
                + "\n  - ".join(problems)
                + "\nRun `openmv-ota project status` to inspect, or "
                "`openmv-ota project sync` to re-peg."
            )
    config = config_mod.load_config(paths.config)
    locked = lock_mod.read(paths.lock)
    repo = _checkout_path(paths, fw)

    sdk_home = _sdk_home(paths, repo)
    return LoadedProject(
        root=paths.root, config=config, lock=locked,
        firmware_path=repo, sdk_home=sdk_home,
    )
