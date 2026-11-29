"""The project's view of keykeeper: which generation of its keys releases are sealed to.

Trust starts at ``[ota].keykeeper_pin`` (a generation, from ``openmv-ota keykeeper pin``) and
moves forward only along the chain, each generation signed by the one before it
(:mod:`openmv_ota.keykeeper.ring`). ``project keys keykeeper sync`` fetches the chain -- from the update
server, which is fine: it can't forge a link -- verifies it from that pin, from the newest
generation this project already trusts on, and keeps it here:

    keys/keykeeper.json     {"pin": "<the generation in effect when last synced>", "chain": [...]}

So the pin follows keykeeper's rotations with no config change and no CLI release per rotation.
The kept file is read as a cache, never as an anchor: every sync and every build verifies its
chain from the configured pin again. A project
on the hosted OpenMV Cloud needs no ``keykeeper_pin`` at all: syncing from the hosted server starts
from :data:`HOSTED_KEYKEEPER_PIN`, built in. A build
seals to the generation in effect now, and refuses once the kept chain has no next generation
announced: keykeeper has rotated since, and sealing to a retiring key would be sealing to the
past. Sync, and build again.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from openmv_ota.keykeeper.ring import Generation, KeykeeperError, current, verify_chain

from .errors import ProjectError

FILE_NAME = "keykeeper.json"

# The hosted OpenMV Cloud's keykeeper: generation 1, as it printed on its first start. Only where
# trust starts -- syncing follows the chain from here, so a rotation needs no CLI release; only a
# keykeeper RESET (after its keys leaked) would change this line.
HOSTED_KEYKEEPER_PIN = (
    "1:04ec6f467d191c8c1c923fb544a2bdbd47e179ca668b60c837344e9ab86d55e2e1"
    "61088f02108a4ed85d3f67a4bfc9f36e922f61fe9ce6fc561d86bd5e122e7690")


def path_for(root: str | Path) -> Path:
    return Path(root) / "keys" / FILE_NAME


def _read(root) -> dict | None:
    p = path_for(root)
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(d.get("pin"), str) or not isinstance(d.get("chain"), list):
            raise ValueError
        return d
    except (ValueError, AttributeError):
        raise ProjectError("%s is damaged" % p) from None


def _kept_before_digests(root) -> ProjectError | None:
    """The error for a kept chain whose pin names its generation by the sign key alone, as the
    file was written before pins carried the record's digest. Such a pin vouches for a chain's
    first generation and no other, so past it the file can only be refused, and the remedy is to
    delete it (the next sync starts again from the configured pin)."""
    state = _read(root)
    if state is None or state["pin"].count(":") != 1 or \
            not state["pin"].split(":")[0].isdigit() or int(state["pin"].split(":")[0]) < 2:
        return None
    return ProjectError("%s was kept before keykeeper pins named the whole record: its pin %s "
                        "vouches for keykeeper's first generation only. Delete it and run "
                        "`openmv-ota project keys keykeeper sync`" % (path_for(root), state["pin"]))


def anchor_pin(config_pin: str, server_url: str = "") -> str:
    """Where this project's trust in keykeeper starts: the configured pin, else -- for the
    hosted server -- :data:`HOSTED_KEYKEEPER_PIN`. Never the kept file's pin: that file is
    committed, and anyone who can rewrite it could name a chain of their own (see
    :func:`_from_anchor`)."""
    from openmv_ota.client.config import DEFAULT_SERVER_URL
    if config_pin:
        return config_pin
    if server_url.rstrip("/") == DEFAULT_SERVER_URL:
        return HOSTED_KEYKEEPER_PIN
    raise ProjectError("no keykeeper pin: set [ota].keykeeper_pin to `openmv-ota keykeeper pin` "
                       "from your keykeeper")


def _from_anchor(chain: list, anchor: str, kept: str | None) -> list[Generation]:
    """``chain``'s generations, verified from ``anchor``, from the ``kept`` pin on (trust moves
    forward only). The kept pin must be a generation of that chain: a file whose pin a chain
    from the anchor does not reach is refused, not trusted from its own pin."""
    gens = verify_chain(chain, anchor)
    if kept is None:
        return gens
    pins = [g.pin() for g in gens]
    if kept not in pins:
        raise KeykeeperError("the kept pin %s is not a generation the chain from the configured "
                             "pin reaches" % kept)
    return gens[pins.index(kept):]


def sync(root, config_pin: str, chain: list, now: datetime | None = None,
         server_url: str = "") -> list[Generation]:
    """Verify ``chain`` (fetched from ``server_url``) from the trusted pin and keep it, advancing
    the pin to the generation in effect now. Raises if the chain doesn't extend what this project
    already trusts."""
    now = now or datetime.now(timezone.utc)
    anchor = anchor_pin(config_pin, server_url)
    state = _read(root)
    try:
        gens = _from_anchor(chain, anchor, state["pin"] if state else None)
        pin = current(gens, now).pin()
    except KeykeeperError as e:
        old = _kept_before_digests(root)
        if old is not None:
            raise old from None
        raise ProjectError("the keykeeper chain doesn't verify from this project's pin: %s -- "
                           "if keykeeper was reset after a leak, set a new [ota].keykeeper_pin "
                           "and delete %s" % (e, path_for(root))) from None
    p = path_for(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"pin": pin, "chain": chain}, indent=2) + "\n", encoding="utf-8")
    return gens


def sealing_generation(root, config_pin: str = "", now: datetime | None = None) -> Generation:
    """The generation a release built now is sealed to: of the kept chain, verified from the
    configured pin (the hosted one when none is set) each time, not from the file's own pin.
    Raises, saying to sync, when there is no kept chain or it is a rotation behind."""
    now = now or datetime.now(timezone.utc)
    state = _read(root)
    if state is None:
        raise ProjectError("per-camera encryption needs keykeeper's keys: run `openmv-ota "
                           "project keys keykeeper sync` first")
    try:
        gens = _from_anchor(state["chain"], config_pin or HOSTED_KEYKEEPER_PIN, state["pin"])
        gen = current(gens, now)
    except KeykeeperError as e:
        raise _kept_before_digests(root) or ProjectError("%s: %s" % (path_for(root), e)) from None
    if gen is gens[-1]:
        raise ProjectError("keykeeper has rotated since this project last synced (no next "
                           "generation is announced): run `openmv-ota project keys keykeeper sync`")
    return gen
