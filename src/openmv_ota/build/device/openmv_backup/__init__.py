"""openmv_backup -- a few KB of state that outlives a reset.

Keys to JSON values, kept in the board's backup memory (``machine.mem_backup``) rather than on
``/flash``: what an app wants back after a watchdog bite, a crash or ``machine.reset()``, with no
flash write -- so it can be written with a watchdog armed::

    import openmv_backup
    openmv_backup.set("boots", openmv_backup.get("boots", 0) + 1)

It outlives every reset. It does NOT outlive a power cut on most boards (``persistent()`` says
which), so keep nothing here that cannot be lost:

- STM32 boards (the OpenMV Cams up to the H7 Plus, the Pure Thermal, the Arduino boards), the N6
  and the AE3: backup SRAM. Lost when the power goes.
- OpenMV Cam RT1062 v6 and later: the M24C32 EEPROM on the secure element's bus (4 KB). Kept
  through a power cut, but a page write takes about 5 ms and wears the part (about a million
  writes): for state that changes now and then, not a counter bumped every frame. This
  backend has not been run on hardware yet.
- Earlier RT1062s: no store (``capacity()`` is 0). Their 16 bytes of SNVS registers are
  openmv_ota's own.

The store is two copies, each a header (magic, sequence, length, CRC-32) and a JSON body, and a
write goes to the older one: a reset or a power cut in the middle of a write leaves the copy
before it. Keys starting with ``_`` are openmv_ota's.

openmv_ota keeps its install-hold record (``hold``/``set_hold``) in the last 8 bytes of the
backup memory, outside the store and in a fixed binary form: it is written on an install's
failure path, under an armed watchdog, where a JSON encode's allocations could start a
collect long enough to bite, and it has to fit the RT1062's registers. The 8 bytes before it
are openmv_wdt's watchdog mark (``wdt_mark``/``set_wdt_mark``), kept the same way for the
same reason.

RAM BUDGET: this module runs inside your application, so its memory is your memory. Nothing is
allocated until the first call. The store is read once and kept parsed: one copy's body (at
most ``capacity()``, about 2 KB; 4 KB on the N6) and the dict it holds. A write encodes the
whole dict again, the same size. The hold record is 8 bytes, read and written in place.
"""

import binascii
import json
import struct

_MAGIC = b"OMB1"
_HEAD = 12                 # magic, sequence (u16), body length (u16), crc32 of the body (u32)
_HOLD = 8                  # openmv_ota's record: the last 8 bytes of the backup memory
_MARK = 8                  # openmv_wdt's watchdog mark: the 8 bytes before it
_MARK_SET = b"OMWDARMD"
_SMALL = 64                # a backup memory under this is registers, not a store (the RT1062)
_EEPROM_ADDR = 0x50        # M24C32, E0-E2 low
_EEPROM_SIZE = 4096
_EEPROM_PAGE = 32
_HOLD_VERSION = 1


class _Bytes:
    """A byte-wide backup memory (STM32 backup SRAM), written a 32-bit word at a time.

    A slice write through ``machine.mem_backup()``'s memoryview resets the N6 at its next soft
    reset on MicroPython without micropython#19658: the store writes the slice's length back into
    the memoryview object, which is const, so on the N6 it is in memory-mapped flash. Stores to
    the memory itself are fine, so ``poke(offset, word)`` stores each word (``_poker``); without
    it (firmware without ``uctypes``) the words go in as 4-byte slices. Offsets and lengths are
    multiples of 4."""

    def __init__(self, mv, poke=None):
        self._mv = mv
        self._poke = poke

    def size(self):
        return len(self._mv)

    def read(self, off, n):
        return bytes(self._mv[off:off + n])

    def write(self, off, data):
        for i in range(0, len(data), 4):
            if self._poke is None:
                self._mv[off + i:off + i + 4] = data[i:i + 4]
            else:
                self._poke(off + i, int.from_bytes(data[i:i + 4], "little"))


class _Words:
    """A backup memory of 32-bit words (the AE3's SRAM, the RT1062's registers), as bytes.
    Offsets and lengths are multiples of 4."""

    def __init__(self, mv):
        self._mv = mv

    def size(self):
        return len(self._mv) * 4

    def read(self, off, n):
        out = bytearray(n)
        for i in range(n // 4):
            out[i * 4:i * 4 + 4] = self._mv[off // 4 + i].to_bytes(4, "little")
        return bytes(out)

    def write(self, off, data):
        for i in range(len(data) // 4):
            self._mv[off // 4 + i] = int.from_bytes(data[i * 4:i * 4 + 4], "little")


class _Eeprom:
    """The M24C32 beside the RT1062's secure element: 4 KB, 32-byte pages, 16-bit addresses."""

    def __init__(self, i2c, sleep_ms):
        self._i2c = i2c
        self._sleep_ms = sleep_ms

    def size(self):
        return _EEPROM_SIZE

    def read(self, off, n):
        return bytes(self._i2c.readfrom_mem(_EEPROM_ADDR, off, n, addrsize=16))

    def write(self, off, data):
        i = 0
        while i < len(data):
            n = min(_EEPROM_PAGE - (off + i) % _EEPROM_PAGE, len(data) - i)   # within a page
            self._i2c.writeto_mem(_EEPROM_ADDR, off + i, data[i:i + n], addrsize=16)
            self._wait()
            i += n

    def _wait(self):
        # The part NAKs its address while it writes a page (about 5 ms).
        for _ in range(20):
            try:
                self._i2c.writeto(_EEPROM_ADDR, b"")
                return
            except OSError:
                self._sleep_ms(1)
        raise OSError("the backup EEPROM did not finish a write")


def _region_of(mv, poke=None):
    """The backup memory behind ``machine.mem_backup(0)``, by its element size."""
    return _Bytes(mv, poke) if len(bytes(mv[:1])) == 1 else _Words(mv)


def _poker(mv):  # pragma: no cover  (device)
    """A 32-bit store into ``mv``'s memory, or None without ``uctypes``."""
    try:
        import machine
        import uctypes
        base, mem32 = uctypes.addressof(mv), machine.mem32
    except Exception:
        return None

    def poke(off, word):
        mem32[base + off] = word
    return poke


def _find_eeprom(sleep_ms):  # pragma: no cover  (device: the secure element's bus)
    try:
        from openmv_se import board
        if board.BUS is None:
            return None
        from machine import I2C
        i2c = I2C(board.BUS, freq=board.FREQ)
        i2c.writeto(_EEPROM_ADDR, b"")             # an ACK: the part is there
    except Exception:
        return None
    return _Eeprom(i2c, sleep_ms)


class _State:
    region = None          # the backup memory (the hold record's home), or None
    store = None           # where the JSON copies live, or None
    store_size = 0
    persistent = False
    cache = None           # (copy index, sequence, dict) of the newest good copy


_s = None


def _use(region, store=None, persistent=False):
    """Bind this module to a backup memory and a store (the device does it on first use)."""
    global _s
    s = _State()
    s.region = region
    if region is not None and store is None and region.size() >= _SMALL:
        store = _Window(region, 0, region.size() - _HOLD - _MARK)
    if store is not None:
        s.store, s.store_size, s.persistent = store, store.size(), persistent
    _s = s
    return s


class _Window:
    """``size`` bytes of ``region`` from ``base``: the store's part of the backup memory."""

    def __init__(self, region, base, size):
        self._r, self._base, self._size = region, base, size & ~3

    def size(self):
        return self._size

    def read(self, off, n):
        return self._r.read(self._base + off, n)

    def write(self, off, data):
        self._r.write(self._base + off, data)


def _state():
    if _s is not None:
        return _s
    try:  # pragma: no cover  (device)
        import machine
        import time
        mv = machine.mem_backup(0)
    except Exception:  # pragma: no cover  (firmware without machine.mem_backup)
        return _use(None)
    region = _region_of(mv, _poker(mv))  # pragma: no cover  (device)
    if region.size() >= _SMALL:  # pragma: no cover  (device)
        return _use(region)
    eeprom = _find_eeprom(time.sleep_ms)  # pragma: no cover  (device: the RT1062)
    return _use(region, eeprom, persistent=eeprom is not None)  # pragma: no cover


# --- the store ------------------------------------------------------------------------------

def capacity():
    """The bytes a value set here may take, encoded as JSON (0: this board has no store)."""
    s = _state()
    return max(0, (s.store_size // 2 & ~3) - _HEAD) if s.store is not None else 0


def persistent():
    """Whether what is set here outlives a power cut, not only a reset."""
    return _state().persistent


def _newer(a, b):
    return (a - b) & 0xFFFF < 0x8000


def _read(s):
    """``(index, seq, dict)`` of the newest good copy, or ``(None, 0, {})``."""
    if s.cache is not None:
        return s.cache
    half = s.store_size // 2 & ~3
    best = (None, 0, {})
    for i in (0, 1):
        head = s.store.read(i * half, _HEAD)
        if head[:4] != _MAGIC:
            continue
        seq, n, crc = struct.unpack("<HHI", head[4:])
        if n > half - _HEAD:
            continue
        body = s.store.read(i * half + _HEAD, (n + 3) & ~3)[:n]
        if binascii.crc32(body) & 0xFFFFFFFF != crc:
            continue
        try:
            d = json.loads(body)
        except ValueError:
            continue
        if isinstance(d, dict) and (best[0] is None or _newer(seq, best[1])):
            best = (i, seq, d)
    s.cache = best
    return best


def _write(s, d):
    body = json.dumps(d).encode()
    half = s.store_size // 2 & ~3
    if len(body) > half - _HEAD:
        raise ValueError("the backup store holds %d bytes; this is %d" % (half - _HEAD, len(body)))
    i, seq, _ = _read(s)
    j = 1 if i == 0 else 0                           # the older copy, or the first
    seq = (seq + 1) & 0xFFFF
    pad = body + b"\0" * (-len(body) % 4)
    # Body first, header last: a write cut short leaves this copy's old header, whose CRC the
    # new body does not match, so the newest good copy is still the other one.
    s.store.write(j * half + _HEAD, pad)
    s.store.write(j * half, _MAGIC + struct.pack("<HHI", seq, len(body),
                                                  binascii.crc32(body) & 0xFFFFFFFF))
    s.cache = (j, seq, d)


def _key(key):
    if not isinstance(key, str) or not key:
        raise ValueError("a backup key is a non-empty string")
    if key.startswith("_"):
        raise ValueError("keys starting with '_' are openmv_ota's")
    return key


def get(key, default=None):
    """The value set under ``key``, or ``default``."""
    s = _state()
    if s.store is None:
        return default
    return _read(s)[2].get(key, default)


def set(key, value):
    """Keep ``value`` (anything JSON can encode) under ``key``. ``OSError`` on a board with no
    store; ``ValueError`` when the whole store would no longer fit (``capacity()``). Writes only
    when the value changes."""
    s = _state()
    if s.store is None:
        raise OSError("this board has no backup store")
    d = dict(_read(s)[2])
    if _key(key) in d and d[key] == value:
        return
    d[key] = value
    _write(s, d)


def delete(key):
    """Forget ``key`` (nothing if it was not set)."""
    s = _state()
    if s.store is None:
        return
    d = dict(_read(s)[2])
    if _key(key) in d:
        del d[key]
        _write(s, d)


# --- openmv_ota's install-hold record -------------------------------------------------------
# Two little-endian words: the failed image's sha256 prefix (24 bits), its failures in a row (4)
# and the images failed in a row (4); then the boots held since (8), the record's version (4),
# 4 spare bits, and a CRC-16 (the low half of a CRC-32) over the rest.

def _sat(v, bits):
    return max(0, min(int(v), (1 << bits) - 1))


def hold():
    """openmv_ota's hold record as text (``b"<sha6> <n> <m> <b>"``), ``b""`` for none, or None
    when the board has no backup memory (the record is then a file on /flash)."""
    s = _state()
    if s.region is None:
        return None
    raw = s.region.read(s.region.size() - _HOLD, _HOLD)
    w0, w1 = struct.unpack("<II", raw)
    if (w1 >> 8) & 0xF != _HOLD_VERSION or \
            binascii.crc32(raw[:6]) & 0xFFFF != w1 >> 16:
        return b""
    return b"%06x %d %d %d" % (w0 & 0xFFFFFF, (w0 >> 24) & 0xF, w0 >> 28, w1 & 0xFF)


def set_hold(rec):
    """Keep ``rec`` (``hold()``'s text; empty: none). False when the board has no backup memory.
    A memory write: no flash erase, so it is safe under an armed watchdog."""
    s = _state()
    if s.region is None:
        return False
    raw = b"\0" * _HOLD
    if rec:
        sha, n, m, b = rec.split()
        w0 = int(sha[:6], 16) | _sat(n, 4) << 24 | _sat(m, 4) << 28
        low = struct.pack("<IH", w0, _sat(b, 8) | _HOLD_VERSION << 8)
        raw = low + struct.pack("<H", binascii.crc32(low) & 0xFFFF)
    s.region.write(s.region.size() - _HOLD, raw)
    return True


# --- openmv_wdt's watchdog mark ------------------------------------------------------------
# Set while a hardware watchdog is armed, cleared by every reset the library makes on purpose:
# found set at boot, the reset was one nobody asked for (see openmv_wdt.reset_cause). Only the
# boards whose chip loses its reset flags before the firmware runs use it.

def wdt_mark():
    """Whether openmv_wdt's watchdog mark is set; None when the board has a memory too small
    to keep it beside the hold record (the earlier RT1062s) or none at all."""
    s = _state()
    if s.region is None or s.region.size() < _SMALL:
        return None
    return s.region.read(s.region.size() - _HOLD - _MARK, _MARK) == _MARK_SET


def set_wdt_mark(on):
    """Set or clear openmv_wdt's watchdog mark. False when the board cannot keep it. A memory
    write, two words: safe under an armed watchdog."""
    if wdt_mark() is None:
        return False
    s = _state()
    s.region.write(s.region.size() - _HOLD - _MARK, _MARK_SET if on else b"\0" * _MARK)
    return True


# --- openmv_ota's Wi-Fi settings, waiting for a boot to save them --------------------------
# The first check-in that gets through saves the network for recovery, to a file on /flash. With
# a watchdog armed that write is not made (relax() cannot feed through a flash erase), so the
# settings wait here, under a key of openmv_ota's, and boot.py writes them before the app runs.
# The settings, not the file: its comments would take a third of a 2 KB store.

_NET = "_net"


def network():
    """The recovery settings (a dict) openmv_ota is keeping for the next boot to save, or None."""
    s = _state()
    if s.store is None:
        return None
    return _read(s)[2].get(_NET)


def set_network(cfg):
    """Keep the recovery settings ``cfg`` for the next boot to save, or forget them (None).
    ``OSError`` on a board with no store; ``ValueError`` when the store would no longer fit."""
    s = _state()
    if s.store is None:
        raise OSError("this board has no backup store")
    d = dict(_read(s)[2])
    if d.get(_NET) == cfg:
        return
    if cfg is None:
        del d[_NET]
    else:
        d[_NET] = cfg
    _write(s, d)
