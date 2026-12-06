"""ECDSA key generation and the trusted-key set for OTA signing.

Host-side, built on ``cryptography``. Public keys are stored as the uncompressed
EC point in hex (``04 || X || Y``), which the device's mbedtls verifier reads
directly via ``mbedtls_ecp_point_read_binary``; private keys are encrypted
PKCS#8 PEM (see :func:`private_key_pem`).

``keys/trusted_keys.json`` is the committed public set the firmware build bakes
into ``TRUSTED_KEYS``. Each entry carries the key's id, COSE algorithm, role
(``ota`` / ``factory`` / ``emergency`` / …), and point — enough for the firmware
to verify and for the build to know which algorithm a given key signs with.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .algorithms import AlgSpec, algorithm_for
from .errors import OtaError

# cryptography curve objects per COSE/mbedtls curve name (supported algs only).
_CURVES = {
    "secp256r1": ec.SECP256R1,
    "secp384r1": ec.SECP384R1,
    "secp521r1": ec.SECP521R1,
}


def curve_for(alg: AlgSpec) -> ec.EllipticCurve:
    """The ``cryptography`` curve instance for an algorithm."""
    return _CURVES[alg.curve]()


def generate_private_key(alg: AlgSpec):
    """Generate an ECDSA private key on ``alg``'s curve."""
    return ec.generate_private_key(curve_for(alg))


def public_point_hex(public_key) -> str:
    """The public key as the uncompressed EC point (``04 || X || Y``) in hex."""
    point = public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return point.hex()


def spki_to_point_hex(der: bytes) -> str:
    """The uncompressed EC point (hex) from a SubjectPublicKeyInfo DER -- what a cloud KMS
    ``GetPublicKey`` returns for an EC key."""
    try:
        pub = serialization.load_der_public_key(der)
    except (ValueError, TypeError) as e:
        raise OtaError("could not parse public key DER: %s" % e) from None
    return public_point_hex(pub)


def public_key_from_hex(point_hex: str, alg: AlgSpec):
    """Reconstruct a public key from an uncompressed-point hex string."""
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(
            curve_for(alg), bytes.fromhex(point_hex)
        )
    except ValueError as e:
        raise OtaError("invalid public point: %s" % e) from None


# PBKDF2-HMAC-SHA256 rounds for a private key at rest. The library's own encrypted PKCS#8
# writer uses 2048, which a GPU walks through at millions of guesses a second; the roots sit
# in the same backup under the same passphrase. This is the count OWASP gives for SHA-256.
KDF_ROUNDS = 600_000


def _der(tag: int, body: bytes) -> bytes:
    n = len(body)
    if n < 0x80:
        return bytes([tag, n]) + body
    size = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(size)]) + size + body


def _der_int(v: int) -> bytes:
    return _der(0x02, v.to_bytes(v.bit_length() // 8 + 1, "big"))


_OID_PBES2 = bytes.fromhex("06092a864886f70d01050d")
_OID_PBKDF2 = bytes.fromhex("06092a864886f70d01050c")
_OID_HMAC_SHA256 = bytes.fromhex("06082a864886f70d0209")
_OID_AES256_CBC = bytes.fromhex("060960864801650304012a")


def private_key_pem(private_key, passphrase: str) -> bytes:
    """Serialize a private key as **encrypted** PKCS#8 PEM under ``passphrase``: PBES2,
    PBKDF2-HMAC-SHA256 at :data:`KDF_ROUNDS`, AES-256-CBC. Standard, so any PKCS#8 reader
    opens it (the rounds are in the file). There is no plaintext-write path: the tool never
    emits an unencrypted private key."""
    import base64
    import hashlib
    import os

    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if not passphrase:
        raise OtaError("a passphrase is required to write a private key (keys are never plaintext)")
    plain = private_key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption())
    salt, iv = os.urandom(16), os.urandom(16)
    key = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, KDF_ROUNDS, 32)
    padder = padding.PKCS7(128).padder()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    data = enc.update(padder.update(plain) + padder.finalize()) + enc.finalize()
    kdf = _der(0x30, _OID_PBKDF2 + _der(0x30, _der(0x04, salt) + _der_int(KDF_ROUNDS)
                                        + _der(0x30, _OID_HMAC_SHA256 + b"\x05\x00")))
    scheme = _der(0x30, _OID_AES256_CBC + _der(0x04, iv))
    info = _der(0x30, _der(0x30, _OID_PBES2 + _der(0x30, kdf + scheme)) + _der(0x04, data))
    b64 = base64.b64encode(info).decode("ascii")
    lines = "\n".join(b64[i:i + 64] for i in range(0, len(b64), 64))
    return ("-----BEGIN ENCRYPTED PRIVATE KEY-----\n%s\n-----END ENCRYPTED PRIVATE KEY-----\n"
            % lines).encode("ascii")


def _tlv(der: bytes, i: int) -> tuple[int, int]:
    """Where the DER element at ``der[i]`` holds its value: ``(start, end)``."""
    if i + 2 > len(der):
        raise ValueError("short")
    n, i = der[i + 1], i + 2
    if n & 0x80:
        k = n & 0x7F
        n, i = int.from_bytes(der[i:i + k], "big"), i + k
    if i + n > len(der):
        raise ValueError("short")
    return i, i + n


def pem_kdf_rounds(data: bytes) -> int | None:
    """The PBKDF2 rounds an encrypted PKCS#8 PEM was written at: :data:`KDF_ROUNDS` for what
    :func:`private_key_pem` writes, 2048 for a key the library wrote (every key minted before
    2026-11). ``None`` for anything else: a plaintext key, another scheme, not a key at all."""
    import base64
    import binascii

    label = b"ENCRYPTED PRIVATE KEY"
    head, foot = b"-----BEGIN %s-----" % label, b"-----END %s-----" % label
    text = data.strip()
    if not (text.startswith(head) and text.endswith(foot)):
        return None
    try:
        der = base64.b64decode(b"".join(text[len(head):-len(foot)].split()), validate=True)
        s, _e = _tlv(der, 0)                 # EncryptedPrivateKeyInfo
        s, _e = _tlv(der, s)                 # its encryption algorithm
        _s, e = _tlv(der, s)
        if der[s:e] != _OID_PBES2:
            return None
        s, _e = _tlv(der, e)                 # PBES2 parameters
        s, _e = _tlv(der, s)                 # the key derivation function
        _s, e = _tlv(der, s)
        if der[s:e] != _OID_PBKDF2:
            return None
        s, _e = _tlv(der, e)                 # PBKDF2 parameters: the salt, then the rounds
        _s, e = _tlv(der, s)
        if der[e] != 0x02:
            return None
        s, e = _tlv(der, e)
        return int.from_bytes(der[s:e], "big")
    except (ValueError, IndexError, binascii.Error):
        return None


def rewrap_pems(paths, passphrase: str) -> list:
    """Re-encrypt, under the same ``passphrase``, each of ``paths`` written at fewer rounds than
    :data:`KDF_ROUNDS` (a PEM in another scheme too). The key inside is unchanged. Every one is
    opened before any is written, so a wrong passphrase rewrites none: ``OtaError`` names the
    first that does not open. Returns the paths rewritten."""
    weak = [p for p in paths if (pem_kdf_rounds(Path(p).read_bytes()) or 0) < KDF_ROUNDS]
    opened = []
    for p in weak:
        try:
            opened.append((p, load_private_key_pem(Path(p).read_bytes(), passphrase)))
        except OtaError:
            raise OtaError("%s doesn't open with this passphrase: no key was rewritten"
                           % Path(p).name) from None
    for p, key in opened:
        write_private(p, private_key_pem(key, passphrase))
    return [p for p, _key in opened]


def write_private(path, data: bytes) -> None:
    """Write key material readable by its owner alone, from the first byte: created 0600,
    never written under the umask and narrowed after."""
    import contextlib
    import os
    import secrets
    # A new file beside it, then renamed over it: the bytes never go THROUGH what is at the
    # path now. A link planted there (a project directory can be someone else's) is replaced,
    # not followed, and an existing file's looser mode does not survive.
    tmp = "%s.%s.tmp" % (path, secrets.token_hex(6))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, str(path))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def load_private_key_pem(data: bytes, passphrase: str | None = None):
    """Load a PKCS#8 PEM private key, decrypting with ``passphrase`` if the PEM is encrypted.
    ``TypeError`` = a passphrase was given for a plaintext PEM (or missing for an encrypted one)."""
    pw = passphrase.encode("utf-8") if passphrase else None
    try:
        return serialization.load_pem_private_key(data, password=pw)
    except (ValueError, TypeError) as e:
        raise OtaError("could not load private key: %s" % e) from None


# --- trusted_keys.json ------------------------------------------------------

TRUSTED_KEYS_NAME = "trusted_keys.json"
TRUSTED_KEYS_SCHEMA = 1


@dataclass
class TrustedKey:
    """One public key in the committed trusted-key set."""

    key_id: int
    alg: int            # COSE algorithm id
    role: str           # "ota" | "factory"
    pubkey: str         # uncompressed EC point, hex
    revoked: bool = False  # kept in the set (never deleted) but rejected; honored by
    #                        the firmware build's device reject-list and the host signer
    cert: str = ""      # the key's certificate (openmv_ota.ota.certificate), hex: what the
    #                     trailer carries so a camera that embeds only the roots trusts this key

    def to_dict(self) -> dict:
        return {"key_id": self.key_id, "alg": self.alg, "role": self.role,
                "pubkey": self.pubkey, "revoked": self.revoked, "cert": self.cert}

    @classmethod
    def from_dict(cls, d: dict) -> "TrustedKey":
        return cls(
            key_id=int(d["key_id"]), alg=int(d["alg"]), role=str(d["role"]),
            pubkey=str(d["pubkey"]), revoked=bool(d.get("revoked", False)),
            cert=str(d.get("cert", "")),
        )


def read_trusted_keys(path: Path) -> list[TrustedKey]:
    """Load the trusted-key set, or raise ``OtaError`` if it is missing/corrupt."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError:
        raise OtaError("no %s found" % TRUSTED_KEYS_NAME) from None
    except json.JSONDecodeError as e:
        raise OtaError("%s is not valid JSON: %s" % (TRUSTED_KEYS_NAME, e)) from None
    return [TrustedKey.from_dict(k) for k in data.get("keys", [])]


def write_trusted_keys(path: Path, keys: list[TrustedKey]) -> None:
    """Write the trusted-key set (committed, public)."""
    doc = {"schema": TRUSTED_KEYS_SCHEMA, "keys": [k.to_dict() for k in keys]}
    Path(path).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


# --- root keys ----------------------------------------------------------------

ROOT_KEYS_NAME = "root_keys.json"
ROOT_KEYS_SCHEMA = 1
ROOT_COUNT = 2            # a primary (0) and a backup (1); the camera embeds both


@dataclass
class RootKey:
    """One root public key: what the camera (its boot stub and firmware) embeds. Roots sign
    certificates and nothing else; the private half stays offline."""

    root_id: int
    alg: int            # COSE algorithm id (ES256: certificates carry P-256 keys only)
    pubkey: str         # uncompressed EC point, hex

    def to_dict(self) -> dict:
        return {"root_id": self.root_id, "alg": self.alg, "pubkey": self.pubkey}

    @classmethod
    def from_dict(cls, d: dict) -> "RootKey":
        return cls(root_id=int(d["root_id"]), alg=int(d["alg"]), pubkey=str(d["pubkey"]))


def read_root_keys(path: Path) -> list[RootKey]:
    """Load the root-key set, or raise ``OtaError`` if it is missing/corrupt."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError:
        raise OtaError("no %s found" % ROOT_KEYS_NAME) from None
    except json.JSONDecodeError as e:
        raise OtaError("%s is not valid JSON: %s" % (ROOT_KEYS_NAME, e)) from None
    return [RootKey.from_dict(k) for k in data.get("roots", [])]


def write_root_keys(path: Path, roots: list[RootKey]) -> None:
    """Write the root-key set (committed, public)."""
    doc = {"schema": ROOT_KEYS_SCHEMA, "roots": [r.to_dict() for r in roots]}
    Path(path).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def root_keys_map(roots: list[RootKey]) -> dict[int, bytes]:
    """``{root_id: raw public point}`` -- the shape the camera embeds and
    :func:`certificate.verify` takes."""
    return {r.root_id: bytes.fromhex(r.pubkey) for r in roots}


def root_pem_name(root_id: int) -> str:
    return "root-%d.pem" % root_id


def certify(root_private_key, root_id: int, keys: list[TrustedKey], *, epoch: int = 0) -> None:
    """Issue a certificate for every key in ``keys`` (in place): ``role`` picks the
    certificate's kind, so a factory key can never sign a release and an OTA key can never
    open a camera's key-provisioning window."""
    from . import certificate as certificate_mod

    kinds = {"ota": certificate_mod.KIND_OTA, "factory": certificate_mod.KIND_FACTORY}
    for k in keys:
        if k.role not in kinds:
            raise OtaError("no certificate kind for a %r key" % k.role)
        c = certificate_mod.issue(root_private_key, root_id, kinds[k.role], epoch,
                                  bytes.fromhex(k.pubkey))
        k.cert = certificate_mod.pack(c).hex()


# --- provisioning -----------------------------------------------------------

# key_id ranges, well-separated so role pools don't collide at realistic counts.
FACTORY_KEY_ID_BASE = 0x0001
OTA_KEY_ID_BASE = 0x0100


@dataclass
class ProvisionedKeys:
    """A freshly provisioned key set: public entries + their private PEMs, and the roots
    that certified them."""

    trusted: list[TrustedKey]       # public set -> keys/trusted_keys.json (each with its cert)
    private_pems: dict[int, bytes]  # key_id -> PKCS#8 PEM (secured, gitignored)
    signing_key_id: int             # the current OTA signer (first ota key)
    roots: list[RootKey] = None     # public roots -> keys/root_keys.json
    root_pems: dict[int, bytes] = None  # root_id -> PKCS#8 PEM (keep OFFLINE)


def provision_roots(passphrase: str) -> tuple[list[RootKey], dict[int, bytes]]:
    """Mint the :data:`ROOT_COUNT` roots (P-256): the public set and the encrypted PEMs."""
    from .algorithms import ES256

    spec = algorithm_for(ES256)
    roots, pems = [], {}
    for root_id in range(ROOT_COUNT):
        priv = generate_private_key(spec)
        roots.append(RootKey(root_id, ES256, public_point_hex(priv.public_key())))
        pems[root_id] = private_key_pem(priv, passphrase)
    return roots, pems


def _certify_with(root_pems: dict[int, bytes], passphrase: str, keys: list[TrustedKey]) -> None:
    certify(load_private_key_pem(root_pems[0], passphrase), 0, keys)


def provision_key_set(alg: AlgSpec, n_factory: int, n_ota: int, passphrase: str) -> ProvisionedKeys:
    """Generate the whole key set for a new OTA project: two roots, then ``n_factory`` factory
    keys + an ``n_ota`` OTA rotation pool, each certified by root 0. Private PEMs are encrypted
    under ``passphrase``. The device embeds the roots; the current signer is the first OTA key.
    Certified keys are P-256, so ``alg`` must be ES256."""
    from .algorithms import ES256

    if alg.cose_id != ES256:
        raise OtaError("certificates carry P-256 keys only: the signing algorithm must be ES256")
    trusted: list[TrustedKey] = []
    private_pems: dict[int, bytes] = {}

    def _mint(key_id: int, role: str) -> None:
        priv = generate_private_key(alg)
        trusted.append(
            TrustedKey(key_id, alg.cose_id, role, public_point_hex(priv.public_key()))
        )
        private_pems[key_id] = private_key_pem(priv, passphrase)

    for i in range(n_factory):
        _mint(FACTORY_KEY_ID_BASE + i, "factory")
    for i in range(n_ota):
        _mint(OTA_KEY_ID_BASE + i, "ota")

    roots, root_pems = provision_roots(passphrase)
    _certify_with(root_pems, passphrase, trusted)
    return ProvisionedKeys(trusted, private_pems, OTA_KEY_ID_BASE, roots, root_pems)
