"""`_after_boot_checkin` -- the late-offer scenarios publish only once the new boot's first
check-in has been answered (with nothing on offer), so the release arrives on a later check-in:
the offer a running camera vets before it reboots for it.
"""

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci" / "hil"))

import ota_cycle  # noqa: E402


class _Cap:
    """A capture whose markers arrive one batch per sleep, as the reader thread delivers them."""

    def __init__(self, before, batches):
        self.markers = [(0.0, p) for p in before]
        self._batches = list(batches)

    def sleep(self, _s):
        if self._batches:
            self.markers += [(1.0, p) for p in self._batches.pop(0)]


def _run(monkeypatch, cap, timeout_s=180):
    published = []
    clock = [0.0]

    def sleep(s):
        clock[0] += s
        cap.sleep(s)
    monkeypatch.setattr(ota_cycle, "time", types.SimpleNamespace(
        time=lambda: clock[0], sleep=sleep))
    monkeypatch.setattr(ota_cycle, "log", lambda m: published.append(("log", m)))
    ota_cycle._after_boot_checkin(cap, lambda: published.append(("publish", len(cap.markers))),
                                  timeout_s)()
    return published


def test_publishes_after_the_new_boots_first_check_in(monkeypatch):
    cap = _Cap(["run.checkin"], [["boot.ready"], ["log.configured"], ["run.clock"],
                                 ["run.checkin"], ["run.poll_tail"]])
    assert _run(monkeypatch, cap) == [("publish", 5)]


def test_a_check_in_from_the_boot_the_reset_ended_does_not_count(monkeypatch):
    """The reader thread can deliver the old boot's last check-in after the reset landed."""
    cap = _Cap([], [["run.checkin"], ["log.configured"], ["run.checkin"]])
    assert _run(monkeypatch, cap) == [("publish", 3)]


def test_publishes_anyway_when_no_check_in_comes(monkeypatch):
    cap = _Cap([], [["log.configured"]])
    out = _run(monkeypatch, cap, timeout_s=10)
    assert out[0][0] == "log" and "publishing anyway" in out[0][1]
    assert out[1] == ("publish", 1)


def test_the_late_scenarios_are_declared_late():
    for name in ("late_offer", "late_bad_sig"):
        assert ota_cycle.SCENARIOS[name]["publish_late"] is True
    assert "install.vetted" in ota_cycle.SCENARIOS["late_offer"]["expect"]
    assert "run.fresh_heap" in ota_cycle.SCENARIOS["late_bad_sig"]["forbid"]
