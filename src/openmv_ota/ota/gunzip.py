"""Gunzip with a bound on what comes out.

``gzip.decompress`` holds whatever its input inflates to, and a few MB of gzip inflates to many
GB. The host takes gzip from places it does not control -- a release image the server hands back,
a file named on the command line -- so it inflates through this instead: one member, streamed, and
refused the moment it passes ``limit``. One member, as on the device, whose inflater stops at the
end of the first: bytes after it would be checked here and never installed there.
"""

from __future__ import annotations

import zlib

from .errors import OtaError

IMAGE_MAX = 64 << 20     # an OTA image is a slot's worth of firmware; the largest slot is 16 MiB
_STEP = 1 << 20          # inflated a MiB at a time


def gunzip(data: bytes, limit: int = IMAGE_MAX) -> bytes:
    """``data`` (one gzip member) inflated, or ``OtaError`` when it is not one, or comes to more
    than ``limit`` bytes."""
    d = zlib.decompressobj(wbits=31)
    out, total, pending = [], 0, data
    try:
        while not d.eof:
            piece = d.decompress(pending, _STEP)
            pending = d.unconsumed_tail
            if not piece and not pending:
                break                                   # input exhausted short of the end
            total += len(piece)
            if total > limit:
                raise OtaError("gzip data inflates to more than %d bytes" % limit)
            out.append(piece)
    except zlib.error as e:
        raise OtaError("not gzip data: %s" % e) from None
    if not d.eof:
        raise OtaError("gzip data ends early")
    if d.unused_data:
        raise OtaError("bytes after the gzip data")
    return b"".join(out)
