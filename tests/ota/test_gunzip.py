"""The host inflates gzip it did not make to a bound, one member, whole."""

import gzip

import pytest

from openmv_ota.ota.errors import OtaError
from openmv_ota.ota.gunzip import gunzip


def test_one_member_inflates_whole():
    data = bytes(range(256)) * 9000                     # past one inflate step
    assert gunzip(gzip.compress(data)) == data


def test_past_the_limit_is_refused_without_inflating_the_rest():
    with pytest.raises(OtaError, match="more than 1000 bytes"):
        gunzip(gzip.compress(b"\0" * (64 << 20)), limit=1000)


@pytest.mark.parametrize("data, why", [
    (b"not gzip at all", "not gzip data"),
    (gzip.compress(b"x" * 100)[:-9], "ends early"),
    (gzip.compress(b"x") + gzip.compress(b"y"), "bytes after"),   # the device reads one member
], ids=["not-gzip", "cut-short", "two-members"])    # (the bytes carry a time: not stable ids)
def test_what_is_not_one_whole_member_is_refused(data, why):
    with pytest.raises(OtaError, match=why):
        gunzip(data)


def test_a_build_input_that_is_not_gzip_is_a_build_error(tmp_path):
    from openmv_ota.build import romfs
    from openmv_ota.build.errors import BuildError
    p = tmp_path / "base.img.gz"
    p.write_bytes(b"\x1f\x8b broken")
    with pytest.raises(BuildError, match="base.img.gz: not gzip data"):
        romfs._read_maybe_gz(p)
