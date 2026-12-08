"""Tests for the committed config and the gitignored local file."""

from __future__ import annotations

from pathlib import Path

import pytest

from openmv_ota.project import config as cfg
from openmv_ota.project.errors import ProjectError


def _write(path: Path, text: str) -> Path:
    path.write_text(text)
    return path


def test_load_config(tmp_path):
    p = _write(tmp_path / cfg.CONFIG_NAME,
               '[product]\nname="p"\nvendor="v"\naccount_id="acct_x"\n'
               '[targets]\nboards=["OPENMV_N6"]\n')
    c = cfg.load_config(p)
    assert c.name == "p" and c.vendor == "v" and c.boards == ["OPENMV_N6"]
    assert c.account_id == "acct_x"


def test_account_id_defaults_empty(tmp_path):
    p = _write(tmp_path / cfg.CONFIG_NAME, '[targets]\nboards=["OPENMV_N6"]\n')
    assert cfg.load_config(p).account_id == ""      # '' = self-host / single account


def test_load_config_defaults_name_to_dir(tmp_path):
    d = tmp_path / "myproj"
    d.mkdir()
    p = _write(d / cfg.CONFIG_NAME, '[targets]\nboards=["OPENMV_N6"]\n')
    c = cfg.load_config(p)
    assert c.name == "myproj" and c.vendor is None


def test_load_config_with_overrides(tmp_path):
    p = _write(tmp_path / cfg.CONFIG_NAME,
               '[targets]\nboards=["OPENMV_AE3"]\n[targets.OPENMV_AE3]\npartition_size=4096\n')
    c = cfg.load_config(p)
    assert c.overrides == {"OPENMV_AE3": {"partition_size": 4096}}


def test_load_config_missing(tmp_path):
    with pytest.raises(ProjectError, match="no openmv-ota.toml"):
        cfg.load_config(tmp_path / cfg.CONFIG_NAME)


def test_load_config_bad_toml(tmp_path):
    p = _write(tmp_path / cfg.CONFIG_NAME, "not = = toml")
    with pytest.raises(ProjectError, match="not valid TOML"):
        cfg.load_config(p)


def test_load_config_bad_boards(tmp_path):
    p = _write(tmp_path / cfg.CONFIG_NAME, "[targets]\nboards=[]\n")
    with pytest.raises(ProjectError, match="non-empty list"):
        cfg.load_config(p)


def test_load_config_unknown_board(tmp_path):
    p = _write(tmp_path / cfg.CONFIG_NAME, '[targets]\nboards=["NOPE"]\n')
    with pytest.raises(ProjectError, match="unknown board"):
        cfg.load_config(p)


def test_load_local(tmp_path):
    p = _write(tmp_path / cfg.LOCAL_NAME,
               '[firmware]\npath="/abs/openmv"\n[sdk]\nhome="/abs/sdk"\n')
    local = cfg.load_local(p)
    assert local.firmware_path == Path("/abs/openmv") and local.sdk_home == Path("/abs/sdk")


def test_load_local_no_sdk_home(tmp_path):
    p = _write(tmp_path / cfg.LOCAL_NAME, '[firmware]\npath="/abs/openmv"\n[sdk]\nhome=""\n')
    assert cfg.load_local(p).sdk_home is None


def test_load_local_absent(tmp_path):
    assert cfg.load_local(tmp_path / cfg.LOCAL_NAME) is None


def test_load_local_missing_path(tmp_path):
    p = _write(tmp_path / cfg.LOCAL_NAME, "[firmware]\n")
    with pytest.raises(ProjectError, match="missing .firmware..path"):
        cfg.load_local(p)


def test_render_config_roundtrips(tmp_path):
    text = cfg.render_config("prod", "Acme", ["OPENMV_N6", "OPENMV_AE3"])
    p = _write(tmp_path / cfg.CONFIG_NAME, text)
    c = cfg.load_config(p)
    assert c.name == "prod" and c.vendor == "Acme" and c.boards == ["OPENMV_N6", "OPENMV_AE3"]
    assert c.ota is False


def test_render_config_says_what_a_release_reaches_per_board(tmp_path):
    """The board table's capability line sits above the boards list, one per board, aligned:
    the fact lives next to the line people edit, and needs no flag."""
    text = cfg.render_config("prod", None, ["OPENMV_N6", "OPENMV4", "OPENMV2"], ota=True,
                             signing_key_id=256)
    assert ("# What an OTA release reaches on each board (from the board table):\n"
            "#   OPENMV_N6  app + firmware, A/B slots of 12.0 MiB\n"
            "#   OPENMV4    app only, one 120 KiB slot (no fallback); firmware over USB\n"
            "#   OPENMV2    app only, one 120 KiB slot (no fallback); firmware over USB; "
            "no network, so the app updates over USB too\n"
            "[targets]\n") in text
    c = cfg.load_config(_write(tmp_path / cfg.CONFIG_NAME, text))   # comments parse away
    assert c.boards == ["OPENMV_N6", "OPENMV4", "OPENMV2"]
    assert "What an OTA release reaches" not in cfg.render_config("prod", None, [])   # no boards, no table


def test_render_config_non_ota_leaves_section_commented(tmp_path):
    text = cfg.render_config("prod", None, ["OPENMV_N6"])
    assert "# [ota]" in text
    c = cfg.load_config(_write(tmp_path / cfg.CONFIG_NAME, text))
    assert c.ota is False


def test_render_config_ota_roundtrips(tmp_path):
    text = cfg.render_config("prod", None, ["OPENMV_N6"], ota=True, signing_key_id=256)
    assert "[ota]\nenabled = true" in text
    assert "[targets.OPENMV_N6]" in text
    c = cfg.load_config(_write(tmp_path / cfg.CONFIG_NAME, text))
    assert c.ota is True and c.signing_key_id == 256
    # product_id is auto-assigned (nonzero, deterministic); board_name defaults to product.
    bid = cfg.derive_product_id("prod", "OPENMV_N6")
    assert bid != 0 and c.overrides["OPENMV_N6"]["product_id"] == bid
    assert c.overrides["OPENMV_N6"]["board_name"] == "prod"


def test_non_ota_config_has_no_signing_key(tmp_path):
    text = cfg.render_config("prod", None, ["OPENMV_N6"])
    c = cfg.load_config(_write(tmp_path / cfg.CONFIG_NAME, text))
    assert c.signing_key_id is None
    # The identity table is scaffolded in every mode (one shape); in a plain
    # project the id is inert until the project moves to OTA.
    assert c.overrides["OPENMV_N6"]["product_id"] == cfg.derive_product_id("prod", "OPENMV_N6")
    assert c.overrides["OPENMV_N6"]["board_name"] == "prod"


def test_derive_product_id_distinct_and_stable():
    # Distinct per board, reproducible, never 0.
    a = cfg.derive_product_id("prod", "OPENMV_N6")
    b = cfg.derive_product_id("prod", "OPENMV_AE3")
    assert a != b
    assert a == cfg.derive_product_id("prod", "OPENMV_N6")  # deterministic
    # 63 bits: wide enough that a platform minting a product per customer never
    # collides, and still a positive value for a signed BIGINT column.
    assert a != 0 and 0 < a <= 0x7FFF_FFFF_FFFF_FFFF
    assert a.bit_length() > 32                     # not the old crc32 space


def test_render_config_no_vendor(tmp_path):
    text = cfg.render_config("prod", None, ["OPENMV_N6"])
    assert "# vendor" in text
    c = cfg.load_config(_write(tmp_path / cfg.CONFIG_NAME, text))
    assert c.vendor is None


def test_render_local_roundtrips(tmp_path):
    text = cfg.render_local(Path("/abs/openmv"), Path("/abs/sdk"))
    local = cfg.load_local(_write(tmp_path / cfg.LOCAL_NAME, text))
    assert local.firmware_path == Path("/abs/openmv") and local.sdk_home == Path("/abs/sdk")


def test_render_local_no_sdk_home(tmp_path):
    text = cfg.render_local(Path("/abs/openmv"), None)
    local = cfg.load_local(_write(tmp_path / cfg.LOCAL_NAME, text))
    assert local.sdk_home is None


# --- v2: recovery config + the single-image opt-out --------------------------------------

def test_recovery_config_parses_and_defaults_empty():
    """server_url and ca are the MAKER's and constant per build, so they get baked into the
    firmware rather than the romfs -- a device whose image is gone still needs both to reach the
    server, which is the case recovery exists for. Empty means 'use the bundled public CAs'."""
    parsed = cfg.parse_config(
        '[product]\nname = "demo"\n'
        '[targets]\nboards = ["OPENMV_N6"]\n'
        '[ota]\nenabled = true\n'
        'server_url = "https://updates.example.com"\n'
        'ca = "certs/root.pem"\n', "demo")
    assert parsed.server_url == "https://updates.example.com"
    assert parsed.ca == "certs/root.pem"

    bare = cfg.parse_config('[targets]\nboards = ["OPENMV_N6"]\n', "demo")
    assert bare.server_url == "" and bare.ca == ""


def test_single_image_is_an_explicit_opt_out_defaulting_off():
    """A/B is derived wherever it fits; this is the only way to refuse it. Named for what you
    GET rather than `ab = false`, because the cost is invisible at the moment you choose it."""
    parsed = cfg.parse_config(
        '[targets]\nboards = ["OPENMV_N6"]\n[ota]\nenabled = true\nsingle_image = true\n', "demo")
    assert parsed.single_image is True
    assert cfg.parse_config('[targets]\nboards = ["OPENMV_N6"]\n', "demo").single_image is False


def test_the_scaffolded_config_documents_the_trade_not_just_the_key():
    """A commented-out knob whose consequence is undocumented is a footgun. The rendered
    template has to say what opting out costs, since nothing else will tell them."""
    text = cfg.render_config(name="demo", vendor=None, boards=["OPENMV_N6"], ota=True, signing_key_id=1)
    assert "single_image" in text
    assert "physical reflash" in text, "the opt-out must state its consequence"
    assert "server_url" in text and "ca =" in text
    assert "BAKED INTO THE FIRMWARE" in text, "say where these live, and why"


def test_the_scaffolded_config_stamps_the_servers_url_for_recovery():
    """A commented-out server_url left a default project's firmware with no SERVER_URL, so
    recovery logged "cannot recover" and stopped. It is set, to the URL main.py checks in to,
    and the line tells a self-hoster to change both."""
    import re

    from openmv_ota.project.project import _APP_MAIN_OTA

    text = cfg.render_config(name="demo", vendor=None, boards=["OPENMV_N6"], ota=True,
                             signing_key_id=1)
    main_url = re.search(r'openmv_ota\.run\("([^"]+)"', _APP_MAIN_OTA).group(1)
    assert cfg.parse_config(text, "demo").server_url == main_url == "https://ota.cloud.openmv.io"
    line = next(ln for ln in text.splitlines() if ln.startswith("server_url"))
    assert "self-hosting" in line and "main.py" in line


def test_the_scaffolded_config_shows_where_account_id_goes():
    """The build warns when it is unset; the line it asks for has to be findable."""
    text = cfg.render_config(name="demo", vendor=None, boards=["OPENMV_N6"], ota=True,
                             signing_key_id=1)
    product = text.split("[product]")[1].split("[ota]")[0]
    assert '# account_id = "acct_..."' in product
    assert cfg.parse_config(text, "demo").account_id == ""     # commented: a hint, not a value

def test_max_attempts_defaults_and_validates():
    """0 would reject every image on its first boot -- a permanently un-updatable device -- and
    it is exactly the value someone reaches for to "turn trials off". Catch it at build time."""
    base = 'name = "p"\n[targets]\nboards = ["OPENMV_N6"]\n[ota]\nenabled = true\n'
    assert cfg.parse_config('[product]\n' + base, "p").max_attempts == 3        # default
    assert cfg.parse_config('[product]\n' + base + "max_attempts = 1\n", "p").max_attempts == 1
    for bad in ("0", "-1", "65", '"three"'):
        with pytest.raises(ProjectError, match="max_attempts"):
            cfg.parse_config('[product]\n' + base + "max_attempts = %s\n" % bad, "p")


def test_secure_boot_is_left_to_the_fuses_unless_forced():
    """The boot stub's secure path is the chip's fuses' to switch on; "always" forces it for a
    bench that cannot burn them. Anything else is a typo, refused at build time."""
    base = 'name = "p"\n[targets]\nboards = ["OPENMV_N6"]\n[ota]\nenabled = true\n'
    assert cfg.parse_config('[product]\n' + base, "p").secure_boot == "fuses"
    forced = cfg.parse_config('[product]\n' + base + 'secure_boot = "always"\n', "p")
    assert forced.secure_boot == "always"
    for bad in ('"never"', "true", "1"):
        with pytest.raises(ProjectError, match="secure_boot"):
            cfg.parse_config('[product]\n' + base + "secure_boot = %s\n" % bad, "p")


def test_debug_stays_as_the_chip_leaves_it_unless_opened():
    """A closed N6 boots with debug shut; "open" has the bootloader open it again, for bring-up
    with a probe. Anything else is refused."""
    base = 'name = "p"\n[targets]\nboards = ["OPENMV_N6"]\n[ota]\nenabled = true\n'
    assert cfg.parse_config('[product]\n' + base, "p").debug == "closed"
    assert cfg.parse_config('[product]\n' + base + 'debug = "open"\n', "p").debug == "open"
    for bad in ('"on"', "true", "1"):
        with pytest.raises(ProjectError, match=r"\[ota\]\.debug"):
            cfg.parse_config('[product]\n' + base + "debug = %s\n" % bad, "p")
