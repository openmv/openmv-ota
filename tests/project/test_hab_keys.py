"""The i.MX RT boot ROM's keys (openmv_ota.project.hab_keys): a HAB PKI made once, read back
checked, and what signs the RT1062 bootloader a chip with HAB closed runs.

The SPSDK tools stand in as small scripts; test_the_real_tools_agree runs NXP's own when
OPENMV_OTA_TEST_SPSDK names an SDK's python/bin."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import struct
import sys
from pathlib import Path

import pytest

from openmv_ota.cli import main
from openmv_ota.project import hab_keys as hk
from openmv_ota.project.errors import ProjectError
from openmv_ota.project.project import ProjectPaths

BOARD = "OPENMV_RT1060"
REAL = os.environ.get("OPENMV_OTA_TEST_SPSDK")

_NXPCRYPTO = r'''
import hashlib, struct, sys
from pathlib import Path
a = sys.argv[1:]
if a[:2] == ["pki-tree", "hab"]:
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    import datetime
    out = Path(a[a.index("-o") + 1])
    (out / "crts").mkdir(parents=True); (out / "keys").mkdir()
    names = [("CA0", "_rsa2048_ca")] + [(k % i, s) for i in range(4)
             for k, s in (("SRK%d", "_rsa2048_ca"), ("CSF%d_0", "_rsa2048"), ("IMG%d_0", "_rsa2048"))]
    now = datetime.datetime(2026, 1, 1)
    for n, s in names:
        k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        nm = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, n)])
        c = (x509.CertificateBuilder().subject_name(nm).issuer_name(nm).public_key(k.public_key())
             .serial_number(1).not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
             .sign(k, hashes.SHA256()))
        (out / "crts" / ("%s%s_cert.pem" % (n, s))).write_bytes(c.public_bytes(serialization.Encoding.PEM))
        (out / "keys" / ("%s%s_key.pem" % (n, s))).write_bytes(k.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption()))
elif a[:2] == ["rot", "export"]:
    certs = [Path(a[i + 1]).read_bytes() for i, v in enumerate(a) if v == "-k"]
    flag = bytes.fromhex(__import__("os").environ.get("FAKE_SRK_FLAG", "00"))   # nxpcrypto's: 00
    body = b"".join(b"\xe1" + struct.pack(">H", 40) + b"\x21\x00\x00\x00" + flag
                    + hashlib.sha256(c).digest() for c in certs)
    Path(a[a.index("-o") + 1]).write_bytes(b"\xd7" + struct.pack(">H", 4 + len(body)) + b"\x40" + body)
else:
    sys.exit("unexpected " + " ".join(a))
'''

_NXPIMAGE = r'''
import json, os, re, struct, sys
from pathlib import Path
a = sys.argv[1:]
cfg = Path(a[a.index("-c") + 1]); text = cfg.read_text(); work = cfg.parent
seen = {"config": text, "dir_mode": oct(os.stat(work).st_mode & 0o777),
        "files": sorted(p.name for p in work.iterdir())}
from cryptography.hazmat.primitives import serialization
for path, pw in re.findall(r"file_path=([^;]+);password=(\S+)", text):
    pw = os.path.expandvars(pw)                          # SPSDK's load_secret reads $NAME
    serialization.load_pem_private_key(Path(path).read_bytes(), password=pw.encode())
    seen.setdefault("signers", []).append(Path(path).name)
json.dump(seen, open(os.environ["FAKE_NXPIMAGE_LOG"], "w"))
if os.environ.get("FAKE_NXPIMAGE_FAIL"):
    print("ERROR: signing with password " + os.path.expandvars(re.search(r"password=(\S+)", text).group(1))); sys.exit(1)
code = (work / "code.bin").read_bytes()
opt = lambda k: int(re.search(k + r": (0x[0-9a-f]+)", text).group(1), 16)
entry, start, ivt_off, init = (opt("entryPointAddress"), opt("startAddress"), opt("ivtOffset"),
                               opt("initialLoadSize"))
ivt, at = start + ivt_off, init - ivt_off          # the file starts at the IVT
csf = at + ((len(code) + 0xFFF) & ~0xFFF)
img = bytearray(csf + 0x2000)
struct.pack_into("<8I", img, 0, 0x402000D1, entry, 0, 0, ivt + 0x20, ivt, ivt + csf, 0)
struct.pack_into("<3I", img, 0x20, start, ivt_off + len(img), 0)
img[at:at + len(code)] = code
img[csf] = 0xD4
if os.environ.get("FAKE_NXPIMAGE_BAD"):
    img[at + 4] ^= 1
Path(a[a.index("-o") + 1]).write_bytes(bytes(img))
'''


def _tool(tmp_path, name, body):
    t = tmp_path / name
    t.write_text("#!%s\n%s" % (sys.executable, body))
    t.chmod(0o755)
    return str(t)


@pytest.fixture
def tools(tmp_path, monkeypatch):
    log = tmp_path / "nxpimage.json"
    monkeypatch.setenv("FAKE_NXPIMAGE_LOG", str(log))
    return (_tool(tmp_path, "nxpcrypto", _NXPCRYPTO), _tool(tmp_path, "nxpimage", _NXPIMAGE), log)


@pytest.fixture
def keys(tmp_path, tools):
    root = tmp_path / "proj"
    root.mkdir()
    return root, hk.create(root, BOARD, nxpcrypto=tools[0])


def _code(entry_off=0x401, size=0x3000):
    return struct.pack("<2I", 0x2020D200, 0x20002000 + entry_off) + bytes(range(256)) * (size // 256)


def test_create_keeps_the_pki_once(tmp_path, tools, keys):
    root, k = keys
    priv = ProjectPaths(root).private_keys_dir
    names = sorted(p.name for p in priv.iterdir())
    assert names == sorted("hab-%s-%s.pem" % (BOARD, n) for n in hk.KEYS)
    for p in priv.iterdir():
        assert b"ENCRYPTED" in p.read_bytes() and stat.S_IMODE(p.stat().st_mode) == 0o600
    d = json.loads(hk.table_path(root, BOARD).read_text())
    assert d["scheme"] == "imxrt-hab4-rsa2048" and d["srk_hash"] == k.srk_hash.hex()
    assert set(d["certs"]) == set(hk.CERTS) and "PRIVATE" not in json.dumps(d)
    with pytest.raises(ProjectError, match="trusts them for good"):
        hk.create(root, BOARD, nxpcrypto=tools[0])
    with pytest.raises(ProjectError, match="HAB is the boot ROM of OPENMV_RT1060"):
        hk.create(root, "OPENMV_N6", nxpcrypto=tools[0])


def test_the_srk_hash_and_its_fuse_words(keys):
    """SHA-256 of the four entries' SHA-256s; word 0x18 + i is bytes 4i..4i+3, little-endian
    (SPSDK's SrkTable.get_fuse)."""
    _root, k = keys
    entries = hk.table_entries(k.srk_table)
    assert k.srk_hash == hashlib.sha256(b"".join(hashlib.sha256(e).digest() for e in entries)).digest()
    assert sorted(k.otp) == list(range(0x18, 0x20))
    assert b"".join(struct.pack("<I", k.otp[0x18 + i]) for i in range(8)) == k.srk_hash


@pytest.mark.parametrize("table, why", [
    (b"", "not a HAB SRK table"),
    (b"\xd6\x00\x04\x40", "not a HAB SRK table"),
    (b"\xd7\x00\x06\x40\x00", "not a HAB SRK table"),
    (b"\xd7\x00\x08\x40\xe0\x00\x04\x00", "damaged"),
    (b"\xd7\x00\x08\x40\xe1\x00\x09\x00", "damaged"),
    (b"\xd7\x00\x08\x40\xe1\x00\x04\x00", "holds 1 keys, not 4"),
])
def test_a_bad_table_is_refused(table, why):
    with pytest.raises(ProjectError, match=why):
        hk.table_entries(table)


def test_read_back_checks_the_key_set(keys):
    root, k = keys
    assert hk.read(root, BOARD).srk_hash == k.srk_hash
    assert hk.read(root.parent, BOARD) is None
    path = hk.table_path(root, BOARD)
    good = json.loads(path.read_text())

    def bad(**edit):
        path.write_text(json.dumps(dict(good, **edit)))
        with pytest.raises(ProjectError):
            hk.read(root, BOARD)
    bad(schema=2)
    bad(board="OPENMV_N6")
    bad(scheme="stm32n6-ecdsa-p256")
    bad(certs={"ca": "x"})
    bad(srk_table="zz")
    bad(srk_hash="00" * 32)
    path.write_text("{")
    with pytest.raises(ProjectError, match="OPENMV_RT1060.json"):
        hk.read(root, BOARD)


def test_import_adopts_a_tree_made_elsewhere(tmp_path, tools):
    import subprocess
    tree = tmp_path / "made-elsewhere"
    subprocess.run([tools[0], "pki-tree", "hab", "-o", str(tree)], check=True)
    root = tmp_path / "proj"
    root.mkdir()
    k = hk.import_keys(root, BOARD, tree, None, nxpcrypto=tools[0])
    assert k.certs["srk2"] == (tree / hk.CERTS["srk2"]).read_text()
    with pytest.raises(ProjectError, match="never made again"):
        hk.import_keys(root, BOARD, tree, None, nxpcrypto=tools[0])


def test_import_refusals(tmp_path, tools):
    import subprocess

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    tree = tmp_path / "tree"
    subprocess.run([tools[0], "pki-tree", "hab", "-o", str(tree)], check=True)
    root = tmp_path / "proj"
    root.mkdir()
    with pytest.raises(ProjectError, match="wrong password"):
        hk.import_keys(root, BOARD, tree, "not-needed", nxpcrypto=tools[0])
    ec_key = ec.generate_private_key(ec.SECP256R1())
    (tree / hk.KEYS["img3"]).write_bytes(ec_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption()))
    with pytest.raises(ProjectError, match="not an RSA-2048 key"):
        hk.import_keys(root, BOARD, tree, None, nxpcrypto=tools[0])
    (tree / hk.KEYS["img3"]).unlink()
    with pytest.raises(ProjectError, match="no .*IMG3_0_rsa2048_key.pem"):
        hk.import_keys(root, BOARD, tree, None, nxpcrypto=tools[0])
    (tree / hk.CERTS["srk1"]).unlink()
    with pytest.raises(ProjectError, match="nxpcrypto's tree"):
        hk.import_keys(root, BOARD, tree, None, nxpcrypto=tools[0])
    assert not hk.table_path(root, BOARD).exists()


def test_a_missing_or_failing_tool_says_so(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    with pytest.raises(ProjectError, match="needs /nope/nxpcrypto"):
        hk.create(root, BOARD, nxpcrypto="/nope/nxpcrypto")
    failing = _tool(tmp_path, "nxpcrypto", "import sys; print('boom'); sys.exit(1)")
    with pytest.raises(ProjectError, match="making the HAB PKI failed .nxpcrypto.: boom"):
        hk.create(root, BOARD, nxpcrypto=failing)


def test_sign_bootloader_signs_with_srk_0_itself_and_leaves_no_key_behind(tmp_path, tools, keys):
    """A non-CA SRK 0 (what nxpcrypto's tree gives): fast authentication -- no key installed
    after the SRK, whose own key signs the CSF and the data (slot 0)."""
    root, k = keys
    assert not k.srk_is_ca(0)
    code = _code()
    img = hk.sign_bootloader(root, BOARD, code, 0x20002401, nxpimage=tools[1])
    assert img[0x1000:0x1000 + len(code)] == code
    seen = json.loads(tools[2].read_text())
    assert seen["dir_mode"] == "0o700"
    assert seen["signers"] == ["srk0.pem", "srk0.pem"]
    cfg = seen["config"]
    assert "InstallSRK_SourceIndex: 0" in cfg and "entryPointAddress: 0x20002401" in cfg
    # the password is in nxpimage's environment only: the config names the variable
    assert cfg.count("password=$OMV_OTA_HAB_KEY_PASSWORD") == 2
    assert "OMV_OTA_HAB_KEY_PASSWORD" not in os.environ
    assert "startAddress: 0x20000000" in cfg and "family: mimxrt1060" in cfg
    workdir = Path(cfg.split("file_path=")[1].split(";")[0]).parent
    assert "InstallNOCAK_File: %s" % (workdir / "srk0-cert.pem") in cfg
    assert "AuthenticateData_VerificationIndex: 0" in cfg
    assert "InstallCSFK" not in cfg and "InstallKey" not in cfg     # HAB_INV_KEY from a non-CA SRK
    assert sorted(seen["files"]) == ["code.bin", "hab.yaml", "srk0-cert.pem", "srk0.pem",
                                     "srk_table.bin"]
    workdir = Path(cfg.split("file_path=")[1].split(";")[0]).parent
    assert not workdir.exists()                       # the scratch directory is gone


def test_sign_bootloader_for_the_roms_serial_download(tmp_path, tools, keys):
    """The same code signed as the ROM's serial download runs it: loaded at 0x20001C00 with its
    IVT first, the code 0x400 in (at 0x20002000), as NXP's own RAM flashloader is laid out."""
    root, _k = keys
    code = _code()
    img = hk.sign_bootloader(root, BOARD, code, 0x20002401, nxpimage=tools[1],
                             layout=hk.SERIAL_DOWNLOAD)
    cfg = json.loads(tools[2].read_text())["config"]
    assert "startAddress: 0x20001c00" in cfg and "ivtOffset: 0x0\n" in cfg
    assert "initialLoadSize: 0x400\n" in cfg
    assert struct.unpack_from("<I", img, 0x14)[0] == 0x20001C00
    assert img[0x400:0x400 + len(code)] == code
    with pytest.raises(ProjectError, match="no IVT at 0x20001000"):
        hk.check_signed(img, code)                      # not the flash layout


def test_a_ca_srk_vouches_for_its_csf_and_image_keys(tmp_path, tools, monkeypatch):
    monkeypatch.setenv("FAKE_SRK_FLAG", "80")
    root = tmp_path / "proj"
    root.mkdir()
    k = hk.create(root, BOARD, nxpcrypto=tools[0])
    assert all(k.srk_is_ca(i) for i in range(4))
    hk.sign_bootloader(root, BOARD, _code(), 0x20002401, nxpimage=tools[1])
    seen = json.loads(tools[2].read_text())
    assert seen["signers"] == ["csf0.pem", "img0.pem"]
    assert "InstallKey_TargetIndex: 2" in seen["config"] and "AuthenticateData_VerificationIndex: 2" in seen["config"]
    assert "InstallNOCAK" not in seen["config"]
    assert sorted(seen["files"]) == ["code.bin", "csf0-cert.pem", "csf0.pem", "hab.yaml",
                                     "img0-cert.pem", "img0.pem", "srk_table.bin"]


def test_sign_bootloader_refusals(tmp_path, tools, keys, monkeypatch):
    root, _k = keys
    with pytest.raises(ProjectError, match="keys rom create -b OPENMV_RT1060"):
        hk.sign_bootloader(tmp_path, BOARD, _code(), 0x20002401, nxpimage=tools[1])
    monkeypatch.setenv("FAKE_NXPIMAGE_FAIL", "1")
    with pytest.raises(ProjectError, match="signing the OPENMV_RT1060 bootloader failed") as e:
        hk.sign_bootloader(root, BOARD, _code(), 0x20002401, nxpimage=tools[1])
    assert "<password>" in str(e.value) and "password=" not in str(e.value).replace("<password>", "")
    monkeypatch.delenv("FAKE_NXPIMAGE_FAIL")
    monkeypatch.setenv("FAKE_NXPIMAGE_BAD", "1")
    with pytest.raises(ProjectError, match="disagree on the image"):
        hk.sign_bootloader(root, BOARD, _code(), 0x20002401, nxpimage=tools[1])
    monkeypatch.delenv("FAKE_NXPIMAGE_BAD")
    (ProjectPaths(root).private_keys_dir / hk.private_name(BOARD, "srk0")).unlink()
    with pytest.raises(ProjectError, match="no .*hab-OPENMV_RT1060-srk0.pem"):
        hk.sign_bootloader(root, BOARD, _code(), 0x20002401, nxpimage=tools[1])


@pytest.mark.parametrize("edit, why", [
    (lambda b: b[:4], "no IVT"),
    (lambda b: b"\x00" + b[1:], "no IVT"),
    (lambda b: b[:0x18] + b"\x00" * 4 + b[0x1C:], "disagree on the image"),
    (lambda b: b[:0x18] + struct.pack("<I", 0x20001800) + b[0x1C:], "not where its IVT says"),
])
def test_check_signed(edit, why):
    code = _code()
    csf = 0x1000 + 0x4000
    img = bytearray(csf + 0x100)
    struct.pack_into("<8I", img, 0, hk.IVT_HEADER, 0x20002401, 0, 0, 0x20001020, 0x20001000,
                     0x20001000 + csf, 0)
    img[0x1000:0x1000 + len(code)] = code
    img[csf] = 0xD4
    hk.check_signed(bytes(img), code)
    with pytest.raises(ProjectError, match=why):
        hk.check_signed(edit(bytes(img)), code)


def test_rom_cli_for_the_rt(tmp_path, tools, monkeypatch, capsys):
    import openmv_ota.flash.tools as ftools
    monkeypatch.setattr(ftools, "find_spsdk", lambda name, sdk_home=None: tools[0])
    root = tmp_path / "proj"
    root.mkdir()
    assert main(["project", "keys", "rom", "show", "-b", BOARD, str(root)]) == 0
    assert "No HAB keys for OPENMV_RT1060" in capsys.readouterr().out
    assert main(["project", "keys", "rom", "create", "-b", BOARD, str(root)]) == 0
    out = capsys.readouterr().out
    k = hk.read(root, BOARD)
    assert k.srk_hash.hex() in out and "hab-OPENMV_RT1060-*.pem" in out
    assert main(["project", "keys", "rom", "show", "-b", BOARD, str(root)]) == 0
    out = capsys.readouterr().out
    assert "SRK 3  %s" % k.hashes[3].hex() in out and "0x18=0x%08x" % k.otp[0x18] in out
    import subprocess
    tree = tmp_path / "tree"
    subprocess.run([tools[0], "pki-tree", "hab", "-o", str(tree)], check=True)
    other = tmp_path / "other"
    other.mkdir()
    assert main(["project", "keys", "rom", "import", "-b", BOARD, "--from", str(tree), str(other)]) == 0
    assert "HAB keys for OPENMV_RT1060 imported" in capsys.readouterr().out
    assert main(["project", "keys", "rom", "import", "-b", "OPENMV_N6", "--from", str(tree), str(other)]) != 0
    assert "the N6 keys are encrypted" in capsys.readouterr().err
    from openmv_ota.flash.errors import FlashError

    def missing(name, sdk_home=None):
        raise FlashError("nxpcrypto not found")
    monkeypatch.setattr(ftools, "find_spsdk", missing)
    assert main(["project", "keys", "rom", "create", "-b", BOARD, str(tmp_path / "x")]) != 0
    assert "nxpcrypto not found" in capsys.readouterr().err


@pytest.mark.skipif(not REAL, reason="set OPENMV_OTA_TEST_SPSDK to an SDK's python/bin")
def test_the_real_tools_agree(tmp_path):
    """NXP's nxpcrypto makes the PKI and its RoT hash; nxpimage signs and parses back."""
    import subprocess
    root = tmp_path / "proj"
    root.mkdir()
    k = hk.create(root, BOARD, nxpcrypto=os.path.join(REAL, "nxpcrypto"))
    for i in range(4):
        (tmp_path / ("srk%d.pem" % i)).write_text(k.certs["srk%d" % i])
    r = subprocess.run([os.path.join(REAL, "nxpcrypto"), "rot", "calculate-hash", "-f", "mimxrt1060",
                        *[a for i in range(4) for a in ("-k", str(tmp_path / ("srk%d.pem" % i)))]],
                       capture_output=True, text=True, check=True)
    assert k.srk_hash.hex() in r.stdout
    img = hk.sign_bootloader(root, BOARD, _code(), 0x20002401, nxpimage=os.path.join(REAL, "nxpimage"))
    (tmp_path / "signed.bin").write_bytes(img)
    subprocess.run([os.path.join(REAL, "nxpimage"), "hab", "parse", "-f", "mimxrt1060", "-b",
                    str(tmp_path / "signed.bin"), "-o", str(tmp_path / "parsed")], check=True,
                   capture_output=True)
    assert (tmp_path / "parsed" / "csf.bin").stat().st_size > 0


def test_the_key_backup_gives_the_hab_keys_back(keys):
    """The SRK table's hash is burned into the chip: the key backup holds the PKI's private
    keys, and a restore writes them back, each checked against its certificate."""
    from openmv_ota.project import project as proj
    from tests.conftest import TEST_KEY_PASSPHRASE

    root, _ = keys
    private = ProjectPaths(root).private_keys_dir
    names = [hk.private_name(BOARD, n) for n in hk.KEYS]
    pems = {n: (private / n).read_bytes() for n in names}
    blob = proj.backup_private_keys(root).read_bytes()
    for n in names:
        (private / n).unlink()
    restored, skipped = proj.restore_private_keys(root, blob, lambda: TEST_KEY_PASSPHRASE)
    assert set(names) <= set(restored) and skipped == []
    assert {n: (private / n).read_bytes() for n in names} == pems
