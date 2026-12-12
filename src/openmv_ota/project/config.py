"""The committed config (``openmv-ota.toml``) and the gitignored local file
(``openmv-ota.local.toml``).

TOML is read with the standard library (``tomllib``, Python 3.11+). The small
amount of TOML we *write* is rendered from a template string, so no TOML writer
dependency is needed.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from openmv_ota.romfs import boards as boards_mod

from .errors import ProjectError
from .outdir import check_project

CONFIG_NAME = "openmv-ota.toml"
LOCAL_NAME = "openmv-ota.local.toml"


@dataclass
class OtaConfig:
    name: str
    vendor: str | None
    boards: list[str]
    ota: bool = False
    signing_key_id: int | None = None  # current OTA signing key
    account_id: str = ""               # the maker's OTA account (baked into system.json; '' = self-host)
    # RECOVERY CONFIG -- baked into the FIRMWARE, not the romfs.
    #
    # These are the maker's and constant per build, and a device whose romfs is gone still needs
    # them to reach the server: that is precisely why recovery could not work while they lived in
    # the app. `ca` is a path relative to the project root; empty means the bundled Mozilla set
    # (allowed only where every board's firmware fits it -- `project new` otherwise scaffolds
    # the hosted OpenMV Cloud's roots and points this at them).
    server_url: str = ""
    ca: str = ""
    # Opt DOWN to one slot. Asymmetric on purpose: A/B is derived wherever it fits, and this is
    # the only way to refuse it. Named for what you GET, because the cost is invisible when you
    # choose it -- without a B slot a failed update needs a network round trip to recover, and a
    # device that cannot reach the network needs physical reflashing.
    single_image: bool = False
    # Boots a newly-installed image gets to call confirm() before it is rejected and the device
    # falls back. 1 is v1's one-shot behaviour; the default 3 buys tolerance of a transient boot
    # failure (a sensor that fails to initialise on a long cable is already documented in this
    # project) at the cost of one reboot per extra attempt on an image that is genuinely bad.
    max_attempts: int = 3
    # What makes the boot stub act as on a chip with a secure boot key (it then boots nothing
    # that did not come from a slot it verified). "fuses": the chip's own fuses decide, on a
    # board whose stub can read them. "always": every board does, fuses or not -- for a bench
    # that cannot burn them.
    secure_boot: str = "fuses"
    # Debug on a closed chip. "closed": as the chip leaves it, which on a closed N6 is OPEN,
    # whatever ST's manuals say: only its debug-lock fuse, the last step of a lockdown, shuts
    # it. "open": the bootloader opens it on every boot, should a chip ever shut it; the fuse
    # overrides that too.
    debug: str = "closed"
    # DEVICE LOCKDOWN. A locked (secure-boot-closed) camera refuses, over USB, the paths that can
    # change what it runs: the REPL, and the IDE protocol's write/ioctl/exec (script injection,
    # file writes). Monitoring (framebuffer preview, stdout, stats) still works, and the /flash
    # drive stays -- boot.py/main.py on it are dead (the frozen boot.py runs /rom). A fused chip
    # engages this on its own (the firmware reads the same fuses the boot stub does); it is not a
    # knob you turn off there. "lockdown = true" FORCES it on an unlocked bench camera so it can be
    # tested without burning fuses -- separate from secure_boot="always" on purpose, so a bench can
    # test secure boot and keep its REPL.
    lockdown: bool = False
    # PLATFORM MODE. A fleet whose cameras are built with product_id 0 can move them
    # between product lines, so their images cannot be ordered by a per-product version
    # -- they are ordered by the account's publish counter, which every build has to take
    # from the server. That is a real cost (there is no offline build once this is on), so
    # it is opt-in and off for everyone who does not need it.
    platform: bool = False
    # ENCRYPTED FOR EACH CAMERA. On, a release's key is sealed to keykeeper and each camera gets
    # it in a lockbox only it opens (see openmv_ota.ota.lockbox), and the firmware carries no
    # payload key at all -- so a dump of one camera no longer opens the fleet's updates. Needs
    # keykeeper on the update server, `keykeeper_pin` here, and registered cameras.
    per_camera_encryption: bool = False
    # The keykeeper generation this project trusts first ("<key_id>:<sign key>", from
    # `openmv-ota keykeeper pin`). `project keys keykeeper sync` walks the chain forward from it.
    keykeeper_pin: str = ""
    overrides: dict[str, dict] = field(default_factory=dict)


@dataclass
class LocalConfig:
    firmware_path: Path
    sdk_home: Path | None = None


def _loads(text: str, what: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ProjectError("%s is not valid TOML: %s" % (what, e)) from None


def load_config(path: Path) -> OtaConfig:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise ProjectError("no %s found (is this a project directory?)" % CONFIG_NAME) from None
    check_project(path.parent)           # every command starts here: see what it refuses
    return parse_config(text, path.parent.name)


def _max_attempts(ota: dict) -> int:
    """``[ota].max_attempts``, validated. Must be at least 1 -- zero would reject every image on
    its first boot, i.e. make the device permanently un-updatable, and it is the kind of typo
    (or clever-looking "disable trials" guess) worth catching at build time rather than in the
    field. Capped at the attempt region's size, which is what the flash can actually record."""
    value = ota.get("max_attempts", 3)
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ProjectError("[ota].max_attempts must be an integer, got %r" % (value,)) from None
    if not 1 <= value <= 64:
        raise ProjectError(
            "[ota].max_attempts must be between 1 and 64, got %d. 1 gives a new image a single "
            "boot to confirm itself; more tolerates a transient boot failure at the cost of one "
            "reboot per extra attempt on an image that is genuinely bad." % value)
    return value


def _debug(ota: dict) -> str:
    """``[ota].debug``, validated: ``closed`` (the default) or ``open``."""
    value = ota.get("debug", "closed")
    if value not in ("closed", "open"):
        raise ProjectError('[ota].debug must be "closed" or "open", got %r' % (value,))
    return value


def _secure_boot(ota: dict) -> str:
    """``[ota].secure_boot``, validated: ``fuses`` (the default) or ``always``."""
    value = ota.get("secure_boot", "fuses")
    if value not in ("fuses", "always"):
        raise ProjectError('[ota].secure_boot must be "fuses" or "always", got %r' % (value,))
    return value


def parse_config(text: str, default_name: str) -> OtaConfig:
    """Parse config TOML text. Used by ``load_config`` and at ``new`` time, so the
    object the digest/resolve see is exactly what was rendered to disk."""
    data = _loads(text, CONFIG_NAME)

    product = data.get("product", {})
    targets = data.get("targets", {})
    boards = targets.get("boards")
    if not isinstance(boards, list) or not boards or not all(isinstance(b, str) for b in boards):
        raise ProjectError("[targets].boards must be a non-empty list of board names")
    validate_boards(boards)

    overrides = {k: v for k, v in targets.items() if k != "boards" and isinstance(v, dict)}
    ota = data.get("ota", {}) or {}
    signing_key_id = ota.get("signing_key_id")
    return OtaConfig(
        name=str(product.get("name") or default_name),
        vendor=product.get("vendor"),
        boards=boards,
        ota=bool(ota.get("enabled", False)),
        signing_key_id=int(signing_key_id) if signing_key_id is not None else None,
        account_id=str(product.get("account_id") or ""),
        server_url=str(ota.get("server_url") or ""),
        ca=str(ota.get("ca") or ""),
        single_image=bool(ota.get("single_image", False)),
        max_attempts=_max_attempts(ota),
        secure_boot=_secure_boot(ota),
        debug=_debug(ota),
        lockdown=bool(ota.get("lockdown", False)),
        platform=bool(ota.get("platform", False)),
        per_camera_encryption=bool(ota.get("per_camera_encryption", False)),
        keykeeper_pin=str(ota.get("keykeeper_pin") or ""),
        overrides=overrides,
    )


def validate_boards(boards: list[str]) -> None:
    for name in boards:
        try:
            boards_mod.get_board(name)
        except KeyError as e:
            raise ProjectError(str(e)) from None


def load_local(path: Path) -> LocalConfig | None:
    """Load the gitignored local file, or ``None`` if it does not exist."""
    if not path.exists():
        return None
    data = _loads(path.read_text(encoding="utf-8"), LOCAL_NAME)
    fw = data.get("firmware", {})
    fw_path = fw.get("path")
    if not fw_path:
        raise ProjectError("%s is missing [firmware].path" % LOCAL_NAME)
    sdk_home = (data.get("sdk", {}) or {}).get("home") or None
    return LocalConfig(
        firmware_path=Path(fw_path),
        sdk_home=Path(sdk_home) if sdk_home else None,
    )


def derive_product_id(product: str, board: str) -> int:
    """A stable, auto-assigned product id for a target, so the user never has to
    invent or track a number. Seeded deterministically from ``product:board`` —
    distinct per board within a project, and reproducible (two machines, or a lost
    config, regenerate the same value). It is written into the config once at
    ``new`` and is the cross-flash guard, so keep it stable once devices ship; it
    stays overridable. Never 0 (0 means "unset").

    **64 bits of SHA-256, not a CRC.** The id was a crc32, and 32 bits is not a
    number space you can auto-assign from: the birthday bound puts a collision at
    evens by ~77k products and at 1% by ~9k, and a collision is not a cosmetic
    clash -- two product lines sharing an id means one line's devices accept the
    other's firmware, because the id IS the cross-flash guard. A platform minting
    a product per end customer reaches those numbers. With 64 bits, a million
    products collide with probability ~3e-8, and the server refuses a second
    product name on an id it already knows, so the residual case is a clear error
    rather than a silent merge.

    Sixty-THREE bits, not 64: the id lives in a signed 64-bit database column
    (Postgres ``bigint``), so the top bit is dropped rather than risking a value the
    catalogue cannot store. It costs nothing that matters -- a million products still
    collide with probability ~5e-8."""
    digest = hashlib.sha256(("%s:%s" % (product, board)).encode("utf-8")).digest()
    bid = int.from_bytes(digest[:8], "big") & 0x7FFF_FFFF_FFFF_FFFF
    return bid or 1


def _render_target(product: str, board: str) -> str:
    """An active ``[targets.<board>]`` section with an auto-assigned product_id and a
    board_name that defaults to the product (aligned comments)."""
    bid = str(derive_product_id(product, board))
    name_val = '"%s"' % product
    w = max(len(bid), len(name_val))
    return (
        "[targets.%s]\n" % board
        + "product_id   = %s%s  # stable product id (auto-assigned; keep it once devices ship)\n"
        % (bid, " " * (w - len(bid)))
        + "board_name = %s%s  # human label; defaults to the product name, rename freely\n\n"
        % (name_val, " " * (w - len(name_val)))
    )


def render_config(
    name: str,
    vendor: str | None,
    boards: list[str],
    ota: bool = False,
    signing_key_id: int | None = None,
    ca: str | None = None,
    cloud_roots: bool = False,
) -> str:
    board_list = ", ".join('"%s"' % b for b in boards)
    vendor_line = ('vendor = "%s"\n' % vendor) if vendor else '# vendor = "Acme Robotics"\n'
    if ota:
        ota_section = (
            "[ota]\n"
            "enabled = true            # each partition holds two updatable images (A/B)\n"
            "signing_key_id = %d       # current OTA signing key (in keys/trusted_keys.json)\n"
            "#                           (the app version lives in app/settings.json)\n"
            "\n"
            "# Where devices fetch updates, and what they trust. BAKED INTO THE FIRMWARE, not the\n"
            "# romfs -- a device whose image is gone still needs both to reach the server, which is\n"
            "# exactly the case recovery exists for.\n"
            "server_url = \"https://ota.cloud.openmv.io\"   # self-hosting? change this AND the URL in app/main.py\n"
            % (signing_key_id or 0)                 # binds to the literal chain above, not below
            + (('# Anchors for the hosted OpenMV Cloud; self-hosting? Replace %s with your\n'
                '# server\'s root (or pass `project new --ca`).\n' % ca) if cloud_roots else "")
            + (('ca = "%s"   # TLS roots for OTA downloads (relative to the project)\n' % ca)
               if ca else
               "# ca = \"certs/root.pem\"   # relative to the project; unset = the bundled public CAs\n"
               "#                           (none on the M4/M7/H7, which then connect unverified)\n")
            + "\n"
            "# single_image = true     # OPT OUT of A/B: run one slot and buy back a full image of\n"
            "#                           flash. The trade, which is invisible until it bites:\n"
            "#                           a failed update then recovers by re-downloading, so a\n"
            "#                           device that cannot reach the network needs a physical reflash.\n"
            "#                           Otherwise this is derived -- A/B wherever two slots fit.\n"
            "\n"
            "# max_attempts = 3        # boots a newly-installed image gets to call confirm()\n"
            "#                           before it is rejected and the device falls back. 1 gives\n"
            "#                           it a single try; higher tolerates a transient boot failure\n"
            "#                           at the cost of one reboot per extra attempt on an image\n"
            "#                           that is genuinely bad. Retries only help a failure that\n"
            "#                           RESETS -- a hang just hangs this many times.\n"
            "\n"
            "# secure_boot = \"always\"  # the boot stub boots only firmware a signed slot vouches\n"
            "#                           for, and the N6 bootloader only a stub sealed under the\n"
            "#                           roots, as they do by themselves on a chip with a secure\n"
            "#                           boot key. For testing that path on a chip without one.\n"
            "\n"
            "# debug = \"open\"          # have the bootloader open a closed N6's debug port on every\n"
            "#                           boot. Leaving it out does not shut the port: only the\n"
            "#                           chip's debug-lock fuse does, and that overrides this.\n"
            "\n"
            "# lockdown = true         # force the device lockdown on an unlocked bench camera: no\n"
            "#                           REPL and no IDE script injection over USB, as a locked chip\n"
            "#                           does on its own. Monitoring and the /flash drive stay. For\n"
            "#                           testing that path on a chip whose fuses are not burnt.\n"
            "\n"
            "# platform = true         # you build for cameras whose product_id is 0, so they can\n"
            "#                           be moved between product lines. Their images are ordered\n"
            "#                           by the ACCOUNT's publish counter rather than by a\n"
            "#                           per-product version, and every build takes the next one\n"
            "#                           from the server -- so there is no offline build with this\n"
            "#                           on. Leave it off unless you are running a fleet that way.\n\n"
        )
    else:
        ota_section = (
            "# [ota]\n"
            "# enabled = true          # opt in to over-the-air updates; halves the\n"
            "#                           usable image size (two A/B slots)\n\n"
        )
    # Active per-board sections with an auto-assigned product_id in EVERY mode -- one
    # scaffold shape. In a plain project the id is inert (recorded in system.json,
    # nothing enforces it; delete the line to re-derive from the product name); under
    # OTA it is the cross-flash guard fielded devices bake in.
    # What a release reaches on each board, read off the board table (romfs.boards): the fact
    # sits right above the line people edit, so a board added later is read against its
    # neighbours. No flag, nothing to acknowledge -- this is a property of the board.
    width = max((len(b) for b in boards), default=0)
    reaches = "".join("#   %-*s  %s\n" % (width, b, boards_mod.capability_line(b)) for b in boards)
    targets = (
        ("# What an OTA release reaches on each board (from the board table):\n" + reaches
         if boards else "")
        + "[targets]\nboards = [%s]\n\n" % board_list
        + "".join(_render_target(name, b) for b in boards)
        + "# A board's table can also set partition_size = N to override the firmware\n"
        "# partition geometry. Multi-core boards (e.g. AE3) build every partition\n"
        "# automatically -- the coprocessor core's romfs is built from app-coprocessor/.\n"
    )
    return (
        "# openmv-ota project config (committed, shared with your team / CI).\n"
        "# No machine paths here - the firmware checkout path lives in\n"
        "# openmv-ota.local.toml, which is gitignored.\n\n"
        "[product]\n"
        'name = "%s"\n' % name
        + vendor_line
        + "# account_id = \"acct_...\"   # your OTA account id: a device is only offered\n"
        "#                              updates published under the account it was built for\n"
        + "# support_period = \"5y\"\n"
        "# security_contact = \"security@example.com\"\n"
        "# disclosure_url = \"https://example.com/.well-known/security.txt\"\n\n"
        + ota_section
        + targets
    )


def set_signing_key_id(path: Path, new_id: int) -> None:
    """Update ``[ota].signing_key_id`` in-place in the config file, preserving the
    rest of the text (comments, formatting). Raises if the key isn't present."""
    text = path.read_text(encoding="utf-8")
    new_text, n = re.subn(
        r"signing_key_id\s*=\s*\d+", "signing_key_id = %d" % new_id, text, count=1
    )
    if n == 0:
        raise ProjectError("could not find signing_key_id in %s" % path.name)
    path.write_text(new_text, encoding="utf-8")


def render_local(firmware_path: Path, sdk_home: Path | None) -> str:
    home_line = ('home = "%s"\n' % sdk_home.as_posix()) if sdk_home else 'home = ""\n'
    return (
        "# Machine-local settings for openmv-ota (gitignored - never commit).\n\n"
        "[firmware]\n"
        'path = "%s"\n\n' % firmware_path.as_posix()
        + "[sdk]\n"
        "# Empty => ~/openmv-sdk-<SDK_VERSION>.\n"
        + home_line
    )
