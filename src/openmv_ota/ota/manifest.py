"""Signed OTA update manifest — the descriptor a device fetches *before* it erases.

The manifest is the pre-flight authority: it names the update's identity (board,
version, the reconstructed-image digest) and the available **representations** (a
full image, and/or a delta against the golden), all under one ECDSA signature
verified with the same trusted keys and primitives as an image trailer. The device
verifies it, checks the device-relative fields (board, anti-rollback floor,
platform) and picks a representation — all while ``/rom`` is still intact, so a
wrong-board / rolled-back / malformed update is rejected without erasing anything.
The downloaded image's own trailer remains the authoritative check on boot; the
manifest just lets the device fail fast and choose the cheapest transport.

Layout mirrors :mod:`openmv_ota.ota.trailer` (little-endian)::

    [ header (HEADER_SIZE) ][ json_body (body_size) ][ signature (sig_size) ][ crc32 ]
    \\______ signed region: header || json_body ______/

The **signed region** is exactly ``header || json_body`` — the signer signs those
bytes and the verifier hashes the identical stored bytes, so there is no
JSON-canonicalisation pitfall. The fixed header names the algorithm and is followed by
the signing key's **certificate** (``openmv_ota.ota.certificate``, root-signed), so a
verifier that embeds only the roots can establish the key before trusting anything --
the same chain the image trailer carries, so a camera needs no key table for either.
Everything the device acts on (product_id, payload_version, representations, the
result digest) lives in the signed JSON body.

    header (24) | certificate (160) | json_body | signature | crc32

The signed region is header + certificate + body.

The JSON body schema (``schema`` == ``SCHEMA``)::

    product_id              int     device cross-flash guard (0 = any)
    product               str     human board/product name (informational)
    version               str     new image's MAJOR.MINOR.PATCH (informational)
    payload_version       int     encoded uint32 -- the app's version
    publish_seq           int     the account's publish counter (0 = unused); what a
                                  PRODUCT_ID 0 camera compares instead of the version
    min_platform_version  int     firmware floor (0 = none)
    min_stub              int     the oldest boot stub that can install this image (0 = none)
    size                  int     reconstructed full-slot image size, bytes
    sha256                str     sha256 (hex) of the reconstructed full-slot image
    representations       list    transports that all reconstruct that one image:
        format            str     "full" | "bsdiff"
        url               str     absolute https:// URL of the (gzipped) artifact
        size              int     compressed artifact size, bytes (for picking smallest)
        base_payload_version int  ("bsdiff" only) the golden this delta applies against
        base_body_sha256   hex str ("bsdiff" only) the base trailer's body_sha256 -- the
                                  device applies a delta only against these EXACT bytes

``size``/``sha256`` are top-level because every representation reconstructs the
*same* image; the per-representation ``size`` is the download cost the device
minimises over.
"""

from __future__ import annotations

import binascii
import json
import struct
from dataclasses import dataclass

from . import certificate as certificate_mod
from .algorithms import ES256, algorithm_for
from .errors import OtaError

MAGIC = b"OMVM"            # OTA update manifest (cf. OMVR image / OMVF firmware)
HEADER_VERSION = 2         # v2: the signing key's certificate follows the header (v1 named a key id)
SCHEMA = 1
DELTA_FORMAT = "ocdl"      # representation["format"] for an openmv_ota.ota.delta patch
PAYLOAD_ALG = "aes-256-cbc"  # representation["enc"]["alg"] a camera can open (== payload.ALG)

# magic, header_version, body_size, sig_size, cert_size, sig_alg (the lone signed "i").
HEADER_STRUCT = "<4sIIIIi"
HEADER_SIZE = struct.calcsize(HEADER_STRUCT)            # 24
CERT_SIZE = certificate_mod.SIZE                        # 160: one packed certificate
BODY_OFFSET = HEADER_SIZE + CERT_SIZE                   # 184: where the JSON body starts
_BODY_SIZE_OFFSET = struct.calcsize("<4sI")             # magic, header_version => 8
CRC_SIZE = 4
# Generous cap: a manifest is a little JSON + one signature, never near this.
MANIFEST_SZ = 8192
# The heap a camera may give its body parsed (``json_cost``; installer._MANIFEST_COST).
MANIFEST_COST = 24 * 1024


@dataclass
class Manifest:
    """A decoded manifest: the signed JSON ``body``, the signing key's packed
    ``certificate`` (root-signed; see :mod:`openmv_ota.ota.certificate`) and the
    signature fields."""

    body: dict
    certificate: bytes
    sig_alg: int = ES256
    signature: bytes = b""
    header_version: int = HEADER_VERSION

    @property
    def key_id(self) -> int:
        """The signing key's id, derived from the certified key (``certificate.key_id_of``)."""
        return certificate_mod.parse(self.certificate).key_id


def json_cost(b: bytes) -> int:
    """The heap a camera's JSON parser may take, in bytes, to parse ``b``, never less than it
    takes: the camera's own estimate (``installer._json_cost``, which this mirrors). Each value
    is a slot in its container, each string and number an object and its bytes, each container
    an object, and the parser's buffer grows to the longest string or number."""
    n = 128                                          # the parser's own state
    top = 0                                          # the longest string or number
    run = 0                                          # the number being read, so far
    i = 0
    end = len(b)
    while i < end:
        c = b[i]
        i += 1
        if 48 <= c <= 57 or c in b"-." or (run and c in b"+eE"):
            run += 1                                 # a digit, '-', '.', or '+' 'e' 'E' in one
            continue
        if run:                                      # a number ended: its object and its slot
            n += 32 + (run + 15) // 16 * 16
            top = max(top, run)
            run = 0
        if c == 34:                                  # '"': one string, skipped to its close
            k = i
            while i < end:                           # unterminated: the parser refuses it
                c = b[i]
                i += 1
                if c == 34:                          # an unescaped quote ends it
                    break
                if c == 92 and i < end:
                    # the camera takes the byte after a `\` as the escape, and four more after
                    # `\u`, whatever they are: a quote among them does not end the string
                    i += 1 + 4 * (b[i] == 117)
            k = i - k                                # its bytes and its close, never fewer
            n += 32 + (k + 15) // 16 * 16
            top = max(top, k)
        elif c in b"[{":                             # a container and its slot
            n += 48
        elif c in b"tfn":                            # a literal: a slot
            n += 16
    if run:
        n += 32 + (run + 15) // 16 * 16
        top = max(top, run)
    return n + (top + 15) // 16 * 32                 # the parser's buffer, grown to the longest


def _check_certificate(cert: bytes) -> None:
    if len(cert) != CERT_SIZE:
        raise OtaError("manifest certificate must be %d bytes, got %d" % (CERT_SIZE, len(cert)))
    try:
        certificate_mod.parse(cert)
    except OtaError as e:
        raise OtaError("manifest certificate: %s" % e) from None


def _serialize_body(body: dict) -> bytes:
    """Deterministic JSON (sorted keys, compact, UTF-8) — reproducible builds;
    correctness relies on signing the stored bytes, not on canonicalisation."""
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def signed_region(data) -> bytes:
    """The exact bytes signed/verified: ``header || certificate || json_body``.

    Given a :class:`Manifest`, build that region (sig_size from the algorithm, no
    signature yet) — the signer's input. Given raw manifest bytes, slice
    ``[0 : BODY_OFFSET + body_size]`` using the bounds-checked ``body_size``."""
    if isinstance(data, Manifest):
        spec = algorithm_for(data.sig_alg)
        _check_certificate(data.certificate)
        body_bytes = _serialize_body(data.body)
        header = struct.pack(
            HEADER_STRUCT, MAGIC, data.header_version, len(body_bytes), spec.sig_size,
            CERT_SIZE, data.sig_alg)
        return header + bytes(data.certificate) + body_bytes
    if len(data) < HEADER_SIZE:
        raise OtaError("manifest too small: %d < %d header bytes" % (len(data), HEADER_SIZE))
    body_size = struct.unpack_from("<I", data, _BODY_SIZE_OFFSET)[0]
    end = BODY_OFFSET + body_size
    if end > len(data):
        raise OtaError("signed region [0:%d] exceeds %d bytes" % (end, len(data)))
    return bytes(data[:end])


def pack_manifest(m: Manifest) -> bytes:
    """Serialise a complete manifest: ``header || certificate || json_body || signature ||
    crc32``. The signature must already be set and match the algorithm's size."""
    region = signed_region(m)
    spec = algorithm_for(m.sig_alg)
    if len(m.signature) != spec.sig_size:
        raise OtaError(
            "signature must be %d bytes for %s, got %d"
            % (spec.sig_size, spec.name, len(m.signature)))
    body = region + m.signature
    crc = binascii.crc32(body) & 0xFFFFFFFF
    out = body + struct.pack("<I", crc)
    if len(out) > MANIFEST_SZ:
        raise OtaError("manifest is %d bytes, over the %d-byte limit" % (len(out), MANIFEST_SZ))
    text = region[BODY_OFFSET:]
    if text.count(b"[") + text.count(b"{") > 64 or json_cost(text) > MANIFEST_COST:
        # the camera's own limit (installer._manifest_parse): a release it would refuse is
        # refused here, where it is built
        raise OtaError("manifest body has more brackets than a camera reads, or takes more heap "
                       "parsed than it gives (drop a delta)")
    return out


def parse_manifest(data: bytes) -> Manifest:
    """Decode and validate a manifest. Raises ``OtaError`` on any malformation — bad
    magic, unknown ``header_version``, an unsupported algorithm, a ``sig_size`` that
    disagrees with the algorithm, a certificate of the wrong size or shape, truncation, a
    bad CRC, or non-JSON body. The certificate is checked for SHAPE only here; its root
    signature is :func:`openmv_ota.ota.verify.verify_manifest`'s job."""
    if len(data) < HEADER_SIZE:
        raise OtaError("manifest too small: %d < %d header bytes" % (len(data), HEADER_SIZE))
    magic, header_version, body_size, sig_size, cert_size, sig_alg = struct.unpack_from(
        HEADER_STRUCT, data, 0)
    if magic != MAGIC:
        raise OtaError("bad magic %r (expected %r)" % (magic, MAGIC))
    if header_version != HEADER_VERSION:
        raise OtaError(
            "unsupported header_version %d (this codec writes %d)"
            % (header_version, HEADER_VERSION))
    spec = algorithm_for(sig_alg)
    if sig_size != spec.sig_size:
        raise OtaError("sig_size %d != %d for %s" % (sig_size, spec.sig_size, spec.name))
    if cert_size != CERT_SIZE:
        raise OtaError("cert_size %d != %d" % (cert_size, CERT_SIZE))

    body_end = BODY_OFFSET + body_size + sig_size
    if body_end + CRC_SIZE > len(data):
        raise OtaError("manifest truncated: needs %d bytes, have %d" % (body_end + CRC_SIZE, len(data)))
    crc_stored = struct.unpack_from("<I", data, body_end)[0]
    if (binascii.crc32(data[:body_end]) & 0xFFFFFFFF) != crc_stored:
        raise OtaError("crc32 mismatch (corrupt manifest)")

    certificate = bytes(data[HEADER_SIZE:BODY_OFFSET])
    _check_certificate(certificate)
    body_bytes = data[BODY_OFFSET : BODY_OFFSET + body_size]
    signature = data[BODY_OFFSET + body_size : body_end]
    try:
        body = json.loads(body_bytes)
    except (ValueError, RecursionError) as e:   # JSONDecodeError/UnicodeDecodeError; deep nesting
        raise OtaError("manifest body is not valid JSON: %s" % e) from None
    if not isinstance(body, dict):
        # The server derives a release from ``body[...]`` and the device vets ``body.get(...)``:
        # a bare list or number is a malformed manifest, never a 500 or an AttributeError.
        raise OtaError("manifest body is not a JSON object")

    return Manifest(body=body, certificate=certificate, sig_alg=sig_alg,
                    signature=bytes(signature), header_version=header_version)


def representations(body: dict) -> list[dict]:
    """``body``'s representations, or ``OtaError`` when the field is not a list of objects. The
    host reads manifests it did not build (``build inspect`` takes any file), and a field of
    another type was a traceback."""
    reps = body.get("representations", [])
    if not isinstance(reps, list) or not all(isinstance(r, dict) for r in reps):
        raise OtaError("manifest representations is not a list of objects")
    return reps


def artifact_name(rep: dict) -> str:
    """The file name a representation's ``url`` ends in, or ``OtaError`` when it has none."""
    url = rep.get("url")
    name = url.rsplit("/", 1)[-1] if isinstance(url, str) else ""
    if not name:
        raise OtaError("a manifest representation names no file (url %r)" % (url,))
    return name


# --- pure policy (mirrored by the device installer, pinned by tests) ---------

def update_reject_reason(body, product_id, platform_version, rollback_floor, account_id="",
                         stub_version=None):
    """The device-relative pre-flight check, applied to an *already signature-verified*
    manifest body before any download/erase. Mirrors the image trailer's checks in
    ``boot.evaluate_slot`` (board cross-flash guard, platform floor, anti-rollback), so
    the manifest rejects the same updates the image's own trailer would on boot — just
    earlier. ``account_id`` (when the device has one baked in) additionally rejects a
    manifest from a different account -- defense in depth behind the server's account
    scoping and the signature. ``stub_version`` is the boot stub that chose this boot (None
    on a board without one): an image whose ``min_stub`` it does not meet is rejected
    (``stub``) -- the stub itself would refuse to install it, after a download and a trial
    boot nobody wants. Returns a short reason string to reject, or ``None``."""
    if body.get("schema") != SCHEMA:
        return "schema"
    if product_id and body.get("product_id", 0) != product_id:
        return "board"
    if account_id and body.get("account_id", "") != account_id:
        return "account"
    mpv = body.get("min_platform_version", 0)
    if mpv and mpv > platform_version:
        return "compat"
    need = body.get("min_stub", 0)
    if need and (stub_version is None or stub_version < need):
        return "stub"
    # The key this camera orders by -- the mirror of boot.rollback_key. A camera built
    # with a real product_id can only ever be offered its own product's images, so its
    # own version sequence orders them; PRODUCT_ID 0 turns that guard off, so such a
    # camera orders by the account's publish counter, which spans products.
    key = body.get("publish_seq", 0) if product_id == 0 else body.get("payload_version", 0)
    if key < rollback_floor:
        return "rollback"
    return None


def select_representation(body, delta_capable, golden_payload_version, base_body_sha256=""):
    """Pick the cheapest usable representation (smallest compressed ``size``). A
    ``full`` is always usable; a delta is usable only if the device can apply deltas
    *and* the delta's base matches the device's running slot by BOTH
    ``base_payload_version`` and ``base_body_sha256`` -- version alone is not an
    identity once ``--allow-republish`` exists. Returns the chosen representation
    dict, or ``None`` if none is usable. (Host mirror of the installer's
    ``_select_rep``; pinned against it by a test.)"""
    best = None
    for rep in body.get("representations", []):
        fmt = rep.get("format")
        if fmt == DELTA_FORMAT:
            if (not delta_capable
                    or rep.get("base_payload_version") != golden_payload_version
                    or not base_body_sha256
                    or rep.get("base_body_sha256") != base_body_sha256):
                continue
        elif fmt != "full":
            continue                                    # unknown transport -- skip
        if rep.get("enc") and rep["enc"].get("alg") != PAYLOAD_ALG:
            continue                                    # unknown cipher -- skip
        if best is None or rep.get("size", 1 << 62) < best.get("size", 1 << 62):
            best = rep
    return best
