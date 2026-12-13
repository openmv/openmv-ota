"""The ``winc_sockets`` HIL scenario: the WINC1500 socket battery run AS the bench app on the H7
Plus, judged by its UART markers against a node-side peer (``winc_peer``) -- and the harness's
one ``skip`` set, which lets the scenario land ahead of the firmware it tests (an old WINC
driver answers the socket ioctl with EIO; the app says ``winc: skip`` and the leg scores it as
skipped, never failed).
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(_HERE, "..", "..", "ci", "hil")))
os.environ.setdefault("WIFI_SSID", "ssid")
os.environ.setdefault("WIFI_PASSWORD", "pw")

import ota_cycle  # noqa: E402  (ci/hil, added to sys.path above)
import winc_peer  # noqa: E402


def test_scenario_shape():
    s = ota_cycle.SCENARIOS["winc_sockets"]
    assert s["publish"] == "none" and s["end"] == "golden" and s["by_marker"] is True
    assert s["app"] == "winc_sockets"
    assert set(s["expect"]) == {"winc.done"}             # every test ran...
    assert set(s["forbid"]) == {"winc.fail"}             # ...none failed...
    assert set(s["skip"]) == {"winc.skip"}               # ...or the driver predates the battery


def test_markers_are_coverage_points():
    assert ota_cycle.COVERAGE["winc: done"] == "winc.done"
    assert ota_cycle.COVERAGE["winc: FAIL"] == "winc.fail"
    assert ota_cycle.COVERAGE["winc: skip"] == "winc.skip"


def test_winc_sockets_has_the_only_skip_set():
    assert ota_cycle.scenario_skip("winc_sockets") == frozenset({"winc.skip"})
    for name in ota_cycle.SCENARIOS:
        if name != "winc_sockets":
            assert ota_cycle.scenario_skip(name) == frozenset(), name


def test_runs_only_on_the_winc_board():
    assert "winc_sockets" in ota_cycle.regression_scenarios("OPENMV4P", "wifi")
    for board, spec in ota_cycle.BOARDS.items():
        if spec.get("winc"):
            continue
        assert "winc_sockets" not in ota_cycle.regression_scenarios(board, spec["network"]), board


def test_bench_app_is_the_battery_and_does_not_run(monkeypatch):
    monkeypatch.setitem(ota_cycle.CFG, "winc_peer", "192.168.0.3")
    src = ota_cycle.bench_main_py("OPENMV4P", "wifi", app="winc_sockets")
    compile(src, "<bench_main_py:winc_sockets>", "exec")     # a syntax slip would cost a flash cycle
    assert "'192.168.0.3'" in src                             # the peer's address, baked in
    for line in ("winc: done", "winc: FAIL", "winc: skip"):
        assert line in src                                    # the lines the scenario keys on
    assert "openmv_ota.run(" not in src                       # no check-ins sharing the module
    assert "socket poll unsupported" in src                   # the self-skip on an old driver
    # ...probed on a CONNECTED socket: before a NIC is attached, MicroPython answers poll()
    # itself and the old driver's EIO is never seen (the fleet ran the battery that way)
    probe = src.split("_skip = None", 1)[1].split("if _skip:", 1)[0]
    assert "_conn(7000)" in probe and probe.index("_conn(7000)") < probe.index("_p.poll(0)")
    assert "await _battery()" in src and "asyncio.run(" not in src.split("async def main")[1].split("\ntry:")[0]


def test_peer_module_ports_and_idempotent_stop():
    assert set(winc_peer.PORTS) == {7000, 7001, 7002, 7003, 7004, 7443}
    winc_peer.stop(None)                                      # a run that never started one
    winc_peer.stop({"procs": [], "dir": "/nonexistent-hil-wincpeer"})
