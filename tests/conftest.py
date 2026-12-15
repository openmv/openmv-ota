"""Shared fixtures: a real temp firmware git repo and a fake SDK home tree.

Used by both the project and build test suites. No network, no real toolchains.
"""

from __future__ import annotations

import subprocess

import pytest


@pytest.fixture(autouse=True)
def _machine_state(tmp_path_factory, monkeypatch):
    """`build firmware` records what it built in this machine's state dir: each test gets its
    own, so none reads another's record or writes the real one."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


@pytest.fixture(autouse=True)
def _no_real_osv(monkeypatch):
    """CVE scans must never reach api.osv.dev from a test: the default client's
    scan is a no-op here, and a test that wants findings monkeypatches its own."""
    from openmv_ota.server import advisor
    if not hasattr(advisor, "REAL_OSV_SCAN"):    # the unit tests exercise the real one
        advisor.REAL_OSV_SCAN = advisor.OsvClient.scan
    monkeypatch.setattr(advisor.OsvClient, "scan", lambda self, components: [])


OMV_PROTOCOL = (
    "#define OMV_FIRMWARE_VERSION_MAJOR  (5)\n"
    "#define OMV_FIRMWARE_VERSION_MINOR  (0)\n"
    "#define OMV_FIRMWARE_VERSION_PATCH  (0)\n"
)
MPCONFIG = (
    "#define MICROPY_VERSION_MAJOR 1\n"
    "#define MICROPY_VERSION_MINOR 28\n"
    "#define MICROPY_VERSION_MICRO 0\n"
    "#define MICROPY_VERSION_PRERELEASE 0\n"
)
PERSISTENT = "#define MPY_VERSION 6\n#define MPY_SUB_VERSION 3\n"
H7_BOARD = (      # a classic: ROMFS in ONE internal-flash sector (partition == erase block)
    '#define OMV_BOARD_TYPE "H7"\n'
    "#define OMV_ROMFS_PART0_ORIGIN 0x081E0000\n"
    "#define OMV_ROMFS_PART0_LENGTH 0x00020000\n"
)
H7P_BOARD = (     # the H7 Plus: firmware in internal flash, ROMFS on the QSPI part
    '#define OMV_BOARD_TYPE "H7P"\n'
    "#define OMV_FLASH_TXT_ORIGIN                  0x08040000\n"   # the OTA build relinks these
    "#define OMV_FLASH_TXT_LENGTH                  1792K\n"        # for the boot stub
    "#define OMV_ROMFS_PART0_ORIGIN                0x91800000\n"
    "#define OMV_ROMFS_PART0_LENGTH                8M\n"
)
ARDUINO_BOARD = (  # Portenta / Giga / Nicla: MCUboot jumps to 0x08040000, ROMFS on the QSPI part
    '#define OMV_BOARD_TYPE "ARDUINO"\n'
    "#define OMV_FLASH_TXT_ORIGIN                0x08040000\n"   # the OTA build relinks these
    "#define OMV_FLASH_TXT_LENGTH                1792K\n"        # for the boot stub
    "#define OMV_ROMFS_PART0_ORIGIN              0x90B00000\n"
    "#define OMV_ROMFS_PART0_LENGTH              4M\n"
)
N6_BOARD = (
    '#define OMV_BOARD_TYPE "N6"\n'
    "#define OMV_FLASH_TXT_ORIGIN                0x70080000\n"   # the OTA build relinks these
    "#define OMV_FLASH_TXT_LENGTH                3584K\n"        # for the boot stub
    "#define OMV_ROMFS_PART0_ORIGIN 0x70800000\n"
    "#define OMV_ROMFS_PART0_LENGTH 0x01800000\n"
)
RT_BOARD = (      # the RT1062: one FlexSPI part; the image is a header block (FCB, IVT, vectors) then text
    '#define OMV_BOARD_TYPE "RT1060"\n'
    "#define OMV_FLASH_ORIGIN                0x60000000\n"   # the whole part: left alone
    "#define OMV_FLASH_LENGTH                0x00800000\n"
    "#define OMV_FLASH_APP_ORIGIN            0x60040000   // 256K reserved for bootloader\n"   # relinked
    "#define OMV_FLASH_APP_LENGTH            0x007C0000\n"
    "#define OMV_FLASH_TXT_ORIGIN            0x60043000\n"   # moves with it, keeping its offset
    "#define OMV_FLASH_TXT_LENGTH            0x00380000\n"
    "#define OMV_FLASH_FFS_ORIGIN            0x60400000\n"   # /flash: left alone
    "#define OMV_FLASH_FFS_LENGTH            0x00400000\n"
    "#define OMV_ROMFS_PART0_ORIGIN          0x60800000\n"
    "#define OMV_ROMFS_PART0_LENGTH          8M\n"
)
AE3_BOARD = (     # the AE3: two cores in MRAM, each with its own text window; ROMFS0 on the OSPI part
    '#define OMV_BOARD_TYPE "AE3"\n'
    "#if CORE_M55_HP\n"
    "#define OMV_FLASH_ORIGIN                0x80020000\n"   # the OTA build relinks these two
    "#define OMV_FLASH_LENGTH                0x00300000      /* 3MB */\n"   # for the boot stub
    "#define OMV_ROMFS_PART0_ORIGIN          0xa0800000\n"
    "#define OMV_ROMFS_PART0_LENGTH          0x01800000\n"
    "#define OMV_ROMFS_PART1_LENGTH          0x00100000\n"
    "#elif CORE_M55_HE\n"
    "#define OMV_FLASH_ORIGIN                0x80320000\n"   # the HE core's: left alone
    "#define OMV_FLASH_LENGTH                0x0015E000      /* 1.4MB */\n"
    "#define OMV_ROMFS_PART0_LENGTH          0x00100000\n"
    "#endif\n"
)


# A minimal but structurally-valid CA bundle, stubbed in for the network download that
# `project new --ota` does (the real fetcher is covered directly in test_project).
FAKE_CA_BUNDLE = b"-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n"


TEST_KEY_PASSPHRASE = "test-passphrase"


@pytest.fixture(autouse=True)
def _stub_ca_bundle(monkeypatch):
    """Creating an OTA project downloads the CA root bundle; stub that network call
    everywhere so tests stay offline. The dedicated fetch tests import the real
    function directly, so this attribute swap doesn't affect them."""
    from openmv_ota.project import project as _proj
    monkeypatch.setattr(_proj, "_fetch_ca_bundle", lambda *a, **k: FAKE_CA_BUNDLE)


@pytest.fixture(autouse=True)
def _key_passphrase_env(monkeypatch):
    """Signing keys are always encrypted; give the whole suite a fixed build-time passphrase via
    the env resolver so build tests don't each have to thread one (a real user passes
    --key-passphrase-file). A test that needs the 'no passphrase' path deletes this itself."""
    monkeypatch.setenv("OPENMV_OTA_KEY_PASSPHRASE", TEST_KEY_PASSPHRASE)


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def git_cmd():
    """The bare ``git`` helper, for tests that need to mutate a fixture repo."""
    return git


@pytest.fixture
def make_firmware(tmp_path):
    """Create a real temp git repo mimicking an openmv checkout.

    ``omit`` drops a file to exercise error branches; ``with_remote`` toggles the
    origin; ``with_mpy_cross`` leaves a stub mpy-cross binary, built and ignored, so the
    project resolves a path for it.
    """
    def _make(name="fw", *, sdk_version="1.6.0", with_remote=True, with_mpy_cross=False, omit=()):
        repo = tmp_path / name
        (repo / "protocol").mkdir(parents=True)
        if "omv_protocol" not in omit:
            (repo / "protocol" / "omv_protocol.h").write_text(OMV_PROTOCOL)
        if "sdk_version" not in omit:
            (repo / "SDK_VERSION").write_text(sdk_version)
        mp = repo / "lib" / "micropython" / "py"
        mp.mkdir(parents=True)
        if "mpconfig" not in omit:
            (mp / "mpconfig.h").write_text(MPCONFIG)
        (mp / "persistentcode.h").write_text(PERSISTENT)
        mbed = repo / "lib" / "micropython" / "extmod" / "mbedtls"
        mbed.mkdir(parents=True)
        # PEM parsing has been on in the common config for every mbedtls board since
        # micropython 8356e67 (2026-08-13); the OTA tooling REQUIRES it, so the fixture
        # mirrors a current firmware rather than a pre-8356e67 one.
        (mbed / "mbedtls_config_common.h").write_text(
            "#ifndef X\n#define MBEDTLS_X509_USE_C\n#define MBEDTLS_PEM_PARSE_C\n#endif\n")
        for port in ("stm32", "alif"):
            pc = repo / "lib" / "micropython" / "ports" / port / "mbedtls"
            pc.mkdir(parents=True)
            (pc / "mbedtls_config_port.h").write_text(
                '#include <time.h>\n#include "extmod/mbedtls/mbedtls_config_common.h"\n')
        firm_addr = {"OPENMV_N6": "OMV_FIRM_BASE=0x70000000\nOMV_FIRM_ADDR=0x70080000\n",
                     "OPENMV4P": "OMV_FIRM_BASE=0x08000000\nOMV_FIRM_ADDR=0x08040000\n",
                     "OPENMVPT": "OMV_FIRM_BASE=0x08000000\nOMV_FIRM_ADDR=0x08040000\n",
                     "OPENMV_AE3": "OMV_BOOT_ADDR=0x80000000\nOMV_FIRM_ADDR=0x80020000\n",
                     "OPENMV_RT1060": "OMV_FIRM_BASE=0x60000000\nOMV_FIRM_ADDR=0x60000000\n"}
        for b in ("ARDUINO_PORTENTA_H7", "ARDUINO_GIGA", "ARDUINO_NICLA_VISION"):
            firm_addr[b] = "OMV_FIRM_ADDR=0x08040000\n"
        (repo / "boot" / "include").mkdir(parents=True)
        (repo / "boot" / "include" / "header.h").write_text(
            "#ifndef OMV_BOOT_MAGIC_VALUE\n#define OMV_BOOT_MAGIC_VALUE            (0xB00710AD)\n#endif\n")
        for board, content in (("OPENMV_N6", N6_BOARD), ("OPENMV_AE3", AE3_BOARD),
                               ("OPENMV_RT1060", RT_BOARD),
                               ("OPENMV2", H7_BOARD),
                               ("OPENMV4", H7_BOARD), ("OPENMV4P", H7P_BOARD),
                               ("OPENMVPT", H7P_BOARD), ("ARDUINO_PORTENTA_H7", ARDUINO_BOARD),
                               ("ARDUINO_GIGA", ARDUINO_BOARD),
                               ("ARDUINO_NICLA_VISION", ARDUINO_BOARD)):
            d = repo / "boards" / board
            d.mkdir(parents=True)
            (d / "board_config.h").write_text(content)
            if board == "OPENMV_N6":     # where its bootloader is asked for DFU (stub/boot_verify.c)
                (d / "boot_config.h").write_text(
                    "#define OMV_BOOT_MAGIC_ADDR         (0x3401FFFCU)\n"
                    "static const partition_t OMV_BOOT_DFU_PARTITIONS[] = {\n"
                    "  { .type = PTYPE_SPI_FLASH, .region = -1, .rdonly = 1, .start = 0x00000000, "
                    ".limit = 0x00080000, .attr = 0 }, // Boot\n"
                    "  { .type = PTYPE_SPI_FLASH, .region = -1, .rdonly = 0, .start = 0x00080000, "
                    ".limit = 0x00400000, .attr = 0 }, // FIRMWARE\n};\n"
                    "static const partition_t OMV_BOOT_XIP_PARTITIONS[] = {\n"
                    "  { .type = PTYPE_XIP_FLASH, .region = 0, .rdonly = 1, .start = 0x70000000, "
                    ".limit = 0x78000000, .attr = MEMATTR_NORMAL_WB_RA_WA },\n};\n")
            if board == "OPENMV2":       # as the tree's: its keys end the boot partition
                (d / "boot_config.h").write_text(
                    "#define OMV_BOOT_MAGIC_ADDR         (0x1000FFFCU)\n"
                    "static const partition_t OMV_BOOT_DFU_PARTITIONS[] = {\n"
                    "  { .type = PTYPE_AXI_FLASH, .region =  -1, .rdonly = 1, .start = 0x08000000, "
                    ".limit = 0x08008000, .attr = 0 }, // Boot\n"
                    "  { .type = PTYPE_AXI_FLASH, .region =  -1, .rdonly = 0, .start = 0x08010000, "
                    ".limit = 0x080E0000, .attr = 0 }, // Firmware\n};\n")
            if board in ("OPENMV4P", "OPENMVPT"):     # as the tree's: its keys end the boot sector
                (d / "boot_config.h").write_text(
                    "#define OMV_BOOT_MAGIC_ADDR         (0x2001FFFCU)\n"
                    "static const partition_t OMV_BOOT_DFU_PARTITIONS[] = {\n"
                    "  { .type = PTYPE_AXI_FLASH, .region =  -1, .rdonly = 1, .start = 0x08000000, "
                    ".limit = 0x08020000, .attr = 0 }, // Boot\n"
                    "  { .type = PTYPE_AXI_FLASH, .region =  -1, .rdonly = 0, .start = 0x08040000, "
                    ".limit = 0x08200000, .attr = 0 }, // FIRMWARE\n};\n")
            if board == "OPENMV_AE3":
                (d / "boot_config.h").write_text(
                    "#define OMV_BOOT_MAGIC_ADDR         (0x200FFFFCU)\n"
                    "static const partition_t OMV_BOOT_DFU_PARTITIONS[] = {\n"
                    "{ .type = PTYPE_AXI_FLASH, .region= 4, .rdonly = 1, .start = 0x80000000, "
                    ".limit = 0x80020000, .attr = MEMATTR_NORMAL_RA },\n};\n")
            (d / "board_config.mk").write_text(
                "PORT=%s\n" % {"OPENMV_AE3": "alif", "OPENMV_RT1060": "mimxrt"}.get(board, "stm32")
                + firm_addr.get(board, ""))
            if board == "OPENMV4":       # the features an OTA build turns off live here
                (d / "imlib_config.h").write_text(
                    "#ifndef __IMLIB_CONFIG_H__\n#define __IMLIB_CONFIG_H__\n"
                    "#define IMLIB_ENABLE_QRCODES\n#define IMLIB_ENABLE_DATAMATRICES\n"
                    "#define IMLIB_ENABLE_BARCODES\n#define IMLIB_ENABLE_FIND_DISPLACEMENT\n"
                    "#define IMLIB_ENABLE_FIND_LBP\n#define IMLIB_ENABLE_LINPOLAR\n"
                    "#define IMLIB_ENABLE_LOGPOLAR\n#define IMLIB_ENABLE_GET_SIMILARITY\n"
                    "#define IMLIB_ENABLE_AGAST\n#define IMLIB_ENABLE_DESCRIPTOR\n#endif\n")
            if board == "OPENMV2":       # 88 bytes short as an OTA firmware, then 9.4 KB
                (d / "imlib_config.h").write_text(
                    "#ifndef __IMLIB_CONFIG_H__\n#define __IMLIB_CONFIG_H__\n"
                    "#define IMLIB_ENABLE_LENS_CORR\n#endif\n")
                (d / "manifest.py").write_text(     # the drivers its OTA firmware leaves out
                    'include("$(MPY_DIR)/extmod/asyncio")\n'
                    + "".join('freeze ("$(OMV_LIB_DIR)/", "%s.py")\n' % m
                              for m in ("_boot", "rpc", "rtsp", "mqtt", "modbus", "ssd1306",
                                        "bno055", "vl53l1x", "tb6612")))
            if board == "OPENMV_AE3":    # its main core: 9 KB short, 3.3 KB (TrueType), 5.7 KB (3D)
                (d / "imlib_config.h").write_text(
                    "#ifndef __IMLIB_CONFIG_H__\n#define __IMLIB_CONFIG_H__\n"
                    "#define IMLIB_ENABLE_DATAMATRICES\n#define IMLIB_ENABLE_FIND_DISPLACEMENT\n"
                    "#define IMLIB_ENABLE_FIND_LBP\n#define IMLIB_ENABLE_FIND_KEYPOINTS\n"
                    "#define IMLIB_ENABLE_DESCRIPTOR\n#endif\n")
            if board in ("OPENMV4P", "OPENMVPT"):   # the LAB LUT moves to the second region;
                (d / "imlib_config.h").write_text(   # the H7 Plus also drops three decoders
                    "#ifndef __IMLIB_CONFIG_H__\n#define __IMLIB_CONFIG_H__\n"
                    "#define IMLIB_ENABLE_LAB_LUT\n#define IMLIB_ENABLE_QRCODES\n"
                    "#define IMLIB_ENABLE_DATAMATRICES\n#define IMLIB_ENABLE_FIND_DISPLACEMENT\n"
                    "#define IMLIB_ENABLE_FIND_LBP\n#endif\n")
        if with_mpy_cross:
            # as the firmware's build leaves it: a file git ignores, not one it tracks
            mc = repo / "lib" / "micropython" / "mpy-cross" / "build"
            mc.mkdir(parents=True)
            (mc / "mpy-cross").write_text("")
            (repo / ".gitignore").write_text("lib/micropython/mpy-cross/build/\n")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "t@t")
        git(repo, "config", "user.name", "t")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        if with_remote:
            git(repo, "remote", "add", "origin", "git@github.com:openmv/openmv.git")
        return repo
    return _make


@pytest.fixture
def make_sdk(tmp_path):
    """Create a fake SDK home tree."""
    def _make(version="1.6.0", *, vela="5.0.0", stedgeai="0400",
              with_bins=False, windows_layout=False, stamp=...):
        home = tmp_path / ("openmv-sdk-%s" % version)
        home.mkdir(parents=True, exist_ok=True)
        (home / "sdk.version").write_text(version if stamp is ... else stamp)
        if vela:
            sp = home / "python" / ("Lib/site-packages" if windows_layout
                                    else "lib/python3.11/site-packages")
            (sp / ("ethos_u_vela-%s.dist-info" % vela)).mkdir(parents=True, exist_ok=True)
            if with_bins:
                bindir = home / "python" / ("Scripts" if windows_layout else "bin")
                bindir.mkdir(parents=True, exist_ok=True)
                (bindir / ("vela.exe" if windows_layout else "vela")).write_text("")
        if stedgeai:
            sd = home / "stedgeai" / ("stedgeai%s" % stedgeai)
            sd.mkdir(parents=True, exist_ok=True)
            if with_bins:
                u = sd / "Utilities" / ("windows" if windows_layout else "linux")
                u.mkdir(parents=True)
                (u / ("stedgeai.exe" if windows_layout else "stedgeai")).write_text("")
        return home
    return _make


@pytest.fixture(autouse=True)
def _fast_key_kdf(monkeypatch):
    """A private key at rest costs 600 000 PBKDF2 rounds to write and to open, and the suite
    does both thousands of times. The count is a constant the file itself records, so a small
    one here changes nothing a test reads; the test of the real count sets it back."""
    from openmv_ota.ota import keys as _keys
    monkeypatch.setattr(_keys, "KDF_ROUNDS", 1000)
