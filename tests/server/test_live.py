"""OpenMV Live camera grants: token minting + the check-in integration.

The token algorithm must stay in lockstep with the relay's verifier
(openmv-cloud services/live-relay src/auth.ts): exp.hex(hmac_sha256(secret,
"role:device_id:exp")) -- re-verified here from first principles.
"""

import hashlib
import hmac
import time

import pytest
from fastapi.testclient import TestClient

from openmv_ota.server import live
from openmv_ota.server.app import create_app
from openmv_ota.server.metastore import SqliteMetadataStore
from openmv_ota.server.settings import ServerSettings
from openmv_ota.server.storage import LocalArtifactStorage
from openmv_ota.server.verify import Registration
from tests.server import camera

RELAY = "https://live.cloud.openmv.io"
SECRET = "live-test-secret"
DATALAKE = "https://data.cloud.openmv.io"


class _Verifier:
    def __init__(self, registered=True, unregistered_type=False):
        self._reg = Registration(registered, "o1",
                                 unregistered_board_type=unregistered_type)

    def verify(self, board, device_id):
        return self._reg


def _app(tmp_path, *, registered=True, unregistered_type=False, **overrides):
    store = SqliteMetadataStore(str(tmp_path / "ota.db"))
    store.migrate()
    store.set_meta("capability_secret", "test-secret")
    storage = LocalArtifactStorage(str(tmp_path / "blobs"))
    settings = ServerSettings(base_url="https://ota.test", checkin_rate_per_min=0,
                              swd_ids_verify_url="u", swd_ids_verify_token="t",
                              **overrides)
    return create_app(settings, storage=storage, metastore=store,
                      verifier=_Verifier(registered, unregistered_type=unregistered_type))


CHECKIN = {"device_id": "cam-42", "product_id": 7, "board": "OPENMV_N6"}


def relay_verify(token: str, role: str, device_id: str) -> bool:
    """The relay's check (src/auth.ts): ``exp.mac``, or ``exp.member.mac`` with the member signed."""
    parts = token.split(".")
    exp, mac = parts[0], parts[-1]
    msg = f"{role}:{device_id}:{exp}" + (f":{parts[1]}" if len(parts) == 3 else "")
    want = hmac.new(SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()
    return len(parts) in (2, 3) and hmac.compare_digest(want, mac)


# --- minting ---------------------------------------------------------------------------------

def test_mint_token_verifies_like_the_relay():
    tok = live.mint_token(SECRET, "camera", "cam-42", 600, now=1_900_000_000)
    exp, _, _ = tok.partition(".")
    assert exp == str(1_900_000_000 + 600)
    assert relay_verify(tok, "camera", "cam-42")
    assert not relay_verify(tok, "viewer", "cam-42")
    assert not relay_verify(tok, "camera", "cam-43")


def test_a_token_names_its_member_and_signs_it():
    """The relay counts a member's viewers in a room: the member is in the MAC, so a holder
    cannot rename themselves to get past the cap."""
    m = live.member_of("a-token-hash")
    tok = live.mint_token(SECRET, "viewer", "cam-42", 600, now=1_900_000_000, member=m)
    exp, member, mac = tok.split(".")
    assert (exp, member) == (str(1_900_000_600), m)
    assert relay_verify(tok, "viewer", "cam-42")
    assert not relay_verify("%s.%s.%s" % (exp, live.member_of("another"), mac), "viewer", "cam-42")
    with pytest.raises(ValueError, match="16 lowercase hex"):
        live.mint_token(SECRET, "viewer", "cam-42", 600, member="NOT-HEX")


def test_a_member_is_a_hash_of_the_credential_never_the_credential():
    a, b = live.member_of("hash-of-token-a"), live.member_of("hash-of-token-b")
    assert len(a) == 16 and int(a, 16) >= 0 and a != b
    assert live.member_of("hash-of-token-a") == a             # the same credential, the same member
    assert "hash-of-token-a" not in a
    assert live.member_of("") == ""                           # none known: the relay counts the grant


@pytest.mark.parametrize("overrides", [
    {},                                              # neither configured
    {"live_relay_url": RELAY},                       # secret missing
    {"live_token_secret": SECRET},                   # relay URL missing
])
def test_camera_grant_none_unless_fully_configured(overrides):
    settings = ServerSettings(swd_ids_verify_url="u", swd_ids_verify_token="t", **overrides)
    assert live.camera_grant(settings, "cam-42") is None


def test_camera_grant_builds_ready_made_urls_per_stream():
    settings = ServerSettings(swd_ids_verify_url="u", swd_ids_verify_token="t",
                              live_relay_url=RELAY + "/", live_token_secret=SECRET,
                              live_token_ttl=1234)
    g = live.camera_grant(settings, "cam-42", ["0", "tele"])
    assert g["expires_in_s"] == 1234
    assert set(g["streams"]) == {"0", "tele"}
    s0, tele = g["streams"]["0"], g["streams"]["tele"]
    assert s0["camera_url"].startswith("wss://live.cloud.openmv.io/camera/cam-42/0?token=")
    assert s0["poll_url"].startswith("https://live.cloud.openmv.io/poll/cam-42/0?token=")
    assert tele["camera_url"].startswith("wss://live.cloud.openmv.io/camera/cam-42/tele?token=")
    token = s0["camera_url"].rsplit("token=", 1)[1]
    assert relay_verify(token, "camera", "cam-42")
    # ONE device credential: every stream URL carries the same token.
    assert tele["camera_url"].rsplit("token=", 1)[1] == token
    assert s0["poll_url"].rsplit("token=", 1)[1] == token


def test_camera_grant_defaults_to_the_single_stream():
    settings = ServerSettings(swd_ids_verify_url="u", swd_ids_verify_token="t",
                              live_relay_url=RELAY, live_token_secret=SECRET)
    assert set(live.camera_grant(settings, "d1")["streams"]) == {"0"}
    assert set(live.camera_grant(settings, "d1", [])["streams"]) == {"0"}


def test_camera_grant_sanitizes_stream_names():
    settings = ServerSettings(swd_ids_verify_url="u", swd_ids_verify_token="t",
                              live_relay_url=RELAY, live_token_secret=SECRET)
    # path-hostile / non-string / duplicate names are dropped, the cap applies,
    # and an all-invalid report falls back to the default stream.
    g = live.camera_grant(settings, "d1", ["ok", "../evil", "a/b", "", 7, "ok", "x" * 65])
    assert set(g["streams"]) == {"ok"}
    assert set(live.camera_grant(settings, "d1", ["../e"])["streams"]) == {"0"}
    over = live.camera_grant(settings, "d1", ["s%d" % i for i in range(20)])
    assert len(over["streams"]) == live._MAX_STREAMS


def test_camera_grant_http_relay_becomes_ws():  # local/dev relays (wrangler dev)
    settings = ServerSettings(swd_ids_verify_url="u", swd_ids_verify_token="t",
                              live_relay_url="http://localhost:8787", live_token_secret=SECRET)
    g = live.camera_grant(settings, "d1")
    assert g["streams"]["0"]["camera_url"].startswith("ws://localhost:8787/camera/d1/0?token=")
    assert g["streams"]["0"]["poll_url"].startswith("http://localhost:8787/poll/d1/0?token=")


# --- the check-in integration ----------------------------------------------------------------

def test_checkin_carries_live_grant_when_configured(tmp_path):
    app = _app(tmp_path, live_relay_url=RELAY, live_token_secret=SECRET)
    r = camera.check(TestClient(app), CHECKIN)
    assert r.status_code == 200
    g = r.json()["live"]
    url = g["streams"]["0"]["camera_url"]
    # the grant's subject is the board-qualified identity the server stores
    assert relay_verify(url.rsplit("token=", 1)[1], "camera", "OPENMV_N6:cam-42")


def test_checkin_reported_streams_shape_the_grant(tmp_path):
    app = _app(tmp_path, live_relay_url=RELAY, live_token_secret=SECRET)
    r = camera.check(TestClient(app), dict(CHECKIN, streams=["front", "tele"]))
    assert set(r.json()["live"]["streams"]) == {"front", "tele"}


def test_checkin_without_live_config_omits_the_key(tmp_path):
    r = camera.check(TestClient(_app(tmp_path)), CHECKIN)
    assert r.status_code == 200
    assert "live" not in r.json()


def test_unregistered_device_gets_no_live_grant(tmp_path):
    app = _app(tmp_path, registered=False, live_relay_url=RELAY, live_token_secret=SECRET)
    r = camera.check(TestClient(app), CHECKIN)
    assert r.status_code == 200
    assert "live" not in r.json()


def test_unregistered_board_type_gets_no_live_grant(tmp_path):
    app = _app(tmp_path, registered=False, unregistered_type=True,
               live_relay_url=RELAY, live_token_secret=SECRET)
    r = TestClient(app).post("/api/v1/check",
                             json={"device_id": "legacy-1", "product_id": 7, "board": "OPENMV2"})
    assert r.status_code == 200
    assert "live" not in r.json()


def test_settings_accept_the_fleet_wide_env_names(monkeypatch):
    monkeypatch.setenv("OPENMV_LIVE_RELAY_URL", RELAY)
    monkeypatch.setenv("OPENMV_LIVE_TOKEN_SECRET", SECRET)
    s = ServerSettings(swd_ids_verify_url="u", swd_ids_verify_token="t")
    assert s.live_relay_url == RELAY
    assert s.live_token_secret == SECRET


# --- viewer grants: the dashboard's credential ----------------------------------------------

def _settings(**kw):
    kw.setdefault("base_url", "https://ota.test")
    kw.setdefault("live_relay_url", RELAY)
    kw.setdefault("live_token_secret", SECRET)
    return ServerSettings(**kw)


def test_viewer_grant_mints_a_viewer_role_token_the_relay_will_accept():
    st = _settings()
    grant = live.viewer_grant(st, "dev1", ["0", "thermal"], product="*")
    exp, _, mac = grant["token"].partition(".")
    want = hmac.new(SECRET.encode(), b"viewer:dev1:%s" % exp.encode(),
                    hashlib.sha256).hexdigest()
    assert mac == want                       # same MAC the relay computes for role "viewer"
    assert set(grant["streams"]) == {"0", "thermal"}
    assert grant["streams"]["thermal"]["watch_url"].startswith(
        "wss://live.cloud.openmv.io/watch/dev1/thermal?token=")
    named = live.viewer_grant(st, "dev1", product="*", member=live.member_of("k"))["token"]
    assert named.split(".")[1] == live.member_of("k") and relay_verify(named, "viewer", "dev1")


def test_a_viewer_token_is_not_a_camera_token():
    # the roles are distinct MACs, so a viewer can never publish frames or poll
    st = _settings()
    viewer = live.viewer_grant(st, "dev1", product="*")["token"]
    camera = live.camera_grant(st, "dev1")["streams"]["0"]["camera_url"]
    assert viewer not in camera


def test_viewer_grant_is_scoped_to_one_device():
    st = _settings()
    a = live.viewer_grant(st, "devA", product="*")["token"]
    b = live.viewer_grant(st, "devB", product="*")["token"]
    assert a != b                            # the device id is inside the MAC


def test_viewer_grant_includes_the_datalake_half_with_its_own_token():
    """The datalake read endpoints verify against the DATALAKE's secret, so the grant
    carries a second viewer token under `datalake` -- decoupled from the relay's."""
    s = _settings(datalake_token_secret="dl-secret")
    grant = live.viewer_grant(s, "dev1", datalake_url="https://data.test/", account_id="acctA",
                              product=77)
    dl = grant["datalake"]
    assert dl["topics_url"] == "https://data.test/api/v1/devices/acctA/77/dev1/topics"
    assert dl["logs_url"] == "https://data.test/api/v1/devices/acctA/77/dev1/logs"
    assert dl["series_url"] == "https://data.test/api/v1/devices/acctA/77/dev1/series"
    assert dl["token"] != grant["token"]          # separate secrets, separate tokens
    exp, mac = dl["token"].split(".", 1)
    # the account and the product are in what the token is for: a camera that changes owner
    # or product keeps its id, and a token for less read back through what it sent before
    want = hmac.new(b"dl-secret", b"viewer:device/acctA/77/dev1:%d" % int(exp),
                    hashlib.sha256).hexdigest()
    assert mac == want                            # signed with the DATALAKE's secret
    own = live.viewer_grant(s, "dev1", datalake_url="https://data.test/", product="*")["datalake"]
    assert own["topics_url"] == "https://data.test/api/v1/devices/default/*/dev1/topics"


def test_a_viewer_grant_names_its_product_or_is_not_made():
    """The product defaulted to every product, so a caller that forgot it handed a token
    limited to one product a grant for the camera's whole history."""
    s = _settings(datalake_token_secret="dl-secret")
    with pytest.raises(TypeError):
        live.viewer_grant(s, "dev1", datalake_url="https://data.test/", account_id="acctA")


def test_viewer_grant_lives_minutes_whatever_the_device_grants_do():
    """A viewer credential leaves the server (browser, script) and can't be recalled, so
    its lifetime is its own short setting, not the day-long camera/ingest TTLs."""
    settings = ServerSettings(swd_ids_verify_url="u", swd_ids_verify_token="t",
                              live_relay_url=RELAY, live_token_secret=SECRET,
                              datalake_token_secret=SECRET,
                              live_token_ttl=86400, datalake_token_ttl=86400)
    g = live.viewer_grant(settings, "cam-42", datalake_url=DATALAKE, product="*")
    assert g["expires_in_s"] == g["datalake"]["expires_in_s"] == 300
    short = ServerSettings(swd_ids_verify_url="u", swd_ids_verify_token="t",
                           live_relay_url=RELAY, live_token_secret=SECRET,
                           datalake_token_secret=SECRET, viewer_token_ttl=60)
    g = live.viewer_grant(short, "cam-42", datalake_url=DATALAKE, product="*")
    assert g["expires_in_s"] == g["datalake"]["expires_in_s"] == 60
    exp = int(g["datalake"]["token"].split(".")[0])
    assert exp - time.time() <= 60


def test_viewer_grant_omits_the_datalake_half_without_its_secret():
    # a datalake URL alone is not enough -- an un-signable half is omitted, not broken
    assert "datalake" not in live.viewer_grant(
        _settings(), "dev1", datalake_url="https://data.test/", product="*")
    assert "datalake" not in live.viewer_grant(_settings(), "dev1", product="*")


def test_viewer_grant_is_none_when_neither_read_side_is_configured():
    assert live.viewer_grant(ServerSettings(base_url="https://ota.test"), "dev1", product="*") is None
    # a datalake secret alone is not a datalake: the URL has to be passed too
    s = ServerSettings(base_url="https://ota.test", datalake_token_secret="dl")
    assert live.viewer_grant(s, "dev1", product="*") is None


def test_viewer_grant_opens_the_datalake_without_a_relay():
    """A dashboard that only charts data (no live video) must not need Live configured:
    the datalake half stands alone, the relay half is simply empty."""
    s = ServerSettings(base_url="https://ota.test", datalake_token_secret="dl-secret")
    g = live.viewer_grant(s, "dev1", ["0"], datalake_url="https://data.test", product="*")
    assert g["token"] == "" and g["streams"] == {}
    assert g["datalake"]["topics_url"] == "https://data.test/api/v1/devices/default/*/dev1/topics"
    assert g["expires_in_s"] == g["datalake"]["expires_in_s"] == 300
