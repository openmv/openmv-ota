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
from tests import alif_toc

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


def _toc(keys, content, boot=BOOT, unsigned=(), entry=True) -> bytes:
    """A TOC with the device config's entry and the bootloader's, signed but the ``unsigned``."""
    entries = {"DEVICE": alif_toc.DEVICE, "HP_BOOT" if entry else "HP_APP": boot}
    return alif_toc.build(keys.certs["key1"] + keys.certs["key2"], content, entries, unsigned=unsigned)


class Camera:
    """MRAM and the SE, as the script sees them."""

    def __init__(self, toc: bytes, boot: bytes = BOOT, dump: str = _DUMP):
        self.mram = {A.TOC: toc, A.BOOT: boot + bytes(A.BOOT_MAX - len(boot))}
        self.dump = dump
        self.mem32 = {A.USB_MUX: 0x3}                   # P15_0 high: USB to the camera

    def bytearray_at(self, addr, size):
        base = A.TOC if addr >= A.TOC else A.BOOT
        return bytearray(self.mram[base][addr - base:addr - base + size])

    def run(self, script: str) -> str:
        out = io.StringIO()
        mods = {"machine": types.SimpleNamespace(unique_id=lambda: b"\x08\x60\xaa\x40",
                                                 mem32=self.mem32),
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


def test_status_reads_the_se_and_the_toc(chain):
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
        "  boot table        signed with this project's keys (%d bytes)" % len(BOOT),
    ]


def test_status_says_when_the_toc_is_not_this_projects(chain):
    keys, content = chain
    for entry in ("HP_BOOT", "DEVICE"):
        other = A.describe(_status(Camera(_toc(keys, content, unsigned=[entry]))), keys)[-1]
        assert other == ("  boot table        not signed with this project's keys (the TOC's %s entry does "
                         "not carry this project's key certificates)" % entry)
    changed = A.describe(_status(Camera(_toc(keys, content), boot=BOOT[:-1] + b"\x00")), keys)[-1]
    assert "does not name the bootloader" in changed
    assert A.describe(_status(Camera(_toc(keys, content, entry=False))), keys)[-1] == \
        "  boot table        no HP_BOOT entry in the TOC"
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


def test_the_ae3_takes_status_rehearse_and_close():
    for step in ("hash", "open", "nope"):
        with pytest.raises(FlashError, match="takes --step status, rehearse or close"):
            A.device_script(step, None)
    for step in A.PROVISION_STEPS:                  # the camera hands its USB to the SE-UART
        assert "machine.mem32[%d]" % A.USB_MUX in A.device_script(step, None)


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


@pytest.mark.parametrize("hbk1, lcs, step, why", [
    (bytes(16), 1, "close", None),
    (bytes(16), 5, "rehearse", "its SE is not in DM: SE"),
    (b"\x01" * 16, 1, "close", "its HBK1 is not blank"),
    (b"\x01" * 16, 1, "rehearse", None),                # a rehearsal burns nothing
])
def test_provisioning_is_refused_where_it_could_never_be_taken_back(chain, hbk1, lcs, step, why):
    keys, content = chain
    s = _status(Camera(_toc(keys, content), dump=_dump(hbk1, lcs)))
    got = A.refusal(s, keys, step)
    assert (got is None) if why is None else (why in got)
    unsigned = _status(Camera(_toc(keys, content, unsigned=("HP_BOOT",))))
    assert "provisioned, it would boot nothing" in A.refusal(unsigned, keys, step)


_SENT = "TX-->  length=   3 cmd    =   5 command= COMMAND_DOWNLOAD_DONE  chksum = 0xf8\n"
_TESTED = _SENT + "APP Provision ran in TEST MODE!\nAPP Provision Return Code: 0xdeadbeef\n"
_BURNED = _SENT + "APP Provision Return Code: 0x0\n"


@pytest.mark.parametrize("output, step, error", [
    (_TESTED, "rehearse", None),
    (_SENT + "[94m APP Provision ran in TEST MODE!\n [0m\n", "rehearse", None),   # SES 1.104
    (_BURNED, "close", None),
    ("the SE did not respond to the provisioning command\n", "close",
     "did not take the package \\(nothing burned\\): the SE did not respond"),
    (_SENT + "COMMAND_UNKNOWN\n", "close", "may have burned. Power-cycle"),     # sent, unread
    (_SENT + "COMMAND_UNKNOWN\n", "rehearse", "a rehearsal burns nothing"),
    (_BURNED, "rehearse", "rehearsal package as asked; it said: APP Provision Return Code: 0x0"),
    (_TESTED, "close", "provisioning package as asked; it said: APP Provision ran in TEST MODE"),
    ("APP Provision Return Code: 0x5\n", "close", "Return Code: 0x5"),
])
def test_the_se_says_what_it_did_with_the_package(output, step, error):
    if error is None:
        A.verdict(output, step)
    else:
        with pytest.raises(FlashError, match=error):
            A.verdict(output, step)


@pytest.fixture
def provisioning(ae3_camera, monkeypatch, chain):
    """``run`` through to the SE-UART: the camera's USB goes to the SE (its mux), the SE-UART
    appears on the next look, and the toolkit's driver answers as ``answers`` says."""
    from openmv_ota.flash import alif, runner
    from openmv_ota.flash import flash as F
    root, calls = ae3_camera
    camera_run = runner.run_quiet
    state = types.SimpleNamespace(answers=[(0, _TESTED)], packages=[], bauds=[], looks=0,
                                  made=False)

    def run_quiet(argv):
        if argv[1:2] != ["-c"]:
            return camera_run(argv)
        state.bauds.append(int(argv[-2]))
        state.packages.append(open(argv[-1], "rb").read())
        return state.answers.pop(0)

    def comports():
        state.looks += 1
        if state.looks < 2:
            return []
        return [types.SimpleNamespace(device="/dev/ttyUSB1", vid=0x0403, pid=0x6015)]

    monkeypatch.setattr(runner, "run_quiet", run_quiet)
    monkeypatch.setattr(device, "_comports", comports)
    monkeypatch.setattr(F, "_alif_toolkit", lambda project, bl, dry: "/toolkit")
    monkeypatch.setattr(A.time, "sleep", lambda s: None)
    monkeypatch.setattr(ak, "assets", lambda root, board, create=False: (
        {"kcp": b"\x11" * 16, "kce": b"\x22" * 16}, state.made and create))
    assert alif.find_se_uart  # the real finder, over the fake ports
    return root, calls, state


def test_rehearse_sends_the_package_in_test_mode(provisioning, chain, capsys):
    root, calls, state = provisioning
    keys, _ = chain
    state.made = True
    assert L.run(root, BOARD, "rehearse") == 0                 # no --confirm: nothing burns
    [pkg] = state.packages
    assert pkg == ak.provision_package(keys.hbk1, b"\x11" * 16, b"\x22" * 16, test=True)
    assert any(A.device_script("rehearse", None) == argv[-1] for argv in calls)   # USB handed over
    out = capsys.readouterr().out
    assert "back them up now" in out and "burned nothing (TEST_MODE)" in out


@pytest.mark.parametrize("ses, baud", [
    ("SES B4 v1.104.0 Feb 19 2025 18:30:17", 55000),
    ("SES B4 v1.112.0 Aug  5 2026 19:55:28", 57600),
    ("SES B4 v2.0.1", 57600),
])
def test_the_se_uart_speed_is_the_se_firmwares(ses, baud):
    assert A.se_baud(ses) == baud


def test_an_se_firmware_it_cannot_read_is_sent_nothing(provisioning, monkeypatch):
    root, calls, state = provisioning
    monkeypatch.setattr(A, "describe", lambda s, plan: [])
    real = A.parse
    monkeypatch.setattr(A, "parse", lambda out: {"ok": True, "state": dict(
        real(out)["state"], ses="who knows")})
    with pytest.raises(FlashError, match="cannot tell the camera's SE firmware version"):
        L.run(root, BOARD, "rehearse")
    assert state.packages == [] and len(calls) == 1               # the USB was not handed over


def test_close_wants_the_confirm_and_then_burns(provisioning, chain, capsys):
    root, calls, state = provisioning
    keys, _ = chain
    with pytest.raises(FlashError, match="--confirm 0860aa40"):
        L.run(root, BOARD, "close")
    assert state.packages == []
    state.answers = [(0, _BURNED)]
    assert L.run(root, BOARD, "close", confirm="0860aa40") == 0
    assert state.bauds == [55000]                                  # its SE firmware: 1.104, once
    assert state.packages[-1] == ak.provision_package(keys.hbk1, b"\x11" * 16, b"\x22" * 16,
                                                      test=False)
    assert "HBK1, Kcp and Kce burned" in capsys.readouterr().out


def test_a_camera_that_could_not_take_it_back_is_sent_nothing(provisioning, chain, monkeypatch):
    root, calls, state = provisioning
    keys, content = chain
    provisioned = _status(Camera(_toc(keys, content), dump=_dump(lcs=5)))
    monkeypatch.setattr(A, "parse", lambda out: {"ok": True, "state": dict(provisioned)})
    with pytest.raises(FlashError, match="its SE is not in DM.*nothing sent"):
        L.run(root, BOARD, "close", confirm="0860aa40")
    assert state.packages == [] and len(calls) == 1               # status only


def test_no_se_uart_no_package(provisioning, monkeypatch):
    root, calls, state = provisioning
    monkeypatch.setattr(device, "_comports", lambda: [])
    clock = iter(range(0, 1000, 5))
    monkeypatch.setattr(A.time, "monotonic", lambda: next(clock))
    with pytest.raises(FlashError, match="no AE3 in SE-UART maintenance mode"):
        L.run(root, BOARD, "rehearse")
    assert state.packages == []


_FAKE_ISP = {
    "isp/__init__.py": "",
    "isp/serialport.py": """
import json, os
LOG = os.environ["FAKE_ISP_LOG"]
def log(*a):
    with open(LOG, "a") as f:
        f.write(json.dumps(a) + "\\n")
class serialPort:
    def __init__(self, baud): log("baud", baud)
    def setPort(self, port): log("port", port)
    def openSerial(self): return True
    def setBaudRate(self, baud): pass
    def setVerbose(self, v): pass
    def closeSerial(self): log("closed")
""",
    "isp/isp_protocol.py": "ISP_COMMAND_DMPU = 0x1D\nISP_COMMAND_DOWNLOAD_DONE = 5\n"
                           "ISP_COMMAND_ACK = 0xFE\n",
    "isp/isp_util.py": """
from .serialport import log
def put_target_in_maintenance_mode(p, baud, info): log("maintenance", baud)
""",
    "isp/isp_core.py": """
import os
from .serialport import log
def isp_start(p): log("start")
def isp_stop(p): log("stop")
def isp_download_data(p, data): log("data", len(data)); return True
def isp_build_packet(p, cmd, data=None, n=None):
    log("packet", cmd)
    if cmd == 5:
        print(os.environ["FAKE_ISP_SAYS"])
    return [3, int(os.environ.get("FAKE_ISP_REPLY", "254")), 0xFF]
""",
}


def test_the_driver_sends_the_package_over_the_toolkits_isp(tmp_path, monkeypatch):
    """The driver as it runs: the toolkit's ISP modules (faked here) take the SE to maintenance
    mode, the DMPU command, the package in sixteen-byte chunks, and the end of it."""
    import json
    import subprocess
    tk = tmp_path / "toolkit"
    for rel, text in _FAKE_ISP.items():
        (tk / rel).parent.mkdir(parents=True, exist_ok=True)
        (tk / rel).write_text(text)
    pkg = tmp_path / "assets.bin"
    pkg.write_bytes(bytes(ak.PACKAGE_SIZE))
    log = tmp_path / "isp.log"
    env = dict(__import__("os").environ, FAKE_ISP_LOG=str(log), FAKE_ISP_SAYS=_BURNED)
    r = subprocess.run([sys.executable, "-c", A._DRIVER, str(tk), "/dev/ttyUSB1", "57600",
                        str(pkg)], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    A.verdict(r.stdout, "close")
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert calls[:4] == [["baud", 57600], ["port", "/dev/ttyUSB1"], ["maintenance", 57600],
                         ["start"]]
    assert calls[4] == ["packet", 0x1D] and calls[-3:] == [["packet", 5], ["stop"], ["closed"]]
    assert [c for c in calls if c[0] == "data"] == [["data", 16]] * (ak.PACKAGE_SIZE // 16)
    # an SE that does not ACK the command: nothing of the package is sent, and the host is told
    log.unlink()
    env["FAKE_ISP_REPLY"] = "0"
    r = subprocess.run([sys.executable, "-c", A._DRIVER, str(tk), "/dev/ttyUSB1", "55000",
                        str(pkg)], capture_output=True, text=True, env=env)
    assert r.returncode != 0
    with pytest.raises(FlashError, match="did not take the package"):
        A.verdict(r.stdout + r.stderr, "close")
    assert not [c for c in map(json.loads, log.read_text().splitlines()) if c[0] == "data"]


def test_close_without_the_oem_assets_sends_nothing(provisioning, monkeypatch):
    """A project whose Alif keys came before the OEM keys makes them at a rehearsal, never at a
    close: a burn takes only what the project already keeps (and has backed up)."""
    from openmv_ota.project.errors import ProjectError
    root, calls, state = provisioning

    def no_assets(root, board, create=False):
        assert not create
        raise ProjectError("no Alif OEM assets (Kcp, Kce)")
    monkeypatch.setattr(ak, "assets", no_assets)
    with pytest.raises(FlashError, match="no Alif OEM assets"):
        L.run(root, BOARD, "close", confirm="0860aa40")
    assert state.packages == []
