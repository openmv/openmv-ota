"""The project's keykeeper pin: it starts at [ota].keykeeper_pin, follows keykeeper's rotations
along the signed chain, and a build refuses to seal once the kept chain is a rotation behind."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from openmv_ota.cli import main
from openmv_ota.keykeeper.ring import Ring
from openmv_ota.project import keykeeper_pins as kp
from openmv_ota.project.config import parse_config
from openmv_ota.project.errors import ProjectError

NOW = datetime(2026, 10, 10, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def ring(tmp_path):
    r = Ring(tmp_path / "kk", "pass")
    r.init(NOW, period_days=30)
    return r


def test_sync_walks_from_the_configured_pin_and_keeps_the_chain(tmp_path, ring):
    root = tmp_path / "proj"
    gens = kp.sync(root, ring.genesis_pin(), ring.chain(), NOW)
    assert [g.key_id for g in gens] == [1, 2]
    assert kp.sealing_generation(root, ring.genesis_pin(), NOW).key_id == 1


def test_the_pin_follows_rotations_with_no_config_change(tmp_path, ring):
    root = tmp_path / "proj"
    kp.sync(root, ring.genesis_pin(), ring.chain(), NOW)
    later = NOW + timedelta(days=31)                 # generation 2 in effect, none announced
    with pytest.raises(ProjectError, match="rotated since this project last synced"):
        kp.sealing_generation(root, ring.genesis_pin(), later)
    ring.extend(later, period_days=30)               # keykeeper announces generation 3
    kp.sync(root, ring.genesis_pin(), ring.chain(), later)
    assert kp._read(root)["pin"].startswith("2:")
    assert kp.sealing_generation(root, ring.genesis_pin(), later).key_id == 2


def test_a_chain_that_doesn_t_extend_the_pin_is_refused(tmp_path, ring):
    root = tmp_path / "proj"
    kp.sync(root, ring.genesis_pin(), ring.chain(), NOW)
    other = Ring(tmp_path / "rogue", "pass")
    other.init(NOW)
    with pytest.raises(ProjectError, match="doesn't verify from this project's pin"):
        kp.sync(root, ring.genesis_pin(), other.chain(), NOW)
    with pytest.raises(ProjectError, match="no keykeeper pin"):
        kp.anchor_pin("")
    with pytest.raises(ProjectError, match="project keys keykeeper sync"):
        kp.sealing_generation(tmp_path / "fresh", ring.genesis_pin(), NOW)


def test_a_hosted_project_starts_from_the_built_in_pin(tmp_path, ring):
    from openmv_ota.client.config import DEFAULT_SERVER_URL
    assert kp.anchor_pin("", DEFAULT_SERVER_URL + "/") == kp.HOSTED_KEYKEEPER_PIN
    assert kp.anchor_pin("1:ab", DEFAULT_SERVER_URL) == "1:ab"            # config wins
    with pytest.raises(ProjectError, match="no keykeeper pin"):
        kp.anchor_pin("", "https://ota.example")                          # self-hosted: set one
    with pytest.raises(ProjectError, match="doesn't verify from this project's pin"):
        kp.sync(tmp_path / "proj", "", ring.chain(), NOW, server_url=DEFAULT_SERVER_URL)


def test_a_damaged_file_says_so(tmp_path, ring):
    root = tmp_path / "proj"
    kp.sync(root, ring.genesis_pin(), ring.chain(), NOW)
    for text in ("[]", '{"pin": 1, "chain": []}'):
        kp.path_for(root).write_text(text, encoding="utf-8")
        with pytest.raises(ProjectError, match="damaged"):
            kp.sync(root, ring.genesis_pin(), ring.chain(), NOW)
    kp.path_for(root).write_text('{"pin": "1:00", "chain": []}', encoding="utf-8")
    with pytest.raises(ProjectError, match="isn't in the chain"):
        kp.sealing_generation(root, ring.genesis_pin(), NOW)


def test_the_config_reads_the_switch_and_the_pin():
    base = '[targets]\nboards = ["OPENMV_N6"]\n[ota]\nenabled = true\n'
    cfg = parse_config(base, "p")
    assert not cfg.per_camera_encryption and cfg.keykeeper_pin == ""
    cfg = parse_config(base + 'per_camera_encryption = true\nkeykeeper_pin = "1:04ab"\n', "p")
    assert cfg.per_camera_encryption and cfg.keykeeper_pin == "1:04ab"


def test_the_sync_command(tmp_path, ring, monkeypatch, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "openmv-ota.toml").write_text(
        '[targets]\nboards = ["OPENMV_N6"]\n[ota]\nenabled = true\nkeykeeper_pin = "%s"\n'
        % ring.genesis_pin())

    class FakeApi:
        def __init__(self, cfg):
            assert (cfg.server_url, cfg.token) == ("https://ota.test", "tok")

        def keykeeper_chain(self):
            return ring.chain()

    monkeypatch.setattr("openmv_ota.client.api.Api", FakeApi)
    assert main(["project", "keys", "keykeeper", "sync", "--server", "https://ota.test",
                 "--token", "tok", str(root)]) == 0
    assert "generations 1-2" in capsys.readouterr().out
    assert kp.path_for(root).exists()


def test_a_file_kept_before_pins_named_the_record_says_to_delete_it(tmp_path, ring):
    """A kept pin of generation 2 or later by its sign key alone (written before pins carried
    the record's digest) can only be refused; the error says to delete the file and sync."""
    import json
    root = tmp_path / "proj"
    later = NOW + timedelta(days=31)
    ring.extend(later, period_days=30)
    kp.sync(root, ring.genesis_pin(), ring.chain(), later)
    state = json.loads(kp.path_for(root).read_text())
    assert state["pin"].startswith("2:")
    state["pin"] = ":".join(state["pin"].split(":")[:2])          # what such a file holds
    kp.path_for(root).write_text(json.dumps(state))
    for call in (lambda: kp.sync(root, ring.genesis_pin(), ring.chain(), later),
                 lambda: kp.sealing_generation(root, ring.genesis_pin(), later)):
        with pytest.raises(ProjectError, match="kept before keykeeper pins named the whole "
                                               "record.*Delete it and run"):
            call()
    kp.path_for(root).unlink()                                   # ...and once it is gone
    assert kp.sync(root, ring.genesis_pin(), ring.chain(), later)[-1].key_id == 3


def test_the_kept_file_is_never_its_own_anchor(tmp_path, ring):
    """keys/keykeeper.json is committed. Read as an anchor, a rewrite of it -- another
    keykeeper's chain under its own pin -- had every later build seal releases to a key the
    rewriter holds, and every later sync follow that chain."""
    import json
    root = tmp_path / "proj"
    kp.sync(root, ring.genesis_pin(), ring.chain(), NOW)
    rogue = Ring(tmp_path / "rogue", "pass")
    rogue.init(NOW, period_days=30)
    rogue_pin = kp.verify_chain(rogue.chain(), rogue.genesis_pin())[0].pin()
    kp.path_for(root).write_text(json.dumps({"pin": rogue_pin, "chain": rogue.chain()}))
    with pytest.raises(ProjectError, match="isn't the one pinned"):
        kp.sealing_generation(root, ring.genesis_pin(), NOW)
    with pytest.raises(ProjectError, match="doesn't verify from this project's pin"):
        kp.sync(root, ring.genesis_pin(), rogue.chain(), NOW)
    # a genuine chain with a kept pin it does not reach is refused the same way
    kp.path_for(root).write_text(json.dumps({"pin": rogue_pin, "chain": ring.chain()}))
    with pytest.raises(ProjectError, match="not a generation the chain from the configured"):
        kp.sealing_generation(root, ring.genesis_pin(), NOW)
