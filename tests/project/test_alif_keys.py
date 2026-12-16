"""The Alif SE's secure boot keys (openmv_ota.project.alif_keys): an RSA-3072 chain made once,
read back checked, laid into a copy of Alif's toolkit to sign the AE3's TOC, and the check of
the TOC it signs.

The known answers are the AE3 secure node's: Alif's toolkit made its keys, its HBK1 and its
key certificates."""

from __future__ import annotations

import base64
import hashlib
import json
import stat
import struct
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from openmv_ota.cli import main
from openmv_ota.project import alif_keys as ak
from openmv_ota.project.errors import ProjectError
from openmv_ota.project.project import ProjectPaths
from tests import alif_toc

BOARD = "OPENMV_AE3"
_GENERATE = rsa.generate_private_key       # `fast` replaces it; a test that needs a new key

# The AE3 secure node's public chain (openmv-hil secure/openmv-ae3-pag7936-secure.toml, public on
# purpose), as Alif's toolkit made it: its HBK1 (utils/key/hbk1.bin) and its Key1 certificate.
NODE_ROT = """-----BEGIN PUBLIC KEY-----
MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEAulD5VzV4VgYXnrGFf90f
sQgvXvy+PZM1IwRXp2Giad3ubA4FNGmWrwU1naK+G5AICnII2V58xiV22ZlP6dy1
qBsT4Gukok85LwVLW4vVn4Eef7UqyvDPdDYJKEnWmBk7iIHnrdwpagO5ttNKum/L
Cf27EqADpL/lQRYGXO7SKBIKDJix6z3SgiL7iHMxu2q13DUB8k423vZonBb1upIs
uErromnU4UdTGRzTLSeDCsmmFrELNNl5LmXoL60Ji8Q5S12BvIM7x743r91Oydq9
u2LqveuDxGjabs/bz03npXfy9K13C0LAzmRoIa0YVWGn2gmWg+415GLAUop21mAY
6sj5DRBDeL+DejfEfKA0E9x/pXpQ5YwvX3EkwCq1VpiWbXXNT//SrZP8hKlqrgat
LxfZxKhCXqj3AsbKrI4uAO4TRwri1WtUuvQYsCtNmk8Mq4urFu/uwVnvcHe4ZqRW
85J7j+qduzTvbgPEnKOkmFYOYIBtx1WNd0P2Qi9xg2VFAgMBAAE=
-----END PUBLIC KEY-----
"""
NODE_SBKEY = """-----BEGIN PUBLIC KEY-----
MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEAoL2I/T0Ly+8nG7qRa8rq
v9T+Thbv5ghmDz6KpqsFcJJt1Mdj4f9sBD7bMsh+iIAHBt1sBYQJONriKFHAL+Qq
Uu2saQtIKtU4iaX1+ExVk0T7ddbJx3YnCHWbdc7axFLSnI8A6lhOET6BTfgMb6oI
sRy/vs45Uye3FPU8UObQ0+aFVrq3tikICDzFA820zrZBECjRYdRYcKjnsu9DuNcZ
36qF6oumVnBOjq6XbRcEXfSxVHbSIC5OZuExhyVF5+b7bPT33bLrOOHKa0bvPkHg
w3FIkp2mZE0hvYxiRNuDXioBY/8qMS624B3/xQDx3HhpxCQBnUXlFwyvnCGDQons
RcJISKKTMXLoHldDZfqSWJhHlMY0zT1Yixek2iEp+HImqvXveyt4FBMYpdA109uB
JPLjKuO2exyyuD/1qnhT3RwYK6d59q3RNCyDK224lD1cpe9LMpmaybRt7TJpJuQj
xd2Lb2BHes6IEn57mORGi7LxP47Y1dLYfxKiLAjGRdNVAgMBAAE=
-----END PUBLIC KEY-----
"""
NODE_KEY1 = ("Y2tCUwAAAQByAAAAAQAAALpQ+Vc1eFYGF56xhX/dH7EIL178vj2TNSMEV6dhomnd7mwOBTRplq8FNZ2ivhuQCApy"
             "CNlefMYldtmZT+nctagbE+BrpKJPOS8FS1uL1Z+BHn+1Ksrwz3Q2CShJ1pgZO4iB563cKWoDubbTSrpvywn9uxKg"
             "A6S/5UEWBlzu0igSCgyYses90oIi+4hzMbtqtdw1AfJONt72aJwW9bqSLLhK66Jp1OFHUxkc0y0ngwrJphaxCzTZ"
             "eS5l6C+tCYvEOUtdgbyDO8e+N6/dTsnavbti6r3rg8Ro2m7P289N56V38vStdwtCwM5kaCGtGFVhp9oJloPuNeRi"
             "wFKKdtZgGOrI+Q0QQ3i/g3o3xHygNBPcf6V6UOWML19xJMAqtVaYlm11zU//0q2T/ISpaq4GrS8X2cSoQl6o9wLG"
             "yqyOLgDuE0cK4tVrVLr0GLArTZpPDKuLqxbv7sFZ73B3uGakVvOSe4/qnbs0724DxJyjpJhWDmCAbcdVjXdD9kIv"
             "cYNlRQAAAAAAAAAAAAAAr996TyNEIX8KAAAAACTpiO1Px/JJFUL2ov0fxJk6IfLlkrrkAF+LRw6KImtxSl04L8yI"
             "LiObmpa/h/QTS+VZ8qhak3Kw6YqfappZfAeddlwLTvCI+z9wavDqmSIB8d4R60a/zM2KnaSK4sySTmCYDG3sQUJL"
             "ZKE0supaWamXsOZc0fRUzs5IrRCIK829yiZ3Wj3jD1WyNFB1Z5Ax+fhgN7oJjA+qSZUpiFwg8Dr+22ULAiGKgYer"
             "/6TB5Hnc03WgfW4cWXw+nvOXwa81yArj6ks9AK2PNjMUyQKRW2tbENrmhpb5Y8dSjg7jwc7Nb7tAPJ+c47TGZnkE"
             "7x1J8b3tMcsgF7IXpbEq2t87OZnRYIj6l3sRm8mggsxTXdeKfWHoTtcBXc5hIOK4xxxN1hhhnojbl0ulmyKSEmo9"
             "+xLgNMo7ZNiSkWj9QsmOritjRXon3zirZek+6ndPDhFRwf6D9aRkkvNJWNpC2//XlaKnocMthivZKdz+SHDf7w3J"
             "NiIGdU2oa89FI7oQC1AwER56K5Sp+l6mZWxuxn8jAc5MFDynbcYPO3uCpMgXdcZX")
NODE_HBK1 = "b70914326a403c70dca82a26ef04d431"


@pytest.fixture(scope="module")
def rsa3072():
    """RSA-3072 keys are slow to make: one set serves the module."""
    return [rsa.generate_private_key(public_exponent=65537, key_size=3072) for _ in range(3)]


@pytest.fixture
def fast(monkeypatch, rsa3072):
    """``create`` takes the module's keys in turn instead of making new ones."""
    pool = iter(rsa3072 * 20)
    monkeypatch.setattr(rsa, "generate_private_key", lambda **kw: next(pool))
    return rsa3072


@pytest.fixture
def keys(tmp_path, fast):
    root = tmp_path / "proj"
    root.mkdir()
    return root, ak.create(root, BOARD)


def _private(root, name):
    from openmv_ota.ota.keys import load_private_key_pem
    from openmv_ota.project.passphrase import resolve_passphrase
    pem = ProjectPaths(root).private_keys_dir / ak.private_name(BOARD, name)
    return load_private_key_pem(pem.read_bytes(), resolve_passphrase(root)[0])


def test_hbk1_and_the_key_certificate_are_alif_toolkits():
    """HBK1 is SHA-256 over the modulus and its Barrett constant (2^3143 // N), cut to 128 bits:
    the node's hbk1.bin. And the node's Key1, as the toolkit wrote it, reads as the root key
    vouching for the secure boot key -- the layout and the byte-reversed PSS signature."""
    rot, sbkey = ak._public(NODE_ROT), ak._public(NODE_SBKEY)
    assert ak.hbk(rot).hex() == NODE_HBK1
    n = rot.public_numbers().n
    assert ak.n_and_np(rot) == n.to_bytes(384, "big") + (2 ** 3143 // n).to_bytes(20, "big")
    ak.check_key_cert(base64.b64decode(NODE_KEY1), rot, sbkey, "the node's key1")
    with pytest.raises(ProjectError, match="names another key"):
        ak.check_key_cert(base64.b64decode(NODE_KEY1), rot, rot, "key1")


def test_a_key_certificate_made_here_is_the_toolkits_but_for_its_salt(fast):
    signer, named, other = fast
    cert = ak.key_cert(signer, named.public_key())
    assert len(cert) == ak.KEY_CERT_SIZE == 840
    assert struct.unpack_from("<IIII", cert) == (0x53426B63, 0x10000, 114, 1)
    assert cert[420:424] == bytes(4)                          # the NV counter: 0
    ak.check_key_cert(cert, signer.public_key(), named.public_key(), "c")
    for bad, why in ((cert[:-1], "not a CryptoCell-312 key certificate"),
                     (b"x" + cert[1:], "not a CryptoCell-312 key certificate"),
                     (cert[:-1] + bytes([cert[-1] ^ 1]), "the signature does not verify")):
        with pytest.raises(ProjectError, match=why):
            ak.check_key_cert(bad, signer.public_key(), named.public_key(), "c")
    with pytest.raises(ProjectError, match="signed by another key"):
        ak.check_key_cert(cert, other.public_key(), named.public_key(), "c")
    with pytest.raises(ProjectError, match="not an RSA-3072 public key"):
        ak._public(_GENERATE(public_exponent=65537, key_size=1024).public_key()
                   .public_bytes(serialization.Encoding.PEM,
                                 serialization.PublicFormat.SubjectPublicKeyInfo).decode())
    with pytest.raises(ProjectError, match="not a PEM public key"):
        ak._public("nope")


def test_create_keeps_the_keys_once(tmp_path, fast, keys):
    root, k = keys
    priv = ProjectPaths(root).private_keys_dir
    assert sorted(p.name for p in priv.iterdir()) == sorted(
        [ak.private_name(BOARD, n) for n in ak.KEYS] + [ak.assets_name(BOARD)])
    for p in priv.iterdir():
        sealed = p.read_bytes().startswith(ak.ASSETS_MAGIC)                # the OEM assets
        assert (sealed or b"ENCRYPTED" in p.read_bytes()) and stat.S_IMODE(p.stat().st_mode) == 0o600
    d = json.loads(ak.table_path(root, BOARD).read_text())
    assert d["scheme"] == "alif-cc312-rsa3072" and d["hbk1"] == k.hbk1.hex()
    assert set(d["certs"]) == {"key1", "key2"} and "PRIVATE" not in json.dumps(d)
    assert ak.read(root, BOARD) == k
    # Key1: the root key vouches for the secure boot key; Key2: that key for the content key
    ak.check_key_cert(k.certs["key1"], k.key("rot"), k.key("sbkey"), "key1")
    ak.check_key_cert(k.certs["key2"], k.key("sbkey"), k.key("content"), "key2")
    assert _private(root, "rot").public_key().public_numbers() == k.key("rot").public_numbers()
    with pytest.raises(ProjectError, match="trusts them for good"):
        ak.create(root, BOARD)
    with pytest.raises(ProjectError, match="the Alif SE boots OPENMV_AE3"):
        ak.create(tmp_path / "other", "OPENMV_N6")
    assert ak.read(tmp_path / "none", BOARD) is None
    with pytest.raises(ProjectError, match="project keys rom create -b OPENMV_AE3"):
        ak.require(tmp_path / "none", BOARD)


@pytest.mark.parametrize("edit, why", [
    (lambda d: d.update(scheme="x"), "is not a alif-cc312-rsa3072 key set"),
    (lambda d: d.update(board="OPENMV_N6"), "is not a alif-cc312-rsa3072 key set"),
    (lambda d: d["public"].pop("rot"), "is not a alif-cc312-rsa3072 key set"),
    (lambda d: d.update(certs=[]), "is not a alif-cc312-rsa3072 key set"),
    (lambda d: d["certs"].update(key1="zz"), "non-hexadecimal"),
    (lambda d: d["certs"].update(key1=d["certs"]["key2"]), "key1 is signed by another key"),
    (lambda d: d["public"].update(rot=7), "key1|object has no attribute"),
    (lambda d: d.update(hbk1="00" * 16), "hbk1 does not match its root key"),
])
def test_read_back_checks_the_key_set(keys, edit, why):
    root, _k = keys
    path = ak.table_path(root, BOARD)
    d = json.loads(path.read_text())
    edit(d)
    path.write_text(json.dumps(d))
    with pytest.raises(ProjectError, match=why):
        ak.read(root, BOARD)


def test_a_damaged_key_file_says_so(keys):
    root, _k = keys
    ak.table_path(root, BOARD).write_text("{")
    with pytest.raises(ProjectError, match="OPENMV_AE3.json"):
        ak.read(root, BOARD)


def _toolkit_layout(where: Path, privs: dict, certs: dict, unlock: str | None = "pw",
                    hbk1: bytes | None = None) -> Path:
    """Keys as Alif's toolkit keeps them: encrypted PEMs, their password file, the certs."""
    enc = (serialization.BestAvailableEncryption(unlock.encode()) if unlock
           else serialization.NoEncryption())
    for name, rel in ak.TOOLKIT_KEYS.items():
        (where / rel).parent.mkdir(parents=True, exist_ok=True)
        (where / rel).write_bytes(privs[name].private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, enc))
    if unlock:
        (where / ak.TOOLKIT_UNLOCK).write_text(unlock + "\n")
    for name, rel in ak.TOOLKIT_CERTS.items():
        (where / rel).parent.mkdir(parents=True, exist_ok=True)
        (where / rel).write_bytes(certs[name])
    if hbk1 is not None:
        (where / ak.TOOLKIT_HBK1).write_bytes(hbk1)
    return where


def _chain(privs):
    return {c: ak.key_cert(privs[s], privs[n].public_key()) for c, (s, n) in ak.SIGNS.items()}


def test_import_adopts_the_toolkits_layout(tmp_path, fast):
    privs = dict(zip(ak.KEYS, fast, strict=True))
    src = _toolkit_layout(tmp_path / "tk", privs, _chain(privs), hbk1=ak.hbk(privs["rot"].public_key()))
    root = tmp_path / "proj"
    root.mkdir()
    k = ak.import_keys(root, BOARD, src, None)              # the toolkit's own password file
    assert k.certs["key1"] == (src / "cert/OEMSBKey1.crt").read_bytes()
    assert k.hbk1 == ak.hbk(privs["rot"].public_key())
    assert _private(root, "content").private_numbers() == privs["content"].private_numbers()
    other = tmp_path / "other"
    other.mkdir()
    plain = _toolkit_layout(tmp_path / "plain", privs, _chain(privs), unlock=None)
    assert ak.import_keys(other, BOARD, plain, None).hbk1 == k.hbk1      # unencrypted, no hbk1.bin


def test_import_refusals(tmp_path, fast):
    privs = dict(zip(ak.KEYS, fast, strict=True))
    src = _toolkit_layout(tmp_path / "tk", privs, _chain(privs))
    root = tmp_path / "proj"
    root.mkdir()
    with pytest.raises(ProjectError, match="wrong password"):
        ak.import_keys(root, BOARD, src, "nope")
    (src / ak.TOOLKIT_HBK1).write_bytes(bytes(16))
    with pytest.raises(ProjectError, match="hbk1.bin is not the hash of"):
        ak.import_keys(root, BOARD, src, None)
    (src / ak.TOOLKIT_HBK1).unlink()
    swapped = dict(privs, content=privs["sbkey"])
    _toolkit_layout(src, swapped, _chain(privs))
    with pytest.raises(ProjectError, match="key2 names another key"):
        ak.import_keys(root, BOARD, src, None)
    (src / "cert/OEMSBKey2.crt").unlink()
    with pytest.raises(ProjectError, match="no .*OEMSBKey2.crt"):
        ak.import_keys(root, BOARD, src, None)
    small = _GENERATE(public_exponent=65537, key_size=1024)
    (src / ak.TOOLKIT_KEYS["sbkey"]).write_bytes(small.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.BestAvailableEncryption(b"pw")))
    with pytest.raises(ProjectError, match="is not an RSA-3072 key"):
        ak.import_keys(root, BOARD, src, None)
    with pytest.raises(ProjectError, match="toolkit's layout"):
        ak.import_keys(root, BOARD, tmp_path / "empty", None)
    assert not ak.table_path(root, BOARD).exists()


def _fake_toolkit(where: Path) -> Path:
    """What the copy keeps and drops of a real toolkit: its tools and configs, its sample keys."""
    for rel, data in (("app-gen-toc.py", "#!/usr/bin/env python3\n"), ("utils/cfg/x.cfg", "cfg"),
                      ("utils/key/kce.txt", "0x00,."), ("utils/key/OEMRoT.pem", "SAMPLE"),
                      ("utils/key/OEMSBKey.pem", "SAMPLE"), ("utils/key/OEMSBContent.pem", "SAMPLE"),
                      ("utils/key/oem_keys_pass.pwd", "sample"), ("cert/OEMSBKey1.crt", "SAMPLE"),
                      ("bin/SES.bin", "x" * 100), (".git", "gitdir: x"), ("guide.pdf", "pdf"),
                      ("utils/__pycache__/m.pyc", "c")):
        (where / rel).parent.mkdir(parents=True, exist_ok=True)
        (where / rel).write_text(data)
    return where


def test_toolkit_with_keys_signs_with_the_content_key_alone(tmp_path, keys):
    root, k = keys
    out = ak.toolkit_with_keys(root, BOARD, _fake_toolkit(tmp_path / "tk"), tmp_path / "w" / "toolkit")
    files = sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file())
    assert files == ["app-gen-toc.py", "cert/OEMSBKey1.crt", "cert/OEMSBKey2.crt", "utils/cfg/x.cfg",
                     "utils/key/OEMSBContent.pem", "utils/key/kce.txt", "utils/key/oem_keys_pass.pwd"]
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    key = out / ak.TOOLKIT_KEYS["content"]
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    unlock = (out / ak.TOOLKIT_UNLOCK).read_bytes()
    loaded = serialization.load_pem_private_key(key.read_bytes(), password=unlock)
    assert loaded.public_key().public_numbers() == k.key("content").public_numbers()
    assert (out / "cert/OEMSBKey2.crt").read_bytes() == k.certs["key2"]
    again = ak.toolkit_with_keys(root, BOARD, tmp_path / "tk", tmp_path / "w2" / "toolkit")
    assert (again / ak.TOOLKIT_UNLOCK).read_bytes() != unlock          # one password per copy
    ProjectPaths(root).private_keys_dir.joinpath(ak.private_name(BOARD, "content")).unlink()
    with pytest.raises(ProjectError, match="the key that signs the OPENMV_AE3 TOC"):
        ak.toolkit_with_keys(root, BOARD, tmp_path / "tk", tmp_path / "w3" / "toolkit")


# The tables of two TOCs on the AE3 secure node, as the toolkit wrote them.
NODE_TABLES = {
    ("DEVICE", "HP_BOOT"): "4f454d544f433031200002002000010000000000000000000000000000000000"
        "90f45780f8000000030000000f0000000000050044455649434500000000000090ea57808068000004000000"
        "420000000000000148505f424f4f540000000000022bcbc890ff578090ea578070150000",
    ("DEVICE", "HP_BOOT", "HP_APP", "HE_APP"): "4f454d544f433031200004002000010000000000000000000000"
        "00000000000060fb578078000000030000000f0000000000050044455649434500000000000080ea578080680000"
        "04000000420000000000000148505f424f4f54000000000080f4578000692f0004000000020100000000000148505f"
        "415050000000000000f0f7578070b51300040000000301000000000001"
        "48455f415050000000000000ecf68b9950ff578080ea578080150000"}


@pytest.mark.parametrize("names", NODE_TABLES)
def test_toc_entries_reads_the_nodes_tables(names):
    toc = bytes(8192 - len(NODE_TABLES[names]) // 2) + bytes.fromhex(NODE_TABLES[names])
    entries = ak.toc_entries(toc)
    assert tuple(entries) == names
    assert entries["HP_BOOT"] + 0x8057E000 == (0x8057EA90 if len(names) == 2 else 0x8057EA80)
    assert entries["DEVICE"] + 0x8057E000 == (0x8057F490 if len(names) == 2 else 0x8057FB60)


def test_toc_entries_refuses_what_is_not_a_table():
    toc = bytes(8192 - 112) + bytes.fromhex(NODE_TABLES["DEVICE", "HP_BOOT"])
    at = toc.find(ak.TOC_MAGIC)
    for bad in (bytes(8192), toc[:at + 12]):
        with pytest.raises(ProjectError, match="there is no TOC in the last"):
            ak.toc_entries(bad)
    for bad in (toc[:at + 12] + b"\x30" + toc[at + 13:],           # entries of another size
                toc[:at + 10] + b"\x09" + toc[at + 11:]):           # more entries than there are
        with pytest.raises(ProjectError, match="not one this openmv-ota reads"):
            ak.toc_entries(bad)


def test_check_signed_toc(keys, fast):
    root, k = keys
    content = _private(root, "content")
    image = bytes(range(256)) * 80
    digest = hashlib.sha256(image).digest()
    chain = k.certs["key1"] + k.certs["key2"]
    entries = {"DEVICE": alif_toc.DEVICE, "HP_BOOT": image}
    toc = alif_toc.build(chain, content, entries)
    ak.check_signed_toc(toc, digest, k)
    ak.check_signed_toc(alif_toc.build(chain, content, dict(reversed(entries.items()))), digest, k)

    at = ak.toc_entries(toc)["HP_BOOT"] + len(chain)
    sig_at = at + 476
    for bad, why in (
            (toc.replace(chain, bytes(len(chain))), "DEVICE entry does not carry this project's key certificates"),
            (toc[:at] + b"x" + toc[at + 1:], "HP_BOOT entry has no content certificate after its key"),
            (toc[:sig_at] + bytes([toc[sig_at] ^ 1]) + toc[sig_at + 1:],
             "HP_BOOT entry is not signed by this project's content key"),
            # an unsigned entry is refused wherever it is, the bootloader's or not
            (alif_toc.build(chain, content, entries, unsigned=["DEVICE"]), "DEVICE entry does not carry"),
            (alif_toc.build(chain, content, entries, unsigned=["HP_BOOT"]), "HP_BOOT entry does not carry"),
            (alif_toc.build(chain, content, {**entries, "HP_APP": b"fw"}, unsigned=["HP_APP"]),
             "HP_APP entry does not carry"),
            (alif_toc.build(chain, content, {"DEVICE": b"d"}), "no HP_BOOT entry")):
        with pytest.raises(ProjectError, match=why):
            ak.check_signed_toc(bad, digest, k)
    # an entry that points outside the TOC, and one whose certificates run past its end
    table = toc.find(ak.TOC_MAGIC)
    for addr, why in ((0x80000000, "DEVICE entry does not carry"), (0x8057FFF0, "DEVICE entry does not carry")):
        with pytest.raises(ProjectError, match=why):
            ak.check_signed_toc(toc[:table + 32] + struct.pack("<I", addr) + toc[table + 36:], digest, k)
    with pytest.raises(ProjectError, match="does not name the bootloader"):
        ak.check_signed_toc(toc, hashlib.sha256(image + b"!").digest(), k)
    with pytest.raises(ProjectError, match="does not name the bootloader"):
        ak.check_signed_toc(toc, hashlib.sha256(alif_toc.DEVICE).digest(), k)    # the other entry's image
    with pytest.raises(ProjectError, match="not signed by this project's content key"):
        ak.check_signed_toc(alif_toc.build(chain, fast[0], entries), digest, k)  # the root key


def test_mram_signature_is_the_toolkits(keys):
    """The .sign file the toolkit's app-sign-image writes: compared with two it made on the AE3
    secure node (a 26752-byte bootloader, an 8192-byte padded TOC), which its SE took."""
    root, k = keys
    content = ak.content_key(root, BOARD)
    chain = k.certs["key1"] + k.certs["key2"]
    for size, addr, body_end, cert_end in (
            (26752, 0x80000000, "ffffffff5267020000000000", "0000009080680000"),
            (8192, 0x8057E000, "ffffffff9281000000000000", "00e0579000200000")):
        data = bytes(i % 251 for i in range(size))
        sig = ak.mram_signature(k, content, data, addr)
        assert len(sig) == 2560 and sig.startswith(chain)
        cert = sig[len(chain):]
        assert struct.unpack_from("<4I", cert) == (0x53426363, 0x10000, 0x77, 0x1010F)
        assert cert[16:420] == ak.n_and_np(k.key("content")) and cert[420:432] == bytes(12)
        assert cert[432:464] == hashlib.sha256(data).digest() and cert[464:476].hex() == body_end
        assert ak._verifies(k.key("content"), cert[:476], cert[476:860])
        assert cert[860:].hex() == cert_end + "00" * 12


def test_rom_cli_for_the_ae3(tmp_path, fast, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    assert main(["project", "keys", "rom", "show", "-b", BOARD, str(root)]) == 0
    assert "No Alif secure boot keys for OPENMV_AE3" in capsys.readouterr().out
    assert main(["project", "keys", "rom", "create", "-b", BOARD, str(root)]) == 0
    out = capsys.readouterr().out
    k = ak.read(root, BOARD)
    assert "HBK1 %s" % k.hbk1.hex() in out and "alif-OPENMV_AE3-*.pem" in out
    assert main(["project", "keys", "rom", "show", "-b", BOARD, str(root)]) == 0
    out = capsys.readouterr().out
    assert "HBK1     %s" % k.hbk1.hex() in out
    assert "content  %s" % ak.key_hash(k.key("content")).hex() in out
    privs = dict(zip(ak.KEYS, fast, strict=True))
    src = _toolkit_layout(tmp_path / "tk", privs, _chain(privs))
    pw = tmp_path / "pw.txt"
    pw.write_text("pw\n")
    other = tmp_path / "other"
    other.mkdir()
    assert main(["project", "keys", "rom", "import", "-b", BOARD, "--from", str(src),
                 "--password-file", str(pw), str(other)]) == 0
    assert "Alif secure boot keys for OPENMV_AE3 imported" in capsys.readouterr().out


def test_the_key_backup_gives_the_alif_keys_back(keys):
    """The Alif root key's hash is burned into the chip: the key backup holds the three keys,
    and a restore writes them back, each checked against the public key the table records."""
    from openmv_ota.project import project as proj
    from tests.conftest import TEST_KEY_PASSPHRASE

    root, _ = keys
    private = ProjectPaths(root).private_keys_dir
    names = [ak.private_name(BOARD, n) for n in ak.KEYS]
    pems = {n: (private / n).read_bytes() for n in names}
    blob = proj.backup_private_keys(root).read_bytes()
    for n in names:
        (private / n).unlink()
    restored, skipped = proj.restore_private_keys(root, blob, lambda: TEST_KEY_PASSPHRASE)
    assert set(names) <= set(restored) and skipped == []
    assert {n: (private / n).read_bytes() for n in names} == pems


# Alif's own sample provisioning package (the toolkit's build/assets-app-cfg.bin, from its
# app-assets-gen with TEST_MODE on): the format the SE takes, byte for byte.
_SAMPLE_PACKAGE = bytes.fromhex(
    "4150504153534554" "0100" "b962" "02000000"
    "74be63bbfbc365ffbcd59dd4fc44b94e" "17466c9f7c5a52471fbea0585519fb66" + "00" * 48
    + "3a9ede51a0fd2fe7559a32b2b1765732" + "00" * 48)


def test_the_provisioning_package_is_the_toolkits():
    hbk1, kcp, kce = _SAMPLE_PACKAGE[16:32], _SAMPLE_PACKAGE[32:48], _SAMPLE_PACKAGE[96:112]
    assert ak.provision_package(hbk1, kcp, kce, test=True) == _SAMPLE_PACKAGE
    real = ak.provision_package(hbk1, kcp, kce, test=False)
    assert real[12:16] == bytes(4) and sum(struct.unpack("<80H", real)) & 0xFFFF == 0
    with pytest.raises(ProjectError, match="16 bytes each"):
        ak.provision_package(hbk1[:15], kcp, kce, test=True)


def test_the_oem_assets_come_with_the_keys_and_back_from_the_backup(keys):
    from openmv_ota.project import project as proj
    from tests.conftest import TEST_KEY_PASSPHRASE

    root, _ = keys
    got, made = ak.assets(root, BOARD)
    assert not made and set(got) == set(ak.ASSETS) and got["kcp"] != got["kce"]
    assert all(len(v) == ak.ASSET_BYTES for v in got.values())
    path = ProjectPaths(root).private_keys_dir / ak.assets_name(BOARD)
    assert got["kcp"].hex() not in path.read_bytes().hex()           # sealed, not in the clear
    blob = proj.backup_private_keys(root).read_bytes()
    path.unlink()
    with pytest.raises(ProjectError, match="no Alif OEM assets"):
        ak.assets(root, BOARD)
    restored, _ = proj.restore_private_keys(root, blob, lambda: TEST_KEY_PASSPHRASE)
    assert ak.assets_name(BOARD) in restored and ak.assets(root, BOARD) == (got, False)
    with pytest.raises(ProjectError, match="did not open"):
        ak.read_assets(path.read_bytes(), "another passphrase")


def test_keys_from_before_the_assets_get_them_at_a_rehearsal(keys):
    root, _ = keys
    (ProjectPaths(root).private_keys_dir / ak.assets_name(BOARD)).unlink()
    made, fresh = ak.assets(root, BOARD, create=True)
    assert fresh and ak.assets(root, BOARD) == (made, False)


def test_import_adopts_the_toolkits_oem_assets(tmp_path, fast):
    privs = dict(zip(ak.KEYS, fast, strict=True))
    src = _toolkit_layout(tmp_path / "tk", privs, _chain(privs))
    (src / ak.TOOLKIT_ASSETS["kcp"]).write_bytes(b"\x0c" * 16)
    (src / ak.TOOLKIT_ASSETS["kce"]).write_bytes(b"\x0e" * 16)
    root = tmp_path / "proj"
    root.mkdir()
    ak.import_keys(root, BOARD, src, None)
    assert ak.assets(root, BOARD) == ({"kcp": b"\x0c" * 16, "kce": b"\x0e" * 16}, False)
    (src / ak.TOOLKIT_ASSETS["kce"]).write_bytes(b"\x0e" * 15)
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(ProjectError, match="is not 16 bytes"):
        ak.import_keys(other, BOARD, src, None)


def test_an_asset_file_of_the_wrong_size_is_refused():
    import json as _json
    from openmv_ota.project.payload_keys import seal
    blob = seal(_json.dumps({"kcp": "11" * 15, "kce": "22" * 16}).encode(), "pw", ak.ASSETS_MAGIC)
    with pytest.raises(ProjectError, match="wrong size"):
        ak.read_assets(blob, "pw")
