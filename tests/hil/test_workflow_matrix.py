"""The leg matrix lives as PYTHON inside the workflow's heredoc -- so it must be executed, not just
parsed as YAML.

`yaml.safe_load` happily accepts a workflow whose embedded script is broken: it sees an opaque
string. That is not hypothetical -- `"advisory": true` (JSON spelling) shipped and failed the run
with `NameError: name 'true' is not defined`, the matrix never expanded, and every leg was skipped
while the workflow itself looked perfectly valid.

These tests run the snippet the way Actions does.
"""

import contextlib
import io
import json
import os
import pathlib
import re
import textwrap
import unittest.mock

_WF = pathlib.Path(__file__).resolve().parents[2] / ".github" / "workflows" / "hil-ota.yml"


def _matrix(board, event):
    body = _WF.read_text().split("python3 - <<'PY'", 1)[1]
    body = body.split("\n", 1)[1]                      # drop the rest of the shell line
    snippet = textwrap.dedent(body.split("\n          PY", 1)[0])
    # patch the REAL environ: the snippet does its own `import os`, so a fake module handed in via
    # globals is silently rebound and every leg comes back regardless of BOARD.
    buf = io.StringIO()
    with unittest.mock.patch.dict(os.environ, {"BOARD": board, "EVENT": event}):
        with contextlib.redirect_stdout(buf):
            exec(snippet, {})
    return json.loads(buf.getvalue().strip().split("matrix=", 1)[1])["include"]


def test_the_embedded_matrix_script_actually_runs():
    """A NameError here skips every leg while the workflow still parses as valid YAML."""
    legs = _matrix("all", "pull_request")
    assert legs, "the fleet matrix must not be empty"
    assert all({"board", "network", "label"} <= set(leg) for leg in legs)


def test_a_dispatch_selects_just_that_board():
    legs = _matrix("ARDUINO_NICLA_VISION", "workflow_dispatch")
    assert [leg["board"] for leg in legs] == ["ARDUINO_NICLA_VISION"]


def test_advisory_is_a_python_bool_not_the_json_spelling():
    """`true` is JSON; this heredoc is Python. Not asserted: that an advisory leg EXISTS -- every
    board being blocking is the goal, so requiring one would make the fleet's best state fail.

    json.dumps still emits `true`, so the job's `matrix.advisory == true` expression keeps working
    whenever a leg does carry the flag."""
    for leg in _matrix("all", "pull_request"):
        if "advisory" in leg:
            assert leg["advisory"] is True, "advisory must be a bool, not %r" % (leg["advisory"],)
            assert '"advisory": true' in json.dumps(leg)


def _device_path_pattern():
    """The ERE the 'detect device-path changes' step greps a PR's changed files with."""
    line = next(ln for ln in _WF.read_text().splitlines() if "grep -qE" in ln and "openmv_ota" in ln)
    return re.compile(line.split("grep -qE '", 1)[1].split("'", 1)[0])


def test_every_path_that_reaches_the_device_runs_the_fleet():
    """A carried firmware fix, boards.json, the N6 bootloader, the image formats, the flasher:
    each changes what a camera runs or how the fleet puts it there, so a PR touching one alone
    must not skip the bench."""
    pat = _device_path_pattern()
    for path in ("src/openmv_ota/build/romfs.py",
                 "src/openmv_ota/build/device/boot.py",
                 "src/openmv_ota/data/firmware_carry/micropython/stm32-flash-dcache.patch",
                 "src/openmv_ota/data/boards.json",
                 "src/openmv_ota/data/n6_bootloader/README.md",
                 "src/openmv_ota/romfs/boards.py",
                 "src/openmv_ota/ota/delta.py",
                 "src/openmv_ota/flash/dfu.py",
                 "src/openmv_ota/project/lock.py",
                 "ci/hil/ota_cycle.py",
                 ".github/workflows/hil-ota.yml"):
        assert pat.search(path), path


def test_a_server_or_docs_change_skips_the_fleet():
    pat = _device_path_pattern()
    for path in ("src/openmv_ota/server/live.py", "src/openmv_ota/keykeeper/app.py",
                 "src/openmv_ota/client/cli.py", "docs/index.md", "CHANGELOG.md",
                 ".github/workflows/ci.yml", "tests/build/test_carry.py"):
        assert not pat.search(path), path
