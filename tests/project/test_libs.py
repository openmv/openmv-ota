"""`project lib status` / `project lib update`: a project's camera libraries against this version's."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from openmv_ota.cli import main
from openmv_ota.project import history
from openmv_ota.project import libs
from openmv_ota.project import project as proj
from openmv_ota.project.errors import ProjectError

NOW = "2026-01-01T00:00:00Z"


def _create(tmp_path, make_firmware, make_sdk, **over):
    root = tmp_path / "proj"
    kwargs = dict(
        firmware=make_firmware(), boards=["OPENMV_N6", "OPENMV_AE3"], product=None, vendor=None,
        sdk_home_override=make_sdk(), install_sdk=False, allow_dirty=True, force=False, now=NOW,
        dev=True, ota=True, ota_keys=2, factory_keys=1,
    )
    kwargs.update(over)
    proj.create_project(root, **kwargs)
    return root


def test_a_new_project_has_this_versions_libraries_and_every_one_is_listed(
        tmp_path, make_firmware, make_sdk):
    """The list update works from is the list new scaffolds: a fresh project is current, file for
    file, the watchdog's switch included."""
    root = _create(tmp_path, make_firmware, make_sdk, watchdog=True)
    out = libs.status(root)
    assert out and all(f.state == "current" for f in out), [f for f in out if f.state != "current"]
    paths = {f.path for f in out}
    assert {"app/lib/openmv_ota/__init__.py", "app/lib/openmv_ota/data/installer.py",
            "app/lib/openmv_cloud/csi.py", "app/lib/openmv_backup/__init__.py",
            "device/openmv_log.py", "device/openmv_wdt.py"} <= paths
    scaffolded = {p.relative_to(root).as_posix() for p in (root / "app" / "lib").rglob("*.py")}
    assert scaffolded <= paths                    # nothing new copies that update would miss


def test_update_brings_an_old_project_up_to_date_and_keeps_your_settings(
        tmp_path, make_firmware, make_sdk, capsys):
    root = _create(tmp_path, make_firmware, make_sdk, watchdog=True)
    runtime = root / "app/lib/openmv_ota/__init__.py"
    runtime.write_text("# the 1.0.5 runtime\n")
    (root / "app/lib/openmv_cloud/datalog.py").unlink()            # a module this version added
    wdt = root / "device/openmv_wdt.py"
    text = wdt.read_text()
    # an older openmv_wdt: different code, and two settings the user changed (one is the switch
    # `new --watchdog` set, which must survive too)
    old_wdt = text.replace("TIMEOUT_MS = 100 ", "TIMEOUT_MS = 250 ", 1) + "\n# old code\n"
    assert old_wdt.count("TIMEOUT_MS = 250 ") == 1
    wdt.write_text(old_wdt)
    log = root / "device/openmv_log.py"
    log.write_text(log.read_text().replace("UART = None ", "UART = 3 ", 1))   # a setting only

    assert main(["project", "lib", "status", str(root)]) == 1
    out = capsys.readouterr().out
    assert "differs  app/lib/openmv_ota/__init__.py" in out
    assert "missing  app/lib/openmv_cloud/datalog.py" in out
    assert "differs  device/openmv_wdt.py" in out
    assert "openmv_log.py" not in out                  # only its settings differ: that is current
    assert main(["project", "lib", "status", "-q", str(root)]) == 1
    assert capsys.readouterr().out == ""

    assert main(["project", "lib", "update", str(root)]) == 0
    out = capsys.readouterr().out
    assert "replaced app/lib/openmv_ota/__init__.py" in out
    assert "added    app/lib/openmv_cloud/datalog.py" in out
    assert "kept your TIMEOUT_MS = 250 (this version's: 100)" in out
    assert "kept your ENABLED = True (this version's: False)" in out
    assert "next release" in out and "build firmware" in out

    assert all(f.state == "current" for f in libs.status(root))
    shipped = (proj._DEVICE_SRC_DIR / "openmv_ota" / "__init__.py").read_text()
    assert runtime.read_text() == shipped
    new_wdt = wdt.read_text()
    assert "# old code" not in new_wdt
    assert new_wdt.count("\nTIMEOUT_MS = 250 ") == 1 and new_wdt.count("\nENABLED = True ") == 1
    assert "UART = 3 " in log.read_text()

    backups = list((root / "build" / "lib-backup").iterdir())
    assert len(backups) == 1
    assert (backups[0] / "app/lib/openmv_ota/__init__.py").read_text() == "# the 1.0.5 runtime\n"
    assert (backups[0] / "device/openmv_wdt.py").read_text() == old_wdt
    assert not (backups[0] / "app/lib/openmv_cloud/datalog.py").exists()   # added, not replaced
    assert any(e.get("action") == "lib-update" for e in history.read(root))

    assert main(["project", "lib", "update", str(root)]) == 0         # nothing left to do
    assert "already" in capsys.readouterr().out
    assert main(["project", "lib", "status", str(root)]) == 0
    assert "openmv-ota" in capsys.readouterr().out


def test_a_missing_file_alone_needs_no_backup(tmp_path, make_firmware, make_sdk):
    root = _create(tmp_path, make_firmware, make_sdk)
    (root / "app/lib/openmv_backup/__init__.py").unlink()
    done, backup = libs.update(root, now=datetime(2026, 1, 2, tzinfo=timezone.utc))
    assert [f.path for f in done] == ["app/lib/openmv_backup/__init__.py"] and backup is None


def test_a_backup_is_named_for_its_time(tmp_path, make_firmware, make_sdk):
    root = _create(tmp_path, make_firmware, make_sdk)
    (root / "app/lib/openmv_ota/se.py").write_text("old\n")
    _, backup = libs.update(root, now=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
    assert backup == root / "build" / "lib-backup" / "20260102T030405Z"
    assert (backup / "app/lib/openmv_ota/se.py").read_text() == "old\n"


def test_a_file_this_version_does_not_ship_is_left_alone(tmp_path, make_firmware, make_sdk):
    root = _create(tmp_path, make_firmware, make_sdk)
    mine = root / "app/lib/openmv_ota/mine.py"
    mine.write_text("x = 1\n")
    assert all(f.state == "current" for f in libs.status(root))
    libs.update(root)
    assert mine.read_text() == "x = 1\n"


def test_only_an_ota_project_has_libraries(tmp_path, make_firmware, make_sdk, capsys):
    root = _create(tmp_path, make_firmware, make_sdk, ota=False, dev=False)
    with pytest.raises(ProjectError, match="not an OTA project"):
        libs.status(root)
    assert main(["project", "lib", "status", str(root)]) != 0
    assert "not an OTA project" in capsys.readouterr().err
    assert main(["project", "lib", "update", str(root)]) != 0
    assert "not an OTA project" in capsys.readouterr().err
    with pytest.raises(ProjectError, match="not an openmv-ota project"):
        libs.status(tmp_path / "nowhere")


def test_a_setting_you_changed_keeps_your_line():
    new = "A = 1        # the a\nB = 2  # b\nC = 3\nD = 4\n"
    old = "A = 10\nB = 'a long value'  # mine\nC = 3    # same value, other spacing\nE = 5\n"
    text, kept = libs._carry(new, old)
    assert text == "A = 10\nB = 'a long value'  # mine\nC = 3\nD = 4\n"
    assert kept == [("A", "10", "1"), ("B", "'a long value'", "2")]
