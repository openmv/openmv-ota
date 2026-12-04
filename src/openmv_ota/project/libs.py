"""The camera libraries a project was made with, against this openmv-ota's own.

``project new --ota`` copies the device libraries into the project, and from then on they are
the project's files: ``app/lib/openmv_ota``, ``app/lib/openmv_cloud`` and ``app/lib/openmv_backup``
ship in every release's ROMFS, and ``device/openmv_log.py`` and ``device/openmv_wdt.py`` are frozen
into the firmware. Nothing refreshed them, so a project made with an older openmv-ota kept sending
its cameras the old libraries while the tool moved on, fixes and all.

``status`` lists the files that differ from this version's; ``update`` replaces them. The
settings in ``device/`` (``ENABLED``, ``UART``, ``TIMEOUT_MS``, ... -- a module's top-level
``NAME = value`` lines) are yours, so ``update`` carries each one you changed over into the new
file and names it. Every file it replaces is copied first to ``build/lib-backup/<time>/``, outside
``app/`` so it never ships. A file the project has that this version does not is left alone.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import config as config_mod
from .errors import ProjectError

_DEVICE = Path(__file__).resolve().parents[1] / "build" / "device"

# (where the bundled copy is, under build/device/) -> (where the project keeps it)
_PACKAGES = ("openmv_ota", "openmv_cloud", "openmv_backup")    # app/lib/<package>/*.py
_DEVICE_MODULES = ("openmv_log.py", "openmv_wdt.py")           # device/<module>, frozen
_INSTALLER = Path("openmv_ota") / "data" / "installer.py"      # shipped as source, exec'd

# A setting: a top-level ``NAME = value`` line, the value up to an optional ``# comment``.
_SETTING = re.compile(r"^([A-Z][A-Z0-9_]*)[ \t]*=[ \t]*([^#\n]*?)[ \t]*(#.*)?$", re.M)


def files() -> list[tuple[Path, str]]:
    """Every library file this version ships into a project: (bundled path, project path)."""
    out = []
    for pkg in _PACKAGES:
        for src in sorted((_DEVICE / pkg).glob("*.py")):
            out.append((src, "app/lib/%s/%s" % (pkg, src.name)))
    out.append((_DEVICE / _INSTALLER, "app/lib/" + _INSTALLER.as_posix()))
    for name in _DEVICE_MODULES:
        out.append((_DEVICE / name, "device/" + name))
    return out


def _settings(text: str) -> dict[str, tuple[str, str]]:
    """Each setting: name -> (value, the whole line)."""
    return {m.group(1): (m.group(2), m.group(0)) for m in _SETTING.finditer(text)}


def _carry(new: str, old: str) -> tuple[str, list[tuple[str, str, str]]]:
    """``new`` with each setting ``old`` gives a different value carried over: ``old``'s whole
    line, as you wrote it. Returns the text and the settings kept, as (name, your value, this
    version's default)."""
    mine = _settings(old)
    kept = []

    def swap(m):
        name, default = m.group(1), m.group(2)
        if name not in mine or mine[name][0] == default:
            return m.group(0)
        kept.append((name, mine[name][0], default))
        return mine[name][1]
    return _SETTING.sub(swap, new), kept


@dataclass
class LibFile:
    path: str                                 # the project's, relative to its root
    state: str                                # "current", "differs" or "missing"
    wanted: str = ""                          # what update writes
    kept: list = field(default_factory=list)  # settings carried over: (name, yours, default)


def _check(root: Path) -> None:
    cfg = root / config_mod.CONFIG_NAME
    if not cfg.is_file():
        raise ProjectError("%s is not an openmv-ota project (no %s)" % (root, config_mod.CONFIG_NAME))
    if not config_mod.load_config(cfg).ota:
        raise ProjectError("%s is not an OTA project: it has no camera libraries to bring up to "
                           "date" % root)


def status(root: str | Path) -> list[LibFile]:
    """Each library file of this version, and how the project's copy compares."""
    root = Path(root)
    _check(root)
    out = []
    for src, rel in files():
        new = src.read_text(encoding="utf-8")
        have = root / rel
        if not have.is_file():
            out.append(LibFile(rel, "missing", new))
            continue
        old = have.read_text(encoding="utf-8")
        wanted, kept = _carry(new, old) if rel.startswith("device/") else (new, [])
        out.append(LibFile(rel, "current" if old == wanted else "differs", wanted, kept))
    return out


def update(root: str | Path, now: datetime | None = None) -> tuple[list[LibFile], Path | None]:
    """Bring every library file up to this version's. Returns the files written and where the
    replaced ones were copied (None when none was replaced)."""
    root = Path(root)
    todo = [f for f in status(root) if f.state != "current"]
    backup = None
    if any(f.state == "differs" for f in todo):
        stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
        backup = root / "build" / "lib-backup" / stamp
        for f in todo:
            if f.state == "differs":
                dst = backup / f.path
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / f.path, dst)
    for f in todo:
        out = root / f.path
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(f.wanted, encoding="utf-8")
    return todo, backup
