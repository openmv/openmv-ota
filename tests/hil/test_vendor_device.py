"""The fleet's project keeps the device modules a customer's project keeps, and no others: a copy
of one of the tool's own in device/ is frozen as the project's code, with its line numbers, and the
fleet then builds a bigger firmware than any customer (the OpenMV Cam H7 overflowed on it)."""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "ci", "hil"))
os.environ.setdefault("WIFI_SSID", "")
os.environ.setdefault("WIFI_PASSWORD", "")

import ota_cycle  # noqa: E402

from openmv_ota.project.project import _DEVICE_MODULES  # noqa: E402

TOOLS = ("boot.py", "openmv_rtc.py", "openmv_netcfg.py", "openmv_recovery.py",
         "openmv_slot_engine.py", "__init__.py")


def _checkout(tmp_path):
    dev = tmp_path / "device-src"
    (dev / "openmv_ota").mkdir(parents=True)
    for name in _DEVICE_MODULES + TOOLS:
        (dev / name).write_text("# checkout's %s\n" % name)
    return dev


def test_the_project_gets_the_checkouts_log_and_watchdog_and_loses_the_tools_modules(tmp_path):
    dev, proj = _checkout(tmp_path), tmp_path / "proj"
    (proj / "device").mkdir(parents=True)
    for name in _DEVICE_MODULES + TOOLS:                 # what an earlier run's `cp *.py` left
        (proj / "device" / name).write_text("# stale\n")
    (proj / "device" / "notes.txt").write_text("kept\n")
    (proj / "device" / "my_driver.py").write_text("kept\n")  # not the tool's: not ours to remove
    ota_cycle._vendor_device(str(dev), str(proj))
    left = sorted(os.listdir(proj / "device"))
    assert left == sorted(list(_DEVICE_MODULES) + ["notes.txt", "my_driver.py"])
    for name in _DEVICE_MODULES:
        assert (proj / "device" / name).read_text() == "# checkout's %s\n" % name


def test_a_project_without_a_device_directory_gets_one(tmp_path):
    dev, proj = _checkout(tmp_path), tmp_path / "proj"
    proj.mkdir()
    ota_cycle._vendor_device(str(dev), str(proj))
    assert sorted(os.listdir(proj / "device")) == sorted(_DEVICE_MODULES)
