"""The i.MX RT boot ROM's keys: the HAB PKI a fused chip checks the bootloader against.

The RT1062's ROM checks the bootloader with HAB (High Assurance Boot v4): RSA signatures in a
CSF appended to the image, by keys certified under one of four super root keys (SRKs). The
SHA-256 of the four SRKs' table goes into fuse words 0x18-0x1F, and once HAB is closed
(SEC_CONFIG[1]) the ROM runs only a bootloader whose CSF verifies against them. So, as for the
N6 (``secure_boot``), the PKI is made once per project and never changes after a chip is fused
with it: ``keys/secure_boot/<board>.json`` holds its public half -- the SRK table and every
certificate (committed) -- and ``keys/private/hab-<board>-<name>.pem`` the private keys,
encrypted under the project passphrase and in the key backup.

The tree is NXP's own (``nxpcrypto pki-tree hab -k rsa2048 -n 4 -ca``, from the SDK's SPSDK):
a CA over SRK0-3, each SRK over one CSF key and one image key. Only SRK 0 signs; revoking
SRK 0 (SRK_REVOKE fuses) moves signing to SRK 1, and so on.

How SRK 0 signs depends on its entry in the table, whose CA flag HAB honours: a CA SRK may
vouch for its CSF and image keys (Install CSFK, Install Key), a non-CA SRK only signs itself
(fast authentication, Install NOCAK: the CSF and the image are signed with the SRK's own key).
nxpcrypto's SRK certificates say CA:TRUE but carry no keyUsage extension, and SPSDK sets the
table's CA flag from keyUsage alone, so a tree it makes has non-CA SRKs: measured on the
RT1062 secure node, a CSF key installed under such an SRK is refused (HAB_INV_KEY) and nothing
is authenticated, while fast authentication passes with no event. The flag is part of what
the fuses hash, so the table stays as it is and the signing follows it (:func:`srk_is_ca`).

The SRK hash is SHA-256 over the four entries' SHA-256s, and fuse word 0x18 + i holds bytes
4i..4i+3 of it as a little-endian word: SPSDK's ``SrkTable.get_fuse``, which NXP's tools burn.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .errors import ProjectError

SCHEMA = 1
SCHEME = "imxrt-hab4-rsa2048"
FAMILIES = {"OPENMV_RT1060": "mimxrt1060"}     # board -> SPSDK family
SRK_COUNT = 4
ACTIVE = 0
OTP_SRK_HASH = 0x18
TABLE_TAG = 0xD7
ENTRY_TAG = 0xE1



def _tree_layout(kind: str, suffix: str) -> dict[str, str]:
    """name -> path in nxpcrypto's tree (and openmv-hil's secure export) of each cert or key."""
    out = {"ca": "%s/CA0_rsa2048_ca_%s.pem" % (kind, suffix)}
    for i in range(SRK_COUNT):
        out["srk%d" % i] = "%s/SRK%d_rsa2048_ca_%s.pem" % (kind, i, suffix)
        out["csf%d" % i] = "%s/CSF%d_0_rsa2048_%s.pem" % (kind, i, suffix)
        out["img%d" % i] = "%s/IMG%d_0_rsa2048_%s.pem" % (kind, i, suffix)
    return out


CERTS = _tree_layout("crts", "cert")
KEYS = _tree_layout("keys", "key")


def is_hab_board(board: str) -> bool:
    return board in FAMILIES


@dataclass
class HabKeys:
    board: str
    scheme: str
    srk_table: bytes                   # the table HAB installs (InstallSRK), as nxpcrypto exports it
    certs: dict[str, str]              # name -> PEM

    @property
    def entries(self) -> list[bytes]:
        return table_entries(self.srk_table)

    @property
    def hashes(self) -> list[bytes]:
        return [hashlib.sha256(e).digest() for e in self.entries]

    def srk_is_ca(self, index: int) -> bool:
        """Whether the table marks SRK ``index`` a CA (its entry's flag byte, 0x80)."""
        return bool(self.entries[index][7] & 0x80)

    @property
    def srk_hash(self) -> bytes:
        return hashlib.sha256(b"".join(self.hashes)).digest()

    @property
    def otp(self) -> dict[int, int]:
        h = self.srk_hash
        return {OTP_SRK_HASH + i: struct.unpack_from("<I", h, 4 * i)[0] for i in range(8)}

    def to_dict(self) -> dict:
        return {"schema": SCHEMA, "board": self.board, "scheme": self.scheme, "active": ACTIVE,
                "srk_table": self.srk_table.hex(), "certs": self.certs,
                "srk_hash": self.srk_hash.hex(),
                "otp": {"0x%02x" % w: "0x%08x" % v for w, v in self.otp.items()}}


def table_entries(table: bytes) -> list[bytes]:
    """The SRK table's entries; ProjectError for anything but a HAB table of SRK_COUNT keys."""
    if len(table) < 4 or table[0] != TABLE_TAG or struct.unpack_from(">H", table, 1)[0] != len(table):
        raise ProjectError("not a HAB SRK table")
    entries, off = [], 4
    while off < len(table):
        if off + 3 > len(table) or table[off] != ENTRY_TAG:
            raise ProjectError("a HAB SRK table entry is damaged")
        n = struct.unpack_from(">H", table, off + 1)[0]
        if n < 4 or off + n > len(table):
            raise ProjectError("a HAB SRK table entry is damaged")
        entries.append(table[off:off + n])
        off += n
    if len(entries) != SRK_COUNT:
        raise ProjectError("a HAB SRK table holds %d keys, not %d" % (len(entries), SRK_COUNT))
    return entries


def table_path(root: Path, board: str) -> Path:
    return Path(root) / "keys" / "secure_boot" / ("%s.json" % board)


def private_name(board: str, name: str) -> str:
    return "hab-%s-%s.pem" % (board, name)


def read(root: Path, board: str) -> HabKeys | None:
    """The board's HAB keys, or None when the project has none."""
    path = table_path(root, board)
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ProjectError("%s: %s" % (path, e)) from None
    certs = d.get("certs")
    if (d.get("schema") != SCHEMA or d.get("board") != board or d.get("scheme") != SCHEME
            or not isinstance(certs, dict) or set(certs) != set(CERTS)):
        raise ProjectError("%s is not a %s key set for %s" % (path, SCHEME, board))
    try:
        t = HabKeys(board, SCHEME, bytes.fromhex(d.get("srk_table", "")), dict(certs))
        digest = t.srk_hash
    except ValueError:
        raise ProjectError("%s: srk_table is not hex" % path) from None
    if d.get("srk_hash") != digest.hex():
        raise ProjectError("%s: srk_hash does not match its table" % path)
    return t


def _check_board(root: Path, board: str) -> Path:
    if board not in FAMILIES:
        raise ProjectError("%s has no HAB keys: HAB is the boot ROM of %s"
                           % (board, ", ".join(sorted(FAMILIES))))
    path = table_path(root, board)
    if path.exists():
        raise ProjectError("%s already exists: a chip fused with those keys trusts them for good, "
                           "so they are never made again" % path)
    return path


def _private_dir():
    d = Path(tempfile.mkdtemp(prefix="openmv-ota-hab-"))
    os.chmod(d, 0o700)
    return d


def _run(argv: list[str], what: str, *, redact: str | None = None,
         env: dict | None = None) -> None:
    try:
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           env=env)
    except FileNotFoundError:
        raise ProjectError("%s needs %s (the SDK's SPSDK)" % (what, argv[0])) from None
    if r.returncode != 0:
        out = (r.stdout + r.stderr)
        if redact:
            out = out.replace(redact, "<password>")
        raise ProjectError("%s failed (%s): %s" % (what, Path(argv[0]).name,
                                                    " / ".join(out.strip().splitlines()[-4:])))


def export_table(tree: Path, board: str, nxpcrypto: str) -> bytes:
    """The SRK table of the PKI in ``tree`` (nxpcrypto's layout), as nxpcrypto exports it."""
    out = tree / "srk_table.bin"
    keys = [a for i in range(SRK_COUNT) for a in ("-k", str(tree / CERTS["srk%d" % i]))]
    _run([nxpcrypto, "rot", "export", "-f", FAMILIES[board], *keys, "-o", str(out)],
         "exporting the HAB SRK table")
    return out.read_bytes()


def _adopt(root: Path, board: str, path: Path, tree: Path, password: str | None, nxpcrypto: str,
           key_passphrase_file) -> HabKeys:
    """Read the PKI in ``tree``, store its private keys under the project passphrase and its
    public half in ``path``."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from openmv_ota.ota.keys import private_key_pem, write_private

    from . import passphrase as passphrase_mod
    from .project import ProjectPaths

    certs, privs = {}, {}
    for name, rel in CERTS.items():
        try:
            certs[name] = (tree / rel).read_text(encoding="utf-8")
        except OSError:
            raise ProjectError("no %s: a HAB key set is nxpcrypto's tree (crts/, keys/) of a CA "
                               "and %d SRKs" % (tree / rel, SRK_COUNT)) from None
    for name, rel in KEYS.items():
        f = tree / rel
        try:
            key = serialization.load_pem_private_key(
                f.read_bytes(), password=password.encode() if password else None)
        except OSError:
            raise ProjectError("no %s" % f) from None
        except (ValueError, TypeError) as e:
            raise ProjectError("%s: %s (wrong password?)" % (f, e)) from None
        if not isinstance(key, rsa.RSAPrivateKey) or key.key_size != 2048:
            raise ProjectError("%s is not an RSA-2048 key" % f)
        privs[name] = key
    table = HabKeys(board, SCHEME, export_table(tree, board, nxpcrypto), certs)
    phrase, _ = passphrase_mod.resolve_passphrase(root, passphrase_file=key_passphrase_file)
    private_dir = ProjectPaths(root).private_keys_dir
    private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, key in privs.items():
        write_private(private_dir / private_name(board, name), private_key_pem(key, phrase))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(table.to_dict(), indent=2) + "\n", encoding="utf-8")
    return table


def create(root: Path, board: str, *, nxpcrypto: str, key_passphrase_file=None) -> HabKeys:
    """Make the board's HAB PKI with nxpcrypto, in a private scratch directory, and keep it:
    private keys under the project passphrase, the rest in the key set. Refused when the
    project has one."""
    path = _check_board(root, board)
    work = _private_dir()
    try:
        _run([nxpcrypto, "pki-tree", "hab", "-k", "rsa2048", "-n", str(SRK_COUNT), "-ca",
              "-o", str(work / "pki")], "making the HAB PKI")
        return _adopt(root, board, path, work / "pki", None, nxpcrypto, key_passphrase_file)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def import_keys(root: Path, board: str, source: Path, password: str | None, *, nxpcrypto: str,
                key_passphrase_file=None) -> HabKeys:
    """Adopt a HAB PKI made elsewhere, as nxpcrypto lays it out in ``source`` (``crts/`` and
    ``keys/``, private keys under ``password`` or none). Refused like ``create``."""
    return _adopt(root, board, _check_board(root, board), Path(source), password or None,
                  nxpcrypto, key_passphrase_file)


@dataclass(frozen=True)
class Layout:
    """Where the ROM finds a signed image, in nxpimage's terms: the address the image's first
    byte loads at, the IVT's offset from it, and how much precedes the code (linked at
    0x20002000). The file nxpimage writes starts at the IVT."""
    start: int
    ivt_offset: int
    initial_load: int

    @property
    def ivt(self) -> int:
        return self.start + self.ivt_offset

    @property
    def code_offset(self) -> int:          # the code's offset in the file
        return self.initial_load - self.ivt_offset


# From flash: the ROM copies flash 0x60000000 on to 0x20000000, the IVT at 0x60001000.
FLASH_BOOT = Layout(start=0x20000000, ivt_offset=0x1000, initial_load=0x2000)
# Over the ROM's serial download (sdphost write-file + jump-address): the IVT at 0x20001C00, as
# NXP's own RAM flashloader has it.
SERIAL_DOWNLOAD = Layout(start=0x20001C00, ivt_offset=0, initial_load=0x400)


def sign_bootloader(root: Path, board: str, code: bytes, entry: int, *, nxpimage: str,
                    key_passphrase_file=None, layout: Layout = FLASH_BOOT) -> bytes:
    """``code`` (linked at 0x20002000, its reset vector ``entry``) as the ROM boots it, signed
    by SRK 0 -- with its CSF and image keys when the table makes it a CA, with its own key
    otherwise: IVT, boot data, code and CSF, from flash 0x60001000 (``FLASH_BOOT``) or loaded
    into RAM over the serial download (``SERIAL_DOWNLOAD``).

    nxpimage reads the keys as files, so the ones that sign go to a private scratch directory,
    encrypted under a password made for this one call, and the directory is removed when the
    tool returns. The password reaches nxpimage only through its environment: the config names
    the variable (SPSDK's load_secret reads ``$NAME``), and no file holds it."""
    from cryptography.hazmat.primitives import serialization

    from openmv_ota.ota.keys import load_private_key_pem

    from . import passphrase as passphrase_mod
    from .project import ProjectPaths

    table = read(root, board)
    if table is None:
        raise ProjectError("no %s: `openmv-ota project keys rom create -b %s` makes it"
                           % (table_path(root, board), board))
    phrase, _ = passphrase_mod.resolve_passphrase(root, passphrase_file=key_passphrase_file)
    password = secrets.token_hex(24)
    work = _private_dir()
    try:
        files = {}
        ca = table.srk_is_ca(ACTIVE)
        for role in (("csf", "img") if ca else ("srk",)):
            name = "%s%d" % (role, ACTIVE)
            pem = ProjectPaths(root).private_keys_dir / private_name(board, name)
            try:
                key = load_private_key_pem(pem.read_bytes(), phrase)
            except OSError:
                raise ProjectError("no %s: the HAB key that signs the bootloader" % pem) from None
            k = work / ("%s.pem" % name)
            fd = os.open(k, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(key.private_bytes(serialization.Encoding.PEM,
                                          serialization.PrivateFormat.TraditionalOpenSSL,
                                          serialization.BestAvailableEncryption(password.encode())))
            c = work / ("%s-cert.pem" % name)
            c.write_text(table.certs[name], encoding="utf-8")
            files[role] = (k, c)
        (work / "srk_table.bin").write_bytes(table.srk_table)
        (work / "code.bin").write_bytes(code)
        (work / "hab.yaml").write_text(_hab_config(board, entry, files, layout), encoding="utf-8")
        out = work / "signed.bin"
        _run([nxpimage, "hab", "export", "-c", str(work / "hab.yaml"), "-o", str(out)],
             "signing the %s bootloader" % board, redact=password,
             env=dict(os.environ, **{SIGNER_ENV: password}))
        image = out.read_bytes()
        check_signed(image, code, layout)
        return image
    finally:
        shutil.rmtree(work, ignore_errors=True)


# The environment variable the signing keys' one-call password reaches nxpimage in: the config
# holds only its name (SPSDK's load_secret reads "$NAME").
SIGNER_ENV = "OMV_OTA_HAB_KEY_PASSWORD"


def _hab_config(board: str, entry: int, files: dict, layout: Layout = FLASH_BOOT) -> str:
    env_ref = "$" + SIGNER_ENV
    head = """options:
  flags: 8
  startAddress: 0x%08x
  ivtOffset: 0x%x
  initialLoadSize: 0x%x
  entryPointAddress: 0x%08x
  family: %s
inputImageFile: code.bin
sections:
  - Header:
      Header_Version: '4.2'
      Header_HashAlgorithm: sha256
      Header_Engine: ANY
      Header_EngineConfiguration: 0
      Header_CertificateFormat: x509
      Header_SignatureFormat: CMS
  - InstallSRK:
      InstallSRK_Table: srk_table.bin
      InstallSRK_SourceIndex: %d
""" % (layout.start, layout.ivt_offset, layout.initial_load, entry, FAMILIES[board], ACTIVE)
    if "srk" in files:                       # a non-CA SRK signs everything itself
        # HAB's fast authentication (CST's Install NOCAK): no key is installed after the SRK,
        # whose own key signs the CSF and the data. SPSDK writes no command for the section
        # (it takes the SRK's certificate from it for the signatures); an explicit CSF key
        # install from a non-CA SRK is refused (HAB_INV_KEY, measured on the RT1062).
        key, cert = files["srk"]
        return head + """  - InstallNOCAK:
      InstallNOCAK_File: %s
      InstallNOCAK_CertificateFormat: x509
  - AuthenticateCSF:
      AuthenticateCSF_EngineConfiguration: 0
      AuthenticateCSF_CertificateFormat: x509
      AuthenticateCSF_SignatureFormat: CMS
      Signer: type=file;file_path=%s;password=%s
  - AuthenticateData:
      AuthenticateData_VerificationIndex: 0
      AuthenticateData_Engine: ANY
      AuthenticateData_EngineConfiguration: 0
      Signer: type=file;file_path=%s;password=%s
""" % (cert, key, env_ref, key, env_ref)
    (csf_key, csf_cert), (img_key, img_cert) = files["csf"], files["img"]
    return head + """  - InstallCSFK:
      InstallCSFK_File: %s
      InstallCSFK_CertificateFormat: x509
  - AuthenticateCSF:
      AuthenticateCSF_EngineConfiguration: 0
      AuthenticateCSF_CertificateFormat: x509
      AuthenticateCSF_SignatureFormat: CMS
      Signer: type=file;file_path=%s;password=%s
  - InstallKey:
      InstallKey_File: %s
      InstallKey_VerificationIndex: 0
      InstallKey_TargetIndex: 2
  - AuthenticateData:
      AuthenticateData_VerificationIndex: 2
      AuthenticateData_Engine: ANY
      AuthenticateData_EngineConfiguration: 0
      Signer: type=file;file_path=%s;password=%s
""" % (csf_cert, csf_key, env_ref, img_cert, img_key, env_ref)


IVT_HEADER = 0x402000D1


def check_signed(image: bytes, code: bytes, layout: Layout = FLASH_BOOT) -> None:
    """Refuse a signed image that is not the code, unchanged, behind an IVT at the layout's
    address naming a CSF."""
    if (len(image) < 0x30 or struct.unpack_from("<I", image)[0] != IVT_HEADER
            or struct.unpack_from("<I", image, 0x14)[0] != layout.ivt):
        raise ProjectError("the signed bootloader has no IVT at 0x%08x" % layout.ivt)
    csf = struct.unpack_from("<I", image, 0x18)[0]
    at = layout.code_offset
    if csf == 0 or image[at:at + len(code)] != code:
        raise ProjectError("the signed bootloader is not the code behind an IVT and a CSF: the "
                           "signing tool and this tool disagree on the image")
    off = csf - layout.ivt
    if not at + len(code) <= off < len(image) or image[off] != 0xD4:
        raise ProjectError("the signed bootloader's CSF is not where its IVT says")
