"""The bench's fake registrar: each run's own, on a port of its own, gone with its run.

It used to bind one fixed port, with its output thrown away. A run killed before ``stop()``
(a cancelled job) left it running, every later run's registrar then failed to bind without a
word, and the leftover answered for them: two fleet nodes had one for weeks. The code it
answered with was the same, so no result was wrong; changed, it would have kept the old answers
on those nodes, and nothing would have said so.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(_HERE, "..", "..", "ci", "hil")))

import bench_server  # noqa: E402


def _start(tmp_path, script, name="registrar.log", timeout=10):
    log = tmp_path / name
    with open(log, "w") as fh:
        reg = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE,
                               stderr=fh, text=True)
    return reg, lambda: bench_server._registrar_port(reg, str(log), timeout=timeout)


def _verify(port, board):
    body = urllib.parse.urlencode({"board": board, "uid": "00"}).encode()
    with urllib.request.urlopen("http://127.0.0.1:%d/verify" % port, body, timeout=5) as r:
        return json.loads(r.read())


def _answers(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


@pytest.fixture
def procs():
    started = []
    yield started
    for p in started:
        p.kill()
        p.wait()


def test_each_registrar_answers_on_a_port_of_its_own(tmp_path, procs):
    a, read_a = _start(tmp_path, bench_server._FAKE_REGISTRAR, "a.log")
    b, read_b = _start(tmp_path, bench_server._FAKE_REGISTRAR, "b.log")
    procs += [a, b]
    port_a, port_b = read_a(), read_b()
    assert port_a != port_b
    for port in (port_a, port_b):
        assert _verify(port, "OPENMV_N6") == {"registered": True, "registrar_ref": "bench"}
        assert _verify(port, "ARDUINO_GIGA") == {"registered": False,
                                                 "unregistered_board_type": True}


def test_a_registrar_that_does_not_start_fails_the_run_with_what_it_said(tmp_path):
    reg, port = _start(tmp_path, "import sys; sys.exit('no socket for you')")
    with pytest.raises(RuntimeError, match="registrar did not start: no socket for you"):
        port()
    assert reg.returncode is not None


def test_a_registrar_that_says_nothing_is_ended_once_its_wait_is_up(tmp_path):
    reg, port = _start(tmp_path, "import time; time.sleep(60)", timeout=0.5)
    with pytest.raises(RuntimeError, match="registrar did not start: no port within 0.5 s"):
        port()
    assert reg.returncode is not None


def test_the_registrar_goes_when_the_process_that_started_it_does():
    # A stand-in harness: starts the registrar, passes its port on, and dies without stop().
    harness = (
        "import os, subprocess, sys\n"
        "reg = subprocess.Popen([sys.executable, '-c', sys.argv[1]], stdout=subprocess.PIPE,\n"
        "                       stderr=subprocess.DEVNULL, text=True)\n"
        "print(reg.stdout.readline(), end='', flush=True)\n"
        "os._exit(0)\n")
    out = subprocess.run([sys.executable, "-c", harness, bench_server._FAKE_REGISTRAR],
                         capture_output=True, text=True, timeout=30, check=True).stdout
    port = int(out)
    deadline = time.monotonic() + 10
    while _answers(port):
        if time.monotonic() > deadline:
            pytest.fail("the registrar on :%d outlived the process that started it" % port)
        time.sleep(0.2)


def test_start_points_the_server_at_the_registrar_it_started(monkeypatch):
    real_popen, seen = subprocess.Popen, {}

    class _Server:                               # the update server, not started
        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    def popen(argv, **kw):
        if argv[2] == bench_server._FAKE_REGISTRAR:
            seen["reg"] = real_popen(argv, **kw)
            return seen["reg"]
        seen["env"] = kw["env"]
        return _Server()

    monkeypatch.setattr(bench_server.subprocess, "Popen", popen)
    monkeypatch.setattr(bench_server.subprocess, "run", lambda *a, **k: None)   # no pkill/fuser
    monkeypatch.setattr(bench_server, "node_ip", lambda: "127.0.0.1")
    monkeypatch.setattr(bench_server, "_ensure_cert", lambda ip: ("cert", "key"))
    monkeypatch.setattr(bench_server, "_wait_ready", lambda url, ca, timeout: None)
    handle = bench_server.start(sys.executable, log=lambda m: None)
    try:
        url = seen["env"]["OPENMV_OTA_SWD_IDS_VERIFY_URL"]
        port = urllib.parse.urlsplit(url).port
        assert _verify(port, "OPENMV_N6")["registered"] is True
    finally:
        bench_server.stop(handle)
    assert seen["reg"].returncode is not None    # stop() ends it
    assert not os.path.exists(handle["dir"])
