"""Tests for the build_romfs orchestration."""

from __future__ import annotations

import gzip
import re
import shutil
import types

from openmv_ota.build import romfs as build_mod
from openmv_ota.build.errors import BuildError
from openmv_ota.ota import geometry
from openmv_ota.romfs.builder import read_image
from tests import built

import hashlib
from pathlib import Path

import pytest


def _names(image_path):
    return {p for p, e in read_image(image_path.read_bytes()).walk()}


def _read_file(body: bytes, name: str) -> bytes:
    return next(e.data for p, e in read_image(body).walk() if p == name)


def _fake_compile(mpy_cross, args, src, out):
    out.write_bytes(b"MPY:" + src.read_bytes())


def test_pack_only(make_project):
    root, repo, app = make_project()
    results = build_mod.build_romfs(root, app=app, firmware=repo,
                                    compile_py=False, convert_models=False)
    assert len(results) == 1
    names = _names(results[0].output)
    assert "main.py" in names and "lib/util.py" in names and "net.tflite" in names


def test_system_json_packed_for_non_ota(make_project):
    import json
    root, repo, app = make_project(
        app_files={"main.py": "print(1)\n",
                   "settings.json": '{"app_version": "2.0.0", "vendor": "Acme"}\n'},
    )
    # Override the SCAFFOLDED identity table in place (new writes one per board).
    from openmv_ota.project.project import ProjectPaths
    cfg_path = ProjectPaths(root).config
    text, n1 = re.subn(r"product_id   = \d+[^\n]*", "product_id = 7", cfg_path.read_text(), count=1)
    text, n2 = re.subn(r'board_name = "[^"]*"[^\n]*', 'board_name = "Widget"', text, count=1)
    assert n1 == n2 == 1
    cfg_path.write_text(text)
    out = build_mod.build_romfs(root, app=app, firmware=repo,
                                compile_py=False, convert_models=False)[0].output
    info = json.loads(_read_file(out.read_bytes(), "system.json"))
    assert info["ota"] is False
    assert info["board"] == "OPENMV_N6" and info["product_id"] == 7
    assert info["board_name"] == "Widget"
    assert info["app_version"] == "2.0.0" and info["vendor"] == "Acme"
    assert info["firmware"]["version"] == "5.0.0"


def test_system_json_product_id_derived_for_non_ota(make_project):
    # The scaffolded pin is optional: DELETE the product_id line and the build
    # re-derives the same stable id into system.json (the documented escape hatch).
    import json

    from openmv_ota.project.config import derive_product_id
    from openmv_ota.project.project import ProjectPaths
    root, repo, app = make_project()
    cfg_path = ProjectPaths(root).config
    text, n = re.subn(r"product_id   = \d+[^\n]*\n", "", cfg_path.read_text(), count=1)
    assert n == 1
    cfg_path.write_text(text)
    info = json.loads(_read_file(
        build_mod.build_romfs(root, app=app, firmware=repo,
                              compile_py=False, convert_models=False)[0].output.read_bytes(),
        "system.json"))
    assert info["product_id"] == derive_product_id(info["product"], "OPENMV_N6") != 0


def test_board_name_defaults_to_product(make_project):
    # With the scaffolded board_name line deleted, system.json's board_name
    # falls back to the product name.
    import json
    from openmv_ota.project.project import ProjectPaths
    root, repo, app = make_project(product="Gadget")
    cfg_path = ProjectPaths(root).config
    text, n = re.subn(r'board_name = "[^"]*"[^\n]*\n', "", cfg_path.read_text(), count=1)
    assert n == 1
    cfg_path.write_text(text)
    info = json.loads(_read_file(
        build_mod.build_romfs(root, app=app, firmware=repo,
                              compile_py=False, convert_models=False)[0].output.read_bytes(),
        "system.json"))
    assert info["product"] == "Gadget" and info["board_name"] == "Gadget"


def test_compiles_py_but_keeps_app_main(monkeypatch, make_project):
    # lib compiles to .mpy, but the app entry point stays main.py: the firmware
    # auto-runs it via pyexec_file_if_exists("main.py") from the mounted slot, and
    # that runs main.py BY NAME -- a compiled main.mpy would never launch the app.
    monkeypatch.setattr(build_mod.mpy, "compile_py", _fake_compile)
    root, repo, app = make_project()
    results = build_mod.build_romfs(root, app=app, firmware=repo, convert_models=False)
    names = _names(results[0].output)
    assert "lib/util.mpy" in names and "lib/util.py" not in names  # lib is compiled
    assert "main.py" in names and "main.mpy" not in names          # app entry stays .py


def test_converts_models(monkeypatch, make_project):
    monkeypatch.setattr(build_mod.mpy, "compile_py", _fake_compile)
    monkeypatch.setattr(build_mod, "convert_model", lambda t, ctx, m: b"CONVERTED")
    root, repo, app = make_project()
    results = build_mod.build_romfs(root, app=app, firmware=repo)
    reader = read_image(results[0].output.read_bytes())
    net = next(e for p, e in reader.walk() if p == "net.tflite")
    assert net.data == b"CONVERTED"


def test_skip_detection_leaves_model(monkeypatch, make_project):
    # convert_model returns None (already converted) -> file packed unchanged.
    monkeypatch.setattr(build_mod, "convert_model", lambda t, ctx, m: None)
    root, repo, app = make_project(app_files={"net.tflite": b"ALREADYCONVERTED"})
    results = build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False)
    reader = read_image(results[0].output.read_bytes())
    net = next(e for p, e in reader.walk() if p == "net.tflite")
    assert net.data == b"ALREADYCONVERTED"


def test_no_npu_board_skips_conversion(monkeypatch, make_project):
    called = {"n": 0}
    monkeypatch.setattr(build_mod, "convert_model", lambda *a: called.__setitem__("n", called["n"] + 1))
    root, repo, app = make_project(boards=("ARDUINO_NICLA_VISION",))
    build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False)
    assert called["n"] == 0  # NiclaV has no NPU


def test_mpy_cross_not_available(make_project, monkeypatch):
    # No firmware-built binary and no pip mpy_cross -> error with the pip hint.
    monkeypatch.setattr(build_mod.mpy, "_has_pip_mpy_cross", lambda: False)
    root, repo, app = make_project(with_mpy_cross=False)
    with pytest.raises(BuildError, match="pip install mpy-cross"):
        build_mod.build_romfs(root, app=app, firmware=repo, convert_models=False)


def test_mpy_cross_via_pip(monkeypatch, make_project):
    # No firmware binary, but pip mpy_cross is available -> uses python -m mpy_cross.
    monkeypatch.setattr(build_mod.mpy, "_has_pip_mpy_cross", lambda: True)
    monkeypatch.setattr(build_mod.mpy, "_pip_mpy_cross_version", lambda: "1.28.0")
    seen = {}
    monkeypatch.setattr(build_mod.mpy, "compile_py",
                        lambda cmd, a, s, o: seen.update(cmd=cmd) or o.write_bytes(b"MPY"))
    root, repo, app = make_project(with_mpy_cross=False)
    build_mod.build_romfs(root, app=app, firmware=repo, convert_models=False)
    assert seen["cmd"][1:] == ["-P", "-m", "mpy_cross"]


def test_missing_app(make_project, tmp_path):
    root, repo, _ = make_project()
    with pytest.raises(BuildError, match="app directory not found"):
        build_mod.build_romfs(root, app=tmp_path / "nope", firmware=repo,
                              compile_py=False, convert_models=False)


def test_no_matching_targets(make_project):
    root, repo, app = make_project()
    with pytest.raises(BuildError, match="no matching targets"):
        build_mod.build_romfs(root, app=app, firmware=repo, boards=["OPENMV_AE3"],
                              compile_py=False, convert_models=False)


def test_oversize(monkeypatch, make_project):
    monkeypatch.setattr(build_mod, "build_image", lambda *a, **k: b"\x00" * (30 * 1024 * 1024))
    root, repo, app = make_project()
    with pytest.raises(BuildError, match="over"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)
    # allow_oversize writes it anyway
    res = build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False,
                                convert_models=False, allow_oversize=True)
    assert res[0].output.exists()


def test_ota_capacity_is_half(make_project):
    from openmv_ota.ota import geometry
    from openmv_ota.project import load_project

    root, repo, app = make_project(ota=True)
    target = load_project(root, firmware=repo).board("OPENMV_N6")
    results = build_mod.build_romfs(root, app=app, firmware=repo,
                                    compile_py=False, convert_models=False)
    r = results[0]
    assert r.bound == "OTA slot"
    assert r.capacity == target.front_size - geometry.slot_overhead(target.erase_size)
    assert r.capacity < target.partition_size


def test_ota_image_over_slot_budget(monkeypatch, make_project):
    from openmv_ota.project import load_project

    root, repo, app = make_project(ota=True)
    front = load_project(root, firmware=repo).board("OPENMV_N6").front_size
    # Fits the whole partition, but overflows a half-partition OTA slot.
    monkeypatch.setattr(build_mod, "build_image", lambda *a, **k: b"\x00" * (front - 0x1000))
    with pytest.raises(BuildError, match="OTA slot"):
        build_mod.build_romfs(root, app=app, firmware=repo,
                              compile_py=False, convert_models=False)


def test_multi_partition_builds_both_role_named(make_project):
    # A multi-core board builds every partition automatically: the main partition keeps
    # the bare board name; the coprocessor (slaved) gets a -coprocessor suffix and is
    # always a plain romfs. (app-coprocessor/ is scaffolded by project new.)
    root, repo, app = make_project(boards=("OPENMV_AE3",))
    results = build_mod.build_romfs(root, app=app, firmware=repo,
                                    compile_py=False, convert_models=False)
    outs = {r.output.name for r in results}
    assert outs == {"OPENMV_AE3-romfs.img", "OPENMV_AE3-coprocessor-romfs.img"}
    copro = next(r for r in results if r.partition_index == 1)
    assert copro.output.name == "OPENMV_AE3-coprocessor-romfs.img" and not copro.ota


def test_ota_build_romfs_ae3_main_zip_coprocessor_plain(make_project):
    # In an OTA project the main partition is a signed .zip bundle, but the coprocessor
    # is still a plain .img -- the helper core can't verify, so it's never OTA.
    root, repo, app = make_project(boards=("OPENMV_AE3",), ota=True)
    results = build_mod.build_romfs(root, app=app, firmware=repo,
                                    compile_py=False, convert_models=False)
    by_idx = {r.partition_index: r for r in results}
    assert by_idx[0].output.name == "OPENMV_AE3-romfs.zip" and by_idx[0].ota
    assert by_idx[1].output.name == "OPENMV_AE3-coprocessor-romfs.img" and not by_idx[1].ota


def test_build_nests_coprocessor_into_main(make_project):
    # An OTA AE3 build nests the real coprocessor romfs into the main's runtime lib
    # (so sync() can write it on-device), with a board-specific resources.json. Build
    # from the scaffolded project app/ (no --app override) so lib/openmv_ota/ is staged.
    import json

    from openmv_ota.ota import bundle
    from openmv_ota.romfs.builder import read_image
    root, repo, _ = make_project(boards=("OPENMV_AE3",), ota=True)
    results = build_mod.build_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    main = next(r for r in results if r.partition_index == 0)
    copro = next(r for r in results if r.partition_index == 1)
    body, _trailer = bundle.read_bundle(main.output)
    files = {p: e for p, e in read_image(body).walk()}
    # nested image is the *real* coprocessor romfs, not the empty placeholder
    assert files["lib/openmv_ota/data/coprocessor.romfs"].data == copro.output.read_bytes()
    manifest = json.loads(files["lib/openmv_ota/data/resources.json"].data)
    assert manifest[0]["partition"] == 1 and manifest[0]["name"] == "High Efficiency Core"


def test_build_keeps_installer_strips_coprocessor_data_for_plain_board(make_project):
    # AE3 + N6 OTA project: the shared app/ has lib/openmv_ota/data/ (scaffolded for
    # AE3). Building N6 keeps the installer + CA bundle (every OTA image needs them) but
    # strips the coprocessor resource so sync() no-ops on the board with no coprocessor.
    from openmv_ota.ota import bundle
    from openmv_ota.romfs.builder import read_image
    root, repo, _ = make_project(boards=("OPENMV_N6", "OPENMV_AE3"), ota=True)
    results = build_mod.build_romfs(root, firmware=repo, boards=["OPENMV_N6"],
                                    compile_py=False, convert_models=False)
    body, _ = bundle.read_bundle(results[0].output)
    paths = {p for p, _ in read_image(body).walk()}
    assert "lib/openmv_ota/__init__.py" in paths
    assert "lib/openmv_ota/data/installer.py" in paths
    # The PUBLIC bundle does NOT ship in the romfs -- it lives at certs/ca.pem and rides in
    # the firmware (builtin_ca()), so the romfs is not charged ~186 KB per slot for it. An
    # image that DOES ship data/ca.pem is the deliberate override the runtime prefers.
    assert "lib/openmv_ota/data/ca.pem" not in paths
    assert "lib/openmv_ota/data/coprocessor.romfs" not in paths
    assert "lib/openmv_ota/data/resources.json" not in paths


def test_installer_source_not_compiled(monkeypatch, make_project):
    # install() exec()s the installer into RAM, so it must survive as source: the build
    # compiles every other .py to .mpy but leaves lib/openmv_ota/data/installer.py alone.
    from openmv_ota.ota import bundle
    monkeypatch.setattr(build_mod.mpy, "compile_py", _fake_compile)
    root, repo, _ = make_project(boards=("OPENMV_N6",), ota=True)
    results = build_mod.build_romfs(root, firmware=repo, convert_models=False)
    body, _ = bundle.read_bundle(results[0].output)
    names = {p for p, _ in read_image(body).walk()}
    assert "lib/openmv_ota/data/installer.py" in names       # kept as source
    assert "lib/openmv_ota/data/installer.mpy" not in names
    assert "lib/openmv_ota/__init__.mpy" in names            # the rest still compiled
    assert "lib/openmv_ota/__init__.py" not in names


def test_coprocessor_missing_app_dir_errors(make_project):
    # If a multi-core board's app-coprocessor/ is gone, the build fails cleanly rather
    # than silently skipping the helper partition.
    root, repo, app = make_project(boards=("OPENMV_AE3",))
    shutil.rmtree(root / "app-coprocessor")
    with pytest.raises(BuildError, match="app directory not found"):
        build_mod.build_romfs(root, app=app, firmware=repo,
                              compile_py=False, convert_models=False)


def test_keep_build_dir(make_project):
    root, repo, app = make_project()
    results = build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False,
                                    convert_models=False, keep_build_dir=True)
    assert results[0].build_dir is not None and results[0].build_dir.exists()


def test_default_app_and_output_dirs(monkeypatch, make_project):
    # No --app/--output: defaults to <project>/app and <project>/build.
    root, repo, app = make_project()
    import shutil
    # `new` scaffolds a starter app/ for every project, so merge over it.
    shutil.copytree(app, root / "app", dirs_exist_ok=True)
    results = build_mod.build_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    assert results[0].output == root / "build" / "OPENMV_N6-romfs.img"


def test_drift_refuses(make_project, git_cmd):
    root, repo, app = make_project()
    (repo / "newfile.txt").write_text("x")
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-q", "-m", "drift")
    with pytest.raises(BuildError, match="refusing to proceed"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


# --- OTA trailer signing ----------------------------------------------------

def _build_ota(make_project, **over):
    settings = over.pop("settings", '{"app_version": "1.2.3", "vendor": "Acme"}\n')
    files = {"main.py": "print(1)\n", "settings.json": settings}
    root, repo, app = make_project(ota=True, app_files=files, **over)
    return root, repo, app


def _set_product_id(root, value):
    import re
    from openmv_ota.project import ProjectPaths
    cfg = ProjectPaths(root).config
    cfg.write_text(re.sub(r"product_id   = \d+", "product_id   = %d" % value, cfg.read_text(), count=1))


def _read_bundle(result):
    """(body, trailer_bytes) from an OTA build's <board>-romfs.zip."""
    from openmv_ota.ota import bundle
    return bundle.read_bundle(result.output)


def test_ota_build_emits_bundle(make_project):
    # OTA build writes one <board>-romfs.zip with romfs.img + trailer.bin.
    import zipfile
    root, repo, app = _build_ota(make_project)
    r = build_mod.build_romfs(root, app=app, firmware=repo,
                              compile_py=False, convert_models=False)[0]
    assert r.output.name == "OPENMV_N6-romfs.zip" and r.ota
    assert set(zipfile.ZipFile(r.output).namelist()) == {"romfs.img", "trailer.bin"}


def test_ota_build_signs_and_verifies(make_project):
    import hashlib

    from openmv_ota.ota import (
        algorithm_for, parse_trailer, public_key_from_hex, read_trusted_keys,
        signed_region, verify_region,
    )
    from openmv_ota.ota.version import encode_app_version
    from openmv_ota.project import ProjectPaths

    root, repo, app = _build_ota(make_project)
    _set_product_id(root, 999)  # config-only identity, no drift
    r = build_mod.build_romfs(root, app=app, firmware=repo,
                              compile_py=False, convert_models=False)[0]

    body, trailer_bytes = _read_bundle(r)
    t = parse_trailer(trailer_bytes)
    assert t.payload_version == encode_app_version("1.2.3")
    assert t.product_id == 999
    import time
    assert abs(t.built - time.time()) < 3600                   # says when it was built
    assert t.body_sha256 == hashlib.sha256(body[:t.body_size]).digest()   # the filesystem only
    assert t.meta["vendor"] == "Acme" and t.meta["app_version"] == "1.2.3"
    assert t.meta["firmware"]["version"] == "5.0.0"

    # The signature verifies against the project's committed trusted public key.
    entry = next(k for k in read_trusted_keys(ProjectPaths(root).trusted_keys)
                 if k.pubkey == t.cert.pubkey.hex())
    alg = algorithm_for(entry.alg)
    pub = public_key_from_hex(entry.pubkey, alg)
    assert verify_region(pub, signed_region(trailer_bytes), t.signature, alg) is True


def test_ota_trailer_carries_the_signing_keys_certificate(make_project):
    """The camera embeds only the roots: the trailer must bring the certificate that chains
    the signing key to one of them, and the whole thing must verify against keys/root_keys.json."""
    from openmv_ota.ota import certificate as cert_mod
    from openmv_ota.ota import parse_trailer, read_root_keys, read_trusted_keys, root_keys_map
    from openmv_ota.ota.verify import verify_image
    from openmv_ota.project.project import ProjectPaths

    root, repo, app = _build_ota(make_project)
    r = build_mod.build_romfs(root, app=app, firmware=repo,
                              compile_py=False, convert_models=False)[0]
    body, trailer_bytes = _read_bundle(r)
    t = parse_trailer(trailer_bytes)
    assert t.body_size == r.size and len(t.components) == 1   # the firmware rides along
    roots = read_root_keys(ProjectPaths(root).root_keys)
    cert = cert_mod.verify(t.certificate, root_keys_map(roots))
    signer = next(k for k in read_trusted_keys(ProjectPaths(root).trusted_keys)
                  if k.role == "ota")
    assert cert.pubkey.hex() == signer.pubkey and cert.kind == cert_mod.KIND_OTA
    assert verify_image(body, trailer_bytes, roots)[0]


def test_ota_trailer_meta_mirrors_system_json(make_project):
    import json

    from openmv_ota.ota import parse_trailer

    root, repo, app = _build_ota(make_project)
    _set_product_id(root, 42)
    r = build_mod.build_romfs(root, app=app, firmware=repo,
                              compile_py=False, convert_models=False)[0]
    body, trailer_bytes = _read_bundle(r)
    info = json.loads(_read_file(body, "system.json"))
    # The trailer carries a verbatim copy of the ROMFS system.json.
    assert parse_trailer(trailer_bytes).meta == info
    assert info["ota"] is True and info["product_id"] == 42 and info["app_version"] == "1.2.3"


def test_ota_build_stamps_a_64_bit_product_id(make_project):
    """The reserved word that used to sit beside product_id is now part of it: the id is
    64-bit, because a 32-bit one (a crc32) collides at a few thousand products and the id
    is the device's cross-flash guard."""
    from openmv_ota.ota import parse_trailer
    from openmv_ota.ota.trailer import HEADER_SIZE, HEADER_VERSION
    from openmv_ota.ota.version import encode_app_version

    root, repo, app = _build_ota(
        make_project, settings='{"app_version": "2.5.0"}\n')
    r = build_mod.build_romfs(root, app=app, firmware=repo,
                              compile_py=False, convert_models=False)[0]
    t = parse_trailer(_read_bundle(r)[1])
    assert t.payload_version == encode_app_version("2.5.0")
    assert t.product_id.bit_length() > 32          # a real 64-bit id, not the old crc32
    assert (HEADER_SIZE, HEADER_VERSION) == (96, 4)


def test_product_id_zero_is_refused_unless_the_project_means_it(make_project, capsys):
    """It turns the cross-flash guard off for the life of every camera built from it --
    firmware is not replaced over the air, so that id is permanent. A real capability, and
    one nobody should arrive at by editing a number to zero."""
    from openmv_ota.build.errors import BuildError

    root, repo, app = _build_ota(make_project)
    _set_product_id(root, 0)
    with pytest.raises(BuildError, match="turns the cross-flash guard off"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False,
                              convert_models=False)

    # ...and with `platform` it is what the project says it is, noted rather than refused
    cfg = root / "openmv-ota.toml"
    cfg.write_text(cfg.read_text().replace("[ota]", "[ota]\nplatform = true\n", 1))
    build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)
    assert "cross-flash guard is off" in capsys.readouterr().err


def test_build_warns_on_product_id_collision(capsys):
    from openmv_ota.build.romfs import _warn_product_id_collisions
    from openmv_ota.project.config import OtaConfig

    cfg = OtaConfig(
        name="p", vendor=None, boards=["A", "B", "C"],
        overrides={"A": {"product_id": 5}, "B": {"product_id": 5}, "C": {"product_id": 0}},
    )
    _warn_product_id_collisions(cfg)
    err = capsys.readouterr().err
    assert "product_id 5 is shared by A and B" in err


def test_ota_build_missing_settings(make_project):
    root, repo, app = _build_ota(make_project)
    (app / "settings.json").unlink()
    with pytest.raises(BuildError, match="needs a readable"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


def test_ota_build_missing_app_version(make_project):
    root, repo, app = _build_ota(make_project, settings='{"vendor": "x"}\n')
    with pytest.raises(BuildError, match="missing app_version"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


def test_ota_build_bad_semver(make_project):
    root, repo, app = _build_ota(make_project, settings='{"app_version": "1.2"}\n')
    with pytest.raises(BuildError, match="invalid app version"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


def test_ota_build_missing_private_key(make_project):
    from openmv_ota.project import ProjectPaths
    root, repo, app = _build_ota(make_project)
    (ProjectPaths(root).private_keys_dir / "ota-0100.pem").unlink()
    with pytest.raises(BuildError, match="private key .* not found"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


def test_ota_build_refuses_revoked_signing_key(make_project):
    from openmv_ota.project import keys as keys_mod
    root, repo, app = _build_ota(make_project)
    keys_mod.revoke_key(root, 0x0100)  # revoke the current signing key
    with pytest.raises(BuildError, match="is revoked"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


def test_ota_image_carries_the_firmware_as_a_component(make_project):
    """On a board with a boot stub the slot image is the filesystem plus the firmware the
    stub installs: LZMA'd, placed after the body, named by one trailer component whose hash
    is over the compressed bytes. body_sha256 still covers only the filesystem."""
    from openmv_ota.ota import components as C
    from openmv_ota.ota import parse_trailer, read_root_keys
    from openmv_ota.ota.verify import verify_image
    from openmv_ota.project.project import ProjectPaths
    from tests.build.conftest import FAKE_FIRMWARE

    root, repo, app = _build_ota(make_project)
    r = build_mod.build_romfs(root, app=app, firmware=repo,
                              compile_py=False, convert_models=False)[0]
    image, trailer_bytes = _read_bundle(r)
    t = parse_trailer(trailer_bytes)
    assert t.body_size == r.size and len(image) > t.body_size
    assert hashlib.sha256(image[:t.body_size]).digest() == t.body_sha256
    [c] = t.components
    assert c.dest == 0x70090000 and c.offset % 16 == 0 and c.offset >= t.body_size
    assert c.installed_size == len(FAKE_FIRMWARE) and c.size < len(FAKE_FIRMWARE)
    blob = image[c.offset:c.offset + c.size]
    assert hashlib.sha256(blob).digest() == c.sha256
    assert C.decompress(blob, c.installed_size) == FAKE_FIRMWARE
    assert hashlib.sha256(FAKE_FIRMWARE).digest() == c.installed_sha256
    assert len(image) == c.offset + c.size                       # the blob ends the image
    assert "main.py" in {p for p, _e in read_image(image).walk()}  # the filesystem still reads
    assert verify_image(image, trailer_bytes, read_root_keys(ProjectPaths(root).root_keys))[0]


def test_ae3_image_carries_both_cores_as_components(make_project):
    """The AE3's stub installs two images from one slot: the HP core's into the HP partition
    behind the stub, the HE core's into the HE partition. The coprocessor ROMFS (the HE
    core's own, which the main core writes) carries no firmware at all."""
    from openmv_ota.ota import components as C
    from openmv_ota.ota import parse_trailer
    from tests.build.conftest import FAKE_COPROC, FAKE_FIRMWARE

    root, repo, app = _build_ota(make_project, boards=("OPENMV_AE3",), ca="tiny")
    results = build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)
    main_r = next(r for r in results if r.partition_index == 0)
    image, trailer_bytes = _read_bundle(main_r)
    hp, he = parse_trailer(trailer_bytes).components
    assert (hp.dest, hp.installed_size) == (0x80028000, len(FAKE_FIRMWARE))
    assert (he.dest, he.installed_size) == (0x80320000, len(FAKE_COPROC))
    assert he.offset >= hp.offset + hp.size and he.offset % 16 == 0
    assert C.decompress(image[he.offset:he.offset + he.size], he.installed_size) == FAKE_COPROC
    assert hashlib.sha256(FAKE_COPROC).digest() == he.installed_sha256
    copro_r = next(r for r in results if r.partition_index == 1)
    assert not copro_r.ota and not copro_r.output.name.endswith(".zip")   # a plain romfs, no trailer
    # an HE image over its partition is refused before anything is signed
    (Path(root) / "build" / "OPENMV_AE3-firmware-M55_HE.bin").write_bytes(b"\xee" * (0x15D000 + 1))
    built.record(root, Path(root) / "build" / "OPENMV_AE3-firmware-M55_HE.bin")
    with pytest.raises(BuildError, match="coprocessor firmware is 1429505 bytes but its window holds 1429504"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


def test_h7_plus_image_carries_both_firmware_regions_as_components(make_project):
    """A board whose stub layout has a second text region ships two blobs: the main window's
    and the spare sector's, each with its own destination and hashes, in that order."""
    from openmv_ota.ota import components as C
    from openmv_ota.ota import parse_trailer
    from tests.build.conftest import FAKE_FIRMWARE, FAKE_TEXT2

    root, repo, app = _build_ota(make_project, boards=("OPENMV4P",), ca="tiny")
    r = build_mod.build_romfs(root, app=app, firmware=repo,
                              compile_py=False, convert_models=False)[0]
    image, trailer_bytes = _read_bundle(r)
    t = parse_trailer(trailer_bytes)
    main, text2 = t.components
    assert (main.dest, main.installed_size) == (0x08060000, len(FAKE_FIRMWARE))
    assert (text2.dest, text2.installed_size) == (0x08020000, len(FAKE_TEXT2))
    assert text2.offset >= main.offset + main.size and text2.offset % 16 == 0
    assert C.decompress(image[text2.offset:text2.offset + text2.size], text2.installed_size) == FAKE_TEXT2
    assert hashlib.sha256(FAKE_TEXT2).digest() == text2.installed_sha256
    # nothing moved into the region -> no second component; a region over its sector -> refused
    (Path(root) / "build" / "OPENMV4P-firmware-text2.bin").write_bytes(b"")
    built.record(root, Path(root) / "build" / "OPENMV4P-firmware-text2.bin")
    r = build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)[0]
    assert len(parse_trailer(_read_bundle(r)[1]).components) == 1
    (Path(root) / "build" / "OPENMV4P-firmware-text2.bin").write_bytes(b"\x00" * (0x20000 + 1))
    built.record(root, Path(root) / "build" / "OPENMV4P-firmware-text2.bin")
    with pytest.raises(BuildError, match="second text region is 131073 bytes but its sector holds 131072"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)
    (Path(root) / "build" / "OPENMV4P-firmware-text2.bin").unlink()
    with pytest.raises(BuildError, match="run `openmv-ota build firmware` first"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


def test_ota_build_needs_the_firmware_built_first(make_project):
    root, repo, app = _build_ota(make_project)
    (Path(root) / "build" / "OPENMV_N6-firmware.bin").unlink()
    with pytest.raises(BuildError, match="run `openmv-ota build firmware` first"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


def test_ota_build_refuses_a_firmware_the_stub_cannot_install(make_project):
    root, repo, app = _build_ota(make_project)
    (Path(root) / "build" / "OPENMV_N6-firmware.bin").write_bytes(b"\x00" * (0x36F000 + 1))
    built.record(root, Path(root) / "build" / "OPENMV_N6-firmware.bin")
    with pytest.raises(BuildError, match="boot stub's window holds 3600384 \\(1 over\\)"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


def test_ota_build_refuses_a_key_without_a_certificate(make_project):
    """A camera trusts a signing key only through its root-signed certificate, so a key that
    has none (an entry edited by hand, or an old set) cannot sign an installable image."""
    from openmv_ota.ota import read_trusted_keys, write_trusted_keys
    from openmv_ota.project import ProjectPaths
    root, repo, app = _build_ota(make_project)
    tk = ProjectPaths(root).trusted_keys
    keys = read_trusted_keys(tk)
    for k in keys:
        k.cert = ""
    write_trusted_keys(tk, keys)
    with pytest.raises(BuildError, match="has no certificate"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


def test_ota_build_unknown_signing_key(make_project):
    from openmv_ota.project import ProjectPaths
    root, repo, app = _build_ota(make_project)
    cfg = ProjectPaths(root).config
    cfg.write_text(cfg.read_text().replace("signing_key_id = 256", "signing_key_id = 9999"))
    with pytest.raises(BuildError, match="not in keys/trusted_keys.json"):
        build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)


# --- factory image (dual-slot golden + initial FRONT) -----------------------

def test_factory_build_composes_dual_slot(make_project):
    from openmv_ota.ota import geometry, parse_trailer, status
    from openmv_ota.project import load_project

    root, repo, app = _build_ota(make_project)
    _set_product_id(root, 7)
    target = load_project(root, firmware=repo).board("OPENMV_N6")
    r = build_mod.build_factory_romfs(root, app=app, firmware=repo,
                                      compile_py=False, convert_models=False)[0]
    assert r.output.name == "OPENMV_N6-factory-romfs.img" and r.bound == "factory slot"
    img = r.output.read_bytes()
    slot = target.front_size
    assert len(img) == 2 * slot            # two EQUAL slots (one image must fit either)

    block = geometry.ota_block(target.erase_size)
    # both slots carry the same body, factory-signed
    assert parse_trailer(img[slot - block:]).product_id == 7           # slot A trailer
    assert parse_trailer(img[2 * slot - block:]).product_id == 7       # slot B trailer
    # ...and the firmware the boot stub installs, in both slots at the same place
    [c] = parse_trailer(img[slot - block:]).components
    assert c.dest == 0x70090000 and c.size > 0
    assert img[c.offset:c.offset + c.size] == img[slot + c.offset:slot + c.offset + c.size]

    a = img[slot - 2 * block: slot - block]                           # slot A status sector
    b = img[2 * slot - 2 * block: 2 * slot - block]                   # slot B status sector
    # v2: no golden shape. BOTH slots ship CONFIRMED and are told apart by ONE number, the
    # install counter -- A higher, so A boots and B is what the first update overwrites.
    for sector in (a, b):
        assert (sector[0:16], sector[16:32], sector[32:48]) == (
            b"\xff" * 16, b"\xff" * 16, status.CONFIRMED)
    co, cn = status.COUNTER_OFFSET, status.COUNTER_SIZE
    assert a[co:co + cn] == status.encode_counter(2)
    assert b[co:co + cn] == status.encode_counter(1)
    # both slots seed the certificate-epoch floor with the factory key's epoch (0 at birth)
    from openmv_ota.ota import rollback
    eo = status.EPOCH_OFFSET
    assert a[eo:eo + 16] == b[eo:eo + 16] == rollback.encode_entry(0)

    # THE PUBLISHABLE PAIR: build/factory/ holds the same bytes in release form -- the
    # gzipped download image + a manifest signed with the FACTORY key -- so `client
    # publish -o build/factory` can put the factory base on the server and the fleet's
    # FIRST OTA can be a delta. The manifest's identity must match the flashed slot.
    import gzip as _gzip
    import hashlib as _hashlib

    from openmv_ota.ota.keys import FACTORY_KEY_ID_BASE
    from openmv_ota.ota.manifest import parse_manifest

    pub = r.output.parent / "factory"
    dl = _gzip.decompress((pub / "OPENMV_N6-ota.img.gz").read_bytes())
    assert len(dl) == slot                                 # one slot, download form
    assert dl[:slot - 2 * block] == img[:slot - 2 * block]  # body+pad = the flashed bytes
    assert dl[slot - 2 * block: slot - block] == b"\xff" * block   # status BLANK (installer's)
    # trailer: same identity, fresh signature (ECDSA is randomized) -- the delta base
    # identity is the BODY sha, asserted byte-equal above
    tr_dl, tr_a = parse_trailer(dl[slot - block:]), parse_trailer(img[slot - block: slot])
    assert (tr_dl.body_sha256, tr_dl.payload_version, tr_dl.product_id) == \
        (tr_a.body_sha256, tr_a.payload_version, tr_a.product_id)
    m = parse_manifest((pub / "OPENMV_N6-manifest.bin").read_bytes())
    from openmv_ota.ota import certificate as C
    cert = C.parse(m.certificate)
    assert cert.kind == C.KIND_FACTORY                        # signed by the factory key...
    assert m.key_id == cert.key_id and m.key_id != FACTORY_KEY_ID_BASE   # ...whose id derives from it
    assert m.body["product_id"] == 7
    assert m.body["sha256"] == _hashlib.sha256(dl).hexdigest()
    assert m.body["size"] == len(dl)
    assert [rep["format"] for rep in m.body["representations"]] == ["full"]


def test_provision_slots_by_mode():
    """A/B lays down the SAME image twice with different counters, so a device has a fallback
    from its first boot; the counters (not the position) decide which one runs and which one the
    first update overwrites. SINGLE lays down one slot spanning the partition."""
    from openmv_ota.ota import geometry

    assert build_mod.provision_slots(12 * 1024 * 1024, 4096) == [(6 * 1024 * 1024, 2),
                                                                 (6 * 1024 * 1024, 1)]
    # one-sector board -> one slot, the whole partition
    assert build_mod.provision_slots(128 * 1024, 128 * 1024) == [(128 * 1024, 1)]
    # ...and the explicit opt-out gets the same shape on a board that COULD do A/B
    assert build_mod.provision_slots(12 * 1024 * 1024, 4096, single_image=True) == [
        (12 * 1024 * 1024, 1)]
    with pytest.raises(ValueError, match="cannot host OTA"):
        build_mod.provision_slots(4096, 4096)
    assert geometry.derive_mode(4096, 4096) is None


def test_factory_signed_by_factory_key(make_project):
    from openmv_ota.ota import (
        algorithm_for, geometry, parse_trailer, public_key_from_hex, read_trusted_keys,
        signed_region, verify_region,
    )
    from openmv_ota.project import ProjectPaths, load_project

    root, repo, app = _build_ota(make_project)
    target = load_project(root, firmware=repo).board("OPENMV_N6")
    r = build_mod.build_factory_romfs(root, app=app, firmware=repo,
                                      compile_py=False, convert_models=False)[0]
    block = geometry.ota_block(target.erase_size)
    sector = r.output.read_bytes()[2 * target.front_size - block:]  # slot B trailer
    t = parse_trailer(sector)
    entry = next(k for k in read_trusted_keys(ProjectPaths(root).trusted_keys)
                 if k.pubkey == t.cert.pubkey.hex())
    assert entry.role == "factory"
    alg = algorithm_for(entry.alg)
    pub = public_key_from_hex(entry.pubkey, alg)
    assert verify_region(pub, signed_region(sector), t.signature, alg) is True


def test_factory_keep_build_dir(make_project):
    root, repo, app = _build_ota(make_project)
    r = build_mod.build_factory_romfs(root, app=app, firmware=repo, compile_py=False,
                                      convert_models=False, keep_build_dir=True)[0]
    assert r.build_dir is not None and r.build_dir.exists()


def test_factory_requires_ota_project(make_project):
    root, repo, app = make_project()  # non-OTA
    with pytest.raises(BuildError, match="needs an OTA project"):
        build_mod.build_factory_romfs(root, app=app, firmware=repo,
                                      compile_py=False, convert_models=False)


def test_factory_no_matching_targets(make_project):
    root, repo, app = _build_ota(make_project)
    with pytest.raises(BuildError, match="no matching targets"):
        build_mod.build_factory_romfs(root, app=app, firmware=repo, boards=["OPENMV_NOPE"],
                                      compile_py=False, convert_models=False)


def test_dev_key_refused_for_production(make_project):
    # a --dev project's keys are dev-graded (encrypted under keys/.dev-passphrase); the production
    # build rail refuses them unless --allow-dev-key.
    root, repo, app = _build_ota(make_project, dev=True)
    assert (root / "keys" / ".dev-passphrase").exists()
    with pytest.raises(BuildError, match="dev signing key"):
        build_mod.build_factory_romfs(root, app=app, firmware=repo,
                                      compile_py=False, convert_models=False)
    r = build_mod.build_factory_romfs(root, app=app, firmware=repo, allow_dev_key=True,
                                      compile_py=False, convert_models=False)[0]
    assert r.output.name == "OPENMV_N6-factory-romfs.img"


def _built_manifest_dev(make_project, dev):
    from openmv_ota.ota.manifest import parse_manifest
    root, repo, app = _build_ota(make_project, dev=dev)
    build_mod.build_ota_romfs(root, app=app, firmware=repo, allow_dev_key=dev,
                              compile_py=False, convert_models=False)
    return parse_manifest((root / "build" / "OPENMV_N6-manifest.bin").read_bytes()).body["dev"]


def test_dev_provenance_stamped_in_manifest(make_project):
    assert _built_manifest_dev(make_project, dev=True) is True


def test_prod_provenance_not_dev(make_project):
    assert _built_manifest_dev(make_project, dev=False) is False


def test_backends_json_selects_the_signer(make_project):
    # keys/backends.json routes a key to a backend; an unknown tag proves _load_signer read it.
    from openmv_ota.project.backends import write_backends
    from openmv_ota.project.config import load_config
    root, repo, app = _build_ota(make_project, dev=True)
    kid = load_config(root / "openmv-ota.toml").signing_key_id
    write_backends(root, {kid: {"backend": "bogus"}})
    with pytest.raises(BuildError, match="unknown signer backend"):
        build_mod.build_ota_romfs(root, app=app, firmware=repo, allow_dev_key=True,
                                  compile_py=False, convert_models=False)


def test_signer_pubkey_must_match_trusted(make_project):
    # the consistency check: a signer whose public key != keys/trusted_keys.json is refused,
    # so you can't sign a release nothing on the fleet would trust.
    import json
    root, repo, app = _build_ota(make_project)
    tk = root / "keys" / "trusted_keys.json"
    data = json.loads(tk.read_text())
    for k in data["keys"]:
        if k["role"] == "factory":
            k["pubkey"] = "04" + "11" * ((len(k["pubkey"]) - 2) // 2)   # right length, wrong point
    tk.write_text(json.dumps(data))
    with pytest.raises(BuildError, match="does not match"):
        build_mod.build_factory_romfs(root, app=app, firmware=repo,
                                      compile_py=False, convert_models=False)


def test_factory_warns_on_unset_account(make_project, capsys):
    """v1 REFUSED this: the golden slot was permanent, so an accountless golden was baked for
    the life of the device and would strand it on fallback. Under A/B both slots are updatable
    and an account can be introduced by a later release, so the honest gate is a warning."""
    root, repo, app = _build_ota(make_project, account="")
    r = build_mod.build_factory_romfs(root, app=app, firmware=repo,
                                      compile_py=False, convert_models=False)[0]
    assert r.output.exists()
    assert "no account_id set" in capsys.readouterr().err


def test_factory_no_account_flag_allows_unset(make_project):
    root, repo, app = _build_ota(make_project, account="")
    r = build_mod.build_factory_romfs(root, app=app, firmware=repo, no_account=True,
                                      compile_py=False, convert_models=False)[0]
    assert r.output.name == "OPENMV_N6-factory-romfs.img"   # explicit self-host build is fine


def test_factory_coprocessor_is_plain(make_project):
    # An OTA multi-core board: the main partition gets a dual-slot factory image, but the
    # coprocessor (slaved) has no golden/trial concept -- it's the same plain romfs.
    root, repo, app = make_project(boards=("OPENMV_AE3",), ota=True)
    results = build_mod.build_factory_romfs(root, app=app, firmware=repo,
                                            compile_py=False, convert_models=False)
    by_idx = {r.partition_index: r for r in results}
    assert by_idx[0].output.name == "OPENMV_AE3-factory-romfs.img"
    assert by_idx[1].output.name == "OPENMV_AE3-coprocessor-romfs.img" and not by_idx[1].ota


def test_factory_drift_refuses(make_project, git_cmd):
    root, repo, app = _build_ota(make_project)
    (repo / "newfile.txt").write_text("x")
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-q", "-m", "drift")
    with pytest.raises(BuildError, match="refusing to proceed"):
        build_mod.build_factory_romfs(root, app=app, firmware=repo,
                                      compile_py=False, convert_models=False)


def test_factory_unknown_key(make_project):
    root, repo, app = _build_ota(make_project)
    with pytest.raises(BuildError, match="not in keys/trusted_keys.json"):
        build_mod.build_factory_romfs(root, app=app, firmware=repo, factory_key=0x9999,
                                      compile_py=False, convert_models=False)


def test_factory_rejects_ota_key(make_project):
    # 0x0100 is an OTA key, not a factory key.
    root, repo, app = _build_ota(make_project)
    with pytest.raises(BuildError, match="not a factory key"):
        build_mod.build_factory_romfs(root, app=app, firmware=repo, factory_key=0x0100,
                                      compile_py=False, convert_models=False)


def test_factory_body_too_big(monkeypatch, make_project):
    from openmv_ota.ota import geometry
    from openmv_ota.project import load_project

    root, repo, app = _build_ota(make_project)
    target = load_project(root, firmware=repo).board("OPENMV_N6")
    front_cap = target.front_size - geometry.slot_overhead(target.erase_size)
    monkeypatch.setattr(build_mod, "build_image", lambda *a, **k: b"\x00" * (front_cap + 1))
    with pytest.raises(BuildError, match="a slot holds"):
        build_mod.build_factory_romfs(root, app=app, firmware=repo,
                                      compile_py=False, convert_models=False)


# --- build_ota_image (the gzipped FRONT-slot download image) -----------------

def _build_n6_ota_bundle(make_project):
    root, repo, _ = make_project(boards=("OPENMV_N6",), ota=True)
    build_mod.build_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    return root, repo


def test_build_ota_image_roundtrip(make_project):
    import gzip

    from openmv_ota.ota import bundle, geometry, parse_trailer
    from openmv_ota.project import load_project
    root, repo = _build_n6_ota_bundle(make_project)

    results = build_mod.build_ota_image(root, firmware=repo)
    assert len(results) == 1
    r = results[0]
    assert r.output.name == "OPENMV_N6-ota.img.gz"
    assert r.gz_size < r.image_size                       # the 0xFF gap compresses away

    image = gzip.decompress(r.output.read_bytes())
    t = load_project(root, firmware=repo).board("OPENMV_N6")
    front_size, block = t.front_size, geometry.ota_block(t.erase_size)
    body, trailer = bundle.read_bundle(root / "build" / "OPENMV_N6-romfs.zip")

    assert len(image) == front_size                       # a full slot, 1:1 writable
    assert image[:len(body)] == body                      # body at offset 0
    assert image[front_size - 2 * block:front_size - block] == b"\xff" * block  # blank status
    assert image[front_size - block:front_size - block + len(trailer)] == trailer
    parse_trailer(image[front_size - block:])             # the trailer parses in place


def test_build_ota_image_non_ota_errors(make_project):
    root, repo, _ = make_project(boards=("OPENMV_N6",))   # not an OTA project
    with pytest.raises(BuildError, match="needs an OTA project"):
        build_mod.build_ota_image(root, firmware=repo)


def test_build_ota_image_missing_bundle_errors(make_project):
    root, repo, _ = make_project(boards=("OPENMV_N6",), ota=True)  # no `build romfs` yet
    with pytest.raises(BuildError, match="not found"):
        build_mod.build_ota_image(root, firmware=repo)


def test_build_ota_image_bad_bundle_errors(make_project):
    root, repo, _ = make_project(boards=("OPENMV_N6",), ota=True)
    (root / "build").mkdir(exist_ok=True)
    (root / "build" / "OPENMV_N6-romfs.zip").write_bytes(b"not a zip")
    with pytest.raises(BuildError):
        build_mod.build_ota_image(root, firmware=repo)


def test_build_ota_image_oversize_body_errors(make_project):
    from openmv_ota.ota import bundle, geometry
    from openmv_ota.project import load_project
    root, repo = _build_n6_ota_bundle(make_project)
    t = load_project(root, firmware=repo).board("OPENMV_N6")
    front_cap = t.front_size - 2 * geometry.ota_block(t.erase_size)
    bundle.write_bundle(root / "build" / "OPENMV_N6-romfs.zip",
                        b"\x00" * (front_cap + 1), b"trailer")
    with pytest.raises(BuildError, match="body is"):
        build_mod.build_ota_image(root, firmware=repo)


def test_build_ota_image_no_targets_errors(make_project):
    root, repo = _build_n6_ota_bundle(make_project)
    with pytest.raises(BuildError, match="no matching"):
        build_mod.build_ota_image(root, firmware=repo, boards=["NOPE"])


def test_build_ota_image_bad_project_errors(make_project, tmp_path):
    root, _repo, _ = make_project(boards=("OPENMV_N6",), ota=True)
    with pytest.raises(BuildError):                       # firmware override isn't a git repo
        build_mod.build_ota_image(root, firmware=tmp_path / "not-a-repo")


# --- build_manifest (the signed update descriptor) ---------------------------

_URL = "https://dl.example.io/fw"


def _build_n6_ota_artifacts(make_project):
    root, repo = _build_n6_ota_bundle(make_project)
    build_mod.build_ota_image(root, firmware=repo)        # produces the .img.gz
    return root, repo


def test_build_manifest_roundtrip(make_project):
    import gzip
    import hashlib

    from openmv_ota.ota import parse_trailer
    from openmv_ota.ota.keys import read_root_keys
    from openmv_ota.ota.manifest import parse_manifest, select_representation
    from openmv_ota.ota.verify import verify_manifest
    from openmv_ota.project.project import ProjectPaths
    root, repo = _build_n6_ota_artifacts(make_project)

    results = build_mod.build_manifest(root, url_base=_URL, firmware=repo)
    assert len(results) == 1 and results[0].output.name == "OPENMV_N6-manifest.bin"

    raw = results[0].output.read_bytes()
    roots = read_root_keys(ProjectPaths(root).root_keys)
    ok, _reason = verify_manifest(raw, roots)              # signed by the project OTA key, certified by its root
    assert ok

    img = root / "build" / "OPENMV_N6-ota.img.gz"
    image = gzip.decompress(img.read_bytes())
    body = parse_manifest(raw).body
    assert body["sha256"] == hashlib.sha256(image).hexdigest()
    assert body["size"] == len(image)

    # product_id / payload_version are taken from the image's own signed trailer
    from openmv_ota.ota import bundle as _bundle
    _b, trailer = _bundle.read_bundle(root / "build" / "OPENMV_N6-romfs.zip")
    expect = parse_trailer(trailer)
    assert body["product_id"] == expect.product_id
    assert body["payload_version"] == expect.payload_version

    rep = select_representation(body, delta_capable=False, golden_payload_version=0)
    assert rep["format"] == "full"
    # what a device downloads is the ENCRYPTED artifact, and the size it picks a
    # transport by is that file's
    assert rep["url"] == _URL + "/OPENMV_N6-ota.img.gz" + build_mod.ENC_SUFFIX
    enc_path = img.with_name(img.name + build_mod.ENC_SUFFIX)
    assert rep["size"] == enc_path.stat().st_size


def test_the_published_image_is_not_readable_without_the_board_key(make_project):
    """The point of the whole feature, in one test: what sits behind the URL is not
    the image, and the only thing that turns it back into one is the key that board's
    firmware was built with."""
    import gzip
    import os

    import hashlib as _hashlib

    from openmv_ota.ota import payload
    from openmv_ota.ota.manifest import parse_manifest
    from openmv_ota.project import payload_keys as pk
    from openmv_ota.project.project import ProjectPaths

    root, repo = _build_n6_ota_artifacts(make_project)
    [r] = build_mod.build_manifest(root, firmware=repo)
    body = parse_manifest(r.output.read_bytes()).body
    rep = body["representations"][0]

    published = (root / "build" / rep["url"]).read_bytes()
    plain = (root / "build" / "OPENMV_N6-ota.img.gz").read_bytes()
    assert published != plain
    assert not published.startswith(b"\x1f\x8b")          # not even recognisable as a gzip
    with pytest.raises(gzip.BadGzipFile):
        gzip.decompress(published)

    keys = pk.read(ProjectPaths(root).private_keys_dir,
                   os.environ["OPENMV_OTA_KEY_PASSPHRASE"])["OPENMV_N6"]
    assert payload.decrypt_artifact(published, keys, rep["enc"]) == plain
    # ...and the image digest the device checks after decrypting is still the
    # plaintext image's, unchanged by any of this
    assert body["sha256"] == _hashlib.sha256(gzip.decompress(plain)).hexdigest()
    # the server's check is the ciphertext's, because it cannot read the plaintext
    assert rep["enc"]["sha256"] == _hashlib.sha256(published).hexdigest()


def test_a_manifest_build_without_the_payload_keys_stops(make_project):
    from openmv_ota.project import payload_keys as pk
    from openmv_ota.project.project import ProjectPaths

    root, repo = _build_n6_ota_artifacts(make_project)
    pk.path_for(ProjectPaths(root).private_keys_dir).unlink()
    with pytest.raises(BuildError, match="cannot decrypt anything you publish"):
        build_mod.build_manifest(root, firmware=repo)


def test_another_projects_key_does_not_open_this_release(make_project):
    from openmv_ota.ota import payload
    from openmv_ota.ota.manifest import parse_manifest

    root, repo = _build_n6_ota_artifacts(make_project)
    [r] = build_mod.build_manifest(root, firmware=repo)
    rep = parse_manifest(r.output.read_bytes()).body["representations"][0]
    published = (root / "build" / rep["url"]).read_bytes()
    stranger = {1: payload.new_key()}
    assert payload.decrypt_artifact(published, stranger, rep["enc"]) \
        != (root / "build" / "OPENMV_N6-ota.img.gz").read_bytes()


def test_build_manifest_requires_https_url(make_project):
    root, repo = _build_n6_ota_artifacts(make_project)
    with pytest.raises(BuildError, match="https://"):
        build_mod.build_manifest(root, url_base="http://insecure/fw", firmware=repo)


def test_build_manifest_non_ota_errors(make_project):
    root, repo, _ = make_project(boards=("OPENMV_N6",))   # not an OTA project
    with pytest.raises(BuildError, match="needs an OTA project"):
        build_mod.build_manifest(root, url_base=_URL, firmware=repo)


def test_build_manifest_missing_image_errors(make_project):
    root, repo = _build_n6_ota_bundle(make_project)        # bundle built, but no ota image
    with pytest.raises(BuildError, match="run `openmv-ota build ota-romfs`"):
        build_mod.build_manifest(root, url_base=_URL, firmware=repo)


def test_build_manifest_no_targets_errors(make_project):
    root, repo = _build_n6_ota_artifacts(make_project)
    with pytest.raises(BuildError, match="no matching"):
        build_mod.build_manifest(root, url_base=_URL, firmware=repo, boards=["NOPE"])


def test_build_manifest_bad_bundle_errors(make_project):
    # the image exists but the bundle it reads product_id/version from is corrupt
    root, repo = _build_n6_ota_artifacts(make_project)
    (root / "build" / "OPENMV_N6-romfs.zip").write_bytes(b"not a zip")
    with pytest.raises(BuildError):
        build_mod.build_manifest(root, url_base=_URL, firmware=repo)


# --- build_delta + manifest delta representation -----------------------------

def test_build_delta_roundtrip(make_project, tmp_path):
    import gzip

    from openmv_ota.ota.delta import apply_delta
    base = tmp_path / "golden.img"
    target = tmp_path / "new.img"
    base_bytes = bytes(range(256)) * 200
    target_bytes = base_bytes[:5000] + b"NEW" * 100 + base_bytes[5000:]
    base.write_bytes(base_bytes)
    target.write_bytes(gzip.compress(target_bytes))       # .img but gzip-magic -> gunzipped
    out = tmp_path / "v1-to-v2.delta.gz"
    r = build_mod.build_delta(base, target, out)
    assert r.output == out and r.target_size == len(target_bytes)
    assert r.gz_size < r.target_size                       # the delta is much smaller
    assert apply_delta(base_bytes, gzip.decompress(out.read_bytes())) == target_bytes


def test_build_delta_self_check_guards(make_project, tmp_path, monkeypatch):
    base = tmp_path / "b.img"
    target = tmp_path / "t.img"
    base.write_bytes(b"A" * 4096)
    target.write_bytes(b"B" * 4096)
    from openmv_ota.ota import delta as delta_mod
    # (a) make_delta emits a structurally invalid patch -> apply_delta raises -> self-check
    monkeypatch.setattr(delta_mod, "make_delta", lambda b, t: b"NOTOCDL!")
    with pytest.raises(BuildError, match="self-check failed"):
        build_mod.build_delta(base, target, tmp_path / "out.gz")
    # (b) a valid-but-empty patch applies cleanly but doesn't reproduce target -> self-check
    monkeypatch.setattr(delta_mod, "make_delta", lambda b, t: delta_mod.MAGIC + b"\x00")
    with pytest.raises(BuildError, match="does not reconstruct"):
        build_mod.build_delta(base, target, tmp_path / "out2.gz")


def test_build_manifest_with_delta_rep(make_project):
    import gzip

    from openmv_ota.ota.manifest import parse_manifest, select_representation
    from openmv_ota.ota.version import encode_app_version
    root, repo = _build_n6_ota_artifacts(make_project)
    img = root / "build" / "OPENMV_N6-ota.img.gz"
    image = gzip.decompress(img.read_bytes())

    # a golden almost identical to the new image -> a tiny delta that beats the full
    base_bytes = bytearray(image)
    base_bytes[100:110] = b"OLDOLDOLD!"
    delta_path = root / "build" / "OPENMV_N6-v0-to-v1.delta.gz"
    base_file = root / "build" / "golden.img"
    base_file.write_bytes(bytes(base_bytes))
    new_file = root / "build" / "new.img"
    new_file.write_bytes(image)
    dr = build_mod.build_delta(base_file, new_file, delta_path)
    assert dr.gz_size < img.stat().st_size                 # delta beats the full download

    base_sha = "ab" * 32
    results = build_mod.build_manifest(root, url_base=_URL, firmware=repo, boards=["OPENMV_N6"],
                                       deltas=[(delta_path, "1.0.0", base_sha)])
    body = parse_manifest(results[0].output.read_bytes()).body
    fmts = {r["format"] for r in body["representations"]}
    assert fmts == {"full", "ocdl"}
    rep = select_representation(body, delta_capable=True,
                               golden_payload_version=encode_app_version("1.0.0"),
                               base_body_sha256=base_sha)
    # a delta is a diff of two images -- it leaks what changed, so it is encrypted too
    assert rep["format"] == "ocdl"
    assert rep["url"] == _URL + "/" + delta_path.name + build_mod.ENC_SUFFIX
    assert rep["enc"]["size"] == delta_path.stat().st_size
    assert all("wbits" not in r for r in body["representations"])   # the N6: deflate's 32 KiB


def test_a_board_with_an_inflate_window_gets_it_in_its_image_deltas_and_manifest(make_project):
    """The Nicla's images and deltas are compressed for a 4 KiB inflate window and its signed
    reps say so: at install time its heap could not be counted on for one 32 KiB run."""
    import gzip
    import zlib

    from openmv_ota.ota.manifest import parse_manifest
    from openmv_ota.romfs.boards import get_board
    board = "ARDUINO_NICLA_VISION"
    w = get_board(board).inflate_wbits
    assert w == 12
    root, repo, _ = make_project(boards=(board,), ota=True)
    build_mod.build_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    [ores] = build_mod.build_ota_image(root, firmware=repo)
    assert ores.wbits == w
    gz = ores.output.read_bytes()
    image = gzip.decompress(gz)
    d = zlib.decompressobj(-w)
    assert d.decompress(gz[10:-8]) + d.flush() == image              # a 4 KiB window suffices

    base = bytearray(image)
    base[100:110] = b"OLDOLDOLD!"
    (root / "build" / "golden.img").write_bytes(bytes(base))
    (root / "build" / "new.img").write_bytes(image)
    delta_path = root / "build" / (board + "-v0-to-v1.delta.gz")
    build_mod.build_delta(root / "build" / "golden.img", root / "build" / "new.img", delta_path)
    [mres] = build_mod.build_manifest(root, url_base=_URL, firmware=repo, boards=[board],
                                      deltas=[(delta_path, "1.0.0", "ab" * 32)])
    reps = parse_manifest(mres.output.read_bytes()).body["representations"]
    assert [(r["format"], r["wbits"]) for r in reps] == [("full", w), ("ocdl", w)]
    dz = delta_path.read_bytes()                     # `build delta` knew no board: written again
    d = zlib.decompressobj(-w)
    assert d.decompress(dz[10:-8]) + d.flush() == gzip.decompress(dz)
    assert reps[1]["enc"]["size"] == len(dz)


def test_build_manifest_delta_size_mismatch(make_project):
    import gzip

    from openmv_ota.ota.delta import make_delta
    root, repo = _build_n6_ota_artifacts(make_project)
    # a delta that reconstructs the WRONG size -> manifest must refuse it
    bad = gzip.compress(make_delta(b"x" * 10, b"y" * 20))
    bad_path = root / "build" / "bad.delta.gz"
    bad_path.write_bytes(bad)
    with pytest.raises(BuildError, match="reconstructs"):
        build_mod.build_manifest(root, url_base=_URL, firmware=repo, boards=["OPENMV_N6"],
                                 deltas=[(bad_path, "1.0.0", "ab" * 32)])


def test_build_manifest_delta_bad_magic(make_project):
    import gzip
    root, repo = _build_n6_ota_artifacts(make_project)
    bad_path = root / "build" / "junk.delta.gz"
    bad_path.write_bytes(gzip.compress(b"NOT-AN-OCDL-PATCH"))   # gunzips to bad magic
    with pytest.raises(BuildError, match="bad delta"):
        build_mod.build_manifest(root, url_base=_URL, firmware=repo, boards=["OPENMV_N6"],
                                 deltas=[(bad_path, "1.0.0", "ab" * 32)])


def test_build_manifest_delta_rejects_multiple_boards(make_project):
    # --delta names one artifact, so it's only valid when one board is selected
    root, repo, _ = make_project(boards=("OPENMV_N6", "OPENMV_AE3"), ota=True)
    (root / "build").mkdir(exist_ok=True)
    (root / "build" / "d.delta.gz").write_bytes(b"x")
    with pytest.raises(BuildError, match="one board"):
        build_mod.build_manifest(root, url_base=_URL, firmware=repo,
                                 deltas=[(root / "build" / "d.delta.gz", "1.0.0", "ab" * 32)])


def test_build_manifest_bad_project_errors(make_project, tmp_path):
    root, _repo, _ = make_project(boards=("OPENMV_N6",), ota=True)
    with pytest.raises(BuildError):
        build_mod.build_manifest(root, url_base=_URL, firmware=tmp_path / "not-a-repo")


# --- build_ota_romfs (the one cloud-publish verb) ----------------------------

def _ota_project_with_factory(make_project):
    # factory golden at v1.0.0, then bump the project app version so a release is newer
    root, repo, _ = make_project(boards=("OPENMV_N6",), ota=True)
    build_mod.build_factory_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    (root / "app" / "settings.json").write_text('{"app_version": "1.1.0", "vendor": "Acme"}\n')
    return root, repo


def test_build_ota_romfs_relative_default(make_project):
    from openmv_ota.ota.manifest import parse_manifest
    root, repo = _build_n6_ota_bundle(make_project)
    [r] = build_mod.build_ota_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    assert r.image.name == "OPENMV_N6-ota.img.gz" and r.deltas == []
    body = parse_manifest(r.manifest.read_bytes()).body
    # relative filename, and it names the encrypted artifact -- the one that is published
    assert body["representations"][0]["url"] == "OPENMV_N6-ota.img.gz.enc"


def test_build_ota_romfs_with_delta_from_file(make_project):
    from openmv_ota.ota.delta import apply_delta
    from openmv_ota.ota.manifest import parse_manifest, select_representation
    from openmv_ota.project import load_project
    root, repo = _ota_project_with_factory(make_project)
    factory = root / "build" / "OPENMV_N6-factory-romfs.img"
    [r] = build_mod.build_ota_romfs(root, firmware=repo, delta_from=factory, compile_py=False, convert_models=False)
    # named for the base it patches FROM, because a release may now ship several
    assert [d.name for d in r.deltas] == ["OPENMV_N6-ota.delta-1.0.0.gz"]

    body = parse_manifest(r.manifest.read_bytes()).body
    assert {rep["format"] for rep in body["representations"]} == {"full", "ocdl"}
    # THE BASE IS THE BODY REGION, not the whole slot: the control sectors hold per-device
    # state (install counter, rollback entries, attempts, CONFIRMED), so a delta that could
    # copy from them would reconstruct differently on every device.
    import gzip

    from openmv_ota.ota import geometry
    t = load_project(root, firmware=repo).board("OPENMV_N6")
    slot = t.front_size
    base_body = factory.read_bytes()[slot:slot + geometry.delta_base_len(slot, t.erase_size)]
    new_img = gzip.decompress((root / "build" / "OPENMV_N6-ota.img.gz").read_bytes())
    assert apply_delta(base_body, gzip.decompress(r.deltas[0].read_bytes())) == new_img
    # the delta rep's base matches the provisioned version AND names its exact bytes --
    # a device picks it only when running that version with that body sha
    ocdl = next(rep for rep in body["representations"] if rep["format"] == "ocdl")
    assert len(ocdl["base_body_sha256"]) == 64          # the base trailer's body sha, hex
    assert select_representation(
        body, delta_capable=True, golden_payload_version=ocdl["base_payload_version"],
        base_body_sha256=ocdl["base_body_sha256"])["format"] == "ocdl"
    # ...and a republished base (same version, different bytes) no longer qualifies
    assert select_representation(
        body, delta_capable=True, golden_payload_version=ocdl["base_payload_version"],
        base_body_sha256="00" * 32)["format"] == "full"


def test_build_ota_romfs_publishes_one_delta_per_base(make_project):
    """Under A/B a device's delta base is the release it is RUNNING, so a fleet mid-rollout is
    spread across versions and a single base reaches only the devices still on it. Measured
    before this: running 1.0.0 took the 5 KB delta, running anything else took the 900 KB full
    image. So --delta-from is repeatable and the manifest carries one ocdl rep per base."""
    from openmv_ota.ota.manifest import parse_manifest, select_representation
    from openmv_ota.ota.version import encode_app_version

    root, repo = _ota_project_with_factory(make_project)
    factory = root / "build" / "OPENMV_N6-factory-romfs.img"
    # publish 1.1.0 with a delta from the provisioned 1.0.0, keeping its image as a base
    [r1] = build_mod.build_ota_romfs(root, firmware=repo, delta_from=factory,
                                     compile_py=False, convert_models=False)
    prev = root / "build" / "prev-1.1.0-ota.img.gz"
    prev.write_bytes(r1.image.read_bytes())

    # ...then 1.2.0 with BOTH bases: the provisioned image and the release before it
    (root / "app" / "settings.json").write_text(
        '{"app_version": "1.2.0", "vendor": ""}\n')
    [r2] = build_mod.build_ota_romfs(root, firmware=repo, delta_from=[factory, prev],
                                     compile_py=False, convert_models=False)
    assert sorted(d.name for d in r2.deltas) == [
        "OPENMV_N6-ota.delta-1.0.0.gz", "OPENMV_N6-ota.delta-1.1.0.gz"]

    body = parse_manifest(r2.manifest.read_bytes()).body
    bases = {rep["base_payload_version"] for rep in body["representations"]
             if rep["format"] == "ocdl"}
    assert bases == {encode_app_version("1.0.0"), encode_app_version("1.1.0")}
    # and a device on EITHER version now picks a delta rather than the full image
    by_base = {rep["base_payload_version"]: rep for rep in body["representations"]
               if rep["format"] == "ocdl"}
    for v in ("1.0.0", "1.1.0"):
        rep = select_representation(
            body, delta_capable=True, golden_payload_version=encode_app_version(v),
            base_body_sha256=by_base[encode_app_version(v)]["base_body_sha256"])
        assert rep["format"] == "ocdl"
    # a device on a version nobody published a base for still gets the full image
    assert select_representation(body, delta_capable=True,
                                 golden_payload_version=encode_app_version("0.9.0"))[
        "format"] == "full"


def test_build_ota_romfs_dedupes_bases_of_the_same_version(make_project):
    """Two files can name the same version -- e.g. the provisioning image and a copy of the
    release built from it. One rep per base version, or the device would see two deltas it
    cannot choose between."""
    from openmv_ota.ota.manifest import parse_manifest

    root, repo = _ota_project_with_factory(make_project)
    factory = root / "build" / "OPENMV_N6-factory-romfs.img"
    copy = root / "build" / "same-version-copy.img"
    copy.write_bytes(factory.read_bytes())
    [r] = build_mod.build_ota_romfs(root, firmware=repo, delta_from=[factory, copy],
                                    compile_py=False, convert_models=False)
    assert len(r.deltas) == 1
    body = parse_manifest(r.manifest.read_bytes()).body
    assert len([x for x in body["representations"] if x["format"] == "ocdl"]) == 1


def test_build_ota_romfs_delta_from_dir(make_project):
    from openmv_ota.ota.manifest import parse_manifest
    root, repo = _ota_project_with_factory(make_project)
    # a directory holding <board>-factory-romfs.img (build/ itself qualifies)
    [r] = build_mod.build_ota_romfs(root, firmware=repo, delta_from=root / "build", compile_py=False, convert_models=False)
    body = parse_manifest(r.manifest.read_bytes()).body
    assert {rep["format"] for rep in body["representations"]} == {"full", "ocdl"}


def test_build_ota_romfs_delta_dir_missing_golden_warns(make_project, tmp_path, capsys):
    from openmv_ota.ota.manifest import parse_manifest
    root, repo = _build_n6_ota_bundle(make_project)
    empty = tmp_path / "no-goldens"
    empty.mkdir()
    [r] = build_mod.build_ota_romfs(root, firmware=repo, delta_from=empty, compile_py=False, convert_models=False)
    assert r.deltas == []                                   # no base -> full image only
    assert "no delta base" in capsys.readouterr().err
    body = parse_manifest(r.manifest.read_bytes()).body
    assert {rep["format"] for rep in body["representations"]} == {"full"}


def test_build_ota_romfs_delta_file_rejects_multiple_boards(make_project):
    root, repo, _ = make_project(boards=("OPENMV_N6", "OPENMV_AE3"), ota=True)
    build_mod.build_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    (root / "build" / "fac.img").write_bytes(b"x")
    with pytest.raises(BuildError, match="single file needs one board"):
        build_mod.build_ota_romfs(root, firmware=repo, delta_from=root / "build" / "fac.img")


def test_build_ota_romfs_delta_from_bad_factory(make_project):
    root, repo = _build_n6_ota_bundle(make_project)
    bad = root / "build" / "OPENMV_N6-factory-romfs.img"
    bad.write_bytes(b"not a factory image" * 100)
    with pytest.raises(BuildError, match="not a usable delta base"):
        build_mod.build_ota_romfs(root, firmware=repo, delta_from=root / "build", compile_py=False, convert_models=False)


def test_build_ota_romfs_no_targets(make_project):
    root, repo = _build_n6_ota_bundle(make_project)
    with pytest.raises(BuildError, match="no matching"):
        build_mod.build_ota_romfs(root, firmware=repo, boards=["NOPE"])


def test_build_ota_romfs_bad_project(make_project, tmp_path):
    root, _repo, _ = make_project(boards=("OPENMV_N6",), ota=True)
    with pytest.raises(BuildError):
        build_mod.build_ota_romfs(root, firmware=tmp_path / "not-a-repo")


def test_build_ota_romfs_auto_resolves_golden_from_ledger(make_project):
    # build factory (records the golden in the ledger), bump version, then ota WITHOUT
    # --delta-from: the golden is resolved automatically.
    from openmv_ota.ota.manifest import parse_manifest
    from openmv_ota.project import ledger
    root, repo = _ota_project_with_factory(make_project)
    assert ledger.golden_for(root, "OPENMV_N6") is not None
    [r] = build_mod.build_ota_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    assert len(r.deltas) == 1                               # auto-resolved -> delta built
    body = parse_manifest(r.manifest.read_bytes()).body
    assert {rep["format"] for rep in body["representations"]} == {"full", "ocdl"}


def test_build_ota_romfs_records_release_and_blocks_rerun(make_project):
    from openmv_ota.project import ledger
    root, repo = _build_n6_ota_bundle(make_project)
    build_mod.build_ota_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    assert ledger.last_release(root, "OPENMV_N6")["version"] == "1.0.0"
    # the same version again is refused (no new build over a shipped version)...
    with pytest.raises(BuildError, match="not newer than the last published"):
        build_mod.build_ota_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    # ...unless explicitly allowed
    build_mod.build_ota_romfs(root, firmware=repo, compile_py=False, convert_models=False,
                              allow_republish=True)


def test_build_ota_romfs_rejects_golden_not_older(make_project):
    # golden at 1.0.0 but the release is also 1.0.0 (deltas must go older -> newer)
    root, repo, _ = make_project(boards=("OPENMV_N6",), ota=True)
    build_mod.build_factory_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    factory = root / "build" / "OPENMV_N6-factory-romfs.img"
    with pytest.raises(BuildError, match="not older than this release"):
        build_mod.build_ota_romfs(root, firmware=repo, compile_py=False, convert_models=False,
                                  delta_from=factory)


def test_build_ota_romfs_rejects_wrong_board_golden(make_project):
    # a factory image for a *different* board passed as the golden -> product_id mismatch
    root, repo, _ = make_project(boards=("OPENMV_N6", "OPENMV_AE3"), ota=True)
    build_mod.build_factory_romfs(root, firmware=repo, boards=["OPENMV_AE3"],
                                  compile_py=False, convert_models=False)
    ae3_factory = root / "build" / "OPENMV_AE3-factory-romfs.img"
    with pytest.raises(BuildError, match="is for product_id"):
        build_mod.build_ota_romfs(root, firmware=repo, boards=["OPENMV_N6"],
                                  delta_from=ae3_factory,
                                  compile_py=False, convert_models=False)


def test_build_ota_romfs_warns_when_recorded_golden_missing(make_project, capsys):
    root, repo = _ota_project_with_factory(make_project)
    (root / "build" / "OPENMV_N6-factory-romfs.img").unlink()   # golden recorded but gone
    [r] = build_mod.build_ota_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    assert r.deltas == []                                   # full image only
    assert "recorded provisioning image is missing" in capsys.readouterr().err


def _firmware_in(root, out):
    """The firmware in ``out``, as `build firmware -o out` on this machine leaves it."""
    out.mkdir(parents=True, exist_ok=True)
    shutil.copy(Path(root) / "build" / "OPENMV_N6-firmware.bin", out)
    built.record(root, out / "OPENMV_N6-firmware.bin")


def test_build_factory_romfs_golden_path_outside_root(make_project, tmp_path):
    # --output outside the project tree -> the golden path is recorded absolute (not relative)
    from openmv_ota.project import ledger
    root, repo, _ = make_project(boards=("OPENMV_N6",), ota=True)
    elsewhere = tmp_path / "artifacts"
    _firmware_in(root, elsewhere)                      # `build firmware -o` put it there
    build_mod.build_factory_romfs(root, output=elsewhere, firmware=repo,
                                  compile_py=False, convert_models=False)
    assert str(elsewhere) in ledger.golden_for(root, "OPENMV_N6")["path"]


def test_build_manifest_relative_default(make_project):
    from openmv_ota.ota.manifest import parse_manifest
    root, repo = _build_n6_ota_artifacts(make_project)
    [r] = build_mod.build_manifest(root, firmware=repo)     # no url_base -> relative
    body = parse_manifest(r.output.read_bytes()).body
    assert body["representations"][0]["url"] == "OPENMV_N6-ota.img.gz.enc"


def test_reject_unsupported_board():
    # build refuses a retired board with its graceful message; supported boards pass
    with pytest.raises(BuildError, match="no longer supported"):
        build_mod._reject_unsupported("ARDUINO_NANO_RP2040_CONNECT")
    build_mod._reject_unsupported("OPENMV4")           # supported -> no raise


# --- _capacity: the image budget, per mode ----------------------------------

class _Tgt:
    def __init__(self, partition_size, erase_size, front_size, role="main"):
        self.partition_size, self.erase_size = partition_size, erase_size
        self.front_size, self.role = front_size, role


class _Proj:
    def __init__(self, ota=True):
        self.config = types.SimpleNamespace(ota=ota)


def test_capacity_uses_the_single_image_budget_on_a_one_sector_partition():
    """A one-erase-sector partition (M4/M7/H7 classic) budgets against the WHOLE partition.

    ``front_size`` is an A/B concept and is 0 in SINGLE mode, so the A/B arithmetic returned a
    NEGATIVE budget -- OPENMV2 reported "the OTA slot holds -16384" and every image was over by
    construction, i.e. `build romfs` could not produce an image for any of the boards SINGLE
    exists for."""
    cap, bound = build_mod._capacity(_Proj(), _Tgt(131072, 131072, front_size=0))
    assert cap == 131072 - geometry.SINGLE_CONTROL_BYTES == 122880
    assert bound == "OTA slot (single image)"


def test_capacity_uses_the_ab_slot_budget_when_two_slots_fit():
    front = geometry.front_size(8 << 20, 4096)
    cap, bound = build_mod._capacity(_Proj(), _Tgt(8 << 20, 4096, front_size=front))
    assert cap == front - geometry.slot_overhead(4096) > 0
    assert bound == "OTA slot"


def test_capacity_of_a_non_ota_project_is_the_whole_partition():
    cap, bound = build_mod._capacity(_Proj(ota=False), _Tgt(131072, 131072, front_size=0))
    assert (cap, bound) == (131072, "ROMFS partition")


# --- single-image mode: the composers, end to end on the host ----------------

def test_single_image_build_set(make_project):
    """The classic (one-big-sector) path: factory composes one partition-spanning
    slot with 4 KiB control sectors, the ota image renders partition-sized with a
    SMALL inflate window, and the manifest records that window -- everything the
    bench bring-up caught, pinned on the host."""
    import gzip as _gzip
    import zlib

    from openmv_ota.build.romfs import (
        SINGLE_WBITS, build_factory_romfs, build_manifest, build_ota_image,
    )
    from openmv_ota.ota import geometry, parse_trailer
    from openmv_ota.ota.manifest import parse_manifest

    root, repo, app = make_project(boards=("OPENMV4",), ota=True, dev=True, ca="tiny",
                                   app_files={"main.py": "print(1)\n",
                                              "settings.json": '{"app_version": "1.0.0"}\n'})
    build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False,
                          convert_models=False, allow_dev_key=True)

    # factory: one slot spanning the partition, trailer in the LAST 4 KiB block
    [fres] = build_factory_romfs(root, app=app, firmware=repo, compile_py=False,
                                 convert_models=False, allow_dev_key=True, no_account=True)
    img = fres.output.read_bytes()
    assert len(img) == 131072                       # partition-sized exactly
    t = parse_trailer(img[-geometry.control_block():])
    assert t.payload_version == (1 << 24)           # 1.0.0, trailer where boot.py looks

    # ota image: partition-sized, compressed with the SMALL window, decodable both ways
    [ores] = build_ota_image(root, firmware=repo)
    assert ores.wbits == SINGLE_WBITS
    gz = ores.output.read_bytes()
    image = _gzip.decompress(gz)                    # any host gzip reads it
    assert len(image) == 131072
    d = zlib.decompressobj(-SINGLE_WBITS)           # and a 2**SINGLE_WBITS window suffices
    assert d.decompress(gz[10:-8]) + d.flush() == image

    # manifest: the signed rep carries the window for the device's DeflateIO
    [mres] = build_manifest(root, firmware=repo, allow_dev_key=True)
    body = parse_manifest(mres.output.read_bytes()).body
    assert body["representations"][0]["wbits"] == SINGLE_WBITS


def test_stale_device_lib_warns(make_project, capsys):
    root, repo, app = make_project(ota=True, dev=True)
    lib = root / "app" / "lib" / "openmv_ota" / "__init__.py"
    lib.write_text(lib.read_text() + "\n# my local edit\n")
    build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False,
                          convert_models=False, allow_dev_key=True)
    err = capsys.readouterr().err
    assert "differs from this tool's bundled device lib" in err
    assert "__init__.py" in err


def test_missing_device_lib_is_silent(make_project, capsys):
    # a non-OTA-shaped app (lib removed) is simply not checked
    import shutil
    root, repo, app = make_project(ota=True, dev=True)
    shutil.rmtree(root / "app" / "lib" / "openmv_ota")
    from openmv_ota.build.romfs import _warn_stale_device_lib
    from openmv_ota.project import load_project
    _warn_stale_device_lib(load_project(root, firmware=repo, verify=False))
    assert "differs from" not in capsys.readouterr().err


def test_current_device_lib_is_silent(make_project, capsys):
    root, repo, app = make_project(ota=True, dev=True)
    build_mod.build_romfs(root, app=app, firmware=repo, compile_py=False,
                          convert_models=False, allow_dev_key=True)
    assert "differs from this tool's bundled" not in capsys.readouterr().err


# --- directory bases are collections, not claims ---------------------------------------------

def test_dir_sourced_base_not_older_is_skipped_not_fatal(make_project, capsys):
    """`client release bases --fleet` legitimately downloads the CURRENT release too, so a
    directory-sourced base at/above the version being built is SKIPPED with a note. An
    explicitly named file stays an error -- naming it is a claim."""
    import shutil as _shutil

    root, repo = _ota_project_with_factory(make_project)
    factory = root / "build" / "OPENMV_N6-factory-romfs.img"
    [r1] = build_mod.build_ota_romfs(root, firmware=repo, delta_from=factory,
                                     compile_py=False, convert_models=False)
    bases = root / "build" / "bases"
    bases.mkdir()
    _shutil.copy2(r1.image, bases / "OPENMV_N6-base-1.1.0.img.gz")   # SAME version as the build

    [r2] = build_mod.build_ota_romfs(root, firmware=repo, delta_from=bases,
                                     compile_py=False, convert_models=False,
                                     allow_republish=True)
    err = capsys.readouterr().err
    assert r2.deltas == [] and "skipping base" in err                # noted, never fatal

    with pytest.raises(BuildError, match="not older than this release"):
        build_mod.build_ota_romfs(root, firmware=repo,
                                  delta_from=bases / "OPENMV_N6-base-1.1.0.img.gz",
                                  compile_py=False, convert_models=False,
                                  allow_republish=True)


def test_the_factory_floor_is_seeded_with_what_the_camera_orders_by():
    """A stock build (product_id 0) can be moved between product lines, so it orders by
    the account's publish counter; every other build orders by its payload version. The
    factory sector seeds whichever one applies -- seed the wrong number and the first
    update either sails past the floor or is refused by it."""
    import types

    from openmv_ota.build.romfs import _rollback_key

    signer = types.SimpleNamespace(payload_version=0x01020300, publish_seq=4242)
    assert _rollback_key({"product_id": 7}, signer) == 0x01020300
    assert _rollback_key({"product_id": 0}, signer) == 4242
    # a stock project that never opted in seeds 0: no floor, rather than a wrong one
    assert _rollback_key({"product_id": 0}, types.SimpleNamespace(
        payload_version=0x01020300, publish_seq=0)) == 0


def test_a_platform_build_without_a_counter_is_refused(make_project):
    """Fail closed. Cameras built with product_id 0 order their images by the account's
    publish counter, so an image carrying none cannot be installed over anything -- and a
    build that produced one anyway would hand back an artifact that is quietly useless."""
    from openmv_ota.build.errors import BuildError
    from openmv_ota.build.romfs import build_ota_romfs

    root, repo, app = make_project(ota=True, dev=True, ca="tiny",
                                   app_files={"main.py": "print(1)\n",
                                              "settings.json": '{"app_version": "1.0.0"}\n'})
    cfg = root / "openmv-ota.toml"
    cfg.write_text(cfg.read_text().replace("[ota]", "[ota]\nplatform = true\n", 1))
    with pytest.raises(BuildError, match="takes the account's next publish counter"):
        build_ota_romfs(root, app=app, firmware=repo, compile_py=False,
                        convert_models=False, allow_dev_key=True)


# --- an app that calls what the board's OTA firmware dropped is refused at build --------

def test_h7_ota_build_refuses_an_app_that_calls_a_dropped_method(make_project):
    """OPENMV4's OTA firmware has no find_barcodes()/find_datamatrices(); a call would only
    fail on the camera, so the build refuses it and names file:line. A mention in a comment
    or a string is not a call, and app/lib is scanned like the rest of the app."""
    root, repo, app = make_project(boards=("OPENMV4",), ota=True, ca="tiny", app_files={
        "main.py": "import sensor\n# img.find_barcodes() is gone here\n"
                   "s = 'find_datamatrices('\nfor c in img.find_barcodes():\n    pass\n",
        "lib/helper.py": "def scan(img):\n    return img.find_datamatrices ( roi=(0, 0, 8, 8))\n",
    })
    with pytest.raises(BuildError) as ei:
        build_mod.build_romfs(root, app=app, firmware=repo, boards=["OPENMV4"], compile_py=False)
    msg = str(ei.value)
    assert "OPENMV4's OTA firmware does not carry find_barcodes() or find_datamatrices()" in msg
    assert "main.py:4: find_barcodes()" in msg
    assert "lib/helper.py:2: find_datamatrices()" in msg
    assert "main.py:2" not in msg and "main.py:3" not in msg


def test_dropped_method_scan_catches_a_method_taken_without_a_call(tmp_path):
    """`f = img.lens_corr` raises on the camera at the lookup, so it is refused like a call;
    the app's own function of that name is not the image method."""
    app = tmp_path / "app"
    app.mkdir()
    (app / "main.py").write_text(
        "def lens_corr(x):\n    return x\n"            # line 1: the app's own function
        "fix = img.lens_corr\n"                         # line 3: the method, not called here
        "img.lens_corr(1.8)\n"                          # line 4: the plain call
        "y = lens_corr(2)\n"                            # line 5: the app's own function, called
        "cfg.lens_corr = 1.8\n"                         # line 6: an attribute the app sets
        "if hasattr(img, 'lens_corr'):\n"
        "    img.lens_corr(1.8)  # openmv-ota: allow\n")   # line 8: guarded, and says so
    with pytest.raises(BuildError) as ei:
        build_mod._refuse_dropped_calls(app, "OPENMV2")
    msg = str(ei.value)
    assert "OPENMV2's OTA firmware does not carry lens_corr()" in msg
    assert "main.py:3: lens_corr()" in msg and "main.py:4: lens_corr()" in msg
    assert not any("main.py:%d" % n in msg for n in (1, 5, 6, 8))
    assert "# openmv-ota: allow" in msg


def test_a_define_that_carries_several_methods_refuses_each(tmp_path):
    """The H7 drops its descriptor functions under one define: each of them is refused."""
    app = tmp_path / "app"
    app.mkdir()
    (app / "main.py").write_text("d = image.load_descriptor('/d.orb')\n"
                                 "image.match_descriptor(d, d)\n"
                                 "kp = img.find_keypoints()\n")
    with pytest.raises(BuildError) as ei:
        build_mod._refuse_dropped_calls(app, "OPENMV4")
    msg = str(ei.value)
    for line, name in ((1, "load_descriptor"), (2, "match_descriptor"), (3, "find_keypoints")):
        assert "main.py:%d: %s()" % (line, name) in msg
    assert "save_descriptor()" in msg                            # named among what is not carried


def test_dropped_method_scan_skips_what_it_cannot_tokenize(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "broken.py").write_bytes(b"def f(:\n  \xff\xfe find_barcodes(\n")   # not tokenizable
    (app / "ok.py").write_text("x = 1\n")
    build_mod._refuse_dropped_calls(app, "OPENMV4")                # nothing to report
    build_mod._refuse_dropped_calls(tmp_path / "missing", "OPENMV4")
    build_mod._refuse_dropped_calls(app, "OPENMV_N6")              # a board that drops nothing


def test_a_stock_firmware_keeps_the_decoders_so_a_plain_project_is_not_scanned(make_project):
    root, repo, app = make_project(boards=("OPENMV4",), app_files={
        "main.py": "for c in img.find_barcodes():\n    pass\n"})
    assert build_mod.build_romfs(root, app=app, firmware=repo, boards=["OPENMV4"], compile_py=False)


def test_compose_slot_refuses_a_slot_of_the_wrong_size():
    """The size check is explicit, not an assert: `python -O` would strip an assert and
    let a misaligned slot through to the image."""
    ok = build_mod._compose_slot(b"b", 2, b"s" * 4, b"t", 4, 11)
    assert len(ok) == 11
    with pytest.raises(ValueError, match="12 bytes, not 11"):
        build_mod._compose_slot(b"b", 3, b"s" * 4, b"t", 4, 11)


# --- default bases: the factory image AND the last few releases built here -----------------
# A device patches against the release it is RUNNING. Basing only on the factory image (the old
# default) meant every device that had already updated took the full image on every release
# after -- measured on an AE3 fleet on 1.3.0 / 1.4.x, offered only a delta from 1.0.0.

def _release(root, repo, version):
    (root / "app" / "settings.json").write_text('{"app_version": "%s", "vendor": ""}\n' % version)
    [r] = build_mod.build_ota_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    return r


def test_default_bases_include_the_previous_releases(make_project):
    from openmv_ota.ota.manifest import parse_manifest
    from openmv_ota.project import ledger
    root, repo = _ota_project_with_factory(make_project)          # factory = 1.0.0
    r1 = _release(root, repo, "1.1.0")
    assert [d.name for d in r1.deltas] == ["OPENMV_N6-ota.delta-1.0.0.gz"]
    kept = root / "build" / "releases" / "OPENMV_N6-ota-1.1.0.img.gz"
    assert kept.read_bytes() == r1.image.read_bytes()              # the next build's base
    assert ledger.last_release(root, "OPENMV_N6")["path"] == "build/releases/OPENMV_N6-ota-1.1.0.img.gz"
    r2 = _release(root, repo, "1.2.0")
    assert sorted(d.name for d in r2.deltas) == [
        "OPENMV_N6-ota.delta-1.0.0.gz", "OPENMV_N6-ota.delta-1.1.0.gz"]
    body = parse_manifest(r2.manifest.read_bytes()).body
    assert len([r for r in body["representations"] if r["format"] == "ocdl"]) == 2


def test_default_bases_are_capped_and_old_copies_pruned(make_project):
    root, repo = _ota_project_with_factory(make_project)
    for v in ("1.1.0", "1.2.0", "1.3.0", "1.4.0"):
        _release(root, repo, v)
    r = _release(root, repo, "1.5.0")
    assert sorted(d.name for d in r.deltas) == [                  # factory + the last 3
        "OPENMV_N6-ota.delta-1.0.0.gz", "OPENMV_N6-ota.delta-1.2.0.gz",
        "OPENMV_N6-ota.delta-1.3.0.gz", "OPENMV_N6-ota.delta-1.4.0.gz"]
    kept = sorted(p.name for p in (root / "build" / "releases").iterdir())
    assert kept == ["OPENMV_N6-ota-1.3.0.img.gz", "OPENMV_N6-ota-1.4.0.img.gz",
                    "OPENMV_N6-ota-1.5.0.img.gz"]                  # nothing older lingers


def test_default_bases_skip_a_missing_copy_and_a_republish(make_project, capsys):
    root, repo = _ota_project_with_factory(make_project)
    _release(root, repo, "1.1.0")
    (root / "build" / "releases" / "OPENMV_N6-ota-1.1.0.img.gz").unlink()   # a cleaned build dir
    r = _release(root, repo, "1.2.0")
    assert [d.name for d in r.deltas] == ["OPENMV_N6-ota.delta-1.0.0.gz"]   # quietly full for 1.1.0
    capsys.readouterr()
    # the same version again (allowed): its own kept copy is not older -> noted, never fatal
    [r] = build_mod.build_ota_romfs(root, firmware=repo, compile_py=False, convert_models=False,
                                    allow_republish=True)
    assert "skipping base OPENMV_N6-ota-1.2.0.img.gz" in capsys.readouterr().err
    assert [d.name for d in r.deltas] == ["OPENMV_N6-ota.delta-1.0.0.gz"]


def test_default_bases_are_only_the_files_the_ledger_recorded(make_project, capsys):
    """The ledger is committed, so a path in it is whatever was committed: a base is used only
    when it is the file the ledger names, not one planted (or rebuilt) at that path since."""
    root, repo = _ota_project_with_factory(make_project)
    _release(root, repo, "1.1.0")
    kept = root / "build" / "releases" / "OPENMV_N6-ota-1.1.0.img.gz"
    kept.write_bytes(gzip.compress(b"another image"))
    capsys.readouterr()
    r = _release(root, repo, "1.2.0")
    assert [d.name for d in r.deltas] == ["OPENMV_N6-ota.delta-1.0.0.gz"]
    assert "is not the 1.1.0 image the ledger recorded" in capsys.readouterr().err
    (root / "build" / "OPENMV_N6-factory-romfs.img").write_bytes(b"not the factory image")
    r = _release(root, repo, "1.3.0")
    assert [d.name for d in r.deltas] == ["OPENMV_N6-ota.delta-1.2.0.gz"]
    assert "is not the provisioning image the ledger recorded" in capsys.readouterr().err


def test_a_ledger_base_reads_no_further_than_an_image(tmp_path, monkeypatch):
    import openmv_ota.ota.gunzip as gz_mod
    monkeypatch.setattr(gz_mod, "IMAGE_MAX", 4)
    big = tmp_path / "big.img"
    big.write_bytes(b"0123456789")
    assert build_mod._ledger_sha(big, gz=False) == ""                 # past the bound: no sha
    (tmp_path / "small.img").write_bytes(b"0123")
    assert build_mod._ledger_sha(tmp_path / "small.img", gz=True) == ""   # not gzip: no sha


def test_default_bases_without_a_factory_image_still_use_releases(make_project):
    root, repo = _build_n6_ota_bundle(make_project)               # no factory build at all
    [r1] = build_mod.build_ota_romfs(root, firmware=repo, compile_py=False, convert_models=False)
    assert r1.deltas == []
    r2 = _release(root, repo, "1.1.0")
    assert [d.name for d in r2.deltas] == ["OPENMV_N6-ota.delta-1.0.0.gz"]


def test_kept_release_outside_the_project_is_recorded_absolute(make_project, tmp_path):
    from openmv_ota.project import ledger
    root, repo = _build_n6_ota_bundle(make_project)
    out = tmp_path / "artifacts"
    _firmware_in(root, out)                            # `build firmware -o` put it there
    build_mod.build_ota_romfs(root, firmware=repo, output=out, compile_py=False,
                              convert_models=False)
    assert ledger.last_release(root, "OPENMV_N6")["path"] == str(
        out / "releases" / "OPENMV_N6-ota-1.0.0.img.gz")


def _per_camera(root, tmp_path, *, sync=True):
    """Turn a built OTA project into one encrypted for each camera: the switch, an account, a
    desk key, and keykeeper's chain synced from its pin. Returns keykeeper's ring."""
    import os
    from datetime import datetime, timezone

    from openmv_ota.keykeeper.ring import Ring
    from openmv_ota.project import desk_keys, keykeeper_pins

    toml = root / "openmv-ota.toml"
    text = toml.read_text().replace("[ota]\n", "[ota]\nper_camera_encryption = true\n", 1)
    import re
    text = re.sub(r'(?m)^account_id = .*$', "", text)
    toml.write_text(text.replace("[product]\n", '[product]\naccount_id = "acct_a"\n', 1))
    desk_keys.create(root, "bench-1", os.environ["OPENMV_OTA_KEY_PASSPHRASE"])
    ring = Ring(tmp_path / "kk", "kk-pass")
    ring.init(datetime.now(timezone.utc))
    # self-hosted: trust in keykeeper starts at the pin the project configures
    toml.write_text(toml.read_text().replace(
        "[ota]\n", '[ota]\nkeykeeper_pin = "%s"\n' % ring.genesis_pin(), 1))
    if sync:
        keykeeper_pins.sync(root, ring.genesis_pin(), ring.chain())
    return ring


def test_a_release_encrypted_for_each_camera_is_sealed_to_keykeeper(make_project, tmp_path):
    """Every representation shares one content key, sealed to keykeeper with the account and
    the desks; keykeeper's lockbox for a registered camera opens every one of them."""
    import gzip
    from datetime import datetime, timezone

    from cryptography.hazmat.primitives.asymmetric import ec

    from openmv_ota.keykeeper import service
    from openmv_ota.ota import lockbox, payload
    from openmv_ota.ota import registration as reg
    from openmv_ota.ota.keys import public_point_hex
    from openmv_ota.ota.manifest import parse_manifest
    from openmv_ota.project import desk_keys

    root, repo = _build_n6_ota_artifacts(make_project)
    ring = _per_camera(root, tmp_path)
    img = root / "build" / "OPENMV_N6-ota.img.gz"
    image = gzip.decompress(img.read_bytes())
    base = bytearray(image)
    base[100:110] = b"OLDOLDOLD!"
    (root / "build" / "golden.img").write_bytes(bytes(base))
    (root / "build" / "new.img").write_bytes(image)
    delta_path = root / "build" / "OPENMV_N6-v0-to-v1.delta.gz"
    build_mod.build_delta(root / "build" / "golden.img", root / "build" / "new.img", delta_path)
    [r] = build_mod.build_manifest(root, url_base=_URL, firmware=repo, boards=["OPENMV_N6"],
                                   deltas=[(delta_path, "1.0.0", "ab" * 32)])
    reps = parse_manifest(r.output.read_bytes()).body["representations"]
    sealed = {str(rep["enc"]["sealed"]) for rep in reps}
    assert len(reps) == 2 and len(sealed) == 1                    # one seal for the release

    # keykeeper, given a camera the project's desk registered, makes its lockbox
    import os
    entry = desk_keys.current(root)
    signer = desk_keys.signer(root, entry, passphrase_provider=lambda: (
        os.environ["OPENMV_OTA_KEY_PASSPHRASE"], "env"))
    exchange = ec.generate_private_key(ec.SECP256R1())
    record = reg.build(account="acct_a", device_id="OPENMV_N6:01", board="OPENMV_N6",
                       identity=public_point_hex(ec.generate_private_key(ec.SECP256R1())
                                                 .public_key()),
                       exchange=public_point_hex(exchange.public_key()), desk=entry.key_id,
                       issued=datetime.now(timezone.utc))
    contents = lockbox.open_seal(reps[0]["enc"]["sealed"], ring.seal_key(1))
    box, _ = service.lockbox_for(contents, record, reg.sign(record, signer))
    key = lockbox.open_lockbox(box, exchange)
    plain = {}
    for rep in reps:
        enc = rep["enc"]
        published = (root / "build" / rep["url"].rsplit("/", 1)[1]).read_bytes()
        plain[rep["format"]] = payload.decrypt(published, key, bytes.fromhex(enc["iv"]),
                                               enc["size"])
    assert plain["full"] == img.read_bytes()
    assert plain["ocdl"] == delta_path.read_bytes()


def test_a_per_camera_build_needs_a_synced_chain_and_a_desk(make_project, tmp_path):
    from openmv_ota.project import desk_keys

    root, repo = _build_n6_ota_artifacts(make_project)
    _per_camera(root, tmp_path, sync=False)
    with pytest.raises(BuildError, match="keykeeper sync"):
        build_mod.build_manifest(root, firmware=repo)
    from openmv_ota.project import keykeeper_pins
    from openmv_ota.keykeeper.ring import Ring
    ring = Ring(tmp_path / "kk", "kk-pass")
    keykeeper_pins.sync(root, ring.genesis_pin(), ring.chain())
    desk_keys.path_for(root).unlink()
    with pytest.raises(BuildError, match="at least one desk key"):
        build_mod.build_manifest(root, firmware=repo)


def test_per_camera_firmware_carries_no_payload_key(make_project, tmp_path):
    from openmv_ota.build import firmware as fw

    root, _repo = _build_n6_ota_artifacts(make_project)
    _per_camera(root, tmp_path)
    from openmv_ota.project.project import load_project
    p = load_project(root, firmware=_repo)
    assert fw._payload_keys(p, ["OPENMV_N6"], None) == {}


# --- the trailer's stub fields come from the project's device modules -----------------

def test_stub_settings_read_the_device_modules_as_text(tmp_path):
    from openmv_ota.build.romfs import stub_settings
    dev = tmp_path / "device"
    dev.mkdir()
    off = dict(uart_en=0, uart_id=0, baud=0, wdt_en=0, wdt_id=0, wdt_timeout_ms=0)
    assert stub_settings(tmp_path) == off                               # no modules at all
    (dev / "openmv_log.py").write_text("ENABLED = False\nUART = 3\nBAUD = 115200\n")
    (dev / "openmv_wdt.py").write_text("STUB_WDT_ID = 0\nSTUB_TIMEOUT_MS = 0\n")
    assert stub_settings(tmp_path) == off                               # present but off
    (dev / "openmv_log.py").write_text("ENABLED = True\nUART = None\nBAUD = 115200\n")
    assert stub_settings(tmp_path)["uart_en"] == 0                      # the USB REPL is not a UART
    (dev / "openmv_log.py").write_text("ENABLED = True\nUART = 3\nBAUD = 921600\nx = 1\n")
    (dev / "openmv_wdt.py").write_text("STUB_WDT_ID = 0\nSTUB_TIMEOUT_MS = 8000\n")
    assert stub_settings(tmp_path) == dict(uart_en=1, uart_id=3, baud=921600,
                                           wdt_en=1, wdt_id=0, wdt_timeout_ms=8000)
    (dev / "openmv_log.py").write_text("ENABLED = True\nUART = machine_id\nBAUD = 0x1C200\n")
    assert stub_settings(tmp_path)["uart_en"] == 0                      # not a literal: off
    (dev / "openmv_log.py").write_text("ENABLED = True\nBAUD = 115200\n")
    assert stub_settings(tmp_path)["uart_en"] == 0                      # UART line missing: off
    (dev / "openmv_wdt.py").write_text("STUB_WDT_ID = True\nSTUB_TIMEOUT_MS = 8000\n")
    assert stub_settings(tmp_path)["wdt_en"] == 0                       # a bool is not an id


def test_stub_settings_check_the_watchdog_against_the_boards_stub(tmp_path):
    from openmv_ota.build.romfs import STUB_TIMEOUT_MIN_MS, stub_settings
    dev = tmp_path / "device"
    dev.mkdir()

    def wdt(wdt_id, ms):
        (dev / "openmv_wdt.py").write_text("STUB_WDT_ID = %d\nSTUB_TIMEOUT_MS = %d\n" % (wdt_id, ms))

    wdt(0, 8000)
    on = stub_settings(tmp_path, "OPENMV_N6")
    assert (on["wdt_en"], on["wdt_id"], on["wdt_timeout_ms"]) == (1, 0, 8000)
    assert stub_settings(tmp_path, "OPENMV4")["wdt_en"] == 0        # no stub: nothing to arm it
    wdt(0, 10737)
    assert stub_settings(tmp_path, "OPENMV_AE3")["wdt_timeout_ms"] == 10737   # its longest
    wdt(0, 10738)
    with pytest.raises(BuildError, match="OPENMV_AE3's boot stub takes 5000 to 10737 ms"):
        stub_settings(tmp_path, "OPENMV_AE3")
    wdt(0, STUB_TIMEOUT_MIN_MS - 1)
    with pytest.raises(BuildError, match="STUB_TIMEOUT_MS = 4999"):
        stub_settings(tmp_path, "OPENMV_RT1060")
    wdt(1, 8000)
    with pytest.raises(BuildError, match="arms watchdog 0 only"):
        stub_settings(tmp_path, "ARDUINO_GIGA")
    assert stub_settings(tmp_path, "OPENMV4")["wdt_en"] == 0        # nor refused where unused


def test_ota_trailer_carries_the_stub_uart_and_watchdog(make_project):
    from openmv_ota.build.romfs import build_romfs
    from openmv_ota.ota import parse_trailer
    from openmv_ota.project import ProjectPaths

    root, repo, app = _build_ota(make_project)
    dev = ProjectPaths(root).root / "device"
    log = dev / "openmv_log.py"
    log.write_text(log.read_text().replace("ENABLED = False", "ENABLED = True", 1)
                   .replace("UART = None", "UART = 3", 1))
    wdt = dev / "openmv_wdt.py"
    wdt.write_text(wdt.read_text().replace("STUB_TIMEOUT_MS = 0", "STUB_TIMEOUT_MS = 8000", 1))
    r = build_romfs(root, app=app, firmware=repo, compile_py=False, convert_models=False)[0]
    _body, trailer_bytes = _read_bundle(r)
    t = parse_trailer(trailer_bytes)
    assert (t.uart_en, t.uart_id, t.baud) == (1, 3, 115200)
    assert (t.wdt_en, t.wdt_id, t.wdt_timeout_ms) == (1, 0, 8000)


def test_a_build_does_not_sign_a_publish_counter_from_the_top_of_the_range():
    """The counter is the server's answer, and a camera that confirms the release it is
    signed into takes nothing below it afterwards."""
    from openmv_ota.build import romfs as R
    assert R.checked_publish_seq(None) == 0 and R.checked_publish_seq(0) == 0
    assert R.checked_publish_seq(4242) == 4242
    assert R.checked_publish_seq(R.PUBLISH_SEQ_MAX - 1) == R.PUBLISH_SEQ_MAX - 1
    for bad in (R.PUBLISH_SEQ_MAX, 2 ** 64 - 1, -1, "7", 7.0, True):
        with pytest.raises(R.BuildError, match="not a counter this build will sign"):
            R.checked_publish_seq(bad)


def test_the_publish_counter_is_the_one_the_trailer_signs(make_project):
    """`build ota-romfs` set the counter on a signer of its own and built the image with
    another, so every platform image was signed with a counter of 0: a PRODUCT_ID 0 camera,
    which orders by nothing else, then took any older image as readily as a newer one."""
    import gzip

    from openmv_ota.build.romfs import build_ota_romfs
    from openmv_ota.ota import geometry
    from openmv_ota.ota.manifest import parse_manifest
    from openmv_ota.ota.trailer import parse_trailer
    root, repo, app = make_project(ota=True, dev=True, ca="tiny",
                                   app_files={"main.py": "print(1)\n",
                                              "settings.json": '{"app_version": "1.0.0"}\n'})
    cfg = root / "openmv-ota.toml"
    cfg.write_text(cfg.read_text().replace("[ota]", "[ota]\nplatform = true\n", 1))
    [r] = build_ota_romfs(root, app=app, firmware=repo, compile_py=False,
                          convert_models=False, allow_dev_key=True, publish_seq=4242)
    image = gzip.decompress(r.image.read_bytes())
    assert parse_trailer(image[-geometry.control_block():]).publish_seq == 4242
    assert parse_manifest(r.manifest.read_bytes()).body["publish_seq"] == 4242


def test_an_app_tree_holds_no_links(tmp_path):
    """A link is copied as its target: an app that points at a key would publish the key."""
    from openmv_ota.build.errors import BuildError
    from openmv_ota.build.staging import stage_app
    secret = tmp_path / "secret.pem"
    secret.write_text("key")
    app = tmp_path / "app"
    (app / "lib").mkdir(parents=True)
    (app / "main.py").write_text("print(1)\n")
    (app / "__pycache__").mkdir()
    (app / "__pycache__" / "x").symlink_to(secret)          # excluded, so never copied
    assert (stage_app(app, tmp_path / "ok") / "main.py").is_file()
    (app / "lib" / "x.pem").symlink_to(secret)
    with pytest.raises(BuildError, match="symbolic link"):
        stage_app(app, tmp_path / "staged")
    (app / "lib" / "x.pem").unlink()
    (app / "keys").symlink_to(tmp_path)
    with pytest.raises(BuildError, match="symbolic link"):
        stage_app(app, tmp_path / "staged")


def test_an_app_tree_holds_only_regular_files(tmp_path):
    """A FIFO in app/ had the copy wait for a writer for ever."""
    import os

    from openmv_ota.build.errors import BuildError
    from openmv_ota.build.staging import stage_app
    app = tmp_path / "app"
    app.mkdir()
    (app / "main.py").write_text("print(1)\n")
    os.mkfifo(app / "pipe")
    with pytest.raises(BuildError, match="pipe is not a regular file"):
        stage_app(app, tmp_path / "staged")
    os.unlink(app / "pipe")
    assert (stage_app(app, tmp_path / "ok") / "main.py").is_file()


def test_a_platform_factory_image_carries_the_counter_and_seeds_its_floor(make_project):
    """The factory image seeds the floor a camera orders by, and for a platform camera that
    is the publish counter. `build factory-romfs` took none, so both factory slots were
    signed with 0 and seeded a floor of 0: a camera fresh from the line took any release the
    account had ever published. Refused without one; signed and seeded with it."""
    from openmv_ota.build.errors import BuildError
    from openmv_ota.build.romfs import build_factory_romfs
    from openmv_ota.ota import geometry
    from openmv_ota.ota.trailer import parse_trailer
    from openmv_ota.project import load_project
    root, repo, app = make_project(ota=True, dev=True, ca="tiny",
                                   app_files={"main.py": "print(1)\n",
                                              "settings.json": '{"app_version": "1.0.0"}\n'})
    cfg = root / "openmv-ota.toml"
    cfg.write_text(cfg.read_text().replace("[ota]", "[ota]\nplatform = true\n", 1))
    with pytest.raises(BuildError, match="the factory image takes the account's next"):
        build_factory_romfs(root, app=app, firmware=repo, compile_py=False,
                            convert_models=False, allow_dev_key=True)
    [r] = build_factory_romfs(root, app=app, firmware=repo, compile_py=False,
                              convert_models=False, allow_dev_key=True, publish_seq=4242)
    target = load_project(root, firmware=repo).board("OPENMV_N6")
    block = geometry.ota_block(target.erase_size)
    image = r.output.read_bytes()
    for end in (target.front_size, 2 * target.front_size):          # slot A, slot B
        assert parse_trailer(image[end - block:end]).publish_seq == 4242


def test_a_repeatable_build_names_its_own_build_time(monkeypatch):
    """`built` is the wall clock, which no two builds share: SOURCE_DATE_EPOCH names it."""
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1795000000")
    assert build_mod._built_now() == 1795000000
    monkeypatch.delenv("SOURCE_DATE_EPOCH")
    assert abs(build_mod._built_now() - __import__("time").time()) < 5
    # a camera will not set its clock earlier than this by NTP: not a time yet to come
    for bad in ("soon", "-5", "0", "4102444800", "\u0661\u0667"):
        monkeypatch.setenv("SOURCE_DATE_EPOCH", bad)
        with pytest.raises(BuildError, match="SOURCE_DATE_EPOCH"):
            build_mod._built_now()


def test_an_app_that_imports_a_driver_the_m4_ota_firmware_left_out_is_refused(tmp_path):
    """The M4's OTA firmware does not freeze rtsp, mqtt or its add-on drivers: an app that imports
    one would fail on the camera with an ImportError, unless it ships its own copy in lib/."""
    app = tmp_path / "app"
    (app / "lib").mkdir(parents=True)
    (app / "main.py").write_text(
        "import sensor\n# import rtsp is gone here\ns = 'import mqtt'\n"
        "import os, mqtt as m\nfrom ssd1306 import SSD1306\nimport rpc\n")
    (app / "lib" / "helper.py").write_text("def f():\n    import bno055\n")
    with pytest.raises(BuildError) as ei:
        build_mod._refuse_dropped_imports(app, "OPENMV2")
    msg = str(ei.value)
    assert "OPENMV2's OTA firmware does not freeze bno055 or mqtt or ssd1306" in msg
    assert "main.py:4: mqtt" in msg and "main.py:5: ssd1306" in msg
    assert "lib/helper.py:2: bno055" in msg
    assert "main.py:2" not in msg and "main.py:3" not in msg and "rpc" not in msg
    assert "copy it from the firmware tree's scripts/libraries/" in msg
    for m in ("mqtt.py", "ssd1306.mpy", "bno055"):                 # shipped: a file, an .mpy, a package
        p = app / "lib" / m
        p.mkdir() if "." not in m else p.write_text("")
    build_mod._refuse_dropped_imports(app, "OPENMV2")              # now nothing to report
    build_mod._refuse_dropped_imports(app, "OPENMV4")              # a board that drops no module
    (app / "broken.py").write_text("import rtsp\ndef f(:\n")
    build_mod._refuse_dropped_imports(app, "OPENMV2")              # unparsable: mpy-cross says so
    build_mod._refuse_dropped_imports(tmp_path / "missing", "OPENMV2")


def test_a_counter_far_above_the_last_one_the_project_was_given_is_not_signed(tmp_path):
    """The bound below 2**48 stops a counter that ends the fleet's updates at once, not a server
    walking it up the range. The project's ledger keeps the highest counter it was handed, and a
    step of more than 2**32 from it (136 years of a publish a second) is refused."""
    from openmv_ota.build.errors import BuildError
    from openmv_ota.build.romfs import PUBLISH_SEQ_JUMP, checked_publish_seq
    from openmv_ota.project import ledger
    assert ledger.last_publish_seq(tmp_path) == 0
    assert checked_publish_seq(4242, tmp_path) == 4242
    assert ledger.last_publish_seq(tmp_path) == 4242
    assert checked_publish_seq(4242 + PUBLISH_SEQ_JUMP, tmp_path) == 4242 + PUBLISH_SEQ_JUMP
    last = 4242 + PUBLISH_SEQ_JUMP
    with pytest.raises(BuildError, match="above the last one this project was given") as e:
        checked_publish_seq(last + PUBLISH_SEQ_JUMP + 1, tmp_path)
    assert e.value.exit_code == 2 and ledger.last_publish_seq(tmp_path) == last
    # a lower one (another machine's older ledger, a counter handed out before) is no jump,
    # and the highest stays
    assert checked_publish_seq(5000, tmp_path) == 5000 and ledger.last_publish_seq(tmp_path) == last
    # nothing taken, nothing kept; and without a project there is no ledger to read
    assert checked_publish_seq(None, tmp_path) == 0 and ledger.last_publish_seq(tmp_path) == last
    assert checked_publish_seq(1 << 40) == 1 << 40
    # a first build of a fresh project takes the same bound from 0
    with pytest.raises(BuildError, match="above the last one"):
        checked_publish_seq(PUBLISH_SEQ_JUMP + 1, tmp_path / "fresh")


def test_the_ledger_reads_no_counter_from_a_damaged_entry(tmp_path):
    from openmv_ota.project import ledger
    ledger.record_publish_seq(tmp_path, 7)
    assert ledger.last_publish_seq(tmp_path) == 7
    for bad in ("7", True, -3, None):
        path = ledger.ledger_path(tmp_path)
        data = __import__("json").loads(path.read_text())
        data["publish_seq"] = bad
        path.write_text(__import__("json").dumps(data))
        assert ledger.last_publish_seq(tmp_path) == 0
