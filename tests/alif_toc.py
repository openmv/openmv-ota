"""An AE3 TOC as Alif's toolkit writes one: each entry's object (its certificates), then the entry
table, at the end of the 8 KiB the bootloader's TOC partition holds."""

from __future__ import annotations

import hashlib
import struct

from openmv_ota.project import alif_keys as ak

SIZE = 8192
DEVICE = b"the device config"


def content_cert(content_priv, image: bytes) -> bytes:
    """A content certificate as the toolkit writes one for a single image."""
    body = (struct.pack("<IIII", ak.CONTENT_CERT_TOKEN, ak.CERT_VERSION, 119, 0x1010F)
            + ak.n_and_np(content_priv.public_key()) + bytes(12) + hashlib.sha256(image).digest()
            + b"\xff\xff\xff\xff" + struct.pack("<II", len(image), 0))
    assert len(body) == 476
    return body + ak._sign(content_priv, body)


def build(chain: bytes, content_priv, entries: dict[str, bytes], *, unsigned=()) -> bytes:
    """A TOC with these entries (name: the image it names), each signed under ``chain`` (Key1 and
    Key2) but the ``unsigned`` ones."""
    objects = {n: b"x" * 64 if n in unsigned else chain + content_cert(content_priv, image)
               for n, image in entries.items()}
    start = ak.TOC_END - (sum(map(len, objects.values())) + ak.TOC_ENTRY * (1 + len(entries)) + 16)
    table = ak.TOC_MAGIC + struct.pack("<HHHH", ak.TOC_ENTRY, len(entries), ak.TOC_ENTRY, 1) + bytes(16)
    for name, image in entries.items():
        table += struct.pack("<5I", start, len(image), 4, 0x42, 0x01000000) + name.encode().ljust(12, b"\0")
        start += len(objects[name])
    toc = b"".join(objects.values()) + table + bytes(16)
    return bytes(SIZE - len(toc)) + toc
