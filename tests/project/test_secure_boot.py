"""The boot ROM key table (openmv_ota.project.secure_boot): made once, read back checked, and
what signs the N6 bootloader the ROM runs on a fused chip."""

from __future__ import annotations

import hashlib
import json
import stat
import struct
import sys
from pathlib import Path

import pytest

from openmv_ota.cli import main
from openmv_ota.project import secure_boot as sb
from openmv_ota.project.errors import ProjectError
from openmv_ota.project.project import ProjectPaths

BOARD = "OPENMV_N6"


def _point(seed: int) -> bytes:
    from openmv_ota.ota import ES256, algorithm_for, keys
    priv = keys.generate_private_key(algorithm_for(ES256))
    return bytes.fromhex(keys.public_point_hex(priv.public_key()))


def test_a_key_hash_is_the_roms(tmp_path):
    """SHA-256 of the algorithm id 1 (le32), X and Y -- what STM32_SigningTool_CLI puts in the
    header's table (checked against its output, 2026-12-07)."""
    p = _point(1)
    assert sb.key_hash(p) == hashlib.sha256(b"\x01\x00\x00\x00" + p[1:]).digest()
    for bad in (p[1:], b"\x02" + p[1:], p + b"\x00"):
        with pytest.raises(ProjectError, match="uncompressed P-256"):
            sb.key_hash(bad)


def test_create_makes_eight_keys_once(tmp_path):
    t = sb.create(tmp_path, BOARD)
    assert len(t.keys) == sb.KEY_COUNT and len(set(t.keys)) == sb.KEY_COUNT
    private = ProjectPaths(tmp_path).private_keys_dir
    for i in range(sb.KEY_COUNT):
        pem = private / sb.private_name(BOARD, i)
        assert pem.read_bytes().startswith(b"-----BEGIN ENCRYPTED PRIVATE KEY-----")
        assert stat.S_IMODE(pem.stat().st_mode) == 0o600
    d = json.loads(sb.table_path(tmp_path, BOARD).read_text())
    assert d["active"] == 0 and d["scheme"] == "stm32n6-ecdsa-p256" and d["keys"] == t.keys
    assert d["table_hash"] == hashlib.sha256(b"".join(sb.key_hash(bytes.fromhex(k))
                                                      for k in t.keys)).hexdigest()
    with pytest.raises(ProjectError, match="trusts it for good"):
        sb.create(tmp_path, BOARD)
    with pytest.raises(ProjectError, match="secure boot is offered on OPENMV_N6"):
        sb.create(tmp_path, "OPENMV4P")


def test_the_fuse_words_are_the_table_hash_big_endian(tmp_path):
    t = sb.create(tmp_path, BOARD)
    words = t.otp
    assert sorted(words) == list(range(160, 168))
    assert b"".join(struct.pack(">I", words[160 + i]) for i in range(8)) == t.table_hash
    d = json.loads(sb.table_path(tmp_path, BOARD).read_text())
    assert d["otp"]["160"] == "0x%08x" % words[160]


def test_read_back_checks_the_table(tmp_path):
    assert sb.read(tmp_path, BOARD) is None
    t = sb.create(tmp_path, BOARD)
    assert sb.read(tmp_path, BOARD).keys == t.keys
    path = sb.table_path(tmp_path, BOARD)
    good = json.loads(path.read_text())

    def bad(**edit):
        path.write_text(json.dumps(dict(good, **edit)))
        with pytest.raises(ProjectError):
            sb.read(tmp_path, BOARD)

    bad(schema=2)
    bad(board="OPENMV4P")
    bad(scheme="other")
    bad(keys=good["keys"][:7])
    bad(table_hash="00" * 32)
    bad(keys=["zz"] + good["keys"][1:])                      # not hex
    bad(keys=[good["keys"][1][2:]] + good["keys"][1:])        # not a point
    path.write_text("{")
    with pytest.raises(ProjectError, match="OPENMV_N6.json"):
        sb.read(tmp_path, BOARD)


def test_elf_entry_reads_e_entry():
    elf = b"\x7fELF\x01\x01" + b"\x00" * 18 + struct.pack("<I", 0x341859E1) + b"\x00" * 16
    assert sb.elf_entry(elf) == 0x341859E1
    for bad in (b"MZ" + elf[2:], elf[:4] + b"\x02" + elf[5:], elf[:5] + b"\x02" + elf[6:]):
        with pytest.raises(ProjectError, match="32-bit little-endian ELF"):
            sb.elf_entry(bad)


def _image(table: bytes) -> bytes:
    """A headed image as the signing tool lays it out: magic, then the key table at 0x114."""
    head = bytearray(b"STM2" + b"\x00" * (sb.HEADER_TABLE - 4))
    return bytes(head) + table + b"\x00" * 0x100


def test_check_signed_wants_the_projects_table_at_its_place(tmp_path):
    t = sb.create(tmp_path, BOARD)
    sb.check_signed(t, _image(t.table))
    with pytest.raises(ProjectError, match="disagree on the header"):
        sb.check_signed(t, b"XXXX" + _image(t.table)[4:])
    with pytest.raises(ProjectError, match="disagree on the header"):
        sb.check_signed(t, _image(t.table[32:] + t.table[:32]))


def _fake_tools(tmp_path, image: bytes, *, fail=False):
    """A stand-in for STM32_SigningTool_CLI (records its argv and what its key file holds, then
    writes ``image`` to -o) and for objcopy (copies its input)."""
    log = tmp_path / "tool-argv.json"
    out_image = tmp_path / "tool-image.bin"
    out_image.write_bytes(image)
    tool = tmp_path / "SigningTool"
    tool.write_text("#!%s\n" % sys.executable + (
        "import json, sys, os\n"
        "a = sys.argv[1:]\n"
        "seen = {'argv': a, 'key': open(a[a.index('-prvk') + 1]).read(),\n"
        "        'dir_mode': oct(os.stat(os.path.dirname(a[a.index('-prvk') + 1])).st_mode & 0o777)}\n"
        "json.dump(seen, open(%r, 'w'))\n" % str(log)
        + ("print('Error: bad password ' + a[a.index('-pwd') + 1]); sys.exit(1)\n" if fail else
           "open(a[a.index('-o') + 1], 'wb').write(open(%r, 'rb').read())\n" % str(out_image))))
    tool.chmod(0o755)
    objcopy = tmp_path / "objcopy"
    objcopy.write_text("#!%s\nimport shutil, sys\nshutil.copyfile(sys.argv[2], sys.argv[3])\n"
                       % sys.executable)
    objcopy.chmod(0o755)
    return str(tool), str(objcopy), log


def _elf(tmp_path) -> Path:
    elf = tmp_path / "bootloader.elf"
    elf.write_bytes(b"\x7fELF\x01\x01" + b"\x00" * 18 + struct.pack("<I", 0x34185A59) + b"\x00" * 64)
    return elf


def test_sign_bootloader_signs_with_key_0_and_leaves_no_key_behind(tmp_path):
    t = sb.create(tmp_path, BOARD)
    tool, objcopy, log = _fake_tools(tmp_path, _image(t.table))
    out = sb.sign_bootloader(tmp_path, BOARD, _elf(tmp_path), tmp_path / "bl.bin",
                             tool=tool, objcopy=objcopy)
    assert out.read_bytes() == _image(t.table)
    seen = json.loads(log.read_text())
    a = seen["argv"]
    pubs = a[a.index("-pubk") + 1:a.index("-prvk")]
    assert len(pubs) == 8 and all(p.endswith("pub%d.pem" % i) for i, p in enumerate(pubs))
    for flag, value in (("-t", "fsbl"), ("-hv", "2.3"), ("-of", "0x80000001"), ("-iv", "0"),
                        ("-la", "0xffffffff"), ("-ep", "0x34185a59")):
        assert a[a.index(flag) + 1] == value
    assert seen["key"].startswith("-----BEGIN EC PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED")
    assert seen["dir_mode"] == "0o700"
    work = Path(a[a.index("-prvk") + 1]).parent
    assert not work.exists()                                 # the scratch went with the call


def test_sign_bootloader_refusals(tmp_path):
    with pytest.raises(ProjectError, match="project keys rom create -b OPENMV_N6"):
        sb.sign_bootloader(tmp_path, BOARD, _elf(tmp_path), tmp_path / "bl.bin",
                           tool="x", objcopy="y")
    t = sb.create(tmp_path, BOARD)
    tool, objcopy, _log = _fake_tools(tmp_path, _image(t.table), fail=True)
    with pytest.raises(ProjectError, match=r"signing the OPENMV_N6 bootloader failed.*<password>") as e:
        sb.sign_bootloader(tmp_path, BOARD, _elf(tmp_path), tmp_path / "bl.bin",
                           tool=tool, objcopy=objcopy)
    assert "Error: bad password <password>" in str(e.value)
    tool, objcopy, _log = _fake_tools(tmp_path, _image(b"\x00" * 256))
    with pytest.raises(ProjectError, match="disagree on the header"):
        sb.sign_bootloader(tmp_path, BOARD, _elf(tmp_path), tmp_path / "bl.bin",
                           tool=tool, objcopy=objcopy)
    assert not (tmp_path / "bl.bin").exists()
    private = ProjectPaths(tmp_path).private_keys_dir
    (private / sb.private_name(BOARD, 0)).write_bytes(
        (private / sb.private_name(BOARD, 1)).read_bytes())  # key 1 where key 0 belongs
    with pytest.raises(ProjectError, match="not the private half of ROM key 0"):
        sb.sign_bootloader(tmp_path, BOARD, _elf(tmp_path), tmp_path / "bl.bin",
                           tool=tool, objcopy=objcopy)
    (private / sb.private_name(BOARD, 0)).unlink()
    with pytest.raises(ProjectError, match="the ROM key that signs the bootloader"):
        sb.sign_bootloader(tmp_path, BOARD, _elf(tmp_path), tmp_path / "bl.bin",
                           tool=tool, objcopy=objcopy)


def test_is_signed_reads_the_headers_flag():
    from importlib.resources import files
    st = files("openmv_ota").joinpath(
        "data/n6_bootloader/OpenBootloader_STM32N6570-DK-trusted.stm32").read_bytes()
    assert not sb.is_signed(st)                              # ST's loader, as ST ships it
    signed = st[:0x84] + struct.pack("<I", 0x80000001) + st[0x88:]       # -of 0x80000001
    assert sb.is_signed(signed)
    assert not sb.is_signed(b"XXXX" + signed[4:])
    assert not sb.is_signed(signed[:0x84]) and not sb.is_signed(b"")


def test_rom_create_and_show_cli(tmp_path, capsys):
    assert main(["project", "keys", "rom", "show", "-b", BOARD, str(tmp_path)]) == 0
    assert "No boot ROM key table for OPENMV_N6" in capsys.readouterr().out
    assert main(["project", "keys", "rom", "create", "-b", BOARD, str(tmp_path)]) == 0
    out = capsys.readouterr().out
    t = sb.read(tmp_path, BOARD)
    assert t.table_hash.hex() in out and "Commit keys/secure_boot/OPENMV_N6.json" in out
    assert main(["project", "keys", "rom", "show", "-b", BOARD, str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "key 7  %s" % t.hashes[7].hex() in out and "160=0x%08x" % t.otp[160] in out
    assert main(["project", "keys", "rom", "create", "-b", BOARD, str(tmp_path)]) != 0
    assert "trusts it for good" in capsys.readouterr().err
    from openmv_ota.project.history import history_path
    assert '"action": "rom-keys-create"' in history_path(tmp_path).read_text()


def _vendor_dir(tmp_path, password="vendor-pass", n=8, curve=None):
    """Eight keys as ST's tools write them: privateKey0N.pem, traditional PEM, AES-256."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    d = tmp_path / "vendor"
    d.mkdir()
    points = []
    for i in range(n):
        priv = ec.generate_private_key(curve or ec.SECP256R1())
        (d / ("privateKey%02d.pem" % i)).write_bytes(priv.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.BestAvailableEncryption(password.encode())))
        n_ = priv.public_key().public_numbers()
        size = (priv.curve.key_size + 7) // 8
        points.append("04" + n_.x.to_bytes(size, "big").hex() + n_.y.to_bytes(size, "big").hex())
    return d, points


def test_import_adopts_a_table_made_elsewhere(tmp_path):
    src, points = _vendor_dir(tmp_path)
    proj = tmp_path / "proj"
    t = sb.import_keys(proj, BOARD, src, "vendor-pass")
    assert t.keys == points
    assert sb.read(proj, BOARD).table_hash == t.table_hash
    pem = ProjectPaths(proj).private_keys_dir / sb.private_name(BOARD, 0)
    assert pem.read_bytes().startswith(b"-----BEGIN ENCRYPTED PRIVATE KEY-----")   # project's
    with pytest.raises(ProjectError, match="never replaced"):
        sb.import_keys(proj, BOARD, src, "vendor-pass")


def test_import_refusals(tmp_path):
    from cryptography.hazmat.primitives.asymmetric import ec
    src, _ = _vendor_dir(tmp_path)
    with pytest.raises(ProjectError, match="wrong password"):
        sb.import_keys(tmp_path / "p1", BOARD, src, "nope")
    with pytest.raises(ProjectError, match="secure boot is offered on OPENMV_N6"):
        sb.import_keys(tmp_path / "p1", "OPENMV4P", src, "vendor-pass")
    (src / "privateKey07.pem").unlink()
    with pytest.raises(ProjectError, match="privateKey07.pem: a ROM key table is eight keys"):
        sb.import_keys(tmp_path / "p1", BOARD, src, "vendor-pass")
    other = tmp_path / "other"
    other.mkdir()
    src2, _ = _vendor_dir(other, curve=ec.SECP384R1())
    with pytest.raises(ProjectError, match="is not a P-256 key"):
        sb.import_keys(tmp_path / "p2", BOARD, src2, "vendor-pass")
    assert not sb.table_path(tmp_path / "p1", BOARD).exists()


def test_rom_import_cli(tmp_path, capsys):
    src, points = _vendor_dir(tmp_path)
    pw = tmp_path / "pw"
    pw.write_text("vendor-pass\n")
    proj = tmp_path / "proj"
    proj.mkdir()
    assert main(["project", "keys", "rom", "import", "-b", BOARD, "--from", str(src),
                 "--password-file", str(pw), str(proj)]) == 0
    assert "imported: 8 keys" in capsys.readouterr().out
    assert sb.read(proj, BOARD).keys == points
    assert main(["project", "keys", "rom", "import", "-b", BOARD, "--from", str(src),
                 "--password-file", str(tmp_path / "missing"), str(tmp_path / "p2")]) != 0
    assert "--password-file" in capsys.readouterr().err


def test_the_key_backup_gives_the_rom_keys_back(tmp_path):
    """The ROM keys are what a closed chip trusts for good: the key backup holds them, and a
    restore writes them back -- each checked against the public key the table records."""
    from openmv_ota.project import project as proj
    from tests.conftest import TEST_KEY_PASSPHRASE

    t = sb.create(tmp_path, BOARD)
    private = ProjectPaths(tmp_path).private_keys_dir
    names = [sb.private_name(BOARD, i) for i in range(len(t.keys))]
    pems = {n: (private / n).read_bytes() for n in names}
    blob = proj.backup_private_keys(tmp_path).read_bytes()
    for n in names:
        (private / n).unlink()
    restored, skipped = proj.restore_private_keys(tmp_path, blob, lambda: TEST_KEY_PASSPHRASE)
    assert set(names) <= set(restored) and skipped == []
    assert {n: (private / n).read_bytes() for n in names} == pems
    # a backup whose ROM key is not the one the table records restores nothing
    from openmv_ota.project import keybackup
    files = keybackup.unpack_keys(blob)
    files[names[0]], files[names[1]] = files[names[1]], files[names[0]]
    for n in names:
        (private / n).unlink()
    with pytest.raises(ProjectError, match="not the key this project records"):
        proj.restore_private_keys(tmp_path, keybackup.pack_keys(files), lambda: TEST_KEY_PASSPHRASE)
    assert not any((private / n).exists() for n in names)
