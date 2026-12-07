"""Locating dfu-util: override > SDK bin > PATH > error."""

from __future__ import annotations

import pytest

from openmv_ota.flash import tools
from openmv_ota.flash.errors import FlashError


def test_override_wins(monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: "/usr/bin/dfu-util")
    assert tools.find_dfu_util(override="/my/dfu-util") == "/my/dfu-util"


def test_sdk_bin_preferred_over_path(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: "/usr/bin/dfu-util")
    binp = tmp_path / "bin"
    binp.mkdir()
    (binp / "dfu-util").write_text("")
    assert tools.find_dfu_util(sdk_home=tmp_path) == str(binp / "dfu-util")


def test_sdk_without_binary_falls_back_to_path(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: "/usr/bin/dfu-util")
    assert tools.find_dfu_util(sdk_home=tmp_path) == "/usr/bin/dfu-util"


def test_path_lookup(monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: "/usr/bin/dfu-util")
    assert tools.find_dfu_util() == "/usr/bin/dfu-util"


def test_not_found_raises(monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: None)
    with pytest.raises(FlashError, match="dfu-util not found"):
        tools.find_dfu_util()


def test_find_spsdk_prefers_sdk_python_bin(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: "/usr/bin/blhost")
    binp = tmp_path / "python" / "bin"
    binp.mkdir(parents=True)
    (binp / "blhost").write_text("")
    assert tools.find_spsdk("blhost", sdk_home=tmp_path) == str(binp / "blhost")


def test_find_spsdk_falls_back_to_path(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: "/usr/bin/sdphost")
    assert tools.find_spsdk("sdphost", sdk_home=tmp_path) == "/usr/bin/sdphost"


def test_find_spsdk_not_found_raises(monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: None)
    with pytest.raises(FlashError, match="blhost not found"):
        tools.find_spsdk("blhost")


def test_find_cubeprog_prefers_sdk_stcubeprog(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: "/usr/bin/STM32_Programmer_CLI")
    binp = tmp_path / "stcubeprog" / "bin"
    binp.mkdir(parents=True)
    (binp / "STM32_Programmer_CLI").write_text("")
    assert tools.find_cubeprog(sdk_home=tmp_path) == str(binp / "STM32_Programmer_CLI")


def test_find_cubeprog_falls_back_to_path(monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: "/usr/bin/STM32_Programmer_CLI")
    assert tools.find_cubeprog() == "/usr/bin/STM32_Programmer_CLI"


def test_find_cubeprog_not_found_raises(monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: None)
    with pytest.raises(FlashError, match="STM32_Programmer_CLI not found"):
        tools.find_cubeprog()


def test_find_signing_tool_prefers_the_sdk_then_path(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda _n: "/usr/bin/STM32_SigningTool_CLI")
    binp = tmp_path / "stcubeprog" / "bin"
    binp.mkdir(parents=True)
    assert tools.find_signing_tool(sdk_home=tmp_path) == "/usr/bin/STM32_SigningTool_CLI"
    (binp / "STM32_SigningTool_CLI").write_text("")
    assert tools.find_signing_tool(sdk_home=tmp_path) == str(binp / "STM32_SigningTool_CLI")
    monkeypatch.setattr(tools.shutil, "which", lambda _n: None)
    with pytest.raises(FlashError, match="STM32_SigningTool_CLI not found"):
        tools.find_signing_tool()


def test_installed_sdk_home_picks_the_newest_with_a_dfu_util(tmp_path):
    for v, dfu in (("1.9.0", True), ("1.10.0", True), ("1.11.0", False), ("dev", True)):
        (tmp_path / ("openmv-sdk-" + v) / "bin").mkdir(parents=True)
        if dfu:
            (tmp_path / ("openmv-sdk-" + v) / "bin" / "dfu-util").write_text("")
    assert tools.installed_sdk_home(tmp_path) == tmp_path / "openmv-sdk-1.10.0"


def test_installed_sdk_home_none_when_nothing_installed(tmp_path):
    assert tools.installed_sdk_home(tmp_path) is None
