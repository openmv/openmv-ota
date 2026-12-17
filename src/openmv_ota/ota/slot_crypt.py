"""The ROMFS slot cipher, as the host sees it.

A board whose boot stub keeps the slots ciphertext at rest (``StubLayout.encrypted``) boots one
slot through the chip's memory cipher engine and leaves the other unmapped; the installer writes
that one, applying the engine's keystream itself (the ``flash_crypt`` C module the firmware
build carries). The key is the chip's own and never leaves it, so the host cannot read or write
a slot's ciphertext -- what it can do, and does here, is name the two inputs the stub and the
installer must agree on for every image:

* the **tweak** -- 80 bits of SHA-256 over a label, the slot index and the SHA-256 of the
  trailer's signed region (the stub's ``common/slot_tweak.c``, pinned to this by a test);
* the **ciphered size** -- how far from the slot's start the cipher reaches: the filesystem
  image and every component, rounded up to the engine's 4 KiB region grain. The pad after it,
  the status sector and the trailer stay in the clear.

The manifest carries both inputs' raw material (``trailer_sha256``, ``crypt_size``), signed, so
the installer knows the keystream before the first body byte arrives (a streamed image delivers
its trailer last). The keystream itself is here only for tests, with a key they choose.
"""

from __future__ import annotations

import hashlib
import struct

from .trailer import Trailer, signed_region

TWEAK_SIZE = 10
CRYPT_GRAIN = 4096                      # the engine's region addresses are 4 KiB aligned
_LABEL = b"omv-slot-crypt-1"            # the stub's slot_label: changing it changes every keystream


def trailer_sha256(t: Trailer) -> bytes:
    """SHA-256 of the trailer's signed region: what the slot tweak is derived from."""
    return hashlib.sha256(signed_region(t)).digest()


def slot_tweak(index: int, trailer_hash: bytes) -> bytes:
    """The tweak slot ``index`` (0 = A, 1 = B) ciphers an image under, from its trailer's
    signed-region hash -- the device derives the same from the manifest's ``trailer_sha256``."""
    if len(trailer_hash) != 32:
        raise ValueError("trailer_sha256 must be 32 bytes")
    h = hashlib.sha256(_LABEL + struct.pack("<I", index) + trailer_hash).digest()
    return h[:TWEAK_SIZE]


def crypt_size(t: Trailer, slot_body_end: int | None = None) -> int:
    """How many bytes from the slot's start the cipher covers for this image: the body and
    every component, rounded up to :data:`CRYPT_GRAIN`, never past the status sector
    (``slot_body_end``, when the caller knows the slot geometry)."""
    used = t.body_size
    for c in t.components:
        used = max(used, c.offset + c.size)
    used = (used + CRYPT_GRAIN - 1) // CRYPT_GRAIN * CRYPT_GRAIN
    if slot_body_end is not None:
        used = min(used, slot_body_end)
    return used


def keystream_xor(key: bytes, tweak: bytes, addr: int, data: bytes) -> bytes:
    """``data`` as the engine stores it at flash address ``addr`` (and back): the AES-128
    stream the stub reproduces in ``mce_stream.c``. For tests, with a key they choose."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if len(key) != 16 or len(tweak) != TWEAK_SIZE:
        raise ValueError("key must be 16 bytes and the tweak 10")
    out = bytearray(data)
    pos = 0
    while pos < len(out):
        block = (addr >> 4) & 0x0FFFFFFF
        ctr = tweak[:8] + b"\x00\x00" + tweak[8:10] + struct.pack(">I", block)
        ks = Cipher(algorithms.AES(key), modes.CTR(ctr)).encryptor().update(bytes(16))[::-1]
        off = addr & 15
        n = min(16 - off, len(out) - pos)
        for i in range(n):
            out[pos + i] ^= ks[off + i]
        pos += n
        addr += n
    return bytes(out)


def bee_keystream_xor(key: bytes, tweak: bytes, addr: int, data: bytes) -> bytes:
    """The same for the i.MX RT1062's bus encryption engine (the stub's ``bee_stream.c``):
    AES-128 over ``tweak || 00 00 || BE32(addr >> 4)``, the block's bytes in address order.
    For tests, with a key they choose."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if len(key) != 16 or len(tweak) != TWEAK_SIZE:
        raise ValueError("key must be 16 bytes and the tweak 10")
    out = bytearray(data)
    pos = 0
    while pos < len(out):
        ctr = tweak + b"\x00\x00" + struct.pack(">I", addr >> 4)
        ks = Cipher(algorithms.AES(key), modes.CTR(ctr)).encryptor().update(bytes(16))
        off = addr & 15
        n = min(16 - off, len(out) - pos)
        for i in range(n):
            out[pos + i] ^= ks[off + i]
        pos += n
        addr += n
    return bytes(out)



# --- The Alif Ensemble (the OpenMV AE3): a block cipher with no address in it ---------------

ECB_SLOT_KEY_LABEL = b"omvslt"
FLASH_KEY_MAGIC = b"OMVF\x01"
FLASH_KEY_PLACE = 64                    # bytes per place in the key area's first 256
FLASH_KEY_PLACES = 4


def aes_block(key: bytes, block: bytes, encrypt: bool = True) -> bytes:
    """One AES-128 block operation and nothing else: the primitive the AE3's engine is, and a
    key derivation's one block. (A single block through CBC with a zero IV is that operation;
    each call starts a new one, so nothing chains.)"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if len(key) != 16 or len(block) != 16:
        raise ValueError("key and block must be 16 bytes")
    c = Cipher(algorithms.AES(key), modes.CBC(bytes(16)))
    return (c.encryptor() if encrypt else c.decryptor()).update(block)


def ecb_slot_key(flash_key: bytes, tweak: bytes) -> bytes:
    """The key a slot image is ciphered under on the AE3 (the stub's ``ecb_slot.c``): one AES
    block under the camera's flash key, ``tweak || "omvslt"``."""
    if len(flash_key) != 16 or len(tweak) != TWEAK_SIZE:
        raise ValueError("flash key must be 16 bytes and the tweak 10")
    return aes_block(flash_key, tweak + ECB_SLOT_KEY_LABEL)


def _ecb(key: bytes, data: bytes, encrypt: bool) -> bytes:
    if len(key) != 16 or len(data) % 16:
        raise ValueError("key must be 16 bytes and the data whole 16-byte blocks")
    return b"".join(aes_block(key, data[i:i + 16][::-1], encrypt)[::-1] for i in range(0, len(data), 16))


def ecb_encrypt(key: bytes, data: bytes) -> bytes:
    """``data`` as the AE3's flash holds it under slot key ``key``: AES-128 a block at a
    time, each block's bytes reversed going in and coming out, as the chip's engine deciphers
    them. For tests and the fleet's read-back, with a key they know."""
    return _ecb(key, data, True)


def ecb_decrypt(key: bytes, data: bytes) -> bytes:
    """What the AE3's engine reads out of stored ``data`` under slot key ``key``."""
    return _ecb(key, data, False)


def flash_key(area: bytes) -> bytes | None:
    """The camera's flash key out of the first 256 bytes of an AE3's key area (the stub's
    ``flash_key_read``): the first place whose commit word and key word are both whole."""
    for off in range(0, FLASH_KEY_PLACE * FLASH_KEY_PLACES, FLASH_KEY_PLACE):
        place = area[off:off + FLASH_KEY_PLACE]
        if place[:len(FLASH_KEY_MAGIC)] != FLASH_KEY_MAGIC:
            continue
        key = place[32:48]
        if bytes(b ^ 0xFF for b in key) == place[48:64]:
            return bytes(key)
    return None


FLASH_KEY_BIND_LABEL = b"omv-flash-bind-1"


def flash_key_binding(key: bytes) -> bytes:
    """What a key record's word 6 holds for the flash key ``key`` on a camera that keeps its own
    (the stub's ``flash_key_bind_input``, hashed: ``key_store.bind``): the firmware ciphers
    nothing under a key the newest record does not bind."""
    return hashlib.sha256(FLASH_KEY_BIND_LABEL + key).digest()
