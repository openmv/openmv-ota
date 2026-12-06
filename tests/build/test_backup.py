"""openmv_backup: a few KB that outlive a reset, and the installer's hold record beside them."""

from __future__ import annotations

import array
import struct

import pytest

from openmv_ota.build.device import openmv_backup as kb


def _bytes(n=4096):
    mem = bytearray(n)
    return mem, kb._region_of(memoryview(mem))


def _words(n=1020):
    mem = array.array("I", [0] * n)
    return mem, kb._region_of(memoryview(mem))


@pytest.fixture(autouse=True)
def _unbound():
    yield
    kb._s = None


def _reset(region, store=None, persistent=False):
    """A reset: the module comes back with nothing in RAM, the memory as it was."""
    kb._use(region, store, persistent)


def test_the_region_is_read_by_its_element_size():
    assert isinstance(_bytes()[1], kb._Bytes)                 # STM32 backup SRAM
    assert isinstance(_words()[1], kb._Words)                 # the AE3's SRAM, the RT1062's regs


def test_a_byte_wide_memory_is_written_a_word_at_a_time():
    """Each store is a whole word: a slice write through mem_backup's memoryview resets the N6
    on firmware without micropython#19658."""
    mem = bytearray(256)
    stores = []

    def poke(off, word):
        stores.append(off)
        mem[off:off + 4] = word.to_bytes(4, "little")
    _reset(kb._region_of(memoryview(mem), poke))
    kb.set("k", "v")
    kb.set_hold(b"abcdef 1 1 0")
    assert stores and all(off % 4 == 0 for off in stores)
    _reset(kb._region_of(memoryview(mem)))                     # read back through plain slices
    assert kb.get("k") == "v" and kb.hold() == b"abcdef 1 1 0"


@pytest.mark.parametrize("make", [_bytes, _words], ids=["bytes", "words"])
def test_what_is_set_is_there_after_a_reset(make):
    _mem, region = make()
    _reset(region)
    assert kb.capacity() == (region.size() - 16) // 2 // 4 * 4 - 12 and not kb.persistent()
    assert kb.get("boots") is None and kb.get("boots", 0) == 0
    kb.set("boots", 1)
    kb.set("cfg", {"mode": "night", "gain": [1, 2]})
    _reset(region)
    assert kb.get("boots") == 1 and kb.get("cfg") == {"mode": "night", "gain": [1, 2]}
    kb.delete("boots")
    kb.delete("never-set")
    _reset(region)
    assert kb.get("boots") is None and kb.get("cfg")["mode"] == "night"


def test_writes_alternate_copies_and_a_write_cut_short_keeps_the_last_good_one():
    mem, region = _bytes()
    _reset(region)
    kb.set("a", 1)
    kb.set("a", 2)
    half = (region.size() - 16) // 2 // 4 * 4
    seqs = [struct.unpack("<H", bytes(mem[o + 4:o + 6]))[0] for o in (0, half)]
    assert sorted(seqs) == [1, 2]                              # one copy each, newest wins

    class _Cut:
        """The power goes after the body, before the header."""
        def __init__(self, r):
            self.r, self.writes = r, 0

        def size(self):
            return self.r.size()

        def read(self, off, n):
            return self.r.read(off, n)

        def write(self, off, data):
            self.writes += 1
            if self.writes == 2:
                raise OSError("power cut")
            self.r.write(off, data)
    cut = _Cut(region)
    _reset(cut)
    with pytest.raises(OSError, match="power cut"):
        kb.set("a", 3)
    _reset(region)
    assert kb.get("a") == 2


def test_an_unchanged_value_is_not_written_again():
    _mem, region = _bytes()
    writes = []
    real = region.write
    region.write = lambda off, data: writes.append(off) or real(off, data)
    _reset(region)
    kb.set("x", [1, 2])
    n = len(writes)
    kb.set("x", [1, 2])
    assert len(writes) == n


def test_the_store_refuses_what_it_cannot_hold_and_keys_that_are_not_the_apps():
    _mem, region = _bytes(256)
    _reset(region)
    with pytest.raises(ValueError, match="holds %d bytes" % kb.capacity()):
        kb.set("big", "x" * 400)
    for bad in ("", "_ota", 7):
        with pytest.raises(ValueError):
            kb.set(bad, 1)
    with pytest.raises(ValueError, match="openmv_ota's"):
        kb.delete("_hold")


def test_a_copy_that_does_not_read_as_one_is_skipped():
    mem, region = _bytes(512)
    _reset(region)
    kb.set("k", "v")
    half = (region.size() - 16) // 2 // 4 * 4
    good = bytes(mem[0:half])

    def copy0(head_and_body):
        mem[0:len(head_and_body)] = head_and_body
        _reset(region)
        return kb.get("k")
    body = b'{"k": "v"}'
    crc = __import__("binascii").crc32(body) & 0xFFFFFFFF
    assert copy0(b"XXXX" + good[4:]) is None                                   # no magic
    assert copy0(kb._MAGIC + struct.pack("<HHI", 1, 9999, crc)) is None        # too long
    assert copy0(kb._MAGIC + struct.pack("<HHI", 1, len(body), crc ^ 1) + body) is None
    nojson = b"{nope}"
    assert copy0(kb._MAGIC + struct.pack("<HHI", 1, len(nojson),
                                         __import__("binascii").crc32(nojson)) + nojson + b"\0\0") is None
    lst = b"[1, 2]"
    assert copy0(kb._MAGIC + struct.pack("<HHI", 1, len(lst),
                                         __import__("binascii").crc32(lst)) + lst + b"\0\0") is None


def test_the_sequence_wraps():
    assert kb._newer(0, 0xFFFF) and not kb._newer(0xFFFF, 0) and kb._newer(5, 5)


def test_registers_alone_hold_the_hold_record_and_no_store():
    """The RT1062 without an EEPROM: 16 bytes of SNVS registers, openmv_ota's."""
    mem, region = _words(4)
    _reset(region)
    assert kb.capacity() == 0 and kb.get("x", "d") == "d" and not kb.persistent()
    with pytest.raises(OSError, match="no backup store"):
        kb.set("x", 1)
    kb.delete("x")
    assert kb.set_hold(b"abcdef 2 1 0") and kb.hold() == b"abcdef 2 1 0"
    assert list(mem[:2]) == [0, 0]                              # the hold is the last 8 bytes


def test_the_hold_record_round_trips_saturates_and_reads_nothing_when_damaged():
    mem, region = _bytes(64)
    _reset(region)
    assert kb.hold() == b""                                     # blank memory: no record
    kb.set_hold(b"abcdef0123 20 3 300")                         # a file's full sha, big counts
    assert kb.hold() == b"abcdef 15 3 255"
    mem[-8] ^= 1                                                # a flipped bit
    assert kb.hold() == b""
    kb.set_hold(b"012345 1 1 0")
    assert kb.hold() == b"012345 1 1 0"
    kb.set_hold(b"")
    assert kb.hold() == b"" and bytes(mem[-8:]) == b"\0" * 8


@pytest.mark.parametrize("make", [_bytes, _words], ids=["bytes", "words"])
def test_the_watchdog_mark_sits_between_the_store_and_the_hold_record(make):
    mem, region = make()
    _reset(region)
    kb.set("k", "v" * (kb.capacity() - 10))                  # the store as full as it goes
    kb.set_hold(b"abcdef 1 2 3")
    assert kb.wdt_mark() is False
    assert kb.set_wdt_mark(True) is True and kb.wdt_mark() is True
    _reset(region)                                            # it outlives a reset
    assert kb.wdt_mark() is True
    assert kb.get("k") == "v" * (kb.capacity() - 10) and kb.hold() == b"abcdef 1 2 3"
    raw = bytes(memoryview(mem).cast("B"))
    assert raw[-16:-8] == b"OMWDARMD"                         # the 8 bytes before the hold
    kb.set_wdt_mark(False)
    assert kb.wdt_mark() is False and kb.hold() == b"abcdef 1 2 3"
    assert kb.get("k") == "v" * (kb.capacity() - 10)


def test_registers_or_nothing_keep_no_watchdog_mark():
    _reset(kb._region_of(memoryview(array.array("I", [0] * 4))))   # the RT1062's 16 bytes
    assert kb.wdt_mark() is None and kb.set_wdt_mark(True) is False
    _reset(None)
    assert kb.wdt_mark() is None and kb.set_wdt_mark(False) is False


def test_a_board_without_backup_memory_has_neither():
    _reset(None)
    assert kb.hold() is None and kb.set_hold(b"abcdef 1 1 0") is False
    assert kb.capacity() == 0 and kb.get("x") is None


def test_on_a_host_there_is_no_backup_memory():
    kb._s = None
    assert kb.hold() is None                                    # no machine module here


class _I2C:
    """An M24C32 on a bus: 16-bit addresses, a write NAKed for `busy` polls after it."""

    def __init__(self, busy=2):
        self.mem, self.busy, self.left, self.pages = bytearray(4096), busy, 0, []

    def readfrom_mem(self, addr, off, n, addrsize=8):
        assert addr == 0x50 and addrsize == 16
        return self.mem[off:off + n]

    def writeto_mem(self, addr, off, data, addrsize=8):
        assert addrsize == 16 and off // 32 == (off + len(data) - 1) // 32   # one page at most
        self.mem[off:off + len(data)] = data
        self.pages.append((off, len(data)))
        self.left = self.busy

    def writeto(self, addr, data):
        if self.left:
            self.left -= 1
            raise OSError(19)
        return 0


def test_the_eeprom_keeps_the_store_through_a_power_cut():
    _mem, regs = _words(4)
    bus = _I2C()
    slept = []
    _reset(regs, kb._Eeprom(bus, slept.append), persistent=True)
    assert kb.persistent() and kb.capacity() == 2048 - 12
    kb.set("calibration", list(range(40)))
    assert len(bus.pages) > 1 and slept                         # paged, and waited out
    _reset(regs, kb._Eeprom(bus, slept.append), persistent=True)
    assert kb.get("calibration") == list(range(40))


def test_an_eeprom_that_never_finishes_a_write_says_so():
    _mem, regs = _words(4)
    _reset(regs, kb._Eeprom(_I2C(busy=99), lambda ms: None), persistent=True)
    with pytest.raises(OSError, match="did not finish"):
        kb.set("x", 1)


def test_the_kept_network_is_openmv_otas_and_outlives_a_reset():
    """run() keeps the recovery settings here while a watchdog is armed; boot.py writes them."""
    _mem, region = _bytes()
    _reset(region)
    assert kb.network() is None
    kb.set("app", 1)
    cfg = {"interface": "wifi", "wifi.ssid": "Home", "wifi.psk": "enc:00"}
    kb.set_network(cfg)
    kb.set_network(cfg)                                         # unchanged: nothing written
    _reset(region)
    assert kb.network() == cfg and kb.get("app") == 1           # the app's keys stay beside it
    with pytest.raises(ValueError, match="openmv_ota's"):
        kb.set("_net", {})                                      # not the app's to set
    kb.set_network(None)
    kb.set_network(None)                                        # already gone: nothing written
    _reset(region)
    assert kb.network() is None and kb.get("app") == 1


def test_no_store_keeps_no_network():
    _mem, region = _words(4)
    _reset(region)
    assert kb.network() is None
    with pytest.raises(OSError, match="no backup store"):
        kb.set_network({"wifi.ssid": "Home"})
