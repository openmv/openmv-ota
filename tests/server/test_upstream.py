"""The upstream clients read a bounded, uncompressed answer or none."""

import httpx
import pytest

from openmv_ota.server import upstream


class _Chunks(httpx.SyncByteStream):
    """A streamed body (a body given as ``content=`` is read before any hook sees it)."""

    def __init__(self, *chunks):
        self.chunks = chunks
        self.closed = False

    def __iter__(self):
        yield from self.chunks

    def close(self):
        self.closed = True


def _client(cap, respond, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        return respond()
    c = upstream.client(cap)
    c._transport = httpx.MockTransport(handler)
    return c


def test_an_answer_within_the_cap_reads_whole():
    seen = []
    c = _client(8, lambda: httpx.Response(200, stream=_Chunks(b'{"a":', b"1}")), seen)
    assert c.get("http://up/x").json() == {"a": 1}
    assert seen[0].headers["accept-encoding"] == "identity"     # asks for no compression


def test_an_answer_past_the_cap_fails_as_a_transport_error():
    body = _Chunks(b"12345", b"6789")
    c = _client(8, lambda: httpx.Response(200, stream=body))
    with pytest.raises(httpx.TransportError, match="over 8 bytes"):
        c.get("http://up/x")
    assert body.closed                                          # and the connection is let go


def test_a_declared_length_past_the_cap_is_refused_unread():
    body = _Chunks(b"x")
    c = _client(8, lambda: httpx.Response(200, headers={"Content-Length": "9"}, stream=body))
    with pytest.raises(upstream.AnswerRefused, match="9 bytes, over 8"):
        c.get("http://up/x")
    assert body.closed


@pytest.mark.parametrize("enc", ["gzip", " BR "])
def test_a_compressed_answer_is_refused(enc):
    c = _client(1 << 20, lambda: httpx.Response(200, headers={"Content-Encoding": enc},
                                                stream=_Chunks(b"x")))
    with pytest.raises(upstream.AnswerRefused, match="compressed"):
        c.get("http://up/x")


def test_identity_is_not_compression():
    c = _client(8, lambda: httpx.Response(200, headers={"Content-Encoding": "identity"},
                                          stream=_Chunks(b"ok")))
    assert c.get("http://up/x").content == b"ok"


def test_every_upstream_client_is_capped(monkeypatch):
    from openmv_ota.server import keykeeper, verify
    from openmv_ota.server.settings import ServerSettings
    made = []
    real = upstream.client
    monkeypatch.setattr(upstream, "client", lambda cap, **kw: made.append(cap) or real(cap, **kw))
    s = ServerSettings(keykeeper_url="keykeeper:1", keykeeper_token="t",
                       swd_ids_verify_url="http://ids/v", swd_ids_verify_token="t")
    assert keykeeper.build_keykeeper(s) is not None
    assert verify.build_verifier(s) is not None
    assert made == [upstream.SMALL, upstream.SMALL]
