"""watchdog_hold pins the camera to the release it fails, so the offer outlives the failure.

The camera reports its hold at the check-in after the fallback, and the server counts it and
pauses a rollout whose cameras fail -- on the bench, with one camera, at once. Only that first
check-in was still offered, so a manifest fetch the WINC lost there (OPENMV4P, PR #194) left
the device nothing to hold back. A pin overrides the rollout and keeps offering.
"""

from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(_HERE, "..", "..", "ci", "hil")))
os.environ.setdefault("WIFI_SSID", "")
os.environ.setdefault("WIFI_PASSWORD", "")

import ota_cycle  # noqa: E402  (ci/hil, added to sys.path above)


def _fake_admin(monkeypatch, releases, fail_patch=False):
    calls = []

    def admin(method, path, body=None):
        calls.append((method, path, body))
        if method == "GET":
            return {"releases": releases, "total": len(releases)}
        if fail_patch:
            raise OSError("server gone")
        return {}
    monkeypatch.setattr(ota_cycle, "_admin", admin)
    monkeypatch.setattr(ota_cycle, "log", lambda *a: None)
    return calls


def test_watchdog_hold_pins_and_nothing_else_does():
    assert ota_cycle.SCENARIOS["watchdog_hold"].get("pin") is True
    assert not any(s.get("pin") for k, s in ota_cycle.SCENARIOS.items() if k != "watchdog_hold")


def test_the_pin_names_the_newest_release_of_the_version(monkeypatch):
    calls = _fake_admin(monkeypatch, [{"release_id": "rel_new", "version": "1.1.0"},
                                      {"release_id": "rel_old", "version": "1.1.0"},
                                      {"release_id": "rel_x", "version": "1.0.0"}])
    ota_cycle.pin_device("393238343033abcd", "1.1.0")
    assert calls[-1] == ("PATCH", "/devices/393238343033abcd/pin", {"release_id": "rel_new"})


def test_every_scenario_clears_a_pin_and_a_failure_to_does_not_fail_it(monkeypatch):
    calls = _fake_admin(monkeypatch, [], fail_patch=True)
    ota_cycle.unpin_device("393238343033abcd")                 # no raise
    assert calls == [("PATCH", "/devices/393238343033abcd/pin", {"release_id": None})]
    src = open(ota_cycle.__file__).read()
    # before the publish closure is built: a scenario that publishes nothing (watchdog_recover,
    # straight after watchdog_hold) would otherwise be offered the release the pin names
    i = src.index('trace["device_id"] = devid')
    assert i < src.index("unpin_device(devid)", i) < src.index("def publish():", i)
