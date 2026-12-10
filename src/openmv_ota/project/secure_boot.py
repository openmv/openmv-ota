"""The boot ROM's key table: what a fused chip checks the bootloader against.

The STM32N6 boot ROM verifies the first-stage bootloader with ECDSA P-256 against one of
eight public keys whose hashes the image header carries (UM3234). The SHA-256 of that
eight-entry table goes into fuse words 160-167 when the chip is locked down (`flash
lockdown`), and from then on the ROM runs only a bootloader signed by one of those keys.
So the table is made once per project and never changes after a chip is fused with it:
``keys/secure_boot/<board>.json`` holds its public half (committed), and
``keys/private/rom-<board>-<i>.pem`` the private keys, encrypted under the project
passphrase and in the key backup like every other private key.

Only key 0 signs. A fused ROM that boots an image signed with key k revokes keys 0..k-1, so
the other seven are kept for a rotation, which revokes the ones before it.

The per-key hash (``SHA-256(le32(1) || X || Y)``) and the table's place in the signed header
(offset 0x114) were checked against STM32_SigningTool_CLI's own output; every signing build
checks them again.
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
SCHEMES = {"OPENMV_N6": "stm32n6-ecdsa-p256"}
KEY_COUNT = 8
OTP_ROT_HASH = 160                 # the first of the eight fuse words that hold the table hash
ACTIVE = 0                         # the only key that ever signs (see the module doc)
HEADER_TABLE = 0x114               # where the signed header carries the eight key hashes
HEADER_MAGIC = b"STM2"
HEADER_FLAGS = 0x84                # bit 0: the image is signed
IMAGE_VERSION = 0                  # the header's anti-rollback version: 0 raises no fuse counter


@dataclass
class RomKeys:
    board: str
    scheme: str
    keys: list[str]                # the eight public keys, uncompressed points in hex

    @property
    def hashes(self) -> list[bytes]:
        return [key_hash(bytes.fromhex(k)) for k in self.keys]

    @property
    def table(self) -> bytes:
        return b"".join(self.hashes)

    @property
    def table_hash(self) -> bytes:
        return hashlib.sha256(self.table).digest()

    @property
    def otp(self) -> dict[int, int]:
        """The fuse words a lockdown burns: word 160 + i holds bytes 4i..4i+3 of the table
        hash, big-endian: what ST's own provisioning burns. It writes the 32-byte hash file
        with STM32CubeProgrammer's ``-otp fwrite ... word=160`` (STM32CubeN6's
        ROT_Provisioning), and that command makes each word (b0 << 24) | (b1 << 16) | (b2 << 8)
        | b3 of the file's next four bytes (STM32CubeProgrammer 2.21.0,
        OTPInterfaceV2::ExecuteFwriteCmd). An N6 closed with these words boots the bootloader
        the table signs."""
        h = self.table_hash
        return {OTP_ROT_HASH + i: int.from_bytes(h[4 * i:4 * i + 4], "big")
                for i in range(KEY_COUNT)}

    def to_dict(self) -> dict:
        return {"schema": SCHEMA, "board": self.board, "scheme": self.scheme,
                "active": ACTIVE, "keys": self.keys, "table_hash": self.table_hash.hex(),
                "otp": {str(w): "0x%08x" % v for w, v in self.otp.items()}}


def key_hash(point: bytes) -> bytes:
    """The ROM's hash of one P-256 public key (``0x04 || X || Y``): SHA-256 of the algorithm
    id 1 (little-endian u32), then X, then Y."""
    if len(point) != 65 or point[0] != 0x04:
        raise ProjectError("a boot ROM key must be an uncompressed P-256 point")
    return hashlib.sha256(struct.pack("<I", 1) + point[1:]).digest()


def table_path(root: Path, board: str) -> Path:
    return Path(root) / "keys" / "secure_boot" / ("%s.json" % board)


def private_name(board: str, index: int) -> str:
    return "rom-%s-%d.pem" % (board, index)


def read(root: Path, board: str) -> RomKeys | None:
    """The board's ROM key table, or None when the project has none."""
    path = table_path(root, board)
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ProjectError("%s: %s" % (path, e)) from None
    keys = d.get("keys")
    if (d.get("schema") != SCHEMA or d.get("board") != board or d.get("scheme") != SCHEMES.get(board)
            or not isinstance(keys, list) or len(keys) != KEY_COUNT):
        raise ProjectError("%s is not a %s ROM key table for %s" % (path, SCHEMES.get(board), board))
    t = RomKeys(board, d["scheme"], [str(k) for k in keys])
    try:
        digest = t.table_hash                  # every key an uncompressed point, or refused here
    except ValueError:
        raise ProjectError("%s: a key is not hex" % path) from None
    if d.get("table_hash") != digest.hex():
        raise ProjectError("%s: table_hash does not match its keys" % path)
    return t


def create(root: Path, board: str, *, key_passphrase_file=None) -> RomKeys:
    """Make the board's ROM key table: eight P-256 keys, the private halves encrypted under
    the project passphrase. Refused when the project already has one -- a chip fused with a
    table trusts it for good."""
    from openmv_ota.ota import ES256, algorithm_for
    from openmv_ota.ota.keys import (generate_private_key, private_key_pem, public_point_hex,
                                     write_private)

    from . import passphrase as passphrase_mod
    from .project import ProjectPaths

    if board not in SCHEMES:
        raise ProjectError("%s has no boot ROM key table: secure boot is offered on %s"
                           % (board, ", ".join(sorted(SCHEMES))))
    path = table_path(root, board)
    if path.exists():
        raise ProjectError("%s already exists: a chip fused with that table trusts it for good, "
                           "so it is never made again" % path)
    phrase, _ = passphrase_mod.resolve_passphrase(root, passphrase_file=key_passphrase_file)
    private_dir = ProjectPaths(root).private_keys_dir
    private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    alg = algorithm_for(ES256)
    points = []
    for i in range(KEY_COUNT):
        priv = generate_private_key(alg)
        write_private(private_dir / private_name(board, i), private_key_pem(priv, phrase))
        points.append(public_point_hex(priv.public_key()))
    table = RomKeys(board, SCHEMES[board], points)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(table.to_dict(), indent=2) + "\n", encoding="utf-8")
    return table


VENDOR_PRIVATE = "privateKey%02d.pem"   # how ST's tools (and openmv-hil's secure export) name them


def import_keys(root: Path, board: str, source: Path, password: str, *,
                key_passphrase_file=None) -> RomKeys:
    """Adopt an existing ROM key table instead of making one: the eight private keys in
    ``source`` as ST's tools lay them out (``privateKey00.pem`` .. ``privateKey07.pem``,
    encrypted under ``password``), re-encrypted under the project passphrase. For a chip whose
    fuses already hold, or will hold, a table made elsewhere. Refused like ``create`` when the
    project has a table."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from openmv_ota.ota.keys import private_key_pem, public_point_hex, write_private

    from . import passphrase as passphrase_mod
    from .project import ProjectPaths

    if board not in SCHEMES:
        raise ProjectError("%s has no boot ROM key table: secure boot is offered on %s"
                           % (board, ", ".join(sorted(SCHEMES))))
    path = table_path(root, board)
    if path.exists():
        raise ProjectError("%s already exists: a chip fused with that table trusts it for good, "
                           "so it is never replaced" % path)
    privs = []
    for i in range(KEY_COUNT):
        f = Path(source) / (VENDOR_PRIVATE % i)
        try:
            priv = serialization.load_pem_private_key(f.read_bytes(), password=password.encode())
        except OSError:
            raise ProjectError("no %s: a ROM key table is eight keys, %s to %s"
                               % (f, VENDOR_PRIVATE % 0, VENDOR_PRIVATE % (KEY_COUNT - 1))) from None
        except (ValueError, TypeError) as e:
            raise ProjectError("%s: %s (wrong password?)" % (f, e)) from None
        if not isinstance(priv, ec.EllipticCurvePrivateKey) or priv.curve.name != "secp256r1":
            raise ProjectError("%s is not a P-256 key" % f)
        privs.append(priv)
    phrase, _ = passphrase_mod.resolve_passphrase(root, passphrase_file=key_passphrase_file)
    private_dir = ProjectPaths(root).private_keys_dir
    private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for i, priv in enumerate(privs):
        write_private(private_dir / private_name(board, i), private_key_pem(priv, phrase))
    table = RomKeys(board, SCHEMES[board], [public_point_hex(k.public_key()) for k in privs])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(table.to_dict(), indent=2) + "\n", encoding="utf-8")
    return table


def elf_entry(elf: bytes) -> int:
    """The entry point of a 32-bit little-endian ELF (``e_entry``)."""
    if elf[:4] != b"\x7fELF" or elf[4] != 1 or elf[5] != 1:
        raise ProjectError("the bootloader ELF is not a 32-bit little-endian ELF")
    return struct.unpack_from("<I", elf, 0x18)[0]


def is_signed(image: bytes) -> bool:
    """Whether a bootloader image is signed for the boot ROM, whoever's key it is."""
    return (image[:4] == HEADER_MAGIC and len(image) >= HEADER_FLAGS + 4
            and bool(struct.unpack_from("<I", image, HEADER_FLAGS)[0] & 1))


def check_signed(table: RomKeys, image: bytes) -> None:
    """Refuse a signed bootloader whose header does not carry this table's key hashes."""
    if image[:4] != HEADER_MAGIC or image[HEADER_TABLE:HEADER_TABLE + 32 * KEY_COUNT] != table.table:
        raise ProjectError("the signed %s bootloader does not carry the project's ROM key table "
                           "at 0x%x: the signing tool and this tool disagree on the header"
                           % (table.board, HEADER_TABLE))


def sign_bootloader(root: Path, board: str, elf: Path, out: Path, *, tool: str, objcopy: str,
                    key_passphrase_file=None) -> Path:
    """Sign the bootloader ``elf`` for the board's boot ROM with ROM key 0 and write it to
    ``out``: the image the ROM runs from the flash's first sector, header and all.

    STM32_SigningTool_CLI wants every key as a PEM file and a password on its command line,
    so the active key goes to a private scratch directory, encrypted under a password made for
    this one call, and the directory is removed when the tool returns."""
    from cryptography.hazmat.primitives import serialization

    from openmv_ota.ota import ES256, algorithm_for
    from openmv_ota.ota.keys import load_private_key_pem, public_key_from_hex, public_point_hex

    from . import passphrase as passphrase_mod
    from .project import ProjectPaths

    table = read(root, board)
    if table is None:
        raise ProjectError("no %s: `openmv-ota project keys rom create -b %s` makes it"
                           % (table_path(root, board), board))
    phrase, _ = passphrase_mod.resolve_passphrase(root, passphrase_file=key_passphrase_file)
    pem_path = ProjectPaths(root).private_keys_dir / private_name(board, ACTIVE)
    try:
        priv = load_private_key_pem(pem_path.read_bytes(), phrase)
    except OSError:
        raise ProjectError("no %s: the ROM key that signs the bootloader" % pem_path) from None
    alg = algorithm_for(ES256)
    if table.keys[ACTIVE].lower() != public_point_hex(priv.public_key()).lower():
        raise ProjectError("%s is not the private half of ROM key %d in %s"
                           % (pem_path.name, ACTIVE, table_path(root, board)))
    elf_bytes = Path(elf).read_bytes()
    entry = elf_entry(elf_bytes)
    work = Path(tempfile.mkdtemp(prefix="openmv-ota-romsign-"))
    try:
        os.chmod(work, 0o700)
        raw = work / "bootloader-raw.bin"
        subprocess.run([objcopy, "-Obinary", str(elf), str(raw)], check=True)
        pubs = []
        for i, point in enumerate(table.keys):
            pub = public_key_from_hex(point, alg)
            p = work / ("pub%d.pem" % i)
            p.write_bytes(pub.public_bytes(serialization.Encoding.PEM,
                                           serialization.PublicFormat.SubjectPublicKeyInfo))
            pubs.append(str(p))
        password = secrets.token_hex(24)
        key = work / "key.pem"
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(priv.private_bytes(serialization.Encoding.PEM,
                                       serialization.PrivateFormat.TraditionalOpenSSL,
                                       serialization.BestAvailableEncryption(password.encode())))
        signed = work / "bootloader-signed.bin"
        argv = [tool, "-bin", str(raw), "-pubk", *pubs, "-prvk", str(key), "-pwd", password,
                "-t", "fsbl", "-hv", "2.3", "-of", "0x80000001", "-iv", str(IMAGE_VERSION),
                "-la", "0xffffffff", "-ep", "0x%08x" % entry, "-align", "-s", "-o", str(signed)]
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        if r.returncode != 0 or not signed.is_file():
            tail = (r.stdout + r.stderr).replace(password, "<password>").strip().splitlines()[-4:]
            raise ProjectError("signing the %s bootloader failed (%s): %s"
                               % (board, Path(tool).name, " / ".join(tail)))
        image = signed.read_bytes()
        check_signed(table, image)
        Path(out).write_bytes(image)
        return Path(out)
    finally:
        shutil.rmtree(work, ignore_errors=True)
