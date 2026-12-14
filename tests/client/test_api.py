"""The Api HTTP layer: request shaping, auth header, error mapping."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openmv_ota.client.api import Api
from openmv_ota.client.errors import ClientError


class _Resp:
    def __init__(self, status_code=200, payload=None, text="", content=b"{}", headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.content = content
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Client:
    def __init__(self, resp):
        self.resp = resp
        self.calls: list = []

    def request(self, method, path, **kw):
        self.calls.append((method, path, kw))
        return self.resp


class _Replies(_Client):
    """Answers each request with the next reply in turn, the last one from then on."""

    def __init__(self, *replies):
        super().__init__(replies[-1])
        self.replies = list(replies)

    def request(self, method, path, **kw):
        self.calls.append((method, path, kw))
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


_BUSY = _Resp(503, {"detail": "the server is checking 2 other publishes; try again in a minute"},
              headers={"Retry-After": "30"})


@pytest.fixture
def naps(monkeypatch):
    """The waits a busy server put the client through, without sleeping them."""
    slept: list = []
    monkeypatch.setattr("openmv_ota.client.api.time.sleep", slept.append)
    return slept


def _cfg():
    return SimpleNamespace(server_url="https://s", token="tok")


def _api(resp):
    c = _Client(resp)
    return Api(_cfg(), client=c), c


def test_default_client_is_constructed():
    assert Api(_cfg())._client is not None            # builds a real httpx.Client (no request)


def test_req_adds_bearer_and_returns_json():
    api, c = _api(_Resp(200, {"ok": 1}))
    assert api.fleet() == {"ok": 1}
    method, path, kw = c.calls[0]
    assert (method, path) == ("GET", "/api/v1/admin/fleet")
    assert kw["headers"]["Authorization"] == "Bearer tok"


def test_error_status_maps_to_client_error_with_detail():
    api, _ = _api(_Resp(409, {"detail": "too old"}))
    with pytest.raises(ClientError, match="409: too old") as e:
        api.create_rollout("rel1", "__default__", 5)
    assert e.value.exit_code == 1


def test_error_detail_falls_back_to_text():
    api, _ = _api(_Resp(500, payload=None, text="boom"))
    with pytest.raises(ClientError, match="boom"):
        api.fleet()


def test_publish_shapes_multipart_and_params():
    """A release carries one delta per base version, so the multipart is a LIST of parts --
    and each keeps the filename the manifest declares, which is how the server matches an
    artifact to its representation and how a device later asks for it."""
    api, c = _api(_Resp(200, {"release_id": "r1"}))
    api.publish_release(b"MAN", b"IMG",
                        {"n6-ota.delta-1.0.0.gz": b"D0", "n6-ota.delta-1.1.0.gz": b"D1"}, True)
    _, path, kw = c.calls[0]
    assert path == "/api/v1/admin/releases"
    fields = [name for name, _part in kw["files"]]
    assert fields == ["manifest", "image", "delta", "delta"]
    assert [part[0] for name, part in kw["files"] if name == "delta"] == [
        "n6-ota.delta-1.0.0.gz", "n6-ota.delta-1.1.0.gz"]        # sorted, named as declared
    assert kw["params"] == {"allow_republish": "true"}
    api.publish_release(b"MAN", b"IMG", None, False)          # no delta, no republish
    _, _, kw2 = c.calls[1]
    assert [n for n, _p in kw2["files"]] == ["manifest", "image"] and kw2["params"] == {}


def test_release_image_returns_raw_bytes_and_maps_errors():
    """A delta base is BYTES, not JSON, so this bypasses the json-decoding path -- including
    for errors, where a release whose image has aged out of retention must read as an error
    rather than as a zero-byte base that silently produces a broken delta."""
    api, c = _api(_Resp(200, payload=None, content=b"GZIPPED-IMAGE"))
    assert api.release_image("rel1") == b"GZIPPED-IMAGE"
    method, path, kw = c.calls[0]
    assert (method, path) == ("GET", "/api/v1/admin/releases/rel1/image")
    assert kw["headers"]["Authorization"] == "Bearer tok"

    api2, _ = _api(_Resp(404, {"detail": "image is no longer retained"}))
    with pytest.raises(ClientError, match="no longer retained"):
        api2.release_image("rel1")


def test_rollout_calls():
    api, c = _api(_Resp(200, {}))
    api.create_rollout("r1", "beta", 5)
    api.patch_rollout("ro1", percent=50)
    api.stop_rollout("ro1")
    assert c.calls[0][:2] == ("POST", "/api/v1/admin/rollouts")
    assert c.calls[0][2]["json"] == {"release_id": "r1", "cohort": "beta", "percent": 5}
    assert c.calls[1][:2] == ("PATCH", "/api/v1/admin/rollouts/ro1")
    assert c.calls[1][2]["json"] == {"percent": 50}
    assert c.calls[2][:2] == ("POST", "/api/v1/admin/rollouts/ro1/stop")


def test_create_rollout_sends_stages():
    api, c = _api(_Resp(200, {}))
    api.create_rollout("r1", "__default__", None,
                       stages=[{"percent": 1, "min_soak": 3600}, {"percent": 100}])
    body = c.calls[0][2]["json"]
    assert body["stages"] == [{"percent": 1, "min_soak": 3600}, {"percent": 100}]
    assert body["percent"] is None                       # the server picks the start from stage 0


def test_read_calls_carry_params():
    api, c = _api(_Resp(200, {}))
    api.fleet(7)
    api.devices()
    api.releases(7)
    api.audit(3)
    assert c.calls[0][2]["params"] == {"product_id": 7}
    assert c.calls[1][2]["params"] == {}
    assert c.calls[2][:2] == ("GET", "/api/v1/admin/releases")
    assert c.calls[2][2]["params"] == {"product_id": 7}
    assert c.calls[3][2]["params"] == {"since": 3}


def test_devices_filter_and_paging_params():
    api, c = _api(_Resp(200, {}))
    api.devices(7, cohort="beta", limit=2, offset=4)
    assert c.calls[0][2]["params"] == {"product_id": 7, "cohort": "beta", "limit": 2, "offset": 4}
    api.devices()                                              # all-None -> no params
    assert c.calls[1][2]["params"] == {}


def test_cohort_calls():
    api, c = _api(_Resp(200, {}))
    api.list_cohorts(7)
    api.assign_cohort("beta", device_ids=["d1", "d2"])
    assert c.calls[0][:2] == ("GET", "/api/v1/admin/cohorts")
    assert c.calls[0][2]["params"] == {"product_id": 7}
    assert c.calls[1][:2] == ("POST", "/api/v1/admin/cohorts/assign")
    assert c.calls[1][2]["json"] == {"cohort": "beta", "device_ids": ["d1", "d2"]}
    api.assign_cohort("beta", product_id=7)
    assert c.calls[2][2]["json"] == {"cohort": "beta", "product_id": 7}


def test_pin_calls():
    api, c = _api(_Resp(200, {}))
    api.pin_device("d1", "rel1")
    api.pin_cohort(7, "beta", None)
    assert c.calls[0][:2] == ("PATCH", "/api/v1/admin/devices/d1/pin")
    assert c.calls[0][2]["json"] == {"release_id": "rel1"}
    assert c.calls[1][:2] == ("POST", "/api/v1/admin/cohorts/pin")
    assert c.calls[1][2]["json"] == {"product_id": 7, "cohort": "beta", "release_id": None}


def test_bind_call():
    api, c = _api(_Resp(200, {"account_id": "acctA"}))
    api.bind_device("d1")
    assert c.calls[0][:2] == ("POST", "/api/v1/admin/devices/d1/account")


def test_account_calls():
    api, c = _api(_Resp(200, {"account_id": "acct_x", "token": "t"}))
    api.create_account("DroneCo")
    api.list_accounts()
    assert c.calls[0][:2] == ("POST", "/api/v1/admin/accounts")
    assert c.calls[0][2]["json"] == {"name": "DroneCo"}
    assert c.calls[1][:2] == ("GET", "/api/v1/admin/accounts")


def test_releases_paging_params():
    api, c = _api(_Resp(200, {}))
    api.releases(7, limit=2, offset=4)
    assert c.calls[0][2]["params"] == {"product_id": 7, "limit": 2, "offset": 4}


def test_account_lifecycle_calls():
    api, c = _api(_Resp(200, {"tokens_revoked": 0}))
    api.rename_account("acctA", "New")
    api.deactivate_account("acctA")
    api.activate_account("acctA")
    assert c.calls[0][:2] == ("PATCH", "/api/v1/admin/accounts/acctA")
    assert c.calls[0][2]["json"] == {"name": "New"}
    assert c.calls[1][:2] == ("POST", "/api/v1/admin/accounts/acctA/deactivate")
    assert c.calls[2][:2] == ("POST", "/api/v1/admin/accounts/acctA/activate")


def test_token_calls():
    api, c = _api(_Resp(200, {"token_hash": "th", "token": "t"}))
    api.issue_token("acctA", "ci")
    api.issue_token("acctA", "ro", scopes=["observe"])
    api.list_account_tokens("acctA")
    api.revoke_token("th")
    api.rotate_token("th")
    assert c.calls[0][:2] == ("POST", "/api/v1/admin/accounts/acctA/tokens")
    assert c.calls[0][2]["json"] == {"name": "ci"}                       # no scopes -> server default
    assert c.calls[1][2]["json"] == {"name": "ro", "scopes": ["observe"]}
    assert c.calls[2][:2] == ("GET", "/api/v1/admin/accounts/acctA/tokens")
    assert c.calls[3][:2] == ("POST", "/api/v1/admin/tokens/th/revoke")
    assert c.calls[4][:2] == ("POST", "/api/v1/admin/tokens/th/rotate")
    assert "json" not in c.calls[3][2] and "json" not in c.calls[4][2]
    # on someone's behalf: the actor hint rides in the body
    api.issue_token("acctA", "ci", actor="kwabena")
    api.revoke_token("th", actor="kwabena")
    api.rotate_token("th", actor="kwabena")
    assert c.calls[5][2]["json"] == {"name": "ci", "actor": "kwabena"}
    assert c.calls[6][2]["json"] == {"actor": "kwabena"} and c.calls[7][2]["json"] == {"actor": "kwabena"}


def test_empty_body_returns_empty_dict():
    api, _ = _api(_Resp(200, payload={"x": 1}, content=b""))   # no content -> {}
    assert api.fleet() == {}


def test_make_api_seam_builds_real_api():
    from openmv_ota.client import cli as client_cli
    assert isinstance(client_cli._make_api(_cfg()), Api)       # the real (unmocked) seam


def test_single_resource_reads():
    """The detail reads a UI's device/release pages need -- listing and filtering client-side is
    the only alternative, and it does not scale past the first page of a real fleet."""
    api, c = _api(_Resp(200, {}))
    api.device("d1")
    api.release("rel1")
    assert c.calls[0][:2] == ("GET", "/api/v1/admin/devices/d1")
    assert c.calls[1][:2] == ("GET", "/api/v1/admin/releases/rel1")


def test_publish_attaches_the_sbom_part_when_given():
    api, c = _api(_Resp(200, {"release_id": "r1"}))
    api.publish_release(b"MAN", b"IMG", None, False, sbom=b'{"bomFormat": "CycloneDX"}')
    _, _, kw = c.calls[0]
    assert [n for n, _p in kw["files"]] == ["manifest", "image", "sbom"]
    name, part = kw["files"][-1]
    assert part[0] == "sbom.cdx.json" and part[2] == "application/json"


def test_fleet_bases_query():
    api, c = _api(_Resp(200, {"bases": [{"payload_version": 1, "version": "0.0.0",
                                         "body_sha256": "aa", "devices": 3}]}))
    assert api.fleet_bases(7)["bases"][0]["devices"] == 3
    _, path, kw = c.calls[0]
    assert path == "/api/v1/admin/fleet/bases" and kw["params"] == {"product_id": 7}
    api.fleet_bases()                                   # unfiltered: no params
    assert c.calls[1][2]["params"] == {}


def test_fleet_cohort_filter_rides_as_a_param():
    api, c = _api(_Resp(200, {}))
    api.fleet(7, cohort="beta")
    assert c.calls[0][2]["params"] == {"product_id": 7, "cohort": "beta"}


def test_data_reads_ride_a_viewer_grant():
    """Reading device data: the admin token buys a grant from the server, and the grant's
    OWN token opens the datalake URLs it names."""
    grant = {"token": "relay", "datalake": {"token": "lake-tok", "topics_url": "https://lake/api/v1/topics/d1",
                                              "logs_url": "https://lake/api/v1/logs/d1",
                                              "series_url": "https://lake/api/v1/series/d1", "expires_in_s": 300}}

    class _Seq(_Client):
        def request(self, method, path, **kw):
            self.calls.append((method, path, kw))
            return _Resp(200, grant if path.endswith("/viewer-grant") else {"ok": path})
    c = _Seq(None)
    api = Api(_cfg(), client=c)
    assert api.viewer_grant("d1") == grant
    assert c.calls[-1][:2] == ("POST", "/api/v1/admin/devices/d1/viewer-grant")
    assert api.data_topics("d1") == {"ok": "https://lake/api/v1/topics/d1"}
    assert c.calls[-1][2]["headers"] == {"Authorization": "Bearer lake-tok"}     # the grant's token
    api.data_logs("d1", "console", sid="ab12", before_seq=40, limit=10)
    assert c.calls[-1][1] == "https://lake/api/v1/logs/d1/console"
    assert c.calls[-1][2]["params"] == {"limit": 10, "sid": "ab12", "before_seq": 40}
    api.data_series("d1", "telemetry", "imu.ax", since=1.0, until=2.0, buckets=50)
    assert c.calls[-1][1] == "https://lake/api/v1/series/d1/telemetry"
    assert c.calls[-1][2]["params"] == {"field": "imu.ax", "buckets": 50, "since": 1.0, "until": 2.0}
    api.data_series("d1", "telemetry", "fps")
    assert c.calls[-1][2]["params"] == {"field": "fps", "buckets": 200}
    # a product's reads ride the product grant instead
    pgrant = {"datalake": {"token": "prod-tok", "topics_url": "https://lake/api/v1/products/a/7/topics",
                           "series_url": "https://lake/api/v1/products/a/7/series", "expires_in_s": 300},
              "expires_in_s": 300}

    class _Prod(_Seq):
        def request(self, method, path, **kw):
            self.calls.append((method, path, kw))
            return _Resp(200, pgrant if path.endswith("/7/viewer-grant") else {"ok": path})
    c = _Prod(None)
    api = Api(_cfg(), client=c)
    assert api.product_grant(7) == pgrant
    assert c.calls[-1][:2] == ("POST", "/api/v1/admin/products/7/viewer-grant")
    assert api.data_topics(product_id=7) == {"ok": "https://lake/api/v1/products/a/7/topics"}
    assert c.calls[-1][2]["headers"] == {"Authorization": "Bearer prod-tok"}
    api.data_series(product_id=7, topic="telemetry", field="temp_c", buckets=8)
    assert c.calls[-1][1] == "https://lake/api/v1/products/a/7/series/telemetry"
    assert c.calls[-1][2]["params"] == {"field": "temp_c", "buckets": 8}

    class _Bad(_Seq):
        def request(self, method, path, **kw):
            if path.startswith("https://lake"):
                return _Resp(403, {"detail": "bad or expired token"})
            return super().request(method, path, **kw)
    with pytest.raises(ClientError, match="403"):
        Api(_cfg(), client=_Bad(None)).data_topics("d1")

    class _NoLake(_Seq):
        def request(self, method, path, **kw):
            return _Resp(200, {"token": "relay"})
    with pytest.raises(ClientError, match="no datalake"):
        Api(_cfg(), client=_NoLake(None)).data_logs("d1")


def test_next_publish_seq_allocates_one_number():
    """The build's one call to the server. Deliberately not cached or batched: a block of
    numbers handed out locally would break "freshly built implies a higher number", which
    is exactly what claiming a camera and returning one rely on."""
    api, c = _api(_Resp(200, {"publish_seq": 4242}))
    assert api.next_publish_seq() == 4242
    assert c.calls[0][:2] == ("POST", "/api/v1/admin/publish-seq")


def test_viewer_grants_asks_for_a_page_in_one_call():
    api, c = _api(_Resp(200, {"grants": {"dev1": {"token": "t"}, "dev2": None}}))
    assert api.viewer_grants(["dev1", "dev2"]) == {"dev1": {"token": "t"}, "dev2": None}
    method, path, kw = c.calls[0]
    assert (method, path) == ("POST", "/api/v1/admin/devices/viewer-grants")
    assert kw["json"] == {"device_ids": ["dev1", "dev2"]}


def test_account_directory_search_and_paging_are_query_parameters():
    api, c = _api(_Resp(200, {"accounts": [], "total": 0}))
    api.list_accounts(q="acme", limit=25, offset=50)
    method, path, kw = c.calls[0]
    assert (method, path) == ("GET", "/api/v1/admin/accounts")
    assert kw["params"] == {"q": "acme", "limit": 25, "offset": 50}
    api.list_accounts()
    assert c.calls[1][2]["params"] == {}


def test_device_lookup_is_the_root_read_by_fragment():
    api, c = _api(_Resp(200, {"devices": [], "total": 0}))
    api.lookup_devices("3d0008", limit=10)
    method, path, kw = c.calls[0]
    assert (method, path) == ("GET", "/api/v1/admin/devices/lookup")
    assert kw["params"] == {"q": "3d0008", "limit": 10}


def test_audit_names_an_account_or_every_account_for_the_root():
    api, c = _api(_Resp(200, {"events": [], "total": 0}))
    api.audit(account_id="acct_1")
    assert c.calls[0][2]["params"] == {"since": 0, "account_id": "acct_1"}
    api.audit(all_accounts=True)
    assert c.calls[1][2]["params"] == {"since": 0, "all": "true"}


def test_desk_keys_and_registrations_go_to_their_endpoints():
    api, c = _api(_Resp(200, {"key_id": 3}))
    entry = SimpleNamespace(key_id=3, label="bench-1", pubkey="04ab", expires="2027-01-01T00:00:00Z",
                            revoked=False, cert="4f4d5643", issuer_cert="4f4d5643aa")
    api.put_desk_key(entry)
    method, path, kw = c.calls[0]
    assert (method, path) == ("PUT", "/api/v1/admin/desk-keys/3")
    assert kw["json"] == {"label": "bench-1", "pubkey": "04ab",
                          "expires": "2027-01-01T00:00:00Z", "revoked": False,
                          "cert": "4f4d5643", "issuer_cert": "4f4d5643aa"}
    api.register_device(b'{"v":1}', "aa")
    method, path, kw = c.calls[1]
    assert (method, path) == ("POST", "/api/v1/admin/registrations")
    assert kw["json"] == {"record": '{"v":1}', "signature": "aa"}     # the exact text
    api.revoke_issuer("4f4d5643aa")
    method, path, kw = c.calls[2]
    assert (method, path) == ("POST", "/api/v1/admin/issuers/revoke")
    assert kw["json"] == {"issuer_cert": "4f4d5643aa"}


def test_the_keykeeper_chain_comes_from_its_endpoint():
    api, c = _api(_Resp(200, {"chain": [{"record": "{}", "signature": "00"}]}))
    assert api.keykeeper_chain() == [{"record": "{}", "signature": "00"}]
    assert c.calls[0][:2] == ("GET", "/api/v1/keykeeper/chain")


def test_roots_are_pinned_and_read_at_their_endpoint():
    api, c = _api(_Resp(200, {"roots": [{"root_id": 0, "pubkey": "04aa"}], "replaced": False}))
    roots = [{"root_id": 0, "pubkey": "04aa"}]
    api.put_roots(roots)
    method, path, kw = c.calls[0]
    assert (method, path) == ("PUT", "/api/v1/admin/roots") and kw["json"] == {"roots": roots}
    api.put_roots(roots, statement={"signed_by": 1, "signature": "00"})
    assert c.calls[1][2]["json"] == {"roots": roots, "statement": {"signed_by": 1, "signature": "00"}}
    assert api.roots() == roots
    assert c.calls[2][:2] == ("GET", "/api/v1/admin/roots")


def test_a_busy_server_is_waited_out_and_the_publish_sent_again(naps, capsys):
    """Eight boards published at once: the server checks two at a time and asked the rest to
    come back in 30 s (503, Retry-After) -- and the command failed. Now it waits and sends the
    same release again, saying so."""
    c = _Replies(_BUSY, _BUSY, _Resp(200, {"release_id": "r1"}))
    api = Api(_cfg(), client=c)
    assert api.publish_release(b"MAN", b"IMG", None, False) == {"release_id": "r1"}
    assert naps == [30, 30] and len(c.calls) == 3
    assert c.calls[0][2]["files"] == c.calls[2][2]["files"]          # the same parts, resent
    assert all(kw["headers"]["Authorization"] == "Bearer tok" for _m, _p, kw in c.calls)
    err = capsys.readouterr().err
    assert err.count("the server is busy: trying again in 30 s (the server is checking 2 "
                     "other publishes; try again in a minute)") == 2


def test_a_server_busy_for_too_long_is_an_error(naps):
    api = Api(_cfg(), client=_Replies(_BUSY))
    with pytest.raises(ClientError, match="503: the server is checking 2 other publishes"):
        api.fleet()
    assert sum(naps) <= 300 and len(naps) == 10               # five minutes of 30 s waits


def test_the_wait_is_the_servers_within_bounds(naps):
    """A Retry-After of 0 is still a pause, and one of an hour is capped: the five minutes in
    all are the CLI's, whatever one reply asks."""
    for asked, waited in (("0", 1.0), ("2", 2.0), ("3600", 60)):
        naps.clear()
        busy = _Resp(503, {"detail": "busy"}, headers={"Retry-After": asked})
        Api(_cfg(), client=_Replies(busy, _Resp(200, {}))).fleet()
        assert naps == [waited]


@pytest.mark.parametrize("headers", [{}, {"Retry-After": "Wed, 03 Dec 2026 06:00:00 GMT"}])
def test_any_other_503_is_an_error_at_once(naps, headers):
    """A 503 that does not say when to come back (a server with no datalake, a proxy between
    deploys) is reported, not retried."""
    api = Api(_cfg(), client=_Replies(_Resp(503, {"detail": "no datalake"}, headers=headers)))
    with pytest.raises(ClientError, match="503: no datalake"):
        api.fleet()
    assert naps == []


def test_byte_reads_wait_out_a_busy_server_too(naps):
    c = _Replies(_BUSY, _Resp(200, payload=None, content=b"SBOM"))
    assert Api(_cfg(), client=c).release_sbom("rel1") == b"SBOM" and naps == [30]
