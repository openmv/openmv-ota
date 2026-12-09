"""``flash lockdown`` on the AE3 (openmv_ota.flash.lockdown_alif): status only. The script runs
here against a simulated camera: MRAM holding a TOC and a bootloader, and an ``alif.info()``
that prints the SE's device data as the firmware does (the dump is the AE3 secure node's)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import struct
import sys
import types

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from openmv_ota.flash import device
from openmv_ota.flash import lockdown as L
from openmv_ota.flash import lockdown_alif as A
from openmv_ota.flash.errors import FlashError
from openmv_ota.project import alif_keys as ak

BOARD = "OPENMV_AE3"

# The AE3 secure node's alif.info(), 2026-12-08: SE firmware 1.104, DM, HBK1 blank. The firmware
# prints the SE's revision buffer past its text.
_DUMP = """SE revision: SES B4 v1.104.0 Feb 19 2025 18:30:17\x008\xff
ALIF_PN:     AE302F80F55D5AE
Raw device data:
 00 b4 00 00 00 00 00 00 41 45 33 30 32 46 38 30
 46 35 35 44 35 41 45 00 4c a4 8f 28 d3 26 7e 1e
 52 07 06 99 5f 1f a3 38 00 00 00 00 00 00 00 00
 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00
 00 00 00 00 00 00 00 00 00 00 00 00 d9 00 00 00
 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00
 04 18 25 29 00 00 02 25 00 00 01 18 00 00 00 00
 00 00 14 80 9b 60 c7 83 00 3c 00 a4 00 00 00 88
 00 00 00 00 00 00 00 00 01 fe 03 00
"""


def _dump(hbk1: bytes = bytes(16), lcs: int = 1) -> str:
    head, raw = _DUMP.split("Raw device data:\n")
    data = bytearray(bytes.fromhex(raw.replace("\n", " ")))
    data[A.HBK1_AT:A.HBK1_AT + 16] = hbk1
    data[A.LCS_AT] = lcs
    rows = [" " + " ".join("%02x" % b for b in data[i:i + 16]) for i in range(0, len(data), 16)]
    return head + "Raw device data:\n" + "\n".join(rows) + "\n"


@pytest.fixture(scope="module")
def chain():
    """The project's Alif keys (RSA-3072: made once) and its content key."""
    privs = {n: rsa.generate_private_key(public_exponent=65537, key_size=3072) for n in ak.KEYS}
    from cryptography.hazmat.primitives import serialization
    public = {n: privs[n].public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        for n in ak.KEYS}
    certs = {c: ak.key_cert(privs[s], privs[n].public_key()) for c, (s, n) in ak.SIGNS.items()}
    return ak.AlifKeys(BOARD, ak.SCHEME, public, certs), privs["content"]


BOOT = bytes(range(256)) * 85 + b"\x01\x02\x03"


def _toc(keys, content, boot=BOOT, sign=True, entry=True) -> bytes:
    """A TOC as the toolkit lays one out: the chain and the bootloader's content certificate,
    then the entry table, whose HP_BOOT entry gives the bootloader's size."""
    body = (struct.pack("<IIII", ak.CONTENT_CERT_TOKEN, ak.CERT_VERSION, 119, 0x1010F)
            + ak.n_and_np(content.public_key()) + bytes(12) + hashlib.sha256(boot).digest()
            + bytes(12))
    certs = keys.certs["key1"] + keys.certs["key2"] + body + ak._sign(content, body) if sign else b"x" * 64
    table = b"OEMTOC01" + bytes(24)
    if entry:
        table += struct.pack("<5I", 0x8057EA80, len(boot), 4, 0x42, 0x01000000) + b"HP_BOOT".ljust(12, b"\0")
    toc = certs + table
    return bytes(A.TOC_SIZE - len(toc)) + toc


class Camera:
    """MRAM and the SE, as the script sees them."""

    def __init__(self, toc: bytes, boot: bytes = BOOT, dump: str = _DUMP):
        self.mram = {A.TOC: toc, A.BOOT: boot + bytes(A.BOOT_MAX - len(boot))}
        self.dump = dump

    def bytearray_at(self, addr, size):
        base = A.TOC if addr >= A.TOC else A.BOOT
        return bytearray(self.mram[base][addr - base:addr - base + size])

    def run(self, script: str) -> str:
        out = io.StringIO()
        mods = {"machine": types.SimpleNamespace(unique_id=lambda: b"\x08\x60\xaa\x40"),
                "uctypes": types.SimpleNamespace(bytearray_at=self.bytearray_at),
                "alif": types.SimpleNamespace(info=lambda: print(self.dump, end=""))}
        sys.modules.update(mods)
        try:
            with contextlib.redirect_stdout(out):
                exec(compile(script, "<lockdown-alif>", "exec"), {})    # noqa: S102
        finally:
            for m in mods:
                del sys.modules[m]
        return out.getvalue()


def _status(cam: Camera) -> dict:
    return A.parse(cam.run(A.device_script("status", None)))["state"]


def test_status_reads_the_se_and_the_tocs_bootloader_entry(chain):
    keys, content = chain
    s = _status(Camera(_toc(keys, content)))
    assert s["uid"] == "0860aa40" and s["lcs"] == 1 and s["hbk1"] == "00" * 16
    assert s["ses"] == "SES B4 v1.104.0 Feb 19 2025 18:30:178"            # printable text only
    assert s["hbk0"] == "4ca48f28d3267e1e520706995f1fa338" and s["dcu"] == "00" * 16
    assert s["boot_size"] == len(BOOT) and s["boot_sha256"] == hashlib.sha256(BOOT).hexdigest()
    assert A.describe(s, keys) == [
        "camera 0860aa40",
        "  SE firmware       SES B4 v1.104.0 Feb 19 2025 18:30:178",
        "  life cycle        DM (1): not provisioned, debug open",
        "  HBK1              blank",
        "  bootloader entry  signed with this project's keys (%d bytes)" % len(BOOT),
    ]


def test_status_says_when_the_toc_is_not_this_projects(chain):
    keys, content = chain
    other = A.describe(_status(Camera(_toc(keys, content, sign=False))), keys)[-1]
    assert other == ("  bootloader entry  not signed with this project's keys (the TOC does not "
                     "carry this project's key certificates)")
    changed = A.describe(_status(Camera(_toc(keys, content), boot=BOOT[:-1] + b"\x00")), keys)[-1]
    assert "does not name the bootloader" in changed
    assert A.describe(_status(Camera(_toc(keys, content, entry=False))), keys)[-1] == \
        "  bootloader entry  no HP_BOOT entry in the TOC"
    big = bytearray(_toc(keys, content))
    at = big.find(b"HP_BOOT") - 16
    struct.pack_into("<I", big, at, A.BOOT_MAX + 1)                   # past the boot partition
    assert _status(Camera(bytes(big)))["boot_sha256"] == ""


@pytest.mark.parametrize("hbk1, lcs, words", [
    ("ours", 5, ["SE (5): provisioned, signatures enforced, debug closed", "this project's root key"]),
    (bytes(range(1, 17)), 0, ["CM (0): chip manufacture", "ANOTHER root key (0102030405060708090a0b0c0d0e0f10)"]),
    (bytes(16), 3, ["unknown (3)", "blank"]),
])
def test_describe_the_life_cycle_and_hbk1(chain, hbk1, lcs, words):
    keys, content = chain
    dump = _dump(keys.hbk1 if hbk1 == "ours" else hbk1, lcs)
    lines = A.describe(_status(Camera(_toc(keys, content), dump=dump)), keys)
    assert words[0] in lines[2] and words[1] in lines[3]


@pytest.mark.parametrize("output", [
    "nothing at all",
    L.MARK + '{"uid": "x"}',
    "SE revision: x\nRaw device data:\n zz\n" + L.MARK + '{"uid": "x"}',
    "Raw device data:\n 00 01\n" + L.MARK + '{"uid": "x"}',
    "SE revision: x\nRaw device data:\n 00 01\n\n" + L.MARK + '{"uid": "x"}',
])
def test_parse_wants_the_dump_and_the_mark(output):
    with pytest.raises(FlashError):
        A.parse(output)


def test_only_status_runs_on_the_ae3():
    for step in ("hash", "close", "nope"):
        with pytest.raises(FlashError, match="flash lockdown burns nothing on the AE3"):
            A.device_script(step, None)


def test_plan_needs_the_projects_alif_keys(tmp_path, monkeypatch, chain):
    with pytest.raises(FlashError, match="no Alif secure boot keys for OPENMV_AE3"):
        A.plan_for(tmp_path, BOARD)
    ak.table_path(tmp_path, BOARD).parent.mkdir(parents=True)
    ak.table_path(tmp_path, BOARD).write_text("{")
    with pytest.raises(FlashError, match="OPENMV_AE3.json"):
        A.plan_for(tmp_path, BOARD)
    monkeypatch.setattr(ak, "read", lambda root, board: chain[0])
    assert A.plan_for(tmp_path, BOARD) is chain[0]


@pytest.fixture
def ae3_camera(tmp_path, monkeypatch, chain):
    """`run` against a simulated AE3: exec runs the script on it."""
    from openmv_ota.flash import runner
    keys, content = chain
    monkeypatch.setattr(A, "plan_for", lambda root, board: keys)
    monkeypatch.setattr(device, "select", lambda raw, serial: device.Camera("/dev/ttyACM9", "SN"))
    cam = Camera(_toc(keys, content))
    calls = []

    def run_quiet(argv):
        calls.append(argv)
        return 0, cam.run(argv[-1])
    monkeypatch.setattr(runner, "run_quiet", run_quiet)
    monkeypatch.setattr(L.time, "sleep", lambda s: None)
    return tmp_path, calls


def test_run_status_on_the_ae3(ae3_camera, capsys):
    root, calls = ae3_camera
    assert L.run(root, BOARD, "status") == 0
    out = capsys.readouterr().out
    assert "camera 0860aa40" in out and "signed with this project's keys" in out
    assert len(calls) == 1


def test_run_refuses_a_burning_step_on_the_ae3_before_it_reaches_the_camera(ae3_camera):
    root, calls = ae3_camera
    with pytest.raises(FlashError, match="burns nothing on the AE3"):
        L.run(root, BOARD, "close", confirm="0860aa40")
    assert calls == []
