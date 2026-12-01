"""The client verbs end-to-end against a real server (via an injected TestClient)."""

from __future__ import annotations

import gzip
import hashlib
import json
import os

import pytest
from fastapi.testclient import TestClient

from openmv_ota.cli import main
from openmv_ota.client import cli as client_cli
from openmv_ota.client.api import Api
from openmv_ota.ota.algorithms import ES256
from openmv_ota.ota.manifest import Manifest, pack_manifest
from openmv_ota.server.app import create_app
from openmv_ota.server.auth import hash_token
from openmv_ota.server.metastore import SqliteMetadataStore
from openmv_ota.server.settings import ServerSettings
from openmv_ota.server.storage import LocalArtifactStorage
from openmv_ota.server.verify import Registration
from tests import trust

BID = 7
_CERT = trust.certificate(trust.keys.generate_private_key(trust.SPEC))
_CERT_KEY_ID = trust.C.parse(_CERT).key_id


class _Verifier:
    def verify(self, board, device_id):
        return Registration(True)


def _server(tmp_path, scopes=("publish", "manage", "observe")):
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    store.add_token(hash_token("tok"), "ci", list(scopes))
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t"),
                     metastore=store, storage=LocalArtifactStorage(str(tmp_path / "blobs")),
                     verifier=_Verifier())
    return app, store


@pytest.fixture
def wired(tmp_path, monkeypatch):
    app, store = _server(tmp_path)
    tc = TestClient(app)
    monkeypatch.setattr(client_cli, "_make_api", lambda cfg: Api(cfg, client=tc))
    monkeypatch.setenv("OPENMV_OTA_SERVER", "https://ota.test")
    monkeypatch.setenv("OPENMV_OTA_TOKEN", "tok")
    return store, tmp_path


def _build_release(project, board="OPENMV_N6", pv=0x02000000, min_stub=0):
    build = project / "build"
    build.mkdir(parents=True, exist_ok=True)
    img = b"\xA5" * 64
    image_gz = gzip.compress(img, mtime=0)
    body = {"schema": 1, "product_id": BID, "product": "P", "version": "2.0.0", "payload_version": pv,
            "min_platform_version": 0, "min_stub": min_stub, "board": board,
            "size": len(img), "sha256": hashlib.sha256(img).hexdigest(),
            "representations": [{"format": "full", "url": "%s-ota.img.gz" % board,
                                 "size": len(image_gz)}]}
    manifest = pack_manifest(Manifest(body=body, certificate=_CERT, sig_alg=ES256,
                                      signature=b"\x00" * 64))
    (build / ("%s-manifest.bin" % board)).write_bytes(manifest)
    (build / ("%s-ota.img.gz" % board)).write_bytes(image_gz)
    return build


def _rewrite_manifest(build, board, reps):
    """Re-sign-shape the built manifest with a different representation set."""
    from openmv_ota.ota.manifest import Manifest, pack_manifest, parse_manifest

    path = build / ("%s-manifest.bin" % board)
    body = parse_manifest(path.read_bytes()).body
    body["representations"] = reps
    path.write_bytes(pack_manifest(Manifest(body=body, certificate=_CERT, sig_alg=ES256,
                                            signature=b"\x00" * 64)))


@pytest.mark.parametrize("min_stub", [0, 1])
def test_publish_says_the_firmware_rides_along_on_a_stub_board(wired, tmp_path, capsys, min_stub):
    """On a board with a boot stub every release carries the firmware the stub installs: the
    publish line says the release reaches it, where someone shipping a firmware fix is
    looking -- whatever the manifest's stub floor (the build leaves it 0: any stub)."""
    project = tmp_path / "proj"
    _build_release(project, min_stub=min_stub)
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 0
    assert "; reaches app + firmware)" in capsys.readouterr().out


def test_publish_says_the_app_alone_reaches_a_board_without_a_stub(wired, tmp_path, capsys):
    project = tmp_path / "proj"
    _build_release(project, board="OPENMV4")
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV4"]) == 0
    assert "; reaches app only (no boot stub on OPENMV4))" in capsys.readouterr().out


def test_publish_and_rollout(wired, tmp_path, capsys):
    store, _ = wired
    project = tmp_path / "proj"
    _build_release(project)
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6", "--cohort", "beta", "--percent", "5", "--name", "First light"]) == 0
    out = capsys.readouterr().out
    assert "published rel_" in out and "rollout ro_" in out
    assert "; reaches app + firmware)" in out   # the N6 has a boot stub
    releases = store.list_releases(BID)
    assert len(releases) == 1 and store.list_rollouts(BID)[0]["cohort"] == "beta"
    assert releases[0]["key_id"] == _CERT_KEY_ID   # the manifest's certified key, recorded
    assert releases[0]["display_name"] == "First light"    # --name rides with publish


def test_publish_uploads_every_delta_the_manifest_declares(wired, tmp_path, capsys):
    """The manifest is the authority on which artifacts belong to a release. A release now
    ships one delta per base version, so there is no single filename to guess at -- and a
    client that guessed would silently publish a release missing most of its deltas."""
    from openmv_ota.ota.delta import make_delta
    from openmv_ota.ota.manifest import DELTA_FORMAT

    store, _ = wired
    project = tmp_path / "proj"
    build = _build_release(project)
    board = "OPENMV_N6"
    image = gzip.decompress((build / ("%s-ota.img.gz" % board)).read_bytes())
    reps = [{"format": "full", "url": "%s-ota.img.gz" % board, "size": 10}]
    for base, filler in (("1.0.0", b"\x00"), ("1.1.0", b"\x11")):
        name = "%s-ota.delta-%s.gz" % (board, base)
        (build / name).write_bytes(gzip.compress(make_delta(filler * 128, image), mtime=0))
        reps.append({"format": DELTA_FORMAT, "url": name, "size": 1,
                     "base_payload_version": 0x01000000})
    _rewrite_manifest(build, board, reps)

    assert main(["client", "release", "publish", str(project), "-b", board]) == 0
    rel = store.list_releases(BID)[0]
    assert len([r for r in rel["representations"] if r["format"] == DELTA_FORMAT]) == 2


def test_publish_errors_when_a_declared_delta_is_missing(wired, tmp_path, capsys):
    """Caught locally, where the fix is, rather than as a 400 from the server."""
    from openmv_ota.ota.manifest import DELTA_FORMAT

    store, _ = wired
    project = tmp_path / "proj"
    build = _build_release(project)
    board = "OPENMV_N6"
    _rewrite_manifest(build, board, [
        {"format": "full", "url": "%s-ota.img.gz" % board, "size": 10},
        {"format": DELTA_FORMAT, "url": "%s-ota.delta-9.9.9.gz" % board, "size": 1,
         "base_payload_version": 0x01000000}])
    assert main(["client", "release", "publish", str(project), "-b", board]) == 2
    assert "declares delta" in capsys.readouterr().err


@pytest.mark.parametrize("reps", [{"format": "full"}, [{"format": "full", "url": 7}],
                                  [{"format": "full", "url": "OPENMV_N6-ota.img.gz", "size": 10},
                                   {"format": "ocdl", "url": None}]],
                         ids=["not-a-list", "url-not-text", "delta-without-url"])
def test_publish_says_a_manifest_of_the_wrong_shape_is_unreadable(wired, tmp_path, capsys, reps):
    project = tmp_path / "proj"
    build = _build_release(project)
    _rewrite_manifest(build, "OPENMV_N6", reps)
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 2
    assert "unreadable manifest" in capsys.readouterr().err


def test_publish_rejects_an_unreadable_manifest(wired, tmp_path, capsys):
    store, _ = wired
    project = tmp_path / "proj"
    build = _build_release(project)
    (build / "OPENMV_N6-manifest.bin").write_bytes(b"not a manifest at all")
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 2
    assert "unreadable manifest" in capsys.readouterr().err


def test_publish_uploads_the_artifact_the_manifest_names(wired, tmp_path, capsys):
    """The published file is the ENCRYPTED one, and the manifest is the only authority on
    which bytes belong to a release -- so publish follows it rather than the filename it
    used to assume."""
    from openmv_ota.ota import payload

    store, _ = wired
    project = tmp_path / "proj"
    build = _build_release(project)
    img = gzip.compress(b"\xA5" * 64, mtime=0)
    keys = {1: payload.new_key()}
    ciphertext, enc = payload.encrypt_artifact(img, keys)
    (build / "OPENMV_N6-ota.img.gz.enc").write_bytes(ciphertext)
    _rewrite_manifest(build, "OPENMV_N6", [{"format": "full", "url": "OPENMV_N6-ota.img.gz.enc",
                                            "size": len(ciphertext), "enc": enc}])

    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 0
    capsys.readouterr()
    [rel] = store.list_releases(BID)
    assert store.get_release(rel["release_id"])["representations"][0]["enc"]["wraps"]


def test_publish_says_which_declared_artifact_is_missing(wired, tmp_path, capsys):
    _store, _ = wired
    project = tmp_path / "proj"
    build = _build_release(project)
    (build / "OPENMV_N6-ota.img.gz").unlink()
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 2
    err = capsys.readouterr().err
    assert "declares image OPENMV_N6-ota.img.gz" in err and "rebuild with" in err


def test_publish_refuses_a_manifest_with_nothing_to_publish(wired, tmp_path, capsys):
    _store, _ = wired
    project = tmp_path / "proj"
    build = _build_release(project)
    _rewrite_manifest(build, "OPENMV_N6", [])
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 2
    assert "declares no full image" in capsys.readouterr().err


def test_bases_downloads_retained_images_for_the_build_to_diff_against(wired, tmp_path, capsys):
    """The retention loop, end to end: publish a release, then pull its image back as a delta
    base. The build machine keeps nothing -- the server does -- and the file lands with the
    name `build ota-romfs --delta-from <dir>` looks for."""
    store, _ = wired
    project = tmp_path / "proj"
    _build_release(project)
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 0
    capsys.readouterr()

    dest = tmp_path / "bases"
    assert main(["client", "release", "bases", "-b", "OPENMV_N6", "-o", str(dest)]) == 0
    written = sorted(p.name for p in dest.iterdir())
    assert written == ["OPENMV_N6-base-2.0.0.img.gz"]
    # ...and it is the published image byte-for-byte, which is what a delta must diff against
    assert (dest / written[0]).read_bytes() == (
        project / "build" / "OPENMV_N6-ota.img.gz").read_bytes()


def test_bases_refuse_a_link_on_the_way_to_the_output(wired, tmp_path, capsys, monkeypatch):
    """`build/bases` is relative to the working directory, often a project someone else
    made: a `build` link there sent the decrypted bases wherever it pointed."""
    store, _ = wired
    project = tmp_path / "proj"
    _build_release(project)
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 0
    theirs, elsewhere = tmp_path / "theirs", tmp_path / "elsewhere"
    theirs.mkdir()
    elsewhere.mkdir()
    (theirs / "build").symlink_to(elsewhere)
    monkeypatch.chdir(theirs)
    capsys.readouterr()
    for output in ("build/bases", str(theirs / "build" / "bases"), "build/../build/bases"):
        assert main(["client", "release", "bases", "-b", "OPENMV_N6", "-o", output]) == 2
        assert "is a link" in capsys.readouterr().err
    (elsewhere / "bases").mkdir()
    (theirs / "build").unlink()
    (theirs / "build").mkdir()
    (theirs / "build" / "bases").symlink_to(elsewhere / "bases")
    assert main(["client", "release", "bases", "-b", "OPENMV_N6"]) == 2
    assert list(elsewhere.rglob("*.gz")) == []
    # a directory outside the working directory is the user's to name
    assert main(["client", "release", "bases", "-b", "OPENMV_N6", "-o",
                 str(elsewhere / "bases")]) == 0
    assert [p.name for p in elsewhere.rglob("*.gz")] == ["OPENMV_N6-base-2.0.0.img.gz"]


def test_bases_reports_when_there_is_no_history_yet(wired, tmp_path, capsys):
    store, _ = wired
    assert main(["client", "release", "bases", "-b", "OPENMV_N6", "-o", str(tmp_path / "b")]) == 2
    assert "no retained releases" in capsys.readouterr().err




def test_publish_missing_artifacts(wired, tmp_path, capsys):
    store, _ = wired
    assert main(["client", "release", "publish", str(tmp_path / "empty"), "-b", "OPENMV_N6"]) == 2
    assert "no built release" in capsys.readouterr().err


def test_publish_bad_rollout_spec(wired, tmp_path, capsys):
    store, _ = wired
    project = tmp_path / "proj"
    _build_release(project)
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6", "--cohort", "beta"]) == 2
    assert "--cohort stages a rollout only with --percent" in capsys.readouterr().err


def test_publish_server_rejects_republish(wired, tmp_path, capsys):
    store, _ = wired
    project = tmp_path / "proj"
    _build_release(project, pv=0x02000000)
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 0
    capsys.readouterr()
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 1   # same pv -> 409
    assert "409" in capsys.readouterr().err


def _publish(store, tmp_path):
    project = tmp_path / "p2"
    _build_release(project)
    main(["client", "release", "publish", str(project), "-b", "OPENMV_N6", "--cohort", "beta", "--percent", "5"])
    return store.list_rollouts(BID)[0]["rollout_id"]


def test_rollout_raise_pause_resume_rollback(wired, tmp_path, capsys):
    store, _ = wired
    rid = _publish(store, tmp_path)
    capsys.readouterr()
    assert main(["client", "rollout", "raise", "--rollout-id", rid, "50"]) == 0
    assert store.get_rollout(rid)["percent"] == 50
    assert main(["client", "rollout", "pause", "--rollout-id", rid]) == 0
    assert store.get_rollout(rid)["state"] == "paused"
    assert main(["client", "rollout", "resume", "--rollout-id", rid]) == 0
    assert store.get_rollout(rid)["state"] == "active"
    assert main(["client", "rollout", "stop", "--rollout-id", rid]) == 0
    assert store.get_rollout(rid)["state"] == "stopped"
    assert "stopped" in capsys.readouterr().out


def test_rollout_server_error_surfaced(wired, tmp_path, capsys):
    store, _ = wired
    assert main(["client", "rollout", "pause", "--rollout-id", "nope"]) == 1   # 404 -> exit 1
    assert "404" in capsys.readouterr().err


def test_fleet_devices_audit(wired, tmp_path, capsys):
    import json
    store, _ = wired
    store.upsert_device(device_id="d1", product_id=BID, current_version="1.0.0", slot="FRONT")
    store.append_audit(actor="ci", action="release.publish")
    assert main(["client", "fleet"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1
    # what has been happening, grouped, and the two day filters behind the chart
    assert main(["client", "activity", "--limit", "3", "--not-action", "advisory.scan"]) == 0
    assert "events" in json.loads(capsys.readouterr().out)
    assert main(["client", "device", "list", "--installed-on", "2026-09-16",
                 "--failed-on", "2026-09-16"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 0
    assert main(["client", "installs", "--days", "3"]) == 0
    series = json.loads(capsys.readouterr().out)
    assert len(series["days"]) == 3 and series["installed"] == 0
    assert main(["client", "installs", "--days", "3", "--product-id", str(BID)]) == 0
    assert len(json.loads(capsys.readouterr().out)["days"]) == 3
    assert main(["client", "fleet", "--totals"]) == 0            # counters, no breakdown
    assert json.loads(capsys.readouterr().out) == {"total": 1, "fell_back": 0,
                                                   "unconfirmed": 0, "up_to_date": 0,
                                                   "measured": 0, "products": {}}
    assert main(["client", "device", "list", "--product-id", str(BID)]) == 0
    assert json.loads(capsys.readouterr().out)["devices"][0]["device_id"] == "d1"
    store.add_release(release_id="rel1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=1, representations=[{"format": "full", "url": "x", "size": 1}],
                      manifest_key="m", image_key="i")
    assert main(["client", "release", "list"]) == 0
    assert json.loads(capsys.readouterr().out)["releases"][0]["release_id"] == "rel1"
    assert main(["client", "audit"]) == 0
    assert json.loads(capsys.readouterr().out)["events"][0]["action"] == "release.publish"


def test_cohort_list_and_assign(wired, tmp_path, capsys):
    import json
    store, _ = wired
    store.upsert_device(device_id="d1", product_id=BID)
    assert main(["client", "cohort", "assign", "--cohort", "beta", "--device-id", "d1"]) == 0
    assert "assigned 1/1 device(s) to cohort beta" in capsys.readouterr().out
    assert main(["client", "cohort", "list"]) == 0
    assert json.loads(capsys.readouterr().out) == {"cohorts": [
        {"cohort": "beta", "devices": 1, "by_product": {str(BID): 1}, "pins": {}}], "total": 1}
    # one cohort by name is the listing's row; one product by id likewise
    assert main(["client", "cohort", "show", "--cohort", "beta"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "cohort": "beta", "devices": 1, "by_product": {str(BID): 1}, "pins": {}}
    assert main(["client", "cohort", "show", "--cohort", "gamma"]) != 0
    assert "404" in capsys.readouterr().err
    assert main(["client", "product", "show", "--product-id", str(BID)]) == 0
    assert json.loads(capsys.readouterr().out)["product_id"] == BID


def test_rollout_list_cohort_filter(wired, tmp_path, capsys):
    import json
    store, _ = wired
    from tests.server.test_admin import _seed_release  # noqa: F401  (same fixture shape)
    store.add_release(release_id="r1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=10, representations=[{"format": "full", "url": "x", "size": 9}],
                      manifest_key="m/r1", image_key="i/r1")
    store.add_rollout(rollout_id="ro_a", release_id="r1", product_id=BID, cohort="beta",
                      percent=10, state="active")
    store.add_rollout(rollout_id="ro_c", release_id="r1", product_id=BID, cohort="canary",
                      percent=10, state="active")
    assert main(["client", "rollout", "list", "--cohort", "beta"]) == 0
    rows = json.loads(capsys.readouterr().out)["rollouts"]
    assert [r["rollout_id"] for r in rows] == ["ro_a"]


def test_list_flags_and_product_list(wired, tmp_path, capsys):
    """The CLI exposes the list contract: --sort/--dir/--limit/--offset on every list
    verb, --q/--not-cohort on devices, and `product list` for the directory."""
    import json
    store, _ = wired
    for d, cohort in (("d1", "beta"), ("d2", "__default__")):
        store.upsert_device(device_id=d, product_id=BID, cohort=cohort)
    store.set_device_name("d2", "Dock east")
    assert main(["client", "device", "list", "--q", "dock", "--sort", "device", "--dir", "asc"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [d["device_id"] for d in out["devices"]] == ["d2"] and out["total"] == 1
    assert main(["client", "device", "list", "--not-cohort", "beta"]) == 0
    assert [d["device_id"] for d in json.loads(capsys.readouterr().out)["devices"]] == ["d2"]
    store.upsert_device(device_id="d3", product_id=BID, current_version="9.9.9",
                        current_payload_version=0x09090900)
    assert main(["client", "device", "list", "--version", "9.9.9"]) == 0
    assert [d["device_id"] for d in json.loads(capsys.readouterr().out)["devices"]] == ["d3"]
    # older than 5.0.0: d1 (1.0.0) and d2 (nothing reported yet); d3 is past it
    store.upsert_device(device_id="d1", product_id=BID, current_version="1.0.0",
                        current_payload_version=0x01000000)
    store.add_release(release_id="r9", product_id=BID, product="P", version="5.0.0",
                      payload_version=0x05000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=10, representations=[{"format": "full", "url": "x", "size": 9}],
                      manifest_key="m/r9", image_key="i/r9")
    assert main(["client", "device", "list", "--older-than-release", "r9", "--sort", "device", "--dir", "asc"]) == 0
    assert [d["device_id"] for d in json.loads(capsys.readouterr().out)["devices"]] == ["d1", "d2"]
    # the attention filters
    store.upsert_device(device_id="d2", product_id=BID, fallback_reason="A:body-sha", confirmed=0)
    assert main(["client", "device", "list", "--fell-back"]) == 0
    assert [d["device_id"] for d in json.loads(capsys.readouterr().out)["devices"]] == ["d2"]
    assert main(["client", "device", "list", "--unconfirmed"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1
    assert main(["client", "device", "list", "--not-seen-since", "2000000000"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 3
    assert main(["client", "device", "list", "--seen-since", "2000000000"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 0        # the exact complement
    # the adoption halves, against the product's newest release (5.0.0): d3 runs 9.9.9
    # and is past it, everyone else is behind, and the two filters partition the fleet
    assert main(["client", "device", "list", "--up-to-date"]) == 0
    up = json.loads(capsys.readouterr().out)
    assert [d["device_id"] for d in up["devices"]] == ["d3"]
    assert main(["client", "device", "list", "--behind"]) == 0
    behind = json.loads(capsys.readouterr().out)
    assert "d3" not in [d["device_id"] for d in behind["devices"]]
    assert main(["client", "device", "list"]) == 0
    assert behind["total"] + up["total"] == json.loads(capsys.readouterr().out)["total"]
    assert main(["client", "rollout", "list", "--pause-reason", "failure_limit"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 0
    assert main(["client", "audit", "--action", "device.rename"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total"] == len(out["events"]) and all(e["action"] == "device.rename"
                                                      for e in out["events"])
    assert main(["client", "product", "list", "--sort", "newest", "--dir", "desc", "--limit", "1"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total"] == 1 and out["products"][0]["newest_version"] == "5.0.0"
    assert main(["client", "product", "list"]) == 0
    prods = json.loads(capsys.readouterr().out)
    assert prods["total"] == 1 and prods["products"][0]["product_id"] == BID
    # rename: a label over the manifest name, --clear brings the manifest name back
    assert main(["client", "product", "rename", "--product-id", str(BID), "--name", "Orchard"]) == 0
    assert "named 'Orchard'" in capsys.readouterr().out
    assert main(["client", "product", "list"]) == 0
    assert json.loads(capsys.readouterr().out)["products"][0]["product"] == "Orchard"
    assert main(["client", "product", "rename", "--product-id", str(BID), "--clear"]) == 0
    assert "name cleared" in capsys.readouterr().out
    assert main(["client", "product", "rename", "--product-id", "999", "--name", "x"]) == 1
    capsys.readouterr()
    assert main(["client", "audit", "--not-action", "device.rename", "--limit", "3"]) == 0
    assert all(e["action"] != "device.rename" for e in json.loads(capsys.readouterr().out)["events"])
    assert main(["client", "audit", "--sort", "action", "--dir", "desc", "--limit", "1"]) == 0
    assert len(json.loads(capsys.readouterr().out)["events"]) <= 1
    assert main(["client", "release", "list", "--sort", "version", "--dir", "asc", "--limit", "5"]) == 0
    assert "total" in json.loads(capsys.readouterr().out)


def test_rollout_limit_verb(wired, tmp_path, capsys):
    store, _ = wired
    store.add_release(release_id="r1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=10, representations=[{"format": "full", "url": "x", "size": 9}],
                      manifest_key="m/r1", image_key="i/r1")
    store.add_rollout(rollout_id="ro_a", release_id="r1", product_id=BID, cohort="beta",
                      percent=10, state="active")
    assert main(["client", "rollout", "limit", "--rollout-id", "ro_a", "20"]) == 0
    assert "rollout ro_a limit -> 20%" in capsys.readouterr().out
    assert store.get_rollout("ro_a")["failure_threshold"] == 0.2


def test_cohort_create_verb(wired, tmp_path, capsys):
    import json
    assert main(["client", "cohort", "create", "--cohort", "staging"]) == 0
    assert "cohort staging created (no devices yet)" in capsys.readouterr().out
    assert main(["client", "cohort", "list"]) == 0
    assert json.loads(capsys.readouterr().out) == {"cohorts": [
        {"cohort": "staging", "devices": 0, "by_product": {}, "pins": {}}], "total": 1}
    assert main(["client", "cohort", "create", "--cohort", "staging"]) != 0   # 409 surfaced
    assert "already in use" in capsys.readouterr().err


def test_cohort_assign_whole_product(wired, tmp_path, capsys):
    """The bulk selector: --product-id moves every device of the product in one call --
    the surgical per-id path stays for anything finer."""
    store, _ = wired
    for d in ("d1", "d2", "d3"):
        store.upsert_device(device_id=d, product_id=BID)
    store.upsert_device(device_id="other", product_id=BID + 1)
    assert main(["client", "cohort", "assign", "--cohort", "beta",
                 "--product-id", str(BID)]) == 0
    assert "assigned 3 device(s) (product %d) to cohort beta" % BID in capsys.readouterr().out
    assert store.get_device("other")["cohort"] == "__default__"   # untouched


def test_cohort_assign_requires_exactly_one_selector(wired, tmp_path, capsys):
    """--id and --product-id are mutually exclusive at the prompt, and the API enforces
    the same rule for direct callers."""
    import pytest

    from openmv_ota.cli import build_parser

    with pytest.raises(SystemExit):
        build_parser().parse_args(["client", "cohort", "assign", "--cohort", "b",
                                   "--device-id", "d1", "--product-id", "7"])
    with pytest.raises(SystemExit):
        build_parser().parse_args(["client", "cohort", "assign", "--cohort", "b"])


def test_cohort_error_surfaced(tmp_path, monkeypatch, capsys):
    app, store = _server(tmp_path, scopes=("observe",))     # token can't control -> assign 403s
    tc = TestClient(app)
    monkeypatch.setattr(client_cli, "_make_api", lambda cfg: Api(cfg, client=tc))
    monkeypatch.setenv("OPENMV_OTA_SERVER", "https://ota.test")
    monkeypatch.setenv("OPENMV_OTA_TOKEN", "tok")
    assert main(["client", "cohort", "assign", "--cohort", "b", "--device-id", "d1"]) == 1
    assert "403" in capsys.readouterr().err


def test_pin_device_and_cohort(wired, tmp_path, capsys):
    store, _ = wired
    store.upsert_device(device_id="d1", product_id=BID)
    assert main(["client", "device", "pin", "--device-id", "d1", "--release", "rel9"]) == 0
    assert "device d1 pinned to rel9" in capsys.readouterr().out
    assert store.get_device("d1")["pinned_release_id"] == "rel9"
    assert main(["client", "device", "pin", "--device-id", "d1", "--clear"]) == 0
    assert "(unpinned)" in capsys.readouterr().out
    assert main(["client", "cohort", "pin", "--product-id", str(BID),
                 "--cohort", "beta", "--release", "rel9"]) == 0
    assert "cohort beta pinned to rel9" in capsys.readouterr().out
    assert store.get_cohort_pin(BID, "beta") == "rel9"


def test_bind_device(wired, tmp_path, capsys):
    store, _ = wired
    store.upsert_device(device_id="d1", product_id=BID)
    assert main(["client", "device", "bind", "--device-id", "d1"]) == 0
    # the wired token acts for the implicit '' account -> renders as (unassigned)
    assert "device d1 bound to (unassigned)" in capsys.readouterr().out
    assert store.device_account("d1")["source"] == "admin"


def test_release_a_device_and_list_unclaimed(wired, tmp_path, capsys):
    store, _ = wired
    store.put_registration("OPENMV4:d1", "", record=b"r", signature="s", identity="04" + "ab" * 64,
                           exchange="04", desk_key_id=1, issued="2026-01-01T00:00:00Z",
                           registered_by="desk")
    assert main(["client", "device", "release", "--device-id", "OPENMV4:d1"]) == 0
    assert "device OPENMV4:d1 released" in capsys.readouterr().out
    assert store.get_registration("OPENMV4:d1") is None
    assert main(["client", "device", "release", "--device-id", "OPENMV4:d1"]) == 1
    assert "404" in capsys.readouterr().err
    store.note_unclaimed("ARDUINO_GIGA:g", "", "ARDUINO_GIGA", BID)
    assert main(["client", "device", "unclaimed", "--limit", "5"]) == 0
    assert "ARDUINO_GIGA:g" in capsys.readouterr().out


def test_forget_device(wired, tmp_path, capsys, monkeypatch):
    """The install ended. The device leaves the fleet; what it installed stays."""
    store, _ = wired
    store.upsert_device(device_id="d1", product_id=BID)
    assert main(["client", "device", "forget", "--device-id", "d1"]) == 0
    assert "device d1 removed from the fleet" in capsys.readouterr().out
    assert store.get_device("d1") is None
    assert main(["client", "device", "forget", "--device-id", "d1"]) == 1   # gone is a 404
    assert "404" in capsys.readouterr().err
    # --keep-data leaves the datalake alone and says so; with a datalake wired, the
    # default erases the device's data and reports what went
    store.upsert_device(device_id="d2", product_id=BID)
    assert main(["client", "device", "forget", "--device-id", "d2", "--keep-data"]) == 0
    assert "removed from the fleet (data kept)" in capsys.readouterr().out
    from openmv_ota.server.datalake import DatalakeAdmin
    monkeypatch.setattr(DatalakeAdmin, "configured", property(lambda self: True))
    monkeypatch.setattr(DatalakeAdmin, "purge_device",
                        lambda self, a, p, d: {"deleted": 5, "bytes": 2048})
    store.upsert_device(device_id="d3", product_id=BID)
    assert main(["client", "device", "forget", "--device-id", "d3"]) == 0
    assert "and 5 stored object(s), 2048 bytes, erased" in capsys.readouterr().out


def test_product_create(wired, tmp_path, capsys):
    """Declared before anything is published to it, then declared again."""
    store, _ = wired
    assert main(["client", "product", "create", "--product-id", "4242",
                 "--name", "Workflow runner"]) == 0
    assert "product 4242 created" in capsys.readouterr().out
    assert store.product_names()[4242] == "Workflow runner"
    assert main(["client", "product", "create", "--product-id", "4242"]) == 0
    assert "product 4242 already known" in capsys.readouterr().out


def test_product_create_error_surfaced(wired, tmp_path, capsys, monkeypatch):
    store, app = wired
    store.add_token(hash_token("lim"), "partner", ["manage"], account_id="", products=[1])
    monkeypatch.setenv("OPENMV_OTA_TOKEN", "lim")
    assert main(["client", "product", "create", "--product-id", "4242"]) == 1
    assert "404" in capsys.readouterr().err


def _wire_super_admin(tmp_path, monkeypatch, scopes):
    app, store = _server(tmp_path, scopes=scopes)
    tc = TestClient(app)
    monkeypatch.setattr(client_cli, "_make_api", lambda cfg: Api(cfg, client=tc))
    monkeypatch.setenv("OPENMV_OTA_SERVER", "https://ota.test")
    monkeypatch.setenv("OPENMV_OTA_TOKEN", "tok")
    return store


def test_account_create_and_list(tmp_path, monkeypatch, capsys):
    _wire_super_admin(tmp_path, monkeypatch, scopes=("accounts",))
    assert main(["client", "account", "create", "--name", "DroneCo"]) == 0
    out = capsys.readouterr().out
    assert "created" in out and "working token" in out
    assert main(["client", "account", "list"]) == 0
    assert "DroneCo" in capsys.readouterr().out
    # a --client-ref makes the call safe to retry: the same account, and no second token
    assert main(["client", "account", "create", "--name", "Acme",
                 "--client-ref", "ws_42"]) == 0
    assert "working token" in capsys.readouterr().out
    assert main(["client", "account", "create", "--name", "Acme",
                 "--client-ref", "ws_42"]) == 0
    assert "already exists for that --client-ref" in capsys.readouterr().out


def test_account_error_surfaced(tmp_path, monkeypatch, capsys):
    _wire_super_admin(tmp_path, monkeypatch, scopes=("observe",))    # no accounts -> 403
    assert main(["client", "account", "create", "--name", "X"]) == 1
    assert "403" in capsys.readouterr().err


def test_account_lifecycle_verbs(tmp_path, monkeypatch, capsys):
    store = _wire_super_admin(tmp_path, monkeypatch, scopes=("accounts",))
    store.add_account(created_by="ci", account_id="acctA", name="A")
    store.add_token(hash_token("x"), "t", ["observe"], account_id="acctA")   # a token to revoke
    assert main(["client", "account", "rename", "--account-id", "acctA", "--name", "New"]) == 0
    assert "renamed to New" in capsys.readouterr().out
    assert main(["client", "account", "limit", "--account-id", "acctA", "--devices", "5"]) == 0
    assert "device limit: 5 (0 registered)" in capsys.readouterr().out
    assert store.get_account("acctA")["device_limit"] == 5
    assert main(["client", "account", "limit", "--account-id", "acctA", "--unlimited"]) == 0
    assert "device limit: unlimited" in capsys.readouterr().out
    assert store.get_account("acctA")["device_limit"] is None
    assert main(["client", "account", "storage-limit", "--account-id", "acctA",
                 "--mib", "1024"]) == 0
    assert "storage limit: 1024.0 MiB (0.0 MiB kept)" in capsys.readouterr().out
    assert store.storage_limit("acctA") == 1 << 30
    assert main(["client", "account", "storage-limit", "--account-id", "acctA",
                 "--unlimited"]) == 0
    assert "storage limit: no limit" in capsys.readouterr().out
    assert store.storage_limit("acctA") is None
    assert main(["client", "account", "deactivate", "--account-id", "acctA"]) == 0
    assert "deactivated" in capsys.readouterr().out and store.get_account("acctA")["active"] == 0
    assert main(["client", "account", "activate", "--account-id", "acctA"]) == 0
    assert "activated" in capsys.readouterr().out
    # one account by id, and the listing narrowed to the switched-off ones
    import json
    assert main(["client", "account", "show", "--account-id", "acctA"]) == 0
    assert json.loads(capsys.readouterr().out)["name"] == "New"
    assert main(["client", "account", "list", "--inactive"]) == 0
    assert json.loads(capsys.readouterr().out) == {"accounts": [], "total": 0}
    assert main(["client", "account", "list", "--active"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1


def test_token_verbs(tmp_path, monkeypatch, capsys):
    store = _wire_super_admin(tmp_path, monkeypatch, scopes=("accounts",))
    store.add_account(created_by="ci", account_id="acctA", name="A")
    assert main(["client", "token", "issue", "--account-id", "acctA", "--name", "ci"]) == 0
    assert "issued for acctA" in capsys.readouterr().out
    th = store.list_tokens(account_id="acctA")[0]["token_hash"]
    assert main(["client", "token", "list", "--account-id", "acctA"]) == 0
    assert "acctA" in capsys.readouterr().out
    assert main(["client", "token", "rotate", th]) == 0
    assert "rotated ->" in capsys.readouterr().out
    live = [t for t in store.list_tokens(account_id="acctA") if not t["revoked"]][0]["token_hash"]
    assert main(["client", "token", "revoke", live]) == 0
    assert "revoked" in capsys.readouterr().out


def test_token_issue_can_limit_the_products(tmp_path, monkeypatch, capsys):
    """`--scope` says what a token may do; `--product-id` says what it may do it to."""
    store = _wire_super_admin(tmp_path, monkeypatch, scopes=("accounts",))
    store.add_account(created_by="ci", account_id="acctA", name="A")
    assert main(["client", "token", "issue", "--account-id", "acctA", "--name", "acme",
                 "--scope", "observe", "--product-id", "4242", "--product-id", "77"]) == 0
    assert "issued for acctA" in capsys.readouterr().out
    assert store.list_tokens(account_id="acctA")[0]["products"] == [4242, 77]


def test_token_verb_error_surfaced(tmp_path, monkeypatch, capsys):
    _wire_super_admin(tmp_path, monkeypatch, scopes=("manage",))    # no accounts scope -> 403
    assert main(["client", "token", "issue", "--account-id", "acctA", "--name", "x"]) == 1
    assert "403" in capsys.readouterr().err


def test_bind_error_surfaced(tmp_path, monkeypatch, capsys):
    app, store = _server(tmp_path, scopes=("observe",))     # token can't control -> bind 403s
    tc = TestClient(app)
    monkeypatch.setattr(client_cli, "_make_api", lambda cfg: Api(cfg, client=tc))
    monkeypatch.setenv("OPENMV_OTA_SERVER", "https://ota.test")
    monkeypatch.setenv("OPENMV_OTA_TOKEN", "tok")
    assert main(["client", "device", "bind", "--device-id", "d1"]) == 1
    assert "403" in capsys.readouterr().err


def test_pin_error_surfaced(tmp_path, monkeypatch, capsys):
    app, store = _server(tmp_path, scopes=("observe",))     # token can't control -> pin 403s
    store.upsert_device(device_id="d1", product_id=BID)
    tc = TestClient(app)
    monkeypatch.setattr(client_cli, "_make_api", lambda cfg: Api(cfg, client=tc))
    monkeypatch.setenv("OPENMV_OTA_SERVER", "https://ota.test")
    monkeypatch.setenv("OPENMV_OTA_TOKEN", "tok")
    assert main(["client", "device", "pin", "--device-id", "d1", "--release", "r"]) == 1
    assert "403" in capsys.readouterr().err


def test_missing_creds(tmp_path, monkeypatch, capsys):
    # The server URL always resolves (the hosted default backstops it) -- the token is the
    # only credential with no default, so it is what a bare verb fails on.
    monkeypatch.delenv("OPENMV_OTA_SERVER", raising=False)
    monkeypatch.delenv("OPENMV_OTA_TOKEN", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))       # no saved profile
    assert main(["client", "fleet"]) == 2
    assert "no API token" in capsys.readouterr().err


def test_client_no_subcommand(capsys):
    assert main(["client"]) == 1


# --- --json on the write verbs ------------------------------------------------------------------

def _ns(argv):
    from openmv_ota.cli import build_parser
    return build_parser().parse_args(argv)


def test_every_client_verb_accepts_json(capsys):
    """Reads have always printed JSON; the writes printed prose, so publishing a release or
    issuing a token could not be scripted without parsing English. A group where one verb speaks
    JSON and its neighbour does not is the inconsistency this removes, so `--json` is on ALL of
    them -- including the local `login`/`logout`, which write the saved profile rather than call
    the API."""
    import re
    import subprocess
    import sys

    def h(a):
        r = subprocess.run([sys.executable, "-m", "openmv_ota.cli"] + a + ["--help"],
                           capture_output=True, text=True)
        return (r.stdout or "") + (r.stderr or "")

    def subs(t):
        # a verb may carry a hyphen (`storage-limit`): without it in the class the group's
        # choices did not match, and `client account` read as a verb with none under it
        m = re.search(r"\{([a-z,_-]+)\}", t)
        return m.group(1).split(",") if m else []

    cmds = []
    for s in subs(h(["client"])):
        third = subs(h(["client", s]))
        cmds += [["client", s, t] for t in third] if third else [["client", s]]
    assert cmds, "no client verbs discovered"
    assert [" ".join(c) for c in cmds if "--json" not in h(c)] == []


def test_write_verbs_emit_the_servers_own_response(monkeypatch, capsys):
    """`--json` prints the response VERBATIM, not a re-rendering -- so a field the prose summary
    does not mention is still there for a caller that needs it. The account secret is the case
    that matters: it exists for exactly one response, and a script that cannot capture it has to
    mint another account."""
    import json
    import types

    from openmv_ota.client import cli as ccli

    class FakeApi:
        def create_account(self, name, client_ref=None):
            return {"account_id": "acct_1", "name": name, "token": "SECRET", "extra": 1,
                    "created": True, "client_ref": client_ref or ""}

    monkeypatch.setattr(ccli, "_make_api", lambda cfg: FakeApi())
    monkeypatch.setattr(ccli.config, "resolve",
                        lambda s, t: types.SimpleNamespace(server_url="x", token="y"))
    ns = _ns(["client", "account", "create", "--name", "DroneCo", "--json"])
    assert ns.func(ns) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["token"] == "SECRET", "the one-time secret must survive into the JSON"
    assert body["extra"] == 1, "verbatim: a field the summary ignores is still delivered"


def test_write_verbs_still_print_prose_without_json(monkeypatch, capsys):
    import types

    from openmv_ota.client import cli as ccli

    class FakeApi:
        def assign_cohort(self, cohort, device_ids=None, product_id=None):
            devices = device_ids
            return {"cohort": cohort, "assigned": len(devices)}

    monkeypatch.setattr(ccli, "_make_api", lambda cfg: FakeApi())
    monkeypatch.setattr(ccli.config, "resolve",
                        lambda s, t: types.SimpleNamespace(server_url="x", token="y"))
    ns = _ns(["client", "cohort", "assign", "--cohort", "beta", "--device-id", "d1"])
    assert ns.func(ns) == 0
    assert "assigned 1/1 device(s) to cohort beta" in capsys.readouterr().out


def test_publish_attaches_a_rendered_sbom(wired, tmp_path, capsys, monkeypatch):
    """publish renders the SBOM fresh from the committed lock and ships it with the release --
    dependency evidence beside the bytes it describes."""
    import openmv_ota.build.sbom as sbom_mod
    store, _tmp = wired
    project = tmp_path / "proj"
    _build_release(project)
    monkeypatch.setattr(sbom_mod, "render_sbom", lambda p: '{"bomFormat": "CycloneDX"}')
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 0
    rel = store.list_releases(BID)[0]
    assert rel["sbom_key"] == "sbom/%s/sbom.cdx.json" % rel["release_id"]


def test_publish_warns_but_ships_without_an_sbom(wired, tmp_path, capsys):
    """A project the renderer cannot read publishes WITHOUT an SBOM, with a warning --
    evidence is worth carrying, never worth blocking a release over. (The fake project here
    has no lock, so the real renderer fails.)"""
    store, _ = wired
    project = tmp_path / "proj"
    _build_release(project)
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 0
    assert "no SBOM attached" in capsys.readouterr().err
    assert store.list_releases(BID)[0]["sbom_key"] is None


def test_rollout_create_status_and_list(wired, tmp_path, capsys):
    """A rollout can be staged AFTER publish (`rollout create`), found again
    (`client rollouts`), and its counters read (`rollout status`) -- losing the publish
    output no longer strands the operator with an id nothing can recover."""
    import json

    store, root = wired
    _build_release(root / "p")
    assert main(["client", "release", "publish", str(root / "p"), "-b", "OPENMV_N6", "--json"]) == 0
    rel = json.loads(capsys.readouterr().out)["release_id"]

    assert main(["client", "rollout", "create", "--release-id", rel, "--cohort", "beta",
                 "--percent", "5"]) == 0
    out = capsys.readouterr().out
    assert "cohort=beta" in out and "5.0%" in out

    assert main(["client", "rollout", "list", "--product-id", str(BID), "--limit", "10",
                 "--offset", "0", "--state", "active"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["total"] == 1 and body["rollouts"][0]["release_id"] == rel
    # --release-id narrows to one release's rollouts (a release page's list); a
    # release nothing targets is an empty list, not an error
    assert main(["client", "rollout", "list", "--release-id", rel]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1
    assert main(["client", "rollout", "list", "--release-id", "rel_nothing"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 0
    # the list is the INVENTORY: identity/state/dial/audience -- the counters are status's
    row = body["rollouts"][0]
    assert "attempted" not in row and "cohort_devices" in row
    rid = row["rollout_id"]
    assert main(["client", "rollout", "list", "--state", "stopped"]) == 0
    assert json.loads(capsys.readouterr().out)["rollouts"] == []

    assert main(["client", "rollout", "status", "--rollout-id", rid]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["state"] == "active" and st["attempted"] == 0



def test_rollout_create_with_stages_ramps(wired, tmp_path, capsys):
    """A `rollout create --stage` declares a ramp: the rollout starts at the first stage's percent
    and stores the whole ordered list, and a malformed --stage is a clean client error."""
    import json as _json

    store, root = wired
    _build_release(root / "p")
    assert main(["client", "release", "publish", str(root / "p"), "-b", "OPENMV_N6", "--json"]) == 0
    rel = _json.loads(capsys.readouterr().out)["release_id"]

    assert main(["client", "rollout", "create", "--release-id", rel, "--json",
                 "--stage", "1:3600:50:0.02", "--stage", "10:3600:200", "--stage", "100"]) == 0
    body = _json.loads(capsys.readouterr().out)
    assert body["percent"] == 1 and len(body["stages"]) == 3          # starts at stage 0
    ro = store.get_rollout(body["rollout_id"])
    assert _json.loads(ro["stages"])[2]["percent"] == 100 and ro["stage_index"] == 0

    assert main(["client", "rollout", "create", "--release-id", rel, "--stage", "notanumber"]) != 0
    assert "bad --stage" in capsys.readouterr().err

    assert main(["client", "rollout", "create", "--release-id", rel]) != 0    # neither given
    assert "needs --percent" in capsys.readouterr().err

def test_cohort_rename_relabels_everything_at_once(wired, tmp_path, capsys):
    """Rename touches the three places a cohort name lives -- device rows, rollouts,
    pins -- in one commit, so a mid-flight rollout keeps its audience under the new name."""
    import json

    store, root = wired
    _build_release(root / "p")
    assert main(["client", "release", "publish", str(root / "p"), "-b", "OPENMV_N6", "--json"]) == 0
    rel = json.loads(capsys.readouterr().out)["release_id"]
    for d in ("d1", "d2"):
        store.upsert_device(device_id=d, product_id=BID, cohort="beta")
    assert main(["client", "rollout", "create", "--release-id", rel, "--cohort", "beta",
                 "--percent", "5"]) == 0
    assert main(["client", "cohort", "pin", "--product-id", str(BID), "--cohort", "beta",
                 "--release-id", rel]) == 0
    capsys.readouterr()

    assert main(["client", "cohort", "rename", "--cohort", "beta", "--name", "pilot"]) == 0
    assert "beta renamed to pilot (2 device(s), 1 rollout(s), 1 pin(s))" \
        in capsys.readouterr().out
    assert store.get_device("d1")["cohort"] == "pilot"
    assert store.list_rollouts(BID)[0]["cohort"] == "pilot"
    assert store.get_cohort_pin(BID, "pilot") == rel and store.get_cohort_pin(BID, "beta") is None

    # renaming ONTO a name in use is refused -- merging is `assign`, never a rename surprise
    store.upsert_device(device_id="d3", product_id=BID, cohort="bench")
    assert main(["client", "cohort", "rename", "--cohort", "bench", "--name", "pilot"]) == 1
    assert "already in use" in capsys.readouterr().err


def test_cohort_delete_returns_devices_to_default(wired, tmp_path, capsys):
    """Delete retires the label: devices back to __default__, pins dropped -- but never
    out from under an ACTIVE rollout (pause or stop it first)."""
    import json

    store, root = wired
    _build_release(root / "p")
    assert main(["client", "release", "publish", str(root / "p"), "-b", "OPENMV_N6", "--json"]) == 0
    rel = json.loads(capsys.readouterr().out)["release_id"]
    store.upsert_device(device_id="d1", product_id=BID, cohort="beta")
    assert main(["client", "rollout", "create", "--release-id", rel, "--cohort", "beta",
                 "--percent", "5", "--json"]) == 0
    rid = json.loads(capsys.readouterr().out)["rollout_id"]
    assert main(["client", "cohort", "pin", "--product-id", str(BID), "--cohort", "beta",
                 "--release-id", rel]) == 0
    capsys.readouterr()

    assert main(["client", "cohort", "delete", "--cohort", "beta"]) == 1   # active rollout
    assert "active rollout" in capsys.readouterr().err
    assert main(["client", "rollout", "pause", "--rollout-id", rid]) == 0
    capsys.readouterr()
    assert main(["client", "cohort", "delete", "--cohort", "beta"]) == 0
    assert "1 device(s) back to __default__, 1 pin(s) dropped" in capsys.readouterr().out
    assert store.get_device("d1")["cohort"] == "__default__"
    assert store.get_cohort_pin(BID, "beta") is None


def test_release_show_and_device_show(wired, tmp_path, capsys):
    """The single-entity reads: the CRUD 'R' the list verbs alone couldn't give a script
    without paging until the row turned up."""
    import json

    store, root = wired
    _build_release(root / "p")
    assert main(["client", "release", "publish", str(root / "p"), "-b", "OPENMV_N6",
                 "--json"]) == 0
    rel = json.loads(capsys.readouterr().out)["release_id"]
    store.upsert_device(device_id="d1", product_id=BID)

    assert main(["client", "release", "show", "--release-id", rel]) == 0
    assert json.loads(capsys.readouterr().out)["release_id"] == rel
    assert main(["client", "device", "show", "--device-id", "d1"]) == 0
    assert json.loads(capsys.readouterr().out)["device_id"] == "d1"


def test_release_sbom_download(wired, tmp_path, capsys):
    """`release sbom` hands back exactly the uploaded evidence -- to stdout for piping
    into a scanner, or to a file with -o. A release without one is a clean error."""
    import json

    store, root = wired
    _build_release(root / "p")
    assert main(["client", "release", "publish", str(root / "p"), "-b", "OPENMV_N6",
                 "--json"]) == 0
    rel = json.loads(capsys.readouterr().out)["release_id"]
    assert main(["client", "release", "sbom", "--release-id", rel]) == 1   # none attached
    assert "404" in capsys.readouterr().err

    sbom = json.dumps({"bomFormat": "CycloneDX", "components": []}).encode()
    key = "sbom/%s/sbom.cdx.json" % rel
    # attach one the way publish would have (the fixture project has no lock to render)
    from openmv_ota.server.storage import LocalArtifactStorage
    # reach the wired server's storage through the metastore row + a fresh handle
    row = store.get_release(rel)
    assert row["sbom_key"] is None
    store.execute("UPDATE releases SET sbom_key = ? WHERE release_id = ?", (key, rel))
    LocalArtifactStorage(str(tmp_path / "blobs")).put(key, sbom, "application/json")

    assert main(["client", "release", "sbom", "--release-id", rel]) == 0
    assert json.loads(capsys.readouterr().out)["bomFormat"] == "CycloneDX"
    out = tmp_path / "sbom.json"
    assert main(["client", "release", "sbom", "--release-id", rel, "-o", str(out)]) == 0
    assert "saved" in capsys.readouterr().out and out.read_bytes() == sbom


def _build_release_with_trailer(project, pv=0x02000000):
    """Like ``_build_release`` but the image is SLOT-SHAPED -- body, 0xFF pad, and a real
    trailer in the final control block -- so `release bases --fleet` can verify the stored
    bytes against the fleet's reported body sha. Returns the trailer's body sha (hex)."""
    from openmv_ota.ota.trailer import Trailer, pack_trailer

    build = project / "build"
    build.mkdir(parents=True, exist_ok=True)
    body_bytes = b"\xA5" * 64
    body_sha = hashlib.sha256(body_bytes).digest()
    from tests import trust
    packed = pack_trailer(Trailer(
        body_size=len(body_bytes), meta={}, product_id=BID, payload_version=pv,
        body_sha256=body_sha, certificate=trust.certificate(trust.ROOT_PRIV),
        signature=b"\x00" * 64))
    # the trailer FRONT-ANCHORS the final 4 KiB control block (parse_trailer reads the
    # header first), exactly as _compose_slot lays a real slot out
    img = (body_bytes + b"\xff" * (8192 - len(body_bytes) - 4096)
           + packed + b"\xff" * (4096 - len(packed)))
    image_gz = gzip.compress(img, mtime=0)
    body = {"schema": 1, "product_id": BID, "product": "P", "version": "2.0.0",
            "payload_version": pv, "min_platform_version": 0, "size": len(img),
            "sha256": hashlib.sha256(img).hexdigest(),
            "representations": [{"format": "full", "url": "OPENMV_N6-ota.img.gz",
                                 "size": len(image_gz)}]}
    manifest = pack_manifest(Manifest(body=body, certificate=_CERT, sig_alg=ES256,
                                      signature=b"\x00" * 64))
    (build / "OPENMV_N6-manifest.bin").write_bytes(manifest)
    (build / "OPENMV_N6-ota.img.gz").write_bytes(image_gz)
    return body_sha.hex()


def test_release_bases_fleet_covers_what_the_fleet_runs(wired, tmp_path, capsys):
    """--fleet asks the server's fleet report and downloads one base per (version, bytes)
    group it can cover, warning AT FETCH TIME about the two groups it can't: an unstored
    release, and a republish whose stored bytes differ from what devices run."""
    import json

    store, root = wired
    sha = _build_release_with_trailer(root / "p")
    assert main(["client", "release", "publish", str(root / "p"), "-b", "OPENMV_N6",
                 "--json"]) == 0
    json.loads(capsys.readouterr().out)
    pv = 0x02000000
    store.upsert_device(device_id="ok1", product_id=BID,
                        current_payload_version=pv, body_sha256=sha)
    store.upsert_device(device_id="ok2", product_id=BID,
                        current_payload_version=pv, body_sha256=sha)
    store.upsert_device(device_id="split", product_id=BID,
                        current_payload_version=pv, body_sha256="ff" * 32)   # republish split
    store.upsert_device(device_id="pruned", product_id=BID,
                        current_payload_version=0x01000000, body_sha256="aa" * 32)
    store.upsert_device(device_id="shaless", product_id=BID,
                        current_payload_version=pv)                          # full by design
    # ...and a release whose STORED image has no readable trailer at all: unverifiable
    # bytes can't cover anyone, so it warns like a republish split
    _build_release(root / "p2", pv=0x03000000)
    assert main(["client", "release", "publish", str(root / "p2"), "-b", "OPENMV_N6"]) == 0
    capsys.readouterr()
    store.upsert_device(device_id="unverif", product_id=BID,
                        current_payload_version=0x03000000, body_sha256="dd" * 32)

    out = tmp_path / "bases"
    assert main(["client", "release", "bases", "--fleet", "-b", "OPENMV_N6",
                 "--product-id", str(BID), "-o", str(out)]) == 0
    text, err = capsys.readouterr()
    assert "2 device(s)" in text                       # the covered group, with its count
    assert (out / "OPENMV_N6-base-2.0.0.img.gz").read_bytes() == (
        root / "p" / "build" / "OPENMV_N6-ota.img.gz").read_bytes()
    assert "no stored release matches" in err
    assert err.count("different bytes than the store") == 2   # the split AND the unverifiable


def test_release_bases_fleet_needs_a_product_and_says_when_nothing_covers(wired, tmp_path,
                                                                          capsys):
    store, root = wired
    assert main(["client", "release", "bases", "--fleet", "-b", "OPENMV_N6",
                 "-o", str(tmp_path / "b")]) == 2
    assert "needs --product-id" in capsys.readouterr().err
    assert main(["client", "release", "bases", "--fleet", "-b", "OPENMV_N6",
                 "--product-id", str(BID), "-o", str(tmp_path / "b")]) == 0
    assert "no coverable fleet bases" in capsys.readouterr().out


def test_device_rename_and_clear(wired, tmp_path, capsys):
    store, _ = wired
    store.upsert_device(device_id="d1", product_id=BID)
    assert main(["client", "device", "rename", "--device-id", "d1",
                 "--name", "Loading dock east"]) == 0
    assert "named 'Loading dock east'" in capsys.readouterr().out
    assert store.get_device("d1")["display_name"] == "Loading dock east"
    assert main(["client", "device", "rename", "--device-id", "d1", "--clear"]) == 0
    assert "name cleared" in capsys.readouterr().out
    assert store.get_device("d1")["display_name"] == ""
    # audited like every mutation
    assert any(e["action"] == "device.rename" for e in store.read_audit())


def _fake_osv_hits(monkeypatch, table):
    """Findings for (name, version) pairs in ``table``; everything else clean."""
    from openmv_ota.server.advisor import OsvClient

    def scan(self, components):
        out = []
        for c in components:
            for f in table.get((c.get("name"), c.get("version")), []):
                out.append(dict(f, component=c["name"], version=c["version"]))
        return out

    monkeypatch.setattr(OsvClient, "scan", scan)


def _seed_scannable(store, storage, *, with_device=True):
    """A release with an SBOM in storage, and (optionally) a device running it --
    the scanner's whole scope condition."""
    sbom = {"components": [{"name": "mbedtls", "version": "3.5.1"},
                           {"name": "lwip", "version": "2.2.0"}]}
    storage.put("sbom/rel1/sbom.cdx.json", json.dumps(sbom).encode(), "application/json")
    store.add_release(release_id="rel1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0,
                      image_sha256="ab" * 32, image_size=1,
                      representations=[{"format": "full", "url": "x", "size": 1}],
                      manifest_key="m", image_key="i",
                      sbom_key="sbom/rel1/sbom.cdx.json")
    if with_device:
        store.upsert_device(device_id="d1", product_id=BID, current_version="2.0.0")


MBEDTLS_CVE = {("mbedtls", "3.5.1"): [
    {"vuln_id": "CVE-2026-21437", "severity": "high", "summary": "x509 overflow"}]}


def test_advisories_scan_finds_clears_and_lists(wired, tmp_path, monkeypatch, capsys):
    store, _ = wired
    storage = LocalArtifactStorage(str(tmp_path / "blobs"))
    _seed_scannable(store, storage)
    _fake_osv_hits(monkeypatch, MBEDTLS_CVE)
    assert main(["client", "advisories", "scan"]) == 0
    out = capsys.readouterr().out
    assert "scanned 1 release(s): 1 finding(s), 1 new" in out
    assert "NEW CVE-2026-21437  high  mbedtls 3.5.1" in out
    # listed as active, with the full row
    assert main(["client", "advisories", "list"]) == 0
    rows = json.loads(capsys.readouterr().out)["advisories"]
    assert rows[0]["vuln_id"] == "CVE-2026-21437" and rows[0]["cleared_at"] is None
    # a second identical scan is not "new" again -- the notification edge
    assert main(["client", "advisories", "scan"]) == 0
    assert "1 finding(s), 0 new" in capsys.readouterr().out
    # the vulnerability database moves on: the finding clears, history remains
    _fake_osv_hits(monkeypatch, {})
    assert main(["client", "advisories", "scan"]) == 0
    capsys.readouterr()
    assert main(["client", "advisories", "list"]) == 0
    assert json.loads(capsys.readouterr().out)["advisories"] == []
    assert main(["client", "advisories", "list", "--all"]) == 0
    rows = json.loads(capsys.readouterr().out)["advisories"]
    assert rows[0]["cleared_at"] is not None
    # audited like every mutation
    assert any(e["action"] == "advisory.scan" for e in store.read_audit())


def test_advisories_clear_when_release_leaves_rotation(wired, tmp_path, monkeypatch,
                                                       capsys):
    store, _ = wired
    storage = LocalArtifactStorage(str(tmp_path / "blobs"))
    _seed_scannable(store, storage)                     # device d1 runs 2.0.0
    _fake_osv_hits(monkeypatch, MBEDTLS_CVE)
    assert main(["client", "advisories", "scan"]) == 0
    capsys.readouterr()
    assert len(store.list_advisories(account_id="")) == 1
    # the fleet moves on: d1 now runs 3.0.0 -> rel1 leaves rotation, and the
    # next account scan clears its findings instead of letting them linger
    store.upsert_device(device_id="d1", product_id=BID, current_version="3.0.0")
    assert main(["client", "advisories", "scan"]) == 0
    capsys.readouterr()
    assert store.list_advisories(account_id="") == []
    rows = store.list_advisories(account_id="", active_only=False)
    assert rows and rows[0]["cleared_at"] is not None    # history kept


def test_advisories_scan_scope(wired, tmp_path, monkeypatch, capsys):
    store, _ = wired
    storage = LocalArtifactStorage(str(tmp_path / "blobs"))
    # no device runs it and no rollout offers it -> not scanned
    _seed_scannable(store, storage, with_device=False)
    _fake_osv_hits(monkeypatch, MBEDTLS_CVE)
    assert main(["client", "advisories", "scan"]) == 0
    assert "scanned 0 release(s)" in capsys.readouterr().out
    # an active rollout offering it is still not enough: no device runs it
    store.add_rollout(rollout_id="ro1", release_id="rel1", product_id=BID,
                      cohort="__default__", percent=10)
    assert main(["client", "advisories", "scan"]) == 0
    assert "scanned 0 release(s)" in capsys.readouterr().out
    # a device running it brings it into scope
    store.upsert_device(device_id="d1", product_id=BID, current_version="2.0.0")
    assert main(["client", "advisories", "scan"]) == 0
    assert "scanned 1 release(s): 1 finding(s), 1 new" in capsys.readouterr().out
    # single-release scan + the 404 edge
    assert main(["client", "advisories", "scan", "--release-id", "rel1"]) == 0
    assert "scanned 1 release(s)" in capsys.readouterr().out
    assert main(["client", "advisories", "scan", "--release-id", "rel_ghost"]) == 1
    capsys.readouterr()
    assert main(["client", "advisories", "list", "--release-id", "rel_ghost"]) == 1
    capsys.readouterr()


def test_publish_does_not_scan_for_advisories(wired, tmp_path, monkeypatch, capsys):
    """CVE monitoring covers releases devices run; a release just published runs nowhere, so
    publishing neither scans it nor records findings against it."""
    store, _ = wired
    project = tmp_path / "proj"
    _build_release(project)
    import openmv_ota.build.sbom as sbom_mod
    monkeypatch.setattr(sbom_mod, "render_sbom", lambda proj: json.dumps(
        {"components": [{"name": "mbedtls", "version": "3.5.1"}]}))
    from openmv_ota.server.advisor import OsvClient
    scans = []
    monkeypatch.setattr(OsvClient, "scan", lambda self, comps: scans.append(comps) or [])
    assert main(["client", "release", "publish", str(project), "-b", "OPENMV_N6"]) == 0
    out = capsys.readouterr().out
    assert "published rel_" in out and "advisor" not in out
    assert scans == [] and store.list_advisories() == []


def test_release_artifact_download(wired, tmp_path, capsys):
    store, _ = wired
    storage = LocalArtifactStorage(str(tmp_path / "blobs"))   # same root the server uses
    store.add_release(release_id="rel1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=4, manifest_key="m", image_key="artifacts/rel1/img.gz",
                      representations=[
                          {"format": "full", "url": "img.gz", "size": 4},
                          {"format": "ocdl", "url": "img.delta-1.9.0.gz", "size": 2,
                           "base_payload_version": 0x01090000, "base_body_sha256": "cd" * 32}])
    storage.put("artifacts/rel1/img.gz", b"FULL", "application/gzip")
    storage.put("artifacts/rel1/img.delta-1.9.0.gz", b"DP", "application/gzip")
    assert main(["client", "release", "artifact", "--release-id", "rel1",
                 "--filename", "img.delta-1.9.0.gz",
                 "-o", str(tmp_path / "d.gz")]) == 0
    assert "saved" in capsys.readouterr().out
    assert (tmp_path / "d.gz").read_bytes() == b"DP"
    # default output name = the artifact filename (written into the cwd)
    import os
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        assert main(["client", "release", "artifact", "--release-id", "rel1",
                     "--filename", "img.gz"]) == 0
    finally:
        os.chdir(cwd)
    assert (tmp_path / "img.gz").read_bytes() == b"FULL"
    capsys.readouterr()
    # a filename the manifest never declared is a 404 (whitelist, not a path)
    assert main(["client", "release", "artifact", "--release-id", "rel1",
                 "--filename", "evil.gz", "-o", str(tmp_path / "x")]) == 1
    capsys.readouterr()
    # declared but no longer retained
    storage.delete("artifacts/rel1/img.gz")
    assert main(["client", "release", "artifact", "--release-id", "rel1",
                 "--filename", "img.gz", "-o", str(tmp_path / "y")]) == 1
    assert "404" in capsys.readouterr().err


def test_audit_entity_filter(wired, capsys):
    store, _ = wired
    store.append_audit(actor="ci", action="release.publish",
                       entity_type="release", entity_id="rel_1")
    store.append_audit(actor="ci", action="release.rename",
                       entity_type="release", entity_id="rel_1")
    store.append_audit(actor="ci", action="rollout.create",
                       entity_type="rollout", entity_id="ro_9")
    assert main(["client", "audit", "--entity-id", "rel_1"]) == 0
    events = json.loads(capsys.readouterr().out)["events"]
    assert [e["action"] for e in events] == ["release.publish", "release.rename"]
    assert main(["client", "audit"]) == 0
    assert len(json.loads(capsys.readouterr().out)["events"]) == 3
    # newest=true flips to most-recent-first -- the history-view read
    from openmv_ota.client import config as cfg_mod
    api = client_cli._make_api(cfg_mod.resolve(None, None))
    ev = api._req("GET", "/api/v1/admin/audit",
                  params={"entity_id": "rel_1", "newest": "true", "limit": 1})["events"]
    assert [e["action"] for e in ev] == ["release.rename"]


def test_release_manifest_download(wired, tmp_path, capsys):
    store, _ = wired
    storage = LocalArtifactStorage(str(tmp_path / "blobs"))
    store.add_release(release_id="rel1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0,
                      image_sha256="ab" * 32, image_size=1, representations=[],
                      manifest_key="manifests/rel1/manifest.bin", image_key="i")
    storage.put("manifests/rel1/manifest.bin", b"SIGNEDMANIFEST", "application/octet-stream")
    assert main(["client", "release", "manifest", "--release-id", "rel1",
                 "-o", str(tmp_path / "m.bin")]) == 0
    assert "saved" in capsys.readouterr().out
    assert (tmp_path / "m.bin").read_bytes() == b"SIGNEDMANIFEST"
    storage.delete("manifests/rel1/manifest.bin")
    assert main(["client", "release", "manifest", "--release-id", "rel1",
                 "-o", str(tmp_path / "n.bin")]) == 1               # retained no longer
    assert "404" in capsys.readouterr().err


def test_a_download_replaces_a_link_at_its_name_and_writes_nothing_through_it(
        wired, tmp_path, capsys, monkeypatch):
    """`release manifest` (and artifact, sbom, bases, watch) save to the working directory by
    default; a link planted there under the file's name took the download elsewhere."""
    store, _ = wired
    storage = LocalArtifactStorage(str(tmp_path / "blobs"))
    store.add_release(release_id="rel1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0,
                      image_sha256="ab" * 32, image_size=1, representations=[],
                      manifest_key="manifests/rel1/manifest.bin", image_key="i")
    storage.put("manifests/rel1/manifest.bin", b"SIGNEDMANIFEST", "application/octet-stream")
    work = tmp_path / "work"
    work.mkdir()
    victim = tmp_path / "victim"
    victim.write_bytes(b"mine")
    (work / "manifest.bin").symlink_to(victim)
    monkeypatch.chdir(work)
    assert main(["client", "release", "manifest", "--release-id", "rel1"]) == 0
    assert victim.read_bytes() == b"mine" and not (work / "manifest.bin").is_symlink()
    assert (work / "manifest.bin").read_bytes() == b"SIGNEDMANIFEST"
    from openmv_ota.client import config as cfg_mod
    monkeypatch.setattr(cfg_mod.os, "replace",
                        lambda a, b: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):            # a failed save leaves no temp
        cfg_mod.write_private(work / "x.bin", b"data")
    assert sorted(p.name for p in work.iterdir()) == ["manifest.bin"]


def test_release_and_rollout_rename(wired, capsys):
    store, _ = wired
    store.add_release(release_id="rel1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=1, representations=[{"format": "full", "url": "x", "size": 1}],
                      manifest_key="m", image_key="i")
    rid = "rel1"
    # a label, never identity: need not be unique, renamable at any time
    assert main(["client", "release", "rename", "--release-id", rid,
                 "--name", "Night vision tuning"]) == 0
    assert "named 'Night vision tuning'" in capsys.readouterr().out
    assert store.get_release(rid)["display_name"] == "Night vision tuning"
    assert main(["client", "rollout", "create", "--release-id", rid,
                 "--percent", "10", "--name", "Beta wave"]) == 0
    ro = store.list_rollouts()[0]
    assert ro["display_name"] == "Beta wave"
    capsys.readouterr()
    assert main(["client", "rollout", "list"]) == 0             # the API row carries the label
    assert json.loads(capsys.readouterr().out)["rollouts"][0]["display_name"] == "Beta wave"
    capsys.readouterr()
    assert main(["client", "rollout", "rename", "--rollout-id", ro["rollout_id"],
                 "--name", "Beta wave 2"]) == 0
    assert "named 'Beta wave 2'" in capsys.readouterr().out
    assert main(["client", "rollout", "rename", "--rollout-id", ro["rollout_id"],
                 "--clear"]) == 0
    assert "name cleared" in capsys.readouterr().out
    assert store.get_rollout(ro["rollout_id"])["display_name"] == ""
    assert main(["client", "release", "rename", "--release-id", rid, "--clear"]) == 0
    assert store.get_release(rid)["display_name"] == ""
    # audited like every mutation
    actions = [e["action"] for e in store.read_audit()]
    assert "release.rename" in actions and "rollout.rename" in actions


def test_release_rollout_rename_errors(wired, capsys):
    store, _ = wired
    assert main(["client", "release", "rename", "--release-id", "rel_ghost",
                 "--name", "x"]) == 1                              # 404 -> exit 1
    capsys.readouterr()
    assert main(["client", "rollout", "rename", "--rollout-id", "ro_ghost",
                 "--name", "x"]) == 1
    capsys.readouterr()


def test_device_rename_errors(wired, tmp_path, capsys):
    store, _ = wired
    assert main(["client", "device", "rename", "--device-id", "ghost",
                 "--name", "x"]) == 1                              # 404 -> exit 1
    capsys.readouterr()
    store.upsert_device(device_id="d1", product_id=BID)
    assert main(["client", "device", "rename", "--device-id", "d1",
                 "--name", "x" * 65]) == 1                         # 400 too long
    assert "400" in capsys.readouterr().err


def test_device_grant_and_data_verbs(wired, tmp_path, capsys, monkeypatch):
    """`device grant` prints the server's grant; `data topics|logs|series` mint one and
    read the datalake with it (the datalake itself is faked here)."""
    store, _ = wired
    store.upsert_device(device_id="d1", product_id=BID)
    from openmv_ota.client import api as api_mod
    grant = {"token": "relay", "streams": {}, "expires_in_s": 60,
             "datalake": {"token": "lake-tok", "topics_url": "https://lake/api/v1/topics/d1",
                          "logs_url": "https://lake/api/v1/logs/d1",
                          "series_url": "https://lake/api/v1/series/d1", "expires_in_s": 300}}
    seen = []
    monkeypatch.setattr(api_mod.Api, "viewer_grant", lambda self, d: grant)
    monkeypatch.setattr(api_mod.Api, "_lake_get",
                        lambda self, url, token, params=None: seen.append((url, token, params)) or {"url": url})
    assert main(["client", "device", "grant", "--device-id", "d1"]) == 0
    assert json.loads(capsys.readouterr().out)["datalake"]["token"] == "lake-tok"
    assert main(["client", "data", "topics", "--device-id", "d1"]) == 0
    assert json.loads(capsys.readouterr().out) == {"url": "https://lake/api/v1/topics/d1"}
    assert main(["client", "data", "logs", "--device-id", "d1", "--topic", "console",
                 "--sid", "ab12", "--before-seq", "9", "--limit", "5"]) == 0
    assert seen[-1] == ("https://lake/api/v1/logs/d1/console", "lake-tok",
                        {"limit": 5, "sid": "ab12", "before_seq": 9})
    assert main(["client", "data", "series", "--device-id", "d1", "--topic", "telemetry",
                 "--field", "fps", "--since", "10", "--until", "20", "--buckets", "4"]) == 0
    assert seen[-1] == ("https://lake/api/v1/series/d1/telemetry", "lake-tok",
                        {"field": "fps", "buckets": 4, "since": 10.0, "until": 20.0})
    capsys.readouterr()
    # the same verbs read a whole product through the product grant
    pgrant = {"datalake": {"token": "prod-tok", "topics_url": "https://lake/api/v1/products/a/1/topics",
                           "series_url": "https://lake/api/v1/products/a/1/series", "expires_in_s": 300},
              "expires_in_s": 300}
    monkeypatch.setattr(api_mod.Api, "product_grant", lambda self, p: pgrant)
    assert main(["client", "product", "grant", "--product-id", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["datalake"]["token"] == "prod-tok"
    assert main(["client", "data", "topics", "--product-id", "1"]) == 0
    assert json.loads(capsys.readouterr().out) == {"url": "https://lake/api/v1/products/a/1/topics"}
    assert main(["client", "data", "series", "--product-id", "1", "--topic", "telemetry",
                 "--field", "temp_c"]) == 0
    assert seen[-1] == ("https://lake/api/v1/products/a/1/series/telemetry", "prod-tok",
                        {"field": "temp_c", "buckets": 200})
    capsys.readouterr()


def test_device_grant_against_the_real_server(wired, tmp_path, capsys):
    """Without live/datalake configured the server says so (503), and the CLI relays it."""
    store, _ = wired
    store.upsert_device(device_id="d1", product_id=BID)
    assert main(["client", "device", "grant", "--device-id", "d1"]) == 1
    assert "503" in capsys.readouterr().err


# --- delta bases come back encrypted ----------------------------------------
#
# The server keeps what it was given, and what it was given is ciphertext. A delta is
# computed against the plaintext, so `release bases` has to open them -- with the
# project's own key, which is the only copy outside the fleet's firmware.

def _publish_encrypted(project, keys, board="OPENMV_N6", pv=0x02000000):
    """Build + publish an encrypted release, returning the plaintext image."""
    from openmv_ota.ota import payload

    build = _build_release(project, board=board, pv=pv)
    image_gz = (build / ("%s-ota.img.gz" % board)).read_bytes()
    ciphertext, enc = payload.encrypt_artifact(image_gz, keys)
    (build / ("%s-ota.img.gz.enc" % board)).write_bytes(ciphertext)
    _rewrite_manifest(build, board, [{"format": "full", "url": "%s-ota.img.gz.enc" % board,
                                      "size": len(ciphertext), "enc": enc}])
    assert main(["client", "release", "publish", str(project), "-b", board]) == 0
    return image_gz


def _project_with_keys(project, board="OPENMV_N6"):
    from openmv_ota.ota import payload
    from openmv_ota.project import payload_keys as pk

    keys = {1: payload.new_key()}
    pk.write(project / "keys" / "private", {board: keys},
             os.environ["OPENMV_OTA_KEY_PASSPHRASE"])
    return keys


def test_bases_decrypt_with_the_projects_key(wired, tmp_path, capsys):
    _store, _ = wired
    project = tmp_path / "proj"
    keys = _project_with_keys(project)
    image_gz = _publish_encrypted(project, keys)
    capsys.readouterr()

    dest = tmp_path / "bases"
    assert main(["client", "release", "bases", "-b", "OPENMV_N6", "-o", str(dest),
                 "--project", str(project)]) == 0
    # the file a delta build reads is the PLAINTEXT image, exactly as before encryption
    assert (dest / "OPENMV_N6-base-2.0.0.img.gz").read_bytes() == image_gz


def test_a_decrypted_base_is_its_owners_alone_whatever_was_at_its_name(wired, tmp_path, capsys):
    """`release bases` writes the plaintext the payload key protects. It came out under the
    umask's mode, and over a file already at the name it took that file's 0644."""
    _store, _ = wired
    project = tmp_path / "proj"
    _publish_encrypted(project, _project_with_keys(project))
    dest = tmp_path / "bases"
    dest.mkdir()
    base = dest / "OPENMV_N6-base-2.0.0.img.gz"
    base.write_bytes(b"stale")
    base.chmod(0o644)
    argv = ["client", "release", "bases", "-b", "OPENMV_N6", "-o", str(dest),
            "--project", str(project)]
    assert main(argv) == 0
    assert (base.stat().st_mode & 0o777) == 0o600 and base.read_bytes() != b"stale"
    base.unlink()
    assert main(argv) == 0
    assert (base.stat().st_mode & 0o777) == 0o600


def test_bases_say_so_when_this_project_cannot_open_them(wired, tmp_path, capsys):
    """Someone else's release, or a project whose payload keys were restored from the
    wrong backup. CBC does not fail on a wrong key -- it produces noise -- so this is
    caught by the digest, not by the cipher: without the check the base directory would
    fill with plausible-looking garbage and fail days later in a delta build."""
    from openmv_ota.ota import payload

    _store, _ = wired
    project = tmp_path / "proj"
    _publish_encrypted(project, {1: payload.new_key()})     # published under a key...
    _project_with_keys(project)                             # ...the project no longer has
    capsys.readouterr()
    dest = tmp_path / "b"
    assert main(["client", "release", "bases", "-b", "OPENMV_N6", "-o", str(dest),
                 "--project", str(project)]) == 1
    err = capsys.readouterr().err
    assert "does not decrypt with this project's payload keys" in err
    assert "is this the project that published it?" in err
    assert not list(dest.iterdir())                         # and nothing was written


def test_bases_for_a_board_this_project_has_no_key_for(wired, tmp_path, capsys):
    _store, _ = wired
    project = tmp_path / "proj"
    keys = _project_with_keys(project, board="OPENMV_N6")
    _publish_encrypted(project, keys)
    capsys.readouterr()
    # the same releases, asked for under another board's name
    assert main(["client", "release", "bases", "-b", "OPENMV_AE3", "-o", str(tmp_path / "b"),
                 "--project", str(project)]) == 2
    assert "OPENMV_AE3 has no payload key in this project" in capsys.readouterr().err


def test_bases_without_the_payload_keys_says_what_to_restore(wired, tmp_path, capsys):
    from openmv_ota.ota import payload

    _store, _ = wired
    project = tmp_path / "proj"
    _publish_encrypted(project, {1: payload.new_key()})
    capsys.readouterr()                                 # ...and no keys in the project at all
    assert main(["client", "release", "bases", "-b", "OPENMV_N6", "-o", str(tmp_path / "b"),
                 "--project", str(project)]) == 1
    assert "cannot decrypt anything you publish" in capsys.readouterr().err


def test_a_base_that_is_not_a_whole_artifact_is_refused_before_it_is_written():
    """The structural failure, the other half of the wrong-key one: bytes that cannot be
    a CBC stream at all. The server refuses to store these, so this is the case where a
    bucket or a proxy handed back something truncated."""
    from openmv_ota.ota import payload

    keys = {1: payload.new_key()}
    ciphertext, enc = payload.encrypt_artifact(gzip.compress(b"image", mtime=0), keys)
    dec = client_cli._BaseDecryptor(".", "OPENMV_N6", None)
    dec._keys = keys                                      # already unlocked
    rel = {"release_id": "rel_x", "representations": [{"format": "full", "enc": enc}]}
    with pytest.raises(client_cli.ClientError, match="does not decrypt with this project"):
        dec(ciphertext[:-1], rel)


def test_account_directory_search_and_root_reads(tmp_path, monkeypatch, capsys):
    """The console's three reads: a searchable, paged account directory with counts;
    a device found anywhere on the server by a fragment; another account's audit."""
    import json
    store = _wire_super_admin(tmp_path, monkeypatch, scopes=("accounts.all", "observe"))
    assert main(["client", "account", "create", "--name", "DroneCo"]) == 0
    assert main(["client", "account", "create", "--name", "Acme"]) == 0
    capsys.readouterr()
    assert main(["client", "account", "list", "--q", "drone", "--limit", "10", "--offset", "0"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["total"] == 1 and body["accounts"][0]["name"] == "DroneCo"
    assert body["accounts"][0]["devices"] == 0
    acct = body["accounts"][0]["account_id"]
    store.upsert_device(device_id="OPENMV_N6:30003d0008", product_id=7, board="OPENMV_N6",
                        account_id=acct)
    assert main(["client", "device", "lookup", "--q", "3d0008", "--limit", "5"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["total"] == 1 and found["devices"][0]["account_id"] == acct
    assert main(["client", "audit", "--account-id", acct]) == 0
    assert json.loads(capsys.readouterr().out)["total"] >= 0
    assert main(["client", "audit", "--all", "--action", "account.create"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 2


def test_webhook_verbs(wired, tmp_path, capsys, monkeypatch):
    """Every webhook verb, against the wired server, with DNS stubbed to a public address."""
    import json
    from openmv_ota.server import webhooks as wh
    store, _ = wired
    monkeypatch.setattr(wh.socket, "getaddrinfo", lambda h, p: [(0, 0, 0, "", ("93.184.216.34", p))])
    assert main(["client", "webhook", "create", "--url", "https://hooks.example/x",
                 "--events", "rollout.*, device.forget", "--description", "ops"]) == 0
    out = capsys.readouterr().out
    assert "created for https://hooks.example/x" in out and "whsec_" in out
    assert main(["client", "webhook", "list"]) == 0
    listing = json.loads(capsys.readouterr().out)
    wid = listing["webhooks"][0]["webhook_id"]
    assert listing["webhooks"][0]["events"] == ["rollout.*", "device.forget"] and "rollout.stop" in listing["events"]
    assert main(["client", "webhook", "show", "--webhook-id", wid]) == 0
    assert json.loads(capsys.readouterr().out)["description"] == "ops"
    assert main(["client", "webhook", "update", "--webhook-id", wid, "--events", "*", "--disable"]) == 0
    assert "updated" in capsys.readouterr().out
    assert main(["client", "webhook", "show", "--webhook-id", wid]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["events"] == ["*"] and shown["active"] == 0
    assert main(["client", "webhook", "update", "--webhook-id", wid, "--enable", "--url", "https://hooks.example/y",
                 "--description", "d2"]) == 0
    capsys.readouterr()
    assert main(["client", "webhook", "rotate", "--webhook-id", wid]) == 0
    assert "secret rotated" in capsys.readouterr().out
    assert main(["client", "webhook", "test", "--webhook-id", wid]) == 0
    assert "webhook.ping queued as dl_" in capsys.readouterr().out
    assert main(["client", "webhook", "deliveries", "--webhook-id", wid, "--status", "pending", "--limit", "5"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["total"] >= 1 and d["deliveries"][0]["event"] == "webhook.ping"
    assert main(["client", "webhook", "retry", "--webhook-id", wid, "--delivery-id", d["deliveries"][0]["delivery_id"]]) == 1
    assert "409" in capsys.readouterr().err                                # pending, not dead
    store.execute("UPDATE webhook_deliveries SET status = 'dead'")         # the worker gave up on it
    assert main(["client", "webhook", "retry", "--webhook-id", wid, "--delivery-id", d["deliveries"][0]["delivery_id"]]) == 0
    assert "queued again" in capsys.readouterr().out
    assert main(["client", "webhook", "delete", "--webhook-id", wid]) == 0
    assert "deleted" in capsys.readouterr().out
    assert main(["client", "webhook", "show", "--webhook-id", wid]) == 1
    assert "404" in capsys.readouterr().err


def test_dashboard_registration_and_neighbors(wired, capsys):
    store, _ = wired
    store.upsert_device(device_id="d1", product_id=BID)
    store.upsert_device(device_id="d2", product_id=BID)
    assert main(["client", "dashboard", "--quiet-hours", "24"]) == 0
    dash = json.loads(capsys.readouterr().out)
    assert dash["devices"] == 2 and dash["quiet_hours"] == 24
    assert main(["client", "device", "neighbors", "--device-id", "d1"]) == 0
    near = json.loads(capsys.readouterr().out)
    assert near["position"] == 1 and near["total"] == 2 and near["next"]["device_id"] == "d2"
    store.put_registration("d1", "", record=b"{}", signature="00", identity="04ab",
                           exchange="04cd", desk_key_id=1, issued="2026-10-10T12:00:00Z",
                           registered_by="desk")
    assert main(["client", "device", "registration", "--device-id", "d1"]) == 0
    assert json.loads(capsys.readouterr().out)["identity"] == "04ab"
    assert main(["client", "device", "registration", "--device-id", "d2"]) == 1
    assert "404" in capsys.readouterr().err


def test_data_logs_until_jumps_back_in_time(wired, monkeypatch, capsys):
    from openmv_ota.client import api as api_mod
    grant = {"token": "relay", "streams": {}, "expires_in_s": 60,
             "datalake": {"token": "lake-tok", "topics_url": "https://lake/api/v1/topics/d1",
                          "logs_url": "https://lake/api/v1/logs/d1",
                          "series_url": "https://lake/api/v1/series/d1", "expires_in_s": 300}}
    seen = []
    monkeypatch.setattr(api_mod.Api, "viewer_grant", lambda self, d: grant)
    monkeypatch.setattr(api_mod.Api, "_lake_get",
                        lambda self, url, token, params=None: seen.append(params) or {})
    assert main(["client", "data", "logs", "--device-id", "d1",
                 "--until", "2026-10-15T03:00Z"]) == 0
    assert seen[-1] == {"limit": 200, "until": 1792033200.0}
    assert main(["client", "data", "logs", "--device-id", "d1", "--until", "1h",
                 "--sid", "s1"]) == 2
    assert "--until picks its own session" in capsys.readouterr().err


@pytest.mark.parametrize("text, want", [
    ("1792033200", 1792033200.0),
    ("1792033200.5", 1792033200.5),
    ("2026-10-15", 1792022400.0),
    ("2026-10-15T03:00", 1792033200.0),
    ("2026-10-15T05:00+02:00", 1792033200.0),
])
def test_when_reads_epochs_and_iso_dates(text, want):
    assert client_cli._when(text) == want


@pytest.mark.parametrize("text, ago", [("30s", 30), ("30m", 1800), ("2h", 7200), ("1d", 86400),
                                       ("1w", 604800), ("1.5h", 5400)])
def test_when_reads_how_long_ago(monkeypatch, text, ago):
    import time
    monkeypatch.setattr(time, "time", lambda: 1_000_000.0)
    assert client_cli._when(text) == 1_000_000.0 - ago


@pytest.mark.parametrize("text", ["yesterday", "xh", "h", "2026-13-01"])
def test_when_says_what_it_takes(text):
    import argparse
    with pytest.raises(argparse.ArgumentTypeError, match="30m/2h/1d/1w ago"):
        client_cli._when(text)


def test_account_delete_takes_only_a_deactivated_account(tmp_path, monkeypatch, capsys):
    store = _wire_super_admin(tmp_path, monkeypatch, scopes=("accounts.all",))
    store.add_account(created_by="ci", account_id="acctD", name="D")
    assert main(["client", "account", "delete", "--account-id", "acctD"]) == 1
    assert "409" in capsys.readouterr().err
    assert main(["client", "account", "deactivate", "--account-id", "acctD"]) == 0
    capsys.readouterr()
    assert main(["client", "account", "delete", "--account-id", "acctD"]) == 0
    assert capsys.readouterr().out.startswith("account acctD deleted (")
    assert store.get_account("acctD") is None


def _lake(monkeypatch, answer, datalake=True):
    """The datalake behind a device/product grant, answered by ``answer(url, params)``."""
    from openmv_ota.client import api as api_mod
    grant = {"token": "relay", "streams": {}, "expires_in_s": 60}
    if datalake:
        grant["datalake"] = {"token": "lake-tok", "topics_url": "https://lake/api/v1/topics/d1",
                             "logs_url": "https://lake/api/v1/logs/d1",
                             "series_url": "https://lake/api/v1/series/d1", "expires_in_s": 300}
    seen = []
    monkeypatch.setattr(api_mod.Api, "viewer_grant", lambda self, d: grant)
    monkeypatch.setattr(api_mod.Api, "product_grant", lambda self, p: grant)

    def get(self, url, token, params=None):
        seen.append((url, params))
        return answer(url, params)
    monkeypatch.setattr(api_mod.Api, "_lake_get", get)
    return seen


_WINDOW = {"since": 0.0, "until": 9.0, "truncated": False, "records": [
    {"sid": "aa", "seq": 7, "ts": 1792054792, "text": "[2026-10-15 08:59:51] INFO app: up\n"},
    {"sid": "bb", "seq": 0, "text": "boot\nsecond line\n"},
    {"sid": "bb", "seq": 2, "text": "=HYPERLINK(\"x\")\n"}]}           # the camera's own text


def test_data_export_writes_the_console_as_csv(wired, monkeypatch, capsys):
    seen = _lake(monkeypatch, lambda url, params: _WINDOW)
    assert main(["client", "data", "export", "--device-id", "d1", "--since", "2026-10-15",
                 "--until", "2026-10-15T09:00"]) == 0
    assert seen == [("https://lake/api/v1/logs/d1/console/window",
                     {"limit": 5000, "since": 1792022400.0, "until": 1792054800.0})]
    import csv
    import io
    rows = list(csv.reader(io.StringIO(capsys.readouterr().out)))
    assert rows == [["time_utc", "session", "seq", "line"],
                    ["2026-10-15 08:59:52", "aa", "7", "INFO app: up"],
                    ["", "bb", "0", "boot\nsecond line"],
                    ["", "bb", "2", "'=HYPERLINK(\"x\")"]]           # shown as text, never run


def test_data_export_ndjson_to_a_file_says_when_the_window_overflowed(wired, monkeypatch,
                                                                      tmp_path, capsys):
    _lake(monkeypatch, lambda url, params: dict(_WINDOW, truncated=True))
    out = tmp_path / "console.ndjson"
    assert main(["client", "data", "export", "--device-id", "d1", "--topic", "events",
                 "--format", "ndjson", "--limit", "2", "--out", str(out)]) == 0
    assert [json.loads(x)["seq"] for x in out.read_text().splitlines()] == [7, 0, 2]
    err = capsys.readouterr().err
    assert "3 record(s) -> %s" % out in err and "held more than 2 records" in err


def test_data_export_to_a_file_writes_it_as_every_download_is(wired, monkeypatch, tmp_path,
                                                               capsys):
    """Opened in place, `--out` followed a link planted at the name (in a directory someone
    else made) and made the file under the umask: the camera's text in another file of the
    user's, readable by every user."""
    import stat
    _lake(monkeypatch, lambda url, params: _WINDOW)
    victim = tmp_path / "victim"
    victim.write_text("mine\n")
    out = tmp_path / "console.csv"
    out.symlink_to(victim)
    assert main(["client", "data", "export", "--device-id", "d1", "--out", str(out)]) == 0
    assert victim.read_text() == "mine\n" and not out.is_symlink()
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert out.read_text(encoding="utf-8").splitlines()[1] == "2026-10-15 08:59:52,aa,7,INFO app: up"


def test_data_export_json_and_no_datalake(wired, monkeypatch, capsys):
    _lake(monkeypatch, lambda url, params: _WINDOW)
    assert main(["client", "data", "export", "--device-id", "d1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == _WINDOW
    _lake(monkeypatch, lambda url, params: _WINDOW, datalake=False)
    assert main(["client", "data", "export", "--device-id", "d1"]) == 1
    assert "no datalake configured" in capsys.readouterr().err


def test_data_series_csv_puts_fields_side_by_side(wired, monkeypatch, capsys):
    answers = {"temp_c": [{"t": 1792054800.0, "n": 3, "min": 30.0, "max": 32.0, "avg": 31.0},
                          {"t": 1792058400.0, "n": 1, "min": 33.0, "max": 33.0, "avg": 33.0}],
               "fps": [{"t": 1792054800.0, "n": 3, "min": 25.0, "max": 27.0, "avg": 26.0}]}
    seen = _lake(monkeypatch, lambda url, params: {"buckets": answers[params["field"]]})
    assert main(["client", "data", "series", "--product-id", "7", "--topic", "telemetry",
                 "--field", "temp_c,fps", "--format", "csv", "--buckets", "2"]) == 0
    import csv
    import io
    rows = list(csv.reader(io.StringIO(capsys.readouterr().out)))
    assert rows == [
        ["time_utc", "temp_c_avg", "temp_c_min", "temp_c_max", "temp_c_n",
         "fps_avg", "fps_min", "fps_max", "fps_n"],
        ["2026-10-15 09:00:00", "31.0", "30.0", "32.0", "3", "26.0", "25.0", "27.0", "3"],
        ["2026-10-15 10:00:00", "33.0", "33.0", "33.0", "1", "", "", "", ""]]
    assert [p["field"] for _, p in seen] == ["temp_c", "fps"]


def test_data_series_several_fields_need_csv_and_errors_surface(wired, monkeypatch, capsys):
    _lake(monkeypatch, lambda url, params: {"buckets": []}, datalake=False)
    assert main(["client", "data", "series", "--device-id", "d1", "--topic", "t",
                 "--field", "a,b"]) == 2
    assert "several fields need --format csv" in capsys.readouterr().err
    assert main(["client", "data", "series", "--device-id", "d1", "--topic", "t",
                 "--field", "a", "--format", "csv"]) == 1
    assert "no datalake configured" in capsys.readouterr().err


def test_data_usage_reads_the_account_s_meter(tmp_path, monkeypatch, capsys):
    class Lake:
        configured = True

        def account_usage(self, account):
            return {"stored_bytes": 1, "ingested_today": 2, "quota_bytes_per_day": 3,
                    "rejected_today": 4, "retention_days": 5}
    app, _store = _server(tmp_path)
    app.state.datalake = Lake()
    tc = TestClient(app)
    monkeypatch.setattr(client_cli, "_make_api", lambda cfg: Api(cfg, client=tc))
    monkeypatch.setenv("OPENMV_OTA_SERVER", "https://ota.test")
    monkeypatch.setenv("OPENMV_OTA_TOKEN", "tok")
    assert main(["client", "data", "usage"]) == 0
    assert json.loads(capsys.readouterr().out)["rejected_today"] == 4
    app.state.datalake.configured = False
    assert main(["client", "data", "usage"]) == 1
    assert "404" in capsys.readouterr().err


def test_rollout_devices_lists_the_audience_with_each_state(wired, capsys):
    store, _ = wired
    store.add_release(release_id="r1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=10, representations=[{"format": "full", "url": "x", "size": 9}],
                      manifest_key="m", image_key="i")
    store.add_rollout(rollout_id="ro_a", release_id="r1", product_id=BID, cohort="beta", percent=10)
    store.upsert_device(device_id="cam-1", product_id=BID, cohort="beta",
                        current_payload_version=0x02000000)
    store.upsert_device(device_id="cam-2", product_id=BID, cohort="beta",
                        last_offered_release_id="r1")
    assert main(["client", "rollout", "devices", "--rollout-id", "ro_a", "--state", "offered",
                 "--sort", "device", "--limit", "5"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [(d["device_id"], d["rollout_state"]) for d in out["devices"]] == [("cam-2", "offered")]
    assert out["states"]["updated"] == 1 and out["total"] == 1
    assert main(["client", "rollout", "devices", "--rollout-id", "ro_a", "--q", "cam-1"]) == 0
    assert json.loads(capsys.readouterr().out)["devices"][0]["rollout_state"] == "updated"
    assert main(["client", "rollout", "devices", "--rollout-id", "ro_nope"]) == 1
    assert "404" in capsys.readouterr().err


def test_release_coverage_reads_one_release_s_standing(wired, capsys):
    store, _ = wired
    store.add_release(release_id="r1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=10, representations=[{"format": "full", "url": "x", "size": 9}],
                      manifest_key="m", image_key="i")
    store.upsert_device(device_id="cam-1", product_id=BID, current_payload_version=0x01000000,
                        body_sha256="aa" * 32)
    assert main(["client", "release", "coverage", "--release-id", "r1"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["adoption"] == {"on": 0, "total": 1} and out["uncovered_bases"][0]["version"] == "1.0.0"


def test_rollout_create_takes_a_named_ramp(wired, capsys):
    store, _ = wired
    store.add_release(release_id="r1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=10, representations=[{"format": "full", "url": "x", "size": 9}],
                      manifest_key="m", image_key="i")
    assert main(["client", "rollout", "presets"]) == 0
    assert set(json.loads(capsys.readouterr().out)["presets"]) == {"cautious", "quick"}
    assert main(["client", "rollout", "create", "--release-id", "r1", "--ramp", "quick"]) == 0
    assert "10.0%" in capsys.readouterr().out
    assert main(["client", "rollout", "create", "--release-id", "r1", "--ramp", "quick",
                 "--stage", "5"]) == 2
    assert "--ramp or --stage, not both" in capsys.readouterr().err


def test_a_download_leaves_another_hosts_save_alone(tmp_path):
    """The temporary was named for the process id, which a second host in its own PID namespace
    (a container) shares: its save in progress was unlinked and the name taken."""
    import os

    from openmv_ota.client import config as cfg_mod
    theirs = tmp_path / (".x.bin.%d.tmp" % os.getpid())
    theirs.write_bytes(b"another host's save, mid-write")
    cfg_mod.write_private(tmp_path / "x.bin", b"mine")
    assert (tmp_path / "x.bin").read_bytes() == b"mine"
    assert theirs.read_bytes() == b"another host's save, mid-write"
    assert sorted(p.name for p in tmp_path.iterdir()) == [theirs.name, "x.bin"]


def test_release_delete_and_storage(wired, capsys):
    store, _ = wired
    store.add_release(release_id="rel1", product_id=BID, product="P", version="2.0.0",
                      payload_version=0x02000000, min_platform_version=0, image_sha256="ab" * 32,
                      image_size=1, representations=[{"format": "full", "url": "x", "size": 1}],
                      manifest_key="m", image_key="i", stored_bytes=3 << 20)
    assert main(["client", "storage"]) == 0
    assert "releases keep 3.0 MiB (no limit)" in capsys.readouterr().out
    assert main(["client", "release", "delete", "--release-id", "rel1"]) == 0
    assert "release rel1 deleted: 3.0 MiB freed" in capsys.readouterr().out
    assert main(["client", "storage", "--json"]) == 0
    assert '"used_bytes": 0' in capsys.readouterr().out
    assert main(["client", "release", "delete", "--release-id", "nope"]) != 0
    assert "error:" in capsys.readouterr().err


def test_storage_shows_the_limit(wired, capsys, monkeypatch):
    from openmv_ota.client import api as api_mod
    monkeypatch.setattr(api_mod.Api, "storage", lambda self: {"used_bytes": 1 << 20,
                                                              "limit_bytes": 4 << 20})
    assert main(["client", "storage"]) == 0
    assert "releases keep 1.0 MiB of 4.0 MiB" in capsys.readouterr().out
    monkeypatch.setattr(api_mod.Api, "storage",
                        lambda self: (_ for _ in ()).throw(__import__(
                            "openmv_ota.client.errors", fromlist=["ClientError"]).ClientError("x")))
    assert main(["client", "storage"]) != 0
