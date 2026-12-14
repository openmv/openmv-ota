"""Per-board ROMFS configuration.

Loads the bundled ``data/boards.json`` (extracted from the OpenMV IDE's
``settings.json``) and exposes each board's ROMFS partitions and per-extension
alignment rules. The core builder only needs the alignment rules and partition
sizes; ``mpy_args`` and ``npu`` are carried through for the future
model-compile layer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from importlib.resources import files
from typing import Any


@dataclass(frozen=True)
class Partition:
    name: str
    index: int
    size: int
    erase_size: int = 0  # flash erase block of the backing store (0 = unknown)
    control_stride: int = 16  # spacing of independently-programmed control records:
                              # 16 (the portable flash write unit) everywhere except
                              # ECC-word flash (H7-classic internal: 32, one record
                              # per one-shot 32-byte flash word)
    role: str = "main"   # "main" (the OTA app partition) or "coprocessor" (a slaved
                         # secondary core's partition, e.g. AE3's M55_HE: never OTA,
                         # always a plain romfs the main core writes)
    alignment_rules: list[dict[str, Any]] = field(default_factory=list)
    npu: dict[str, Any] | None = None


# What a board does on the hosted OpenMV Cloud, from most to least: OTA + console + telemetry
# + Live video; all but Live; OTA updates only. A board with tls_verify false (the M4/M7/H7)
# keeps its level but reaches the cloud without verifying it: the website flags it
# "unverified" beside that level and shows the disclaimer. The build stamps the level into
# the firmware (_ota_config.CLOUD), and the device SDK never starts what its level leaves out.
CLOUD_LEVELS = ("full", "no-live", "ota-only")

# The Live frame sizes a "full" board may cap its video at, as (width, height). The device SDK
# (openmv_cloud/csi.py) carries the same table to downscale a bigger frame before encoding it;
# tests pin the two together.
LIVE_FRAMESIZES = {"QQVGA": (160, 120), "QVGA": (320, 240), "VGA": (640, 480)}


@dataclass(frozen=True)
class StubLayout:
    """Where this board's boot stub lives and installs the firmware: ``origin`` is the address
    the bootloader jumps to (the stub's own sector, the start of the FIRMWARE partition), the
    firmware's first component goes to ``firmware_dest`` with ``firmware_max`` bytes to grow
    into (the install window, less the stub's record sector). A board with a layout builds OTA
    images that carry the firmware; one without does not."""

    origin: int
    firmware_dest: int
    firmware_max: int
    # A second text region, where a board has a flash sector the bootloader jumps past and
    # nothing uses (the STM32H7 boards' 0x08020000 sector): `build firmware` relinks a
    # packer-chosen set of objects into it and the image carries it as a second component.
    text2_dest: int | None = None
    text2_max: int = 0
    text2_prefer: tuple[str, ...] = ()      # object-path substrings placed first
    text2_exclude: tuple[str, ...] = ()     # object-path substrings never moved
    # A second core's firmware (the AE3's M55_HE image), where the board has one: its own
    # partition, its own component, installed by the same stub from the same slot.
    coproc_dest: int | None = None
    coproc_max: int = 0
    # Where the install record lives when it is not the sector after the firmware window
    # (the AE3 keeps it at the end of the HE partition, the last of its install windows).
    record: int | None = None
    # The stub keeps the firmware area ciphertext at rest, deciphered by the chip as it reads
    # (the N6's memory cipher engine, keyed from the chip's own hardware key): what the tool
    # flashes there in the clear is installed again, encrypted, on the first boot.
    encrypted: bool = False
    # The stub keeps the booted ROMFS slot ciphertext at rest and nothing else (the AE3: its
    # firmware is in the chip's own MRAM, its slots on a flash part beside it), under a key
    # the camera makes on its first boot.
    slots_encrypted: bool = False
    # The longest timeout the watchdog the stub arms can count (openmv_wdt.STUB_TIMEOUT_MS):
    # its counter's width times its slowest clock. The build refuses a longer one.
    wdt_max_ms: int = 0

    @property
    def slot_crypt(self) -> bool:
        """The stub keeps the ROMFS slots ciphertext at rest, with the firmware area or alone:
        the installer writes a slot through the cipher."""
        return self.encrypted or self.slots_encrypted

    @property
    def stub_max(self) -> int:
        """Bytes the stub binary may take: its sector(s), up to the firmware's destination."""
        return self.firmware_dest - self.origin

    @property
    def record_addr(self) -> int:
        """The install record's 4 KiB: ``record`` where the board names one, else the sector
        after the firmware's install window (``docs/design/firmware-updates.md``)."""
        return self.record if self.record is not None else self.firmware_dest + self.firmware_max


def _stub(name: str, raw) -> StubLayout | None:
    if raw is None:
        return None
    try:
        origin = int(str(raw["origin"]), 0)
        dest, size = int(str(raw["firmware_dest"]), 0), int(str(raw["firmware_max"]), 0)
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError("boards.json: %s has a bad stub layout: %s" % (name, e)) from None
    if origin <= 0 or size <= 0 or dest <= origin:
        raise ValueError("boards.json: %s has a bad stub layout: origin < firmware_dest and "
                         "firmware_max > 0 required" % name)
    t2_dest, t2_max, prefer, exclude = None, 0, (), ()
    t2 = raw.get("text2")
    if t2 is not None:
        try:
            t2_dest, t2_max = int(str(t2["dest"]), 0), int(str(t2["max"]), 0)
            prefer, exclude = tuple(t2.get("prefer", ())), tuple(t2.get("exclude", ()))
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError("boards.json: %s has a bad stub text2 region: %s" % (name, e)) from None
        if t2_max <= 0 or (t2_dest < origin + size + (dest - origin) and t2_dest + t2_max > origin):
            raise ValueError("boards.json: %s stub text2 region must not overlap the stub or the "
                             "firmware window" % name)
        if not all(isinstance(x, str) and x for x in prefer + exclude):
            raise ValueError("boards.json: %s stub text2 prefer/exclude must be non-empty strings"
                             % name)
    cp_dest, cp_max = None, 0
    cp = raw.get("coprocessor")
    if cp is not None:
        try:
            cp_dest, cp_max = int(str(cp["dest"]), 0), int(str(cp["max"]), 0)
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError("boards.json: %s has a bad stub coprocessor window: %s"
                             % (name, e)) from None
        if cp_max <= 0 or cp_dest < dest + size:
            raise ValueError("boards.json: %s stub coprocessor window must follow the firmware "
                             "window" % name)
    record = raw.get("record")
    if record is not None:
        try:
            record = int(str(record), 0)
        except (TypeError, ValueError) as e:
            raise ValueError("boards.json: %s has a bad stub record address: %s" % (name, e)) from None
        windows = [(dest, size), (cp_dest, cp_max)] if cp_dest is not None else [(dest, size)]
        if record % 4096 or record < origin or any(w <= record < w + n for w, n in windows):
            raise ValueError("boards.json: %s stub record must be a sector outside the stub and "
                             "the install windows" % name)
    encrypted = raw.get("encrypted", False)
    if not isinstance(encrypted, bool):
        raise ValueError("boards.json: %s stub encrypted must be true or false" % name)
    slots_encrypted = raw.get("slots_encrypted", False)
    if not isinstance(slots_encrypted, bool) or (encrypted and slots_encrypted):
        raise ValueError("boards.json: %s stub slots_encrypted must be true or false, and not "
                         "set beside encrypted (which covers the slots too)" % name)
    wdt_max_ms = raw.get("wdt_max_ms")
    if not isinstance(wdt_max_ms, int) or isinstance(wdt_max_ms, bool) or wdt_max_ms <= 0:
        raise ValueError("boards.json: %s stub wdt_max_ms must be a positive number of "
                         "milliseconds" % name)
    return StubLayout(origin, dest, size, t2_dest, t2_max, prefer, exclude, cp_dest, cp_max, record,
                      encrypted, slots_encrypted, wdt_max_ms)


def firmware_image_name(name: str) -> str:
    """The main firmware image ``build firmware`` leaves in the output dir, ``<board>-<file>``:
    ``firmware.bin`` unless the board's ``flash.file`` map names it otherwise (the AE3's
    per-core ``firmware-M55_HP.bin``)."""
    return "%s-%s" % (name, _flash_file(name, "firmware", "firmware.bin"))


def coprocessor_image_name(name: str) -> str:
    """The second core's firmware image, ``<board>-<file>`` (the AE3's ``firmware-M55_HE.bin``),
    from the board's ``flash.file`` map."""
    return "%s-%s" % (name, _flash_file(name, "coprocessor", "firmware-M55_HE.bin"))


def _flash_file(name: str, artifact: str, default: str) -> str:
    flash = get_board(name).flash or {}
    return flash.get("file", {}).get(artifact, default)


@dataclass(frozen=True)
class BoardConfig:
    name: str
    display_name: str
    arch: str
    mpy_args: list[str]
    partitions: list[Partition]
    flash: dict[str, Any] | None = None  # how to flash the board (backend + usb + alt map);
                                         # None for boards without a configured flasher
    unsupported: str | None = None       # if set, a reason the board is retired -- every
                                         # tool refuses it gracefully with this message
    recovery_ca_bundle: bool = False     # firmware is large enough to freeze the full
                                         # public CA bundle (~186 KB) for recovery when
                                         # [ota].ca is unset; smaller boards must pin
                                         # their server's root(s) via [ota].ca instead
    tls_verify: bool = True              # False only on the discontinued M4/M7/H7: with
                                         # [ota].ca unset their firmware freezes no anchors
                                         # and connects to the hosted cloud UNVERIFIED (the
                                         # build stamps _ota_config.TLS_VERIFY = False).
                                         # Firmware integrity does not rest on it: images
                                         # stay signed. Every other board verifies, always
    ota_runtime_drops_network: bool = False
                                         # this board's firmware has no `ssl`, so the OTA
                                         # runtime's polling stack (run/_checkin/...) can
                                         # never execute on it -- the pack drops that code
                                         # rather than spend heap it cannot use. The F427
                                         # installs with ~650 bytes to spare; see
                                         # build/pystrip.drop_network_runtime
    ota_firmware_drops: dict[str, str] = field(default_factory=dict)
    ota_frozen_drops: dict[str, str] = field(default_factory=dict)
                                         # {file the board's manifest freezes: module}: left
                                         # out of the OTA firmware so it fits; an app that
                                         # needs one ships it in app/lib/ (build romfs refuses
                                         # an app that imports one it does not ship)
    ota_firmware_small_tflm: bool = False
                                         # build the OTA firmware with the firmware's
                                         # MICROPY_PY_ML_TFLM_SMALL: no comparison ops,
                                         # SelectV2 or SquaredDifference in the TFLM op
                                         # resolver. For a board the full set does not fit
                                         # imlib features an OTA firmware build turns off
                                         # to fit this board's flash, `{define: image
                                         # method}` -- the build refuses an app that
                                         # calls the method (see build/firmware.py)
    inflate_wbits: int | None = None     # the inflate window an A/B board's images and deltas
                                         # are compressed for, 2**wbits bytes (the manifest
                                         # tells the device). None: deflate's default 32 KiB.
                                         # For a board whose heap cannot be counted on for one
                                         # 32 KiB run at install time (a single-image board
                                         # always gets SINGLE_WBITS, see build/romfs.py)
    stub: StubLayout | None = None       # the boot stub's firmware destination + window;
                                         # set on boards whose OTA images carry firmware
    cloud: str | None = None             # what this board does on the hosted OpenMV Cloud:
                                         # one of CLOUD_LEVELS, or None (not offered there).
                                         # One place for the website's board picker and the
                                         # tools to agree on
    live_framesize: str | None = None    # the Live video frame size cap (a LIVE_FRAMESIZES
                                         # name); set on every "full" board, on no other
    registers_as: str | None = None      # the board the registrar files this one's cameras
                                         # under: one die-id space (the H7 Plus and the Pure
                                         # Thermal are STM32H743s, as the H7 is), so one row
                                         # there. None: its own name (see registry_unit)
    secure_element: dict[str, Any] | None = None
                                         # where the board's own keys live: a chip,
                                         # {"chip": "se050"/"atecc608", "bus": machine.I2C
                                         # id, "addr": 7-bit address, "enable": Pin name or
                                         # None, "freq": Hz, "recover": "deepsleep" where a
                                         # deep sleep cuts the chip's power and there is no
                                         # enable pin}, or the board's key area,
                                         # {"chip": "soft", "key_area": address,
                                         # "bootloader_max": bytes the bootloader may use}.
                                         # The romfs build ships only that one module and
                                         # its wiring (see openmv_ota.se); None = none

    def partition(self, index: int | None = None) -> Partition:
        """Return the partition with the given ``index`` (default: the first).

        Raises ``LookupError`` if the index is not present.
        """
        if index is None:
            return self.partitions[0]
        for p in self.partitions:
            if p.index == index:
                return p
        raise LookupError(
            "board %r has no partition index %d (available: %s)"
            % (self.name, index, ", ".join(str(p.index) for p in self.partitions))
        )


SE_CHIPS = ("se050", "atecc608", "soft")


def _secure_element(board: str, se: dict[str, Any] | None) -> dict[str, Any] | None:
    """A board's key home, checked: a secure element chip this tool has a module for, wired by
    I2C bus id, 7-bit address and an optional enable pin name; or ``soft``, the board's key
    area at the end of its boot partition, with the room the bootloader may use before it."""
    if se is None:
        return None
    # ``trust`` false: firmware too small for openmv_se.trust (signed check-ins, lockboxes)
    trust = se.get("trust", True)
    if not isinstance(trust, bool):
        raise ValueError("boards.json: %s secure_element trust must be true or false" % board)
    chip = se.get("chip")
    if chip not in SE_CHIPS:
        raise ValueError("boards.json: %s has secure_element chip %r, expected one of %s"
                         % (board, chip, ", ".join(SE_CHIPS)))
    if chip == "soft":
        area, room = se.get("key_area"), se.get("bootloader_max")
        if not isinstance(area, int) or not isinstance(room, int) or room <= 0:
            raise ValueError("boards.json: %s soft key store needs an integer key_area and "
                             "bootloader_max" % board)
        return {"chip": chip, "key_area": area, "bootloader_max": room, "trust": trust}
    bus, addr, enable = se.get("bus"), se.get("addr"), se.get("enable")
    if not isinstance(bus, int) or not isinstance(addr, int) or not 0 < addr < 0x80:
        raise ValueError("boards.json: %s secure_element needs an integer bus and a 7-bit addr"
                         % board)
    if enable is not None and not isinstance(enable, str):
        raise ValueError("boards.json: %s secure_element enable must be a Pin name" % board)
    # How the camera power-cycles a chip a reset left wedged, where it has no enable pin to do
    # it with (see openmv_se.recover): "deepsleep" on a board whose deep sleep cuts its power.
    recover = se.get("recover")
    if recover not in (None, "deepsleep") or (recover and enable):
        raise ValueError("boards.json: %s secure_element recover must be \"deepsleep\", and only "
                         "on a chip with no enable pin" % board)
    return {"chip": chip, "bus": bus, "addr": addr, "enable": enable,
            "freq": int(se.get("freq", 400000)), "recover": recover, "trust": trust}


def _load_raw() -> dict[str, Any]:
    text = files("openmv_ota").joinpath("data/boards.json").read_text(encoding="utf-8")
    return json.loads(text)


def _inflate_wbits(board: str, wbits: Any) -> int | None:
    """A window deflate can use (9..15, 512 B to 32 KiB), or None for the default."""
    if wbits is None:
        return None
    if not isinstance(wbits, int) or isinstance(wbits, bool) or not 9 <= wbits <= 15:
        raise ValueError("boards.json: %s has inflate_wbits %r, expected 9..15" % (board, wbits))
    return wbits


def _cloud_level(board: str, level: str | None) -> str | None:
    if level is not None and level not in CLOUD_LEVELS:
        raise ValueError("boards.json: %s has cloud %r, expected one of %s"
                         % (board, level, ", ".join(CLOUD_LEVELS)))
    return level


def _live_framesize(board: str, level: str | None, size: str | None) -> str | None:
    """A Live frame size belongs to a board that streams Live -- "full" -- and every such
    board names one: without it the device would stream whatever the app captures."""
    if level != "full":
        if size is not None:
            raise ValueError("boards.json: %s has live_framesize %r but cloud %r; only a "
                             "\"full\" board streams Live" % (board, size, level))
        return None
    if size not in LIVE_FRAMESIZES:
        raise ValueError("boards.json: %s is cloud \"full\" and needs live_framesize, one of %s"
                         % (board, ", ".join(LIVE_FRAMESIZES)))
    return size


@dataclass(frozen=True)
class UpdateCapability:
    """What an OTA release reaches on a board, read off the board table alone -- nothing a
    project chooses. ``firmware``: the board has a boot stub, so a release carries the
    firmware and the stub installs it; without one only the app updates and the firmware is
    flashed over USB. ``ab``: two slots fit the ROMFS partition, so a failed update falls back
    to the other; a single slot re-downloads (or needs USB) instead. ``slot_bytes``: the usable
    image body per slot. ``network``: the OTA runtime keeps the network stack (the M4's does
    not, so it updates over USB only)."""
    firmware: bool
    ab: bool
    slot_bytes: int
    network: bool = True


def _main_partition(b: BoardConfig) -> Partition | None:
    for p in b.partitions:
        if p.role == "main":
            return p
    return None


def update_capability(name: str) -> UpdateCapability | None:
    """The board's update capability, or None for a board with no OTA partition at all
    (a QEMU target, a board the table lists only to name it)."""
    from openmv_ota.ota import geometry
    b = get_board(name)
    part = _main_partition(b)
    if part is None or part.erase_size <= 0:
        return None
    mode = geometry.derive_mode(part.size, part.erase_size)
    if mode is None:
        return None
    ab = mode == geometry.AB
    slot = (geometry.body_capacity(part.size, part.erase_size) if ab
            else geometry.single_body_capacity(part.size, part.erase_size))
    return UpdateCapability(firmware=b.stub is not None, ab=ab, slot_bytes=slot,
                            network=not b.ota_runtime_drops_network)


def _size_text(n: int) -> str:
    if n >= 1 << 20 and n % (1 << 20) == 0:
        return "%d MiB" % (n >> 20)
    if n >= 1 << 20:
        return "%.1f MiB" % (n / (1 << 20))
    return "%d KiB" % (n >> 10)


def capability_line(name: str) -> str:
    """One line for a human: what a release reaches and what a failed one costs, e.g.
    ``app + firmware, A/B slots of 11.9 MiB`` or ``app only, one 112 KiB slot (no fallback);
    firmware over USB``."""
    cap = update_capability(name)
    if cap is None:
        return "no OTA partition"
    what = "app + firmware" if cap.firmware else "app only"
    slots = ("A/B slots of %s" % _size_text(cap.slot_bytes) if cap.ab
             else "one %s slot (no fallback)" % _size_text(cap.slot_bytes))
    line = "%s, %s" % (what, slots)
    if not cap.firmware:
        line += "; firmware over USB"
    if not cap.network:
        line += "; no network, so the app updates over USB too"
    return line


def load_boards() -> dict[str, BoardConfig]:
    """Return every known board keyed by its firmware-folder name."""
    raw = _load_raw()
    boards: dict[str, BoardConfig] = {}
    for name, b in raw["boards"].items():
        parts = [
            Partition(
                name=p.get("name", ""),
                index=int(p.get("index", 0)),
                size=int(p.get("size", 0)),
                erase_size=int(p.get("erase_size", 0)),
                control_stride=int(p.get("control_stride", 16)),
                role=p.get("role", "main"),
                alignment_rules=list(p.get("alignment_rules", [])),
                npu=p.get("npu"),
            )
            for p in b.get("partitions", [])
        ]
        boards[name] = BoardConfig(
            name=name,
            display_name=b.get("display_name", name),
            arch=b.get("arch", ""),
            mpy_args=list(b.get("mpy_args", [])),
            recovery_ca_bundle=bool(b.get("recovery_ca_bundle", False)),
            tls_verify=bool(b.get("tls_verify", True)),
            ota_runtime_drops_network=bool(b.get("ota_runtime_drops_network", False)),
            ota_firmware_drops=dict(b.get("ota_firmware_drops", {})),
            ota_frozen_drops=dict(b.get("ota_frozen_drops", {})),
            ota_firmware_small_tflm=bool(b.get("ota_firmware_small_tflm", False)),
            inflate_wbits=_inflate_wbits(name, b.get("inflate_wbits")),
            stub=_stub(name, b.get("stub")),
            cloud=_cloud_level(name, b.get("cloud")),
            live_framesize=_live_framesize(name, b.get("cloud"), b.get("live_framesize")),
            secure_element=_secure_element(name, b.get("secure_element")),
            registers_as=b.get("registers_as"),
            partitions=parts,
            flash=b.get("flash"),
            unsupported=b.get("unsupported"),
        )
    for name, board in boards.items():
        to = board.registers_as
        if to is not None and (to not in boards or boards[to].registers_as is not None):
            raise ValueError("boards.json: %s registers_as %r, which is not a board that "
                             "registers as itself" % (name, to))
    return boards


def registry_unit(device_id: str) -> str:
    """The camera a ``BOARD:unit`` device id names at the registrar, which files boards of one
    die-id space as one row (``registers_as``): OPENMV4P:X and OPENMVPT:X are OPENMV4:X there.
    An id of any other board, or not of that form, is its own."""
    board, sep, unit = device_id.partition(":")
    b = load_boards().get(board) if sep else None
    return device_id if b is None or b.registers_as is None else "%s:%s" % (b.registers_as, unit)


def get_board(name: str) -> BoardConfig:
    """Look up one board, with a helpful error listing valid names."""
    boards = load_boards()
    try:
        return boards[name]
    except KeyError:
        raise KeyError(
            "unknown board %r. Known boards: %s"
            % (name, ", ".join(sorted(boards)))
        ) from None


def board_names() -> list[str]:
    return sorted(load_boards())


def unsupported_reason(name: str) -> str | None:
    """Why ``name`` is retired (the graceful refusal message every tool shows), or ``None``
    if it's supported. An unknown board returns ``None`` -- the caller's own unknown-board
    handling applies there."""
    try:
        return get_board(name).unsupported
    except KeyError:
        return None
