"""Release publish: manifest-derived metadata, artifact consistency, anti-rollback."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import threading
import time
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient

from openmv_ota.ota import delta as delta_codec
from openmv_ota.ota.algorithms import ES256
from openmv_ota.ota.manifest import DELTA_FORMAT, Manifest, pack_manifest
from openmv_ota.server.app import create_app
from openmv_ota.server.auth import hash_token
from openmv_ota.server.metastore import SqliteMetadataStore
from openmv_ota.server.publish import _publish_place
from openmv_ota.server.settings import ServerSettings
from openmv_ota.server.storage import LocalArtifactStorage
from openmv_ota.server.verify import Registration
from tests import trust

BID = 7
_CERT = trust.certificate(trust.keys.generate_private_key(trust.SPEC))   # the server never verifies
AUTH = {"Authorization": "Bearer tok"}


class _Verifier:
    def verify(self, board, device_id):
        return Registration(True)


def _app(tmp_path, scopes=("publish", "observe"), account=""):
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    store.add_token(hash_token("tok"), "ci", list(scopes), account_id=account)
    storage = LocalArtifactStorage(str(tmp_path / "blobs"))
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t"),
                     metastore=store, storage=storage, verifier=_Verifier())
    return app, store, storage


def _gz(b):
    return gzip.compress(b, mtime=0)          # mtime=0 -> deterministic (no header timestamp)


def _body(image, *, pv=0x02000000, size=None, with_delta=False):
    reps = [{"format": "full", "url": "x-ota.img.gz", "size": len(_gz(image))}]
    if with_delta:
        reps.append({"format": DELTA_FORMAT, "url": "x-ota.delta.gz", "size": 1,
                     "base_payload_version": 0x01000000})
    return {"schema": 1, "product_id": BID, "product": "P", "version": "2.0.0", "payload_version": pv,
            "min_platform_version": 0, "size": size if size is not None else len(image),
            "sha256": hashlib.sha256(image).hexdigest(), "representations": reps}


def _manifest(body):
    return pack_manifest(Manifest(body=body, certificate=_CERT, sig_alg=ES256, signature=b"\x00" * 64))


DELTA_NAME = "x-ota.delta.gz"          # must equal the rep url the manifest declares
ENC_DELTA_NAME = "x-ota.delta.gz.enc"  # ...and the encrypted release declares this one


def _files(manifest, image_gz, delta_gz=None, delta_name=DELTA_NAME):
    files = {"manifest": ("manifest.bin", manifest, "application/octet-stream"),
             "image": ("img.gz", image_gz, "application/gzip")}
    if delta_gz is not None:
        files["delta"] = (delta_name, delta_gz, "application/gzip")
    return files


def _post(app, manifest, image_gz, delta_gz=None, query="", delta_name=DELTA_NAME):
    return TestClient(app).post("/api/v1/admin/releases" + query, headers=AUTH,
                                files=_files(manifest, image_gz, delta_gz, delta_name))


# --- happy paths ----------------------------------------------------------------------------

def test_publish_full_release(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    r = _post(app, _manifest(_body(img)), _gz(img))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["product_id"] == BID and body["payload_version"] == 0x02000000
    assert body["representations"] == ["full"]
    rel = store.get_release(body["release_id"])
    assert rel["image_sha256"] == hashlib.sha256(img).hexdigest()
    assert storage.get(rel["manifest_key"]) == _manifest(_body(img))
    assert storage.get(rel["image_key"]) == _gz(img)
    assert any(e["action"] == "release.publish" for e in store.read_audit())


def test_a_product_limited_token_publishes_only_into_its_own_products(tmp_path):
    """The manifest names the product, so publish is a write into one. A credential
    limited to other products is answered 404 -- the same as a product that does not
    exist, so the error cannot be used to map the account's product ids."""
    app, store, _ = _app(tmp_path, account="acct")
    store.add_token(hash_token("limited"), "partner", ["publish", "observe"],
                    account_id="acct", products=[BID + 1])     # NOT the BID we publish
    img = b"\xA5" * 64
    body = _body(img)
    body["account_id"] = "acct"
    files = _files(_manifest(body), _gz(img))
    resp = TestClient(app).post("/api/v1/admin/releases", files=files,
                                headers={"Authorization": "Bearer limited"})
    assert resp.status_code == 404
    assert store.list_releases() == []                          # nothing stored

    # the same token publishing into a product it DOES hold goes through
    store.add_token(hash_token("mine"), "partner2", ["publish", "observe"],
                    account_id="acct", products=[BID])
    ok = TestClient(app).post("/api/v1/admin/releases", files=_files(_manifest(body), _gz(img)),
                              headers={"Authorization": "Bearer mine"})
    assert ok.status_code == 200


def test_a_colliding_product_id_is_refused_not_merged(tmp_path):
    """A product id is crc32("<product>:<board>"), so two product names CAN hash to the
    same id -- a real prospect for a platform minting thousands of them. Merging them
    would offer one product line's firmware to the other's devices, silently. The second
    name is refused with the id and both names in the message, and nothing is stored."""
    app, store, _ = _app(tmp_path)
    img = b"\xA5" * 64
    assert _post(app, _manifest(_body(img)), _gz(img)).status_code == 200      # product "P"

    other = _body(img, pv=0x02010000)
    other["product"] = "Q"                       # same BID, different product name
    resp = _post(app, _manifest(other), _gz(other and img))
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "'P'" in detail and "'Q'" in detail and str(BID) in detail
    assert "product_id" in detail                # tells them how to fix it
    assert store.list_releases(product_id=BID) and len(store.list_releases()) == 1

    # The same name keeps publishing: this guards collisions, not new versions.
    assert _post(app, _manifest(_body(img, pv=0x02020000)), _gz(img)).status_code == 200


def test_publish_stores_dev_flag(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    body = _body(img)
    body["dev"] = True                                     # a dev-signed manifest
    r = _post(app, _manifest(body), _gz(img))
    assert r.status_code == 200 and store.get_release(r.json()["release_id"])["dev"] == 1
    # a normal release defaults to dev=0
    assert store.get_release(_post(app, _manifest(_body(img, pv=0x02010000)),
                                   _gz(img)).json()["release_id"])["dev"] == 0


def test_publish_with_delta(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 128
    patch = delta_codec.make_delta(b"\x00" * 128, img)
    r = _post(app, _manifest(_body(img, with_delta=True)), _gz(img), _gz(patch))
    assert r.status_code == 200, r.text
    assert r.json()["representations"] == ["full", DELTA_FORMAT]
    rel = store.get_release(r.json()["release_id"])
    # stored under the name the manifest declares -- that is how the gateway finds it, and
    # how a release can carry several deltas without them overwriting each other
    assert storage.get("artifacts/%s/%s" % (rel["release_id"], DELTA_NAME)) == _gz(patch)


# --- auth + scopes --------------------------------------------------------------------------

def test_an_upload_larger_than_the_limit_is_refused_not_read(tmp_path):
    """`await upload.read()` allocates whatever the caller sent, and a publish token is
    a tenant's credential on a server every other fleet shares -- so without a ceiling
    one token is an out-of-memory button for all of them. It is the rule the device code
    lives by, applied where the server was not applying it."""
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "x")
    store.add_token(hash_token("tok"), "ci", ["publish", "observe"])
    storage = LocalArtifactStorage(str(tmp_path / "blobs"))
    app = create_app(ServerSettings(base_url="https://ota.test", swd_ids_verify_url="u",
                                    swd_ids_verify_token="t",
                                    max_image_bytes=2048, max_manifest_bytes=1024),
                     metastore=store, storage=storage, verifier=_Verifier())
    img = b"\xA5" * 64
    big = b"\x00" * 4096
    r = TestClient(app).post("/api/v1/admin/releases", headers=AUTH,
                             files=_files(_manifest(_body(img)), big))
    assert r.status_code == 413 and "image is larger" in r.json()["detail"]
    r = TestClient(app).post("/api/v1/admin/releases", headers=AUTH,
                             files=_files(big, _gz(img)))
    assert r.status_code == 413 and "manifest is larger" in r.json()["detail"]
    assert store.list_releases() == []          # nothing was stored on the way to refusing
    # and the ordinary case still goes through
    assert _post(app, _manifest(_body(img)), _gz(img)).status_code == 200


def test_only_so_many_publishes_are_checked_at_once(tmp_path):
    """Each publish holds its parts in memory while they are checked (1.7 GiB at the default
    caps), and nothing bounded how many ran at once. Past the setting, once the wait for a
    place is over: a 503 to try again; a publish that fails still gives its place back."""
    app, store, storage = _app(tmp_path)
    c = TestClient(app)
    img = b"\xA5" * 64
    app.state.settings.publish_wait_s = 0                             # no place, no waiting
    app.state.publishing = app.state.settings.max_concurrent_publishes   # that many under way
    r = c.post("/api/v1/admin/releases", headers=AUTH, files=_files(_manifest(_body(img)), _gz(img)))
    assert r.status_code == 503 and r.headers["Retry-After"] == "30"
    assert "try again" in r.json()["detail"] and store.list_releases() == []
    app.state.publishing = 0
    bad = c.post("/api/v1/admin/releases", headers=AUTH,
                 files=_files(_manifest(_body(img, size=1)), _gz(img)))
    assert bad.status_code == 400 and app.state.publishing == 0
    ok = c.post("/api/v1/admin/releases", headers=AUTH, files=_files(_manifest(_body(img)), _gz(img)))
    assert ok.status_code == 200 and app.state.publishing == 0


def test_a_publish_waits_for_a_place_to_free_up(tmp_path):
    """Eight boards published from one build machine at once: the third and later got the 503
    while the first two were checked, a second or two of work each. One more now waits a few
    seconds for a place instead, and goes through when one frees up."""
    app, store, storage = _app(tmp_path)
    c = TestClient(app)
    img = b"\xA5" * 64
    app.state.settings.publish_wait_s = 30
    app.state.publishing = app.state.settings.max_concurrent_publishes   # every place taken
    freed = threading.Timer(1.0, lambda: setattr(app.state, "publishing", 0))
    freed.start()
    started = time.monotonic()
    r = c.post("/api/v1/admin/releases", headers=AUTH, files=_files(_manifest(_body(img)), _gz(img)))
    freed.join()
    assert r.status_code == 200 and 1.0 <= time.monotonic() - started < 30
    assert app.state.publishing == 0 and len(store.list_releases()) == 1


def test_a_place_is_taken_the_moment_one_frees_up_or_not_at_all():
    """The wait itself, on its own event loop: a place freed while waiting is taken (and
    counted); none freed by the deadline is a refusal that takes nothing."""
    st = SimpleNamespace(publishing=2,
                         settings=SimpleNamespace(max_concurrent_publishes=2, publish_wait_s=30))

    async def freed_meanwhile():
        async def finish_one():
            await asyncio.sleep(0.2)
            st.publishing -= 1
        other = asyncio.get_running_loop().create_task(finish_one())
        took = await _publish_place(st)
        await other
        return took

    assert asyncio.run(freed_meanwhile()) is True and st.publishing == 2
    st.settings.publish_wait_s = 0.2
    assert asyncio.run(_publish_place(st)) is False and st.publishing == 2


def test_publish_no_token_401(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    assert TestClient(app).post("/api/v1/admin/releases",
                                files=_files(_manifest(_body(img)), _gz(img))).status_code == 401


def test_publish_wrong_scope_403(tmp_path):
    app, store, storage = _app(tmp_path, scopes=("observe",))
    img = b"\xA5" * 64
    assert _post(app, _manifest(_body(img)), _gz(img)).status_code == 403


def test_publish_account_must_match_token_403(tmp_path):
    # the token acts for acctA, but the signed manifest is stamped for a different ('') account
    app, store, storage = _app(tmp_path, account="acctA")
    img = b"\xA5" * 64
    r = _post(app, _manifest(_body(img)), _gz(img))            # manifest account_id defaults to ''
    assert r.status_code == 403
    assert r.json()["detail"] == ('this project names no account: add account_id = "acctA" to the '
                                  "[product] section of openmv-ota.toml, then rebuild")


def test_publish_account_for_another_account_403(tmp_path):
    # the manifest names an account, just not this token's: say both
    app, store, storage = _app(tmp_path, account="acctA")
    img = b"\xA5" * 64
    body = _body(img)
    body["account_id"] = "acctB"
    r = _post(app, _manifest(body), _gz(img))
    assert r.status_code == 403
    assert r.json()["detail"] == "this release is built for account acctB, but this token acts for account acctA"


def test_publish_account_for_an_unscoped_token_403(tmp_path):
    # a token with no account (single-tenant self-hosting) cannot publish an account's release
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    body = _body(img)
    body["account_id"] = "acctB"
    r = _post(app, _manifest(body), _gz(img))
    assert r.status_code == 403 and r.json()["detail"].endswith("acts for account (none)")


def test_publish_account_match_ok(tmp_path):
    app, store, storage = _app(tmp_path, account="acctA")
    img = b"\xA5" * 64
    body = _body(img)
    body["account_id"] = "acctA"
    r = _post(app, _manifest(body), _gz(img))
    assert r.status_code == 200
    assert store.get_release(r.json()["release_id"])["account_id"] == "acctA"


# --- validation -----------------------------------------------------------------------------

def test_publish_bad_manifest_400(tmp_path):
    app, store, storage = _app(tmp_path)
    r = _post(app, b"garbage", _gz(b"\xA5" * 64))
    assert r.status_code == 400 and "bad manifest" in r.json()["detail"]


def test_publish_no_full_representation_400(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    body = _body(img)
    body["representations"] = [{"format": DELTA_FORMAT, "url": "d.gz", "size": 1,
                                "base_payload_version": 1}]
    r = _post(app, _manifest(body), _gz(img))
    assert r.status_code == 400 and "no 'full'" in r.json()["detail"]


def test_publish_image_not_gzip_400(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    r = _post(app, _manifest(_body(img)), b"not gzip")
    assert r.status_code == 400 and "not gzip" in r.json()["detail"]


def test_publish_sha_mismatch_400(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    r = _post(app, _manifest(_body(img)), _gz(b"\xFF" * 64))    # same size, wrong content
    assert r.status_code == 400 and "sha256" in r.json()["detail"]


def test_publish_size_mismatch_400(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    r = _post(app, _manifest(_body(img, size=999)), _gz(img))   # correct sha, wrong declared size
    assert r.status_code == 400 and "size does not match" in r.json()["detail"]


def test_publish_several_deltas_are_stored_and_served_separately(tmp_path):
    """The bug this exists for: with one delta_key per release, every ocdl rep resolved to the
    SAME stored object, so a device asking for the 1.1.0 patch got the 1.0.0 patch, failed its
    sha256, and never installed. A release now carries one delta per base version."""
    from openmv_ota.server import capability

    app, store, storage = _app(tmp_path)
    img = b"IMAGE-BYTES" * 40
    p0 = delta_codec.make_delta(b"\x00" * 128, img)
    p1 = delta_codec.make_delta(b"\x11" * 128, img)
    body = _body(img)
    body["representations"] += [
        {"format": DELTA_FORMAT, "url": "n6-ota.delta-1.0.0.gz", "size": 1,
         "base_payload_version": 0x01000000},
        {"format": DELTA_FORMAT, "url": "n6-ota.delta-1.1.0.gz", "size": 1,
         "base_payload_version": 0x01010000},
    ]
    files = {"manifest": ("manifest.bin", _manifest(body), "application/octet-stream"),
             "image": ("image.gz", _gz(img), "application/gzip")}
    r = TestClient(app).post(
        "/api/v1/admin/releases", headers=AUTH,
        files=[("manifest", files["manifest"]), ("image", files["image"]),
               ("delta", ("n6-ota.delta-1.0.0.gz", _gz(p0), "application/gzip")),
               ("delta", ("n6-ota.delta-1.1.0.gz", _gz(p1), "application/gzip"))])
    assert r.status_code == 200, r.text
    rel_id = r.json()["release_id"]

    # each is stored under its own name...
    assert storage.get("artifacts/%s/n6-ota.delta-1.0.0.gz" % rel_id) == _gz(p0)
    assert storage.get("artifacts/%s/n6-ota.delta-1.1.0.gz" % rel_id) == _gz(p1)
    # ...and the capability gateway serves each the right bytes, which is the actual fix
    c = TestClient(app)
    tok = capability.mint(app.state.secret, rel_id)
    assert c.get("/d/%s/n6-ota.delta-1.0.0.gz" % tok).content == _gz(p0)
    assert c.get("/d/%s/n6-ota.delta-1.1.0.gz" % tok).content == _gz(p1)


def test_publish_delta_declared_but_missing_400(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    r = _post(app, _manifest(_body(img, with_delta=True)), _gz(img))
    assert r.status_code == 400 and "declares delta(s) not uploaded" in r.json()["detail"]


def test_publish_delta_uploaded_but_not_declared_400(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    patch = delta_codec.make_delta(b"\x00" * 64, img)
    r = _post(app, _manifest(_body(img)), _gz(img), _gz(patch))
    assert r.status_code == 400 and "does not declare" in r.json()["detail"]


def test_publish_delta_not_gzip_400(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    r = _post(app, _manifest(_body(img, with_delta=True)), _gz(img), b"not gzip")
    assert r.status_code == 400 and "is not gzip" in r.json()["detail"]


def test_publish_delta_target_size_mismatch_400(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 128
    wrong = delta_codec.make_delta(b"\x00" * 64, b"\xA5" * 64)   # target 64 != 128
    r = _post(app, _manifest(_body(img, with_delta=True)), _gz(img), _gz(wrong))
    assert r.status_code == 400 and "target size" in r.json()["detail"]


def test_publish_delta_malformed_400(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    r = _post(app, _manifest(_body(img, with_delta=True)), _gz(img), _gz(b"not-an-ocdl-patch"))
    assert r.status_code == 400 and "malformed" in r.json()["detail"]


def test_publish_anti_rollback_409_and_override(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    assert _post(app, _manifest(_body(img, pv=0x02000000)), _gz(img)).status_code == 200
    assert _post(app, _manifest(_body(img, pv=0x02000000)), _gz(img)).status_code == 409
    assert _post(app, _manifest(_body(img, pv=0x02000000)), _gz(img),
                 query="?allow_republish=true").status_code == 200
    assert _post(app, _manifest(_body(img, pv=0x02010000)), _gz(img)).status_code == 200


def test_publish_stores_and_records_the_sbom(tmp_path):
    """The SBOM rides beside the artifacts and its key lands on the release row -- the
    dependency evidence for exactly the bytes this release ships."""
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    files = _files(_manifest(_body(img)), _gz(img))
    files["sbom"] = ("sbom.cdx.json", b'{"bomFormat": "CycloneDX"}', "application/json")
    r = TestClient(app).post("/api/v1/admin/releases", headers=AUTH, files=files)
    assert r.status_code == 200, r.text
    rel = store.get_release(r.json()["release_id"])
    assert rel["sbom_key"] == "sbom/%s/sbom.cdx.json" % r.json()["release_id"]
    assert storage.get(rel["sbom_key"]) == b'{"bomFormat": "CycloneDX"}'


def test_publish_rejects_a_non_json_sbom(tmp_path):
    """Validated as JSON only -- a schema gate would reject evidence over formatting, but
    bytes that are not even JSON are a wrong file, not evidence."""
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    files = _files(_manifest(_body(img)), _gz(img))
    files["sbom"] = ("sbom.cdx.json", b"\x00not json", "application/json")
    r = TestClient(app).post("/api/v1/admin/releases", headers=AUTH, files=files)
    assert r.status_code == 400 and "sbom" in r.json()["detail"]


def test_publish_without_sbom_records_none(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    r = _post(app, _manifest(_body(img)), _gz(img))
    assert store.get_release(r.json()["release_id"])["sbom_key"] is None


# --- encrypted artifacts ----------------------------------------------------
#
# The server stores what a camera downloads, and that is ciphertext. It cannot check
# the image digest any more -- it cannot read the image -- so what it checks is the
# ciphertext digest out of the same signed manifest. The plaintext check moves to the
# device, which is the only party holding the key.

def _encrypted(image, *, pv=0x02000000, with_delta=False):
    """``(body, image_ciphertext, delta_ciphertext, keys)`` for an encrypted release."""
    from openmv_ota.ota import payload

    keys = {1: payload.new_key()}
    image_ct, image_enc = payload.encrypt_artifact(_gz(image), keys)
    reps = [{"format": "full", "url": "x-ota.img.gz.enc", "size": len(image_ct),
             "enc": image_enc}]
    delta_ct = None
    if with_delta:
        patch = _gz(delta_codec.make_delta(b"\x00" * len(image), image))
        delta_ct, delta_enc = payload.encrypt_artifact(patch, keys)
        reps.append({"format": DELTA_FORMAT, "url": "x-ota.delta.gz.enc",
                     "size": len(delta_ct), "base_payload_version": 0x01000000,
                     "base_body_sha256": "ab" * 32, "enc": delta_enc})
    body = {"schema": 1, "product_id": BID, "product": "P", "version": "2.0.0",
            "payload_version": pv, "min_platform_version": 0, "size": len(image),
            "sha256": hashlib.sha256(image).hexdigest(), "representations": reps}
    return body, image_ct, delta_ct, keys


def test_an_encrypted_release_publishes_and_the_store_never_sees_the_image(tmp_path):
    image = b"\xA5" * 512
    body, image_ct, _d, _k = _encrypted(image)
    app, store, storage = _app(tmp_path)
    resp = _post(app, _manifest(body), image_ct)
    assert resp.status_code == 200, resp.text

    rel = store.get_release(resp.json()["release_id"])
    stored = storage.get(rel["image_key"])
    assert stored == image_ct
    assert image not in stored                       # the bytes at rest are not the image
    assert _gz(image) not in stored


def test_an_encrypted_artifact_that_does_not_match_its_manifest_is_refused(tmp_path):
    """The check the server can still make: these bytes belong to this manifest."""
    image = b"\xA5" * 512
    body, image_ct, _d, _k = _encrypted(image)
    app, _store, _storage = _app(tmp_path)
    resp = _post(app, _manifest(body), image_ct[:-16] + b"\x00" * 16)
    assert resp.status_code == 400
    assert "sha256 does not match" in resp.json()["detail"]


def test_an_encrypted_artifact_of_the_wrong_length_is_refused(tmp_path):
    image = b"\xA5" * 512
    body, image_ct, _d, _k = _encrypted(image)
    body["representations"][0]["size"] = len(image_ct) + 16
    app, _store, _storage = _app(tmp_path)
    resp = _post(app, _manifest(body), image_ct)
    assert resp.status_code == 400
    assert "size does not match" in resp.json()["detail"]


def test_an_artifact_that_is_not_whole_blocks_is_refused(tmp_path):
    """A release nobody could decrypt is refused at publish, not discovered by a fleet."""
    image = b"\xA5" * 512
    body, image_ct, _d, _k = _encrypted(image)
    short = image_ct[:-1]
    body["representations"][0]["size"] = len(short)
    body["representations"][0]["enc"]["sha256"] = hashlib.sha256(short).hexdigest()
    app, _store, _storage = _app(tmp_path)
    resp = _post(app, _manifest(body), short)
    assert resp.status_code == 400
    assert "well-formed encrypted artifact" in resp.json()["detail"]


def test_a_declared_plaintext_length_past_the_ciphertext_is_refused(tmp_path):
    image = b"\xA5" * 512
    body, image_ct, _d, _k = _encrypted(image)
    body["representations"][0]["enc"]["size"] = len(image_ct) + 1
    app, _store, _storage = _app(tmp_path)
    resp = _post(app, _manifest(body), image_ct)
    assert resp.status_code == 400
    assert "well-formed encrypted artifact" in resp.json()["detail"]


def test_an_encrypted_delta_is_checked_the_same_way(tmp_path):
    image = b"\xA5" * 512
    body, image_ct, delta_ct, _k = _encrypted(image, with_delta=True)
    app, _store, _storage = _app(tmp_path)
    ok = _post(app, _manifest(body), image_ct, delta_ct, delta_name=ENC_DELTA_NAME)
    assert ok.status_code == 200, ok.text

    bad = _post(app, _manifest(body), image_ct, delta_ct[:-16] + b"\x00" * 16,
                query="?allow_republish=1", delta_name=ENC_DELTA_NAME)
    assert bad.status_code == 400
    assert "x-ota.delta.gz.enc sha256 does not match" in bad.json()["detail"]


def test_a_reused_publish_counter_is_refused(tmp_path):
    """Per PRODUCT and not account-wide, on purpose: concurrent builds finish out of
    order, and an account-wide gate would 409 a publish for the crime of arriving second.
    What must never get through is two artifacts of one product sharing a number -- a
    camera cannot order those, and the ordering is the whole anti-rollback story for a
    fleet whose cameras can change product."""
    app, store, _storage = _app(tmp_path)
    img = b"\xA5" * 64

    body = _body(img, pv=0x02000000)
    body["publish_seq"] = 500
    assert _post(app, _manifest(body), _gz(img)).status_code == 200
    assert store.newest_publish_seq(BID) == 500

    # same number again -> refused, and the message says what to do about it
    again = _body(img, pv=0x03000000)
    again["publish_seq"] = 500
    r = _post(app, _manifest(again), _gz(img))
    assert r.status_code == 409 and "take a fresh one" in r.json()["detail"]

    # ...and a higher one goes through
    ahead = _body(img, pv=0x03000000)
    ahead["publish_seq"] = 501
    assert _post(app, _manifest(ahead), _gz(img)).status_code == 200


def test_publish_a_delta_whose_header_is_one_endless_varint_is_malformed_and_fast(tmp_path):
    """The server decodes target_size off every uploaded delta. 0xFF bytes after the magic are
    one "varint" that never ends; uncapped, decoding it was quadratic -- a few MB of it pinned
    a worker for hours, from a gzip of a few KB. Now it is refused at the 10th byte."""
    import time
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    # under the inflate cap for a 64-byte image, so it is the VARINT cap that answers
    bomb = _gz(delta_codec.MAGIC + b"\xff" * 60_000)
    t0 = time.monotonic()
    r = _post(app, _manifest(_body(img, with_delta=True)), _gz(img), bomb)
    assert r.status_code == 400 and "malformed" in r.json()["detail"]
    assert time.monotonic() - t0 < 10                   # was: effectively unbounded
    assert store.list_releases() == []



def _raw_manifest(body_bytes):
    import binascii
    import struct

    from openmv_ota.ota.manifest import HEADER_STRUCT, MAGIC
    head = struct.pack(HEADER_STRUCT, MAGIC, 1, len(body_bytes), 64, 0x0100, ES256)
    out = head + body_bytes + b"\x00" * 64
    return out + struct.pack("<I", binascii.crc32(out) & 0xFFFFFFFF)


def test_publish_a_manifest_body_that_is_not_an_object_is_400_not_500(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    for raw in (_raw_manifest(b"[]"), _raw_manifest(b"[" * 50_000 + b"]" * 50_000)):
        r = _post(app, raw, _gz(img))
        assert r.status_code == 400 and "bad manifest" in r.json()["detail"]
    assert store.list_releases() == []



# --- a hostile manifest body / artifact (found by tests/fuzz/test_fuzz_publish.py) ----------

@pytest.mark.parametrize("change, detail", [
    ({"product_id": "7"}, "product_id must be an integer"),
    ({"product_id": True}, "product_id must be an integer"),
    ({"product_id": -1}, "product_id must be an integer"),
    ({"product_id": 1 << 63}, "product_id must be an integer"),    # past a bigint column
    ({"payload_version": 1.5}, "payload_version must be an integer"),
    ({"min_stub": 1 << 31}, "min_stub must be under 2**31"),       # past its 32-bit column
    ({"publish_seq": "9"}, "publish_seq must be an integer"),
    ({"min_platform_version": None}, "min_platform_version must be an integer"),
    ({"size": 1 << 40}, "over the"),
    ({"sha256": 5}, "sha256 must be a string"),
    ({"product": ["P"]}, "product must be a string"),
    ({"version": 2}, "version must be a string"),
    ({"account_id": {}}, "account_id must be a string"),
    ({"representations": {}}, "representations must be a list of objects"),
    ({"representations": ["x"]}, "representations must be a list of objects"),
    ({"representations": [{"format": "full"}]}, "string format and url"),
    ({"representations": [{"format": 1, "url": "x"}]}, "string format and url"),
])
def test_publish_a_malformed_body_is_400_not_500(tmp_path, change, detail):
    """The server never verifies the signature, so the body is whatever the uploader wrote --
    and every one of these was a 500 (KeyError/TypeError, or the database refusing a value)."""
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    body = _body(img)
    body.update(change)
    r = _post(app, _manifest(body), _gz(img))
    assert r.status_code == 400 and detail in r.json()["detail"], r.text
    assert store.list_releases() == []


def test_publish_a_body_missing_a_required_field_is_400(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    for field in ("product_id", "payload_version", "size", "sha256", "representations"):
        body = _body(img)
        del body[field]
        r = _post(app, _manifest(body), _gz(img))
        assert r.status_code == 400, (field, r.text)


@pytest.mark.parametrize("url", ["../rel_victim/x-ota.img.gz", "..", ".", "a/../b.gz",
                                 "dir/", "a\\b.gz"])
def test_publish_a_representation_url_that_is_not_a_plain_name_is_refused(tmp_path, url):
    """The url's last segment is a storage key under the NEW release. With '..' in it the
    filesystem backend resolved the key into ANOTHER release's directory and overwrote that
    release's image -- any publish token could clobber any release whose id it knew."""
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    body = _body(img)
    body["representations"][0]["url"] = url
    r = _post(app, _manifest(body), _gz(img))
    assert r.status_code == 400 and "not a plain artifact name" in r.json()["detail"]


def test_publish_cannot_overwrite_another_release_through_its_url(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    victim = _post(app, _manifest(_body(img)), _gz(img)).json()["release_id"]
    key = store.get_release(victim)["image_key"]
    evil = b"\x5A" * 64
    body = _body(evil, pv=0x03000000)
    body["representations"][0]["url"] = "../%s/x-ota.img.gz" % victim
    assert _post(app, _manifest(body), _gz(evil)).status_code == 400
    assert storage.get(key) == _gz(img)                       # untouched


def test_publish_an_image_gzip_bomb_is_refused_without_inflating_it(tmp_path):
    """The upload cap bounds the COMPRESSED bytes; gzip.decompress held the whole inflated
    image. 64 MiB of zeros is a 64 KiB upload -- the ratio is ~1000:1, so the 512 MiB cap was a
    ~500 GiB allocation. Streamed now, and it stops one step past the declared size."""
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    bomb = _gz(bytes(64 << 20))
    r = _post(app, _manifest(_body(img)), bomb)
    assert r.status_code == 400 and "size does not match" in r.json()["detail"]


def test_publish_a_delta_gzip_bomb_is_refused(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    bomb = _gz(delta_codec.MAGIC + bytes(64 << 20))
    r = _post(app, _manifest(_body(img, with_delta=True)), _gz(img), bomb)
    assert r.status_code == 400 and "inflates past" in r.json()["detail"]


@pytest.mark.parametrize("mangle", [
    lambda gz: gz[:10] + b"\xff" * 16 + gz[-8:],     # invalid deflate block -> zlib.error
    lambda gz: gz[:-4],                                # truncated trailer
    lambda gz: gz + gz,                                # a second member the device never reads
    lambda gz: gz + b"junk",                           # trailing garbage
])
def test_publish_a_corrupt_gzip_is_400(tmp_path, mangle):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    r = _post(app, _manifest(_body(img)), mangle(_gz(img)))
    assert r.status_code == 400 and "not gzip" in r.json()["detail"]
    patch = delta_codec.make_delta(b"\x00" * 64, img)
    r = _post(app, _manifest(_body(img, with_delta=True)), _gz(img), mangle(_gz(patch)))
    assert r.status_code == 400 and "not gzip" in r.json()["detail"]


def test_publish_an_sbom_nested_past_the_recursion_limit_is_400(tmp_path):
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    files = _files(_manifest(_body(img)), _gz(img))
    files["sbom"] = ("sbom.json", b"[" * 50_000 + b"]" * 50_000, "application/json")
    r = TestClient(app).post("/api/v1/admin/releases", headers=AUTH, files=files)
    assert r.status_code == 400 and "sbom is not JSON" in r.json()["detail"]


def test_publish_refuses_a_manifest_that_declares_more_deltas_than_a_release_carries(tmp_path):
    """Each declared delta is a part held in memory and inflated to check it; the count was
    whatever the manifest said."""
    from openmv_ota.server import publish as publish_mod
    app, store, storage = _app(tmp_path)
    img = b"\xA5" * 64
    body = _body(img, with_delta=True)
    one = next(r for r in body["representations"] if r["format"] != "full")
    body["representations"] += [dict(one, url="extra-%d.delta.gz" % i)
                                for i in range(publish_mod.MAX_DELTAS)]
    r = _post(app, _manifest(body), _gz(img))
    assert r.status_code == 400 and "at most %d" % publish_mod.MAX_DELTAS in r.json()["detail"]


# --- the upload is read from where it is spooled, never held whole --------------------------

def test_a_publish_stores_the_image_and_its_deltas_from_their_files(tmp_path, monkeypatch):
    """Held in memory whole, a publish at the default caps was about 1.7 GiB (the image and 32
    deltas). The parts are checked and stored from the files the upload is spooled to."""
    app, store, storage = _app(tmp_path)
    sent = []
    real = storage.put_file

    def put_file(key, f, content_type):
        sent.append((key.rsplit("/", 1)[-1], type(f).__name__))
        assert not isinstance(f, (bytes, bytearray))
        real(key, f, content_type)
    monkeypatch.setattr(storage, "put_file", put_file)

    def put(key, data, content_type):
        assert not key.startswith("artifacts/"), "an artifact went to storage as bytes"
        LocalArtifactStorage.put(storage, key, data, content_type)
    monkeypatch.setattr(storage, "put", put)
    img = b"\xA5" * 128
    patch = delta_codec.make_delta(b"\x00" * 128, img)
    r = _post(app, _manifest(_body(img, with_delta=True)), _gz(img), _gz(patch))
    assert r.status_code == 200, r.text
    assert sorted(name for name, _t in sent) == sorted(["x-ota.img.gz", DELTA_NAME])
    rel = r.json()["release_id"]
    assert storage.get("artifacts/%s/x-ota.img.gz" % rel) == _gz(img)
    assert storage.get("artifacts/%s/%s" % (rel, DELTA_NAME)) == _gz(patch)


def test_inflate_reads_a_file_a_piece_at_a_time(monkeypatch):
    import io

    from openmv_ota.server import publish as P
    monkeypatch.setattr(P, "_READ_STEP", 7)                  # a member split across many reads
    data = bytes(range(256)) * 40
    gz = _gz(data)
    out = bytearray()
    assert P._inflate(io.BytesIO(gz), len(data), out.extend) == len(data) and out == data
    assert P._inflate(io.BytesIO(gz), 100, lambda b: None) == 101            # the cap
    # trailing bytes, in the read that ends the member and in a later one
    assert P._inflate(io.BytesIO(gz + b"x"), len(data), lambda b: None) is None
    assert P._inflate(io.BytesIO(gz + b"x" * 20), len(data), lambda b: None) is None
    assert P._inflate(io.BytesIO(gz[:-3]), len(data), lambda b: None) is None  # truncated
    f = io.BytesIO(gz)
    f.read(5)                                                # read from the start, wherever it was
    assert P._inflate(f, len(data), lambda b: None) == len(data)
    monkeypatch.setattr(P, "_READ_STEP", len(gz))            # the member ends with a read...
    assert P._inflate(io.BytesIO(gz + b"x"), len(data), lambda b: None) is None   # ...junk after


@pytest.mark.parametrize("read_step", [1, 3, 64, 1 << 20])
@pytest.mark.parametrize("inflate_step", [1, 7, 4096])
def test_inflate_finishes_a_member_whatever_the_step_sizes(monkeypatch, read_step, inflate_step):
    """zlib takes the member's trailer only after the last of its output, so every byte comes
    out in the read loop, whether the input runs out mid-match or not."""
    import io

    from openmv_ota.server import publish as P
    monkeypatch.setattr(P, "_READ_STEP", read_step)
    monkeypatch.setattr(P, "_INFLATE_STEP", inflate_step)
    data = bytes(20000) + bytes(range(256)) * 8 + bytes(5000)
    out = bytearray()
    assert P._inflate(io.BytesIO(_gz(data)), len(data), out.extend) == len(data) and out == data
    assert P._inflate(io.BytesIO(_gz(data)[:-8]), len(data), lambda b: None) is None


def test_an_encrypted_artifact_is_hashed_from_its_file(monkeypatch):
    import hashlib
    import io

    from fastapi import HTTPException

    from openmv_ota.server import publish as P
    monkeypatch.setattr(P, "_READ_STEP", 5)
    data = bytes(range(64))
    rep = {"size": 64, "enc": {"sha256": hashlib.sha256(data).hexdigest(), "size": 60}}
    assert P._verify_encrypted(rep, io.BytesIO(data), "image") is True
    with pytest.raises(HTTPException, match="sha256"):
        P._verify_encrypted(rep, io.BytesIO(data[:-1] + b"\x00"), "image")
