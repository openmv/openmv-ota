"""The Alif Ensemble's secure boot keys: the RSA-3072 chain its Secure Enclave checks the TOC
against.

The AE3's Secure Enclave (SE) boots what the application TOC (ATOC, the last 8 KiB of MRAM)
lists, and checks a signed entry through a chain of three RSA-3072 keys (Arm CryptoCell-312
certificates, as Alif's Security Toolkit makes them):

* the OEM root key (``rot``), whose hash HBK1 provisioning burns into the chip;
* the key certificate Key1, by the root key, naming the OEM secure boot key (``sbkey``);
* the key certificate Key2, by that key, naming the content key (``content``);
* and one content certificate per image, by the content key, holding the image's SHA-256,
  which the TOC carries next to Key1 and Key2.

HBK1 is SHA-256 over the root key's modulus and its Barrett constant, cut to 128 bits. Until
it is burned (and the part moves from the DM to the SE life cycle) the SE checks a signed
entry's chain and image hash, but not that the chain starts at this project's root: measured
on the AE3 secure node, a TOC signing the bootloader with that node's keys booted, and the
same TOC signed over a bootloader one byte different booted nothing. The SE life cycle also
closes the debug port, so it is the last step a chip takes.

As for the N6 (``secure_boot``) and the RT1062 (``hab_keys``), the keys are made once per
project and never change after a chip is provisioned with them: ``keys/secure_boot/<board>.json``
holds the public half -- the three public keys, Key1 and Key2 (committed) -- and
``keys/private/alif-<board>-<name>.pem`` the private keys, encrypted under the project
passphrase and in the key backup. Only the content key signs a build; the root key and the
secure boot key sign the two key certificates once.

Provisioning burns HBK1 into the chip's OTP with two more of the project's: the OEM keys Kcp
(asset provisioning) and Kce (code encryption), sixteen random bytes each, which nothing here
uses yet but which the chip keeps for good. They are made with the keys and kept beside them,
under the project passphrase, as ``keys/private/alif-<board>-assets.bin`` (and in the key
backup): :func:`assets`. :func:`provision_package` is what goes to the SE (``flash lockdown``).

The certificate layout and the signature (RSASSA-PSS, SHA-256, 32-byte salt, stored byte-
reversed) are what the toolkit's ``utils/common`` writes; :func:`check_key_cert` checks the
toolkit's own certificates, and every signing build checks the TOC it made with them.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import struct
from dataclasses import dataclass
from pathlib import Path

from .errors import ProjectError

SCHEMA = 1
SCHEME = "alif-cc312-rsa3072"
BOARDS = ("OPENMV_AE3",)
KEY_BITS = 3072
KEY_BYTES = KEY_BITS // 8
NP_BYTES = 20
NP_SHIFT = KEY_BITS + 64 + 8 - 1      # the toolkit's SNP: modulus + PKA word + extra bits - 1
SALT = 32
KEY_CERT_TOKEN = 0x53426B63           # "ckBS"
CONTENT_CERT_TOKEN = 0x53426363       # "ccBS"
CERT_VERSION = 0x00010000
KEY_CERT_SIGNED = 456                 # header, N, Np, NV counter, the next key's hash
KEY_CERT_SIZE = KEY_CERT_SIGNED + KEY_BYTES
CONTENT_CERT_SIGNED = 476             # header, N, Np, the image's hash, load address and size
CONTENT_CERT_FLAGS = 0x0001010F       # one image, verified where it is
SE_MRAM_OFFSET = 0x10000000           # where the SE sees the MRAM, past where the cores do
HBK_ID = 1                            # HBK1: the OEM's root, in the chip's OTP
KEYS = ("rot", "sbkey", "content")
CERTS = ("key1", "key2")
SIGNS = {"key1": ("rot", "sbkey"), "key2": ("sbkey", "content")}   # cert -> (signer, named)

# Alif's Security Toolkit layout (and openmv-hil's secure export): where its tools read each file.
TOOLKIT_KEYS = {"rot": "utils/key/OEMRoT.pem", "sbkey": "utils/key/OEMSBKey.pem",
                "content": "utils/key/OEMSBContent.pem"}
TOOLKIT_CERTS = {"key1": "cert/OEMSBKey1.crt", "key2": "cert/OEMSBKey2.crt"}
TOOLKIT_UNLOCK = "utils/key/oem_keys_pass.pwd"     # the file the toolkit reads its keys' password from
TOOLKIT_HBK1 = "utils/key/hbk1.bin"
TOOLKIT_ASSETS = {"kcp": "utils/key/oem_prov_asset.bin", "kce": "utils/key/oem_enc_asset.bin"}

ASSETS = ("kcp", "kce")                # the OEM keys provisioning burns beside HBK1
ASSET_BYTES = 16
ASSETS_MAGIC = b"OMVAA1"
# The SE's provisioning package (the toolkit's app-assets-gen, the "APP" assets): magic,
# version 1, a 16-bit checksum making the package's 16-bit words sum to zero, the flags, then
# HBK1, Kcp and Kce at fixed places. TEST_MODE: the SE checks the package and burns nothing.
PACKAGE_MAGIC = b"APPASSET"
PACKAGE_SIZE = 160
PACKAGE_TEST_MODE = 1 << 1
PACKAGE_HBK1, PACKAGE_KCP, PACKAGE_KCE = 16, 32, 96


def is_alif_board(board: str) -> bool:
    return board in BOARDS


def _public(pem: str):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    try:
        key = serialization.load_pem_public_key(pem.encode())
    except ValueError:
        raise ProjectError("not a PEM public key") from None
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size != KEY_BITS:
        raise ProjectError("not an RSA-%d public key" % KEY_BITS)
    return key


def n_and_np(public_key) -> bytes:
    """The key as CryptoCell-312 takes it: the modulus and its Barrett constant, big-endian."""
    n = public_key.public_numbers().n
    return n.to_bytes(KEY_BYTES, "big") + ((1 << NP_SHIFT) // n).to_bytes(NP_BYTES, "big")


def key_hash(public_key) -> bytes:
    """SHA-256 of the key as CryptoCell-312 takes it: what a key certificate names."""
    return hashlib.sha256(n_and_np(public_key)).digest()


def hbk(public_key) -> bytes:
    """The truncated hash a chip's OTP holds for a root key (HBK0, HBK1)."""
    return key_hash(public_key)[:16]


def _sign(private_key, data: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, utils
    sig = private_key.sign(hashlib.sha256(data).digest(),
                           padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=SALT),
                           utils.Prehashed(hashes.SHA256()))
    return sig[::-1]


def _verifies(public_key, data: bytes, sig: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, utils
    try:
        public_key.verify(sig[::-1], hashlib.sha256(data).digest(),
                          padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=SALT),
                          utils.Prehashed(hashes.SHA256()))
    except InvalidSignature:
        return False
    return True


def key_cert(signer, named_public) -> bytes:
    """A key certificate: ``signer`` (a private key) vouches for ``named_public``."""
    body = (struct.pack("<IIII", KEY_CERT_TOKEN, CERT_VERSION, KEY_CERT_SIGNED // 4, HBK_ID)
            + n_and_np(signer.public_key()) + struct.pack("<I", 0) + key_hash(named_public))
    return body + _sign(signer, body)


def check_key_cert(cert: bytes, signer_public, named_public, what: str) -> None:
    """Refuse a key certificate that is not ``signer_public`` vouching for ``named_public``."""
    if (len(cert) != KEY_CERT_SIZE
            or struct.unpack_from("<III", cert) != (KEY_CERT_TOKEN, CERT_VERSION, KEY_CERT_SIGNED // 4)):
        raise ProjectError("%s is not a CryptoCell-312 key certificate" % what)
    if cert[16:16 + KEY_BYTES + NP_BYTES] != n_and_np(signer_public):
        raise ProjectError("%s is signed by another key" % what)
    if cert[KEY_CERT_SIGNED - 32:KEY_CERT_SIGNED] != key_hash(named_public):
        raise ProjectError("%s names another key" % what)
    if not _verifies(signer_public, cert[:KEY_CERT_SIGNED], cert[KEY_CERT_SIGNED:]):
        raise ProjectError("%s: the signature does not verify" % what)


@dataclass
class AlifKeys:
    board: str
    scheme: str
    public: dict[str, str]             # rot / sbkey / content -> PEM
    certs: dict[str, bytes]            # key1 / key2 -> the certificate

    def key(self, name: str):
        return _public(self.public[name])

    @property
    def hbk1(self) -> bytes:
        return hbk(self.key("rot"))

    def check(self) -> None:
        """Refuse a key set whose certificates do not chain its keys."""
        for cert, (signer, named) in SIGNS.items():
            check_key_cert(self.certs[cert], self.key(signer), self.key(named), cert)

    def to_dict(self) -> dict:
        return {"schema": SCHEMA, "board": self.board, "scheme": self.scheme,
                "public": self.public, "certs": {k: v.hex() for k, v in self.certs.items()},
                "hbk1": self.hbk1.hex()}


def table_path(root: Path, board: str) -> Path:
    return Path(root) / "keys" / "secure_boot" / ("%s.json" % board)


def private_name(board: str, name: str) -> str:
    return "alif-%s-%s.pem" % (board, name)


def read(root: Path, board: str) -> AlifKeys | None:
    """The board's keys, or None when the project has none."""
    path = table_path(root, board)
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ProjectError("%s: %s" % (path, e)) from None
    public, certs = d.get("public"), d.get("certs")
    if (d.get("schema") != SCHEMA or d.get("board") != board or d.get("scheme") != SCHEME
            or not isinstance(public, dict) or set(public) != set(KEYS)
            or not isinstance(certs, dict) or set(certs) != set(CERTS)):
        raise ProjectError("%s is not a %s key set for %s" % (path, SCHEME, board))
    try:
        keys = AlifKeys(board, SCHEME, dict(public), {k: bytes.fromhex(v) for k, v in certs.items()})
        keys.check()
    except (ValueError, TypeError, AttributeError, ProjectError) as e:
        raise ProjectError("%s: %s" % (path, e)) from None
    if d.get("hbk1") != keys.hbk1.hex():
        raise ProjectError("%s: hbk1 does not match its root key" % path)
    return keys


def _check_board(root: Path, board: str) -> Path:
    if board not in BOARDS:
        raise ProjectError("%s has no Alif secure boot keys: the Alif SE boots %s"
                           % (board, ", ".join(BOARDS)))
    path = table_path(root, board)
    if path.exists():
        raise ProjectError("%s already exists: a chip provisioned with those keys trusts them for "
                           "good, so they are never made again" % path)
    return path


def _keep(root: Path, board: str, path: Path, privs: dict, certs: dict[str, bytes],
          key_passphrase_file) -> AlifKeys:
    """Store the private keys under the project passphrase and the public half in ``path``."""
    from cryptography.hazmat.primitives import serialization

    from openmv_ota.ota.keys import private_key_pem, write_private

    from . import passphrase as passphrase_mod
    from .project import ProjectPaths

    public = {n: privs[n].public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        for n in KEYS}
    keys = AlifKeys(board, SCHEME, public, certs)
    keys.check()
    phrase, _ = passphrase_mod.resolve_passphrase(root, passphrase_file=key_passphrase_file)
    private_dir = ProjectPaths(root).private_keys_dir
    private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in KEYS:
        write_private(private_dir / private_name(board, name), private_key_pem(privs[name], phrase))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(keys.to_dict(), indent=2) + "\n", encoding="utf-8")
    return keys


def create(root: Path, board: str, *, key_passphrase_file=None) -> AlifKeys:
    """Make the board's three keys and the two key certificates, and keep them. Refused when
    the project has keys."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    path = _check_board(root, board)
    privs = {n: rsa.generate_private_key(public_exponent=65537, key_size=KEY_BITS) for n in KEYS}
    certs = {c: key_cert(privs[s], privs[n].public_key()) for c, (s, n) in SIGNS.items()}
    keys = _keep(root, board, path, privs, certs, key_passphrase_file)
    _write_assets(root, board, {n: secrets.token_bytes(ASSET_BYTES) for n in ASSETS},
                  key_passphrase_file)
    return keys


def import_keys(root: Path, board: str, source: Path, password: str | None, *,
                key_passphrase_file=None) -> AlifKeys:
    """Adopt keys made with Alif's toolkit, laid out as it keeps them under ``source``
    (``utils/key/``, ``cert/``). The private keys open with ``password``, or with the
    toolkit's own password file beside them. Refused like ``create``."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    path = _check_board(root, board)
    source = Path(source)
    if password is None:
        try:
            password = (source / TOOLKIT_UNLOCK).read_text(encoding="utf-8").strip()
        except OSError:
            password = None
    privs = {}
    for name, rel in TOOLKIT_KEYS.items():
        f = source / rel
        try:
            key = serialization.load_pem_private_key(
                f.read_bytes(), password=password.encode() if password else None)
        except OSError:
            raise ProjectError("no %s: Alif keys are the toolkit's layout (utils/key/, cert/)"
                               % f) from None
        except (ValueError, TypeError) as e:
            raise ProjectError("%s: %s (wrong password?)" % (f, e)) from None
        if not isinstance(key, rsa.RSAPrivateKey) or key.key_size != KEY_BITS:
            raise ProjectError("%s is not an RSA-%d key" % (f, KEY_BITS))
        privs[name] = key
    certs = {}
    for name, rel in TOOLKIT_CERTS.items():
        try:
            certs[name] = (source / rel).read_bytes()
        except OSError:
            raise ProjectError("no %s" % (source / rel)) from None
    try:
        recorded = (source / TOOLKIT_HBK1).read_bytes()
    except OSError:
        recorded = None
    if recorded is not None and recorded != hbk(privs["rot"].public_key()):
        raise ProjectError("%s is not the hash of %s" % (source / TOOLKIT_HBK1,
                                                         source / TOOLKIT_KEYS["rot"]))
    found = {n: source / rel for n, rel in TOOLKIT_ASSETS.items() if (source / rel).is_file()}
    adopted = {n: f.read_bytes() for n, f in found.items()}
    if any(len(v) != ASSET_BYTES for v in adopted.values()):
        raise ProjectError("an Alif OEM asset in %s is not %d bytes" % (source, ASSET_BYTES))
    keys = _keep(root, board, path, privs, certs, key_passphrase_file)
    if len(adopted) == len(ASSETS):          # a chip may have been provisioned with these
        _write_assets(root, board, adopted, key_passphrase_file)
    return keys


def assets_name(board: str) -> str:
    return "alif-%s-assets.bin" % board


def _write_assets(root: Path, board: str, assets: dict[str, bytes], key_passphrase_file) -> None:
    from openmv_ota.ota.keys import write_private

    from . import passphrase as passphrase_mod
    from .payload_keys import seal
    from .project import ProjectPaths

    phrase, _ = passphrase_mod.resolve_passphrase(root, passphrase_file=key_passphrase_file)
    private_dir = ProjectPaths(root).private_keys_dir
    private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    body = json.dumps({n: assets[n].hex() for n in ASSETS}).encode("utf-8")
    write_private(private_dir / assets_name(board), seal(body, phrase, ASSETS_MAGIC))


def read_assets(blob: bytes, passphrase: str) -> dict[str, bytes]:
    """The OEM assets out of their file's bytes; ``ProjectError`` when they do not open."""
    from .payload_keys import unseal

    body = unseal(blob, passphrase, ASSETS_MAGIC, "Alif OEM asset file")
    d = json.loads(body)
    out = {n: bytes.fromhex(d[n]) for n in ASSETS}
    if any(len(v) != ASSET_BYTES for v in out.values()):
        raise ProjectError("the Alif OEM asset file holds keys of the wrong size")
    return out


def assets(root: Path, board: str, *, key_passphrase_file=None,
           create: bool = False) -> tuple[dict[str, bytes], bool]:
    """``(assets, made)``: the board's OEM assets (Kcp, Kce). A project whose keys came before
    them gets them made here when ``create`` (``made`` True: back them up); else
    ``ProjectError``."""
    from . import passphrase as passphrase_mod
    from .project import ProjectPaths

    require(root, board)
    path = ProjectPaths(root).private_keys_dir / assets_name(board)
    phrase, _ = passphrase_mod.resolve_passphrase(root, passphrase_file=key_passphrase_file)
    if path.is_file():
        return read_assets(path.read_bytes(), phrase), False
    if not create:
        raise ProjectError("%s: no Alif OEM assets (Kcp, Kce) for %s: `flash lockdown --step "
                           "rehearse` makes them" % (path, board))
    made = {n: secrets.token_bytes(ASSET_BYTES) for n in ASSETS}
    _write_assets(root, board, made, key_passphrase_file)
    return made, True


def provision_package(hbk1: bytes, kcp: bytes, kce: bytes, *, test: bool) -> bytes:
    """The package the SE burns (``test``: checks only): HBK1 and the OEM keys, as the toolkit's
    app-assets-gen lays them out."""
    if not (len(hbk1) == len(kcp) == len(kce) == ASSET_BYTES):
        raise ProjectError("HBK1, Kcp and Kce are 16 bytes each")
    d = bytearray(PACKAGE_SIZE)
    d[:8] = PACKAGE_MAGIC
    struct.pack_into("<HHI", d, 8, 1, 0, PACKAGE_TEST_MODE if test else 0)
    d[PACKAGE_HBK1:PACKAGE_HBK1 + 16] = hbk1
    d[PACKAGE_KCP:PACKAGE_KCP + 16] = kcp
    d[PACKAGE_KCE:PACKAGE_KCE + 16] = kce
    struct.pack_into("<H", d, 10, -sum(struct.unpack("<80H", d)) & 0xFFFF)
    return bytes(d)


def require(root: Path, board: str) -> AlifKeys:
    keys = read(root, board)
    if keys is None:
        raise ProjectError("no %s: `openmv-ota project keys rom create -b %s` makes it"
                           % (table_path(root, board), board))
    return keys


def content_key(root: Path, board: str, *, key_passphrase_file=None):
    """The project's content key (private): what signs the TOC, and a write to the MRAM."""
    from openmv_ota.ota.keys import load_private_key_pem

    from . import passphrase as passphrase_mod
    from .project import ProjectPaths

    phrase, _ = passphrase_mod.resolve_passphrase(root, passphrase_file=key_passphrase_file)
    pem = ProjectPaths(root).private_keys_dir / private_name(board, "content")
    try:
        return load_private_key_pem(pem.read_bytes(), phrase)
    except OSError:
        raise ProjectError("no %s: the key that signs the %s TOC" % (pem, board)) from None


def mram_signature(keys: AlifKeys, content, data: bytes, addr: int) -> bytes:
    """What the SE wants before it writes ``data`` to the MRAM at ``addr`` over its SE-UART: the
    toolkit's ``<image>.sign``, which ``app-write-mram -a`` sends. Key1, Key2, and a content
    certificate by ``content`` (the private key); a chip that is not provisioned checks them
    when they are sent, a provisioned one writes nothing without them."""
    body = (struct.pack("<4I", CONTENT_CERT_TOKEN, CERT_VERSION, CONTENT_CERT_SIGNED // 4,
                        CONTENT_CERT_FLAGS)
            + n_and_np(content.public_key()) + bytes(12) + hashlib.sha256(data).digest()
            # no load address; and the size the way the toolkit has it, its decimal digits as hex
            + struct.pack("<III", 0xFFFFFFFF, int(str(len(data)), 16), 0))
    return (keys.certs["key1"] + keys.certs["key2"] + body + _sign(content, body)
            + struct.pack("<II", addr + SE_MRAM_OFFSET, len(data)) + bytes(12))


def toolkit_with_keys(root: Path, board: str, toolkit: Path, dest: Path, *,
                      key_passphrase_file=None) -> Path:
    """A copy of Alif's toolkit at ``dest`` that signs with this project's keys: the content
    key, under a password made for this one copy, and the two key certificates where the
    toolkit reads them. Nothing else of the project's goes in, and the sample keys the toolkit
    ships are taken out. ``dest`` is made private (0700); the caller removes it."""
    from cryptography.hazmat.primitives import serialization

    keys = require(root, board)
    content = content_key(root, board, key_passphrase_file=key_passphrase_file)
    shutil.copytree(toolkit, dest, ignore=shutil.ignore_patterns(
        ".git", "__pycache__", "*.pdf", "bin"))
    os.chmod(dest, 0o700)
    for rel in (*TOOLKIT_KEYS.values(), TOOLKIT_UNLOCK):
        (dest / rel).unlink(missing_ok=True)
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
    one_use = secrets.token_hex(24)
    _write_owner_only(dest / TOOLKIT_KEYS["content"], content.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(one_use.encode())))
    _write_owner_only(dest / TOOLKIT_UNLOCK, one_use.encode())
    for name, rel in TOOLKIT_CERTS.items():
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        (dest / rel).write_bytes(keys.certs[name])
    return dest


def _write_owner_only(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


TOC_MAGIC = b"OEMTOC01"
TOC_END = 0x80580000                  # the end of the OEM MRAM: the TOC is the last thing in it
TOC_ENTRY = 0x20


def toc_entries(toc: bytes) -> dict[str, int]:
    """The entry table of a TOC that ends at TOC_END: where each entry's object (its
    certificates, and the device config's data) starts in ``toc``, by the entry's name."""
    at = toc.rfind(TOC_MAGIC)
    if at < 0 or len(toc) < at + TOC_ENTRY:
        raise ProjectError("there is no TOC in the last %d bytes of the MRAM" % len(toc))
    head, count, size = struct.unpack_from("<HHH", toc, at + len(TOC_MAGIC))
    out = {}
    for i in range(count):
        e = toc[at + head + i * size:][:TOC_ENTRY]
        if size != TOC_ENTRY or len(e) != TOC_ENTRY:
            raise ProjectError("the TOC's entry table is not one this openmv-ota reads")
        name = e[20:32].rstrip(b"\0").decode("ascii", "replace")
        out[name] = struct.unpack_from("<I", e)[0] - (TOC_END - len(toc))
    return out


def check_signed_toc(toc: bytes, image_sha256: bytes, keys: AlifKeys) -> None:
    """Refuse a TOC that ``keys`` do not sign whole, or whose bootloader is not the image with
    this SHA-256. Every entry starts with Key1 and Key2 as the project keeps them, then a content
    certificate by the content key. One entry left unsigned is enough to refuse it: a
    provisioned SE runs signed entries only, and one it leaves out takes with it what it
    configures (the DEVICE entry's firewall rules, without which no core reaches its memory)."""
    entries = toc_entries(toc)
    if "HP_BOOT" not in entries:
        raise ProjectError("the TOC has no HP_BOOT entry")
    certs = {name: _content_cert(toc, at, name, keys) for name, at in entries.items()}
    if image_sha256 not in certs["HP_BOOT"]:
        raise ProjectError("the TOC's content certificate does not name the bootloader")


def _content_cert(toc: bytes, at: int, name: str, keys: AlifKeys) -> bytes:
    """The signed part of the content certificate of the TOC entry whose object is at ``at``."""
    chain = keys.certs["key1"] + keys.certs["key2"]
    if at < 0 or toc[at:at + len(chain)] != chain:
        raise ProjectError("the TOC's %s entry does not carry this project's key certificates" % name)
    cc = at + len(chain)
    if len(toc) < cc + 16 or struct.unpack_from("<II", toc, cc) != (CONTENT_CERT_TOKEN, CERT_VERSION):
        raise ProjectError("the TOC's %s entry has no content certificate after its key "
                           "certificates" % name)
    signed = struct.unpack_from("<I", toc, cc + 8)[0] * 4
    body, sig = toc[cc:cc + signed], toc[cc + signed:cc + signed + KEY_BYTES]
    content = keys.key("content")
    if (len(body) != signed or len(sig) != KEY_BYTES
            or body[16:16 + KEY_BYTES + NP_BYTES] != n_and_np(content)
            or not _verifies(content, body, sig)):
        raise ProjectError("the TOC's %s entry is not signed by this project's content key" % name)
    return body
