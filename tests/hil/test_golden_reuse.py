"""The golden build reuses the firmware the last one built when nothing `build firmware` reads has
changed since: a leg rebuilds its golden per scenario and only the app differs in most of them.
Anything that does feed the firmware -- the project outside app/, the firmware tree, the
package -- builds it again, and so does any doubt."""

import os
import subprocess
import sys
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "ci", "hil"))
os.environ.setdefault("WIFI_SSID", "")
os.environ.setdefault("WIFI_PASSWORD", "")

import ota_cycle  # noqa: E402

BOARD = "OPENMV_N6"
_real_run = subprocess.run


def _git(repo, *argv):
    _real_run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *argv],
              check=True, capture_output=True)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A project, a firmware tree with one commit, and a recorder for the builds the golden runs
    (git itself runs for real: the key reads the tree)."""
    proj, fw = tmp_path / "proj", tmp_path / "fw"
    for d in ("app", "app-coprocessor", "device", "build"):
        (proj / d).mkdir(parents=True)
    (proj / "openmv-ota.toml").write_text('[ota]\nenabled = true\n')
    (proj / "app" / "settings.json").write_text('{"app_version": "1.0.0"}')
    (proj / "app" / "main.py").write_text("print('confirm')\n")
    (proj / "device" / "openmv_wdt.py").write_text("ENABLED = False\n")
    fw.mkdir()
    (fw / "main.c").write_text("int main;\n")
    _git(fw, "init", "-q")
    _git(fw, "add", "main.c")
    _git(fw, "commit", "-q", "-m", "base")
    monkeypatch.setitem(ota_cycle.CFG, "project", str(proj))
    monkeypatch.setitem(ota_cycle.CFG, "sdk", "/sdk")
    import openmv_ota.project
    monkeypatch.setattr(openmv_ota.project, "load_project",
                        lambda root: types.SimpleNamespace(firmware_path=fw))
    rig = types.SimpleNamespace(proj=proj, fw=fw, steps=[], refuse=set())

    def run(argv, **kw):
        if argv[0] == "git":
            return _real_run(argv, **kw)
        step = argv[2]
        rig.steps.append(step)
        if step in rig.refuse:
            rig.refuse.discard(step)
            raise subprocess.CalledProcessError(1, argv)
        # As the real CLI does: every factory-romfs build (and every flash) appends to the
        # project's history and records the golden in its ledger.
        state = proj / ".openmv-ota"
        state.mkdir(exist_ok=True)
        with open(state / "history.jsonl", "a") as f:
            f.write('{"action": "build-%s", "n": %d}\n' % (step, len(rig.steps)))
        (state / "ledger.json").write_text('{"golden": %d}' % len(rig.steps))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(ota_cycle.subprocess, "run", run)
    return rig


def _golden(rig):
    rig.steps.clear()
    ota_cycle.build_golden(BOARD)
    return list(rig.steps)


def test_the_firmware_is_built_once_while_only_the_app_changes(rig):
    assert _golden(rig) == ["firmware", "factory-romfs"]
    (rig.proj / "app" / "main.py").write_text("print('no_confirm')\n")
    (rig.proj / "app" / ".hilcov_uart").write_text("2")
    (rig.proj / "app-coprocessor" / "hil_nonce.txt").write_text("a fresh nonce")
    (rig.proj / "build" / "OPENMV_N6-romfs0.img").write_bytes(b"romfs")
    assert _golden(rig) == ["factory-romfs"]
    assert _golden(rig) == ["factory-romfs"]


@pytest.mark.parametrize("change", [
    lambda r: (r.proj / "device" / "openmv_wdt.py").write_text("ENABLED = True\n"),
    lambda r: (r.proj / "openmv-ota.toml").write_text('[ota]\nenabled = true\nsecure_boot = "always"\n'),
    lambda r: ((r.proj / "keys").mkdir(), (r.proj / "keys" / "root.pem").write_text("k")),
    lambda r: (r.fw / "main.c").write_text("int main = 1;\n"),        # an edit on the commit
    lambda r: (r.fw / "new.c").write_text("int new;\n"),               # a file it does not track
    lambda r: (_git(r.fw, "commit", "-q", "--allow-empty", "-m", "next")),   # another commit
], ids=["device module", "project config", "keys", "tree edit", "untracked", "commit"])
def test_anything_the_firmware_reads_builds_it_again(rig, change):
    _golden(rig)
    change(rig)
    assert _golden(rig) == ["firmware", "factory-romfs"]
    assert _golden(rig) == ["factory-romfs"]          # ...once


def test_a_different_sdk_or_board_builds_it_again(rig, monkeypatch):
    _golden(rig)
    monkeypatch.setitem(ota_cycle.CFG, "sdk", "/sdk-1.8")
    assert _golden(rig) == ["firmware", "factory-romfs"]
    rig.steps.clear()
    ota_cycle.build_golden("OPENMV_RT1060")
    assert rig.steps == ["firmware", "factory-romfs"]


def test_a_refused_reuse_builds_the_firmware_and_tries_again(rig):
    _golden(rig)
    rig.refuse.add("factory-romfs")
    assert _golden(rig) == ["factory-romfs", "firmware", "factory-romfs"]
    assert _golden(rig) == ["factory-romfs"]


def test_a_failed_firmware_build_leaves_nothing_to_reuse(rig):
    _golden(rig)
    (rig.proj / "device" / "openmv_wdt.py").write_text("ENABLED = True\n")
    rig.refuse.add("firmware")
    with pytest.raises(subprocess.CalledProcessError):
        _golden(rig)
    assert not (rig.proj / "build" / ota_cycle._FIRMWARE_KEY).exists()
    (rig.proj / "device" / "openmv_wdt.py").write_text("ENABLED = False\n")    # back as it was
    assert _golden(rig) == ["firmware", "factory-romfs"]


def test_a_secure_boot_build_is_never_reused(rig):
    _golden(rig)
    ota_cycle.set_secure_boot(BOARD, False)        # builds with the stub's bench UART
    rig.steps.clear()
    assert _golden(rig) == ["firmware", "factory-romfs"]


def test_an_unreadable_firmware_tree_builds_and_keeps_no_key(rig, monkeypatch):
    import openmv_ota.project

    def drift(root):
        raise RuntimeError("firmware checkout is dirty")

    monkeypatch.setattr(openmv_ota.project, "load_project", drift)
    assert _golden(rig) == ["firmware", "factory-romfs"]
    assert _golden(rig) == ["firmware", "factory-romfs"]
    assert not (rig.proj / "build" / ota_cycle._FIRMWARE_KEY).exists()


def test_the_key_reads_files_not_caches_or_git(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text("x")
    (tmp_path / "lib" / "__pycache__").mkdir(parents=True)
    (tmp_path / "lib" / "__pycache__" / "m.pyc").write_text("x")
    (tmp_path / "lib" / "app").mkdir()                   # only the TOP-level app is skipped
    (tmp_path / "lib" / "app" / "a.py").write_text("x")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("x")
    (tmp_path / "z.py").write_text("x")
    assert [r for r, _ in ota_cycle._tree_files(str(tmp_path), ("app",))] == \
        ["z.py", os.path.join("lib", "app", "a.py")]      # a fixed order: a directory's files first
