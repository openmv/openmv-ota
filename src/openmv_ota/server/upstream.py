"""HTTP clients for the services this server calls -- the advisory service, the registrar,
keykeeper, the datalake -- with the size of each answer bounded.

httpx reads a whole answer into memory before ``.get()`` returns, so an upstream that is broken,
or is not the one configured, could hand a request worker as much as it liked. A client from
:func:`client` reads at most ``cap`` bytes of an answer and fails the request past that with
:class:`AnswerRefused`, an ``httpx.TransportError``: every caller already reads an exception from
``.get()`` / ``.post()`` as the upstream failing. It asks for no compression and refuses a
compressed answer, because a cap on the bytes on the wire says nothing about what they inflate to.
"""

import httpx

SMALL = 1 << 20          # a registrar verdict, a lockbox, keykeeper's chain, a datalake count
ADVISORIES = 16 << 20    # one OSV batch or advisory; the largest (kernel ones) run to a few MiB


class AnswerRefused(httpx.ReadError):
    """An upstream answer this server will not read: past its cap, or compressed."""


class _Capped(httpx.SyncByteStream):
    """``inner``'s bytes, failing once more than ``cap`` of them have come."""

    def __init__(self, inner, cap: int):
        self._inner = inner
        self._cap = cap

    def __iter__(self):
        n = 0
        for chunk in self._inner:
            n += len(chunk)
            if n > self._cap:
                raise AnswerRefused("answer over %d bytes" % self._cap)
            yield chunk

    def close(self) -> None:
        self._inner.close()


def _bounded(cap: int):
    """The response hook that caps an answer before httpx reads its body."""
    def hook(response: httpx.Response) -> None:
        enc = response.headers.get("content-encoding", "").strip().lower()
        if enc not in ("", "identity"):
            raise AnswerRefused("compressed answer (%s)" % enc[:20], request=response.request)
        size = response.headers.get("content-length", "").strip()
        if size.isdigit() and int(size) > cap:
            raise AnswerRefused("answer of %s bytes, over %d" % (size[:20], cap),
                                request=response.request)
        response.stream = _Capped(response.stream, cap)
    return hook


def client(cap: int, **kwargs) -> httpx.Client:
    """An ``httpx.Client`` whose answers are at most ``cap`` bytes, uncompressed."""
    return httpx.Client(headers={"Accept-Encoding": "identity"},
                        event_hooks={"response": [_bounded(cap)]}, **kwargs)
