"""Firmware-resident recovery -- what runs when no slot is bootable.

This is what the factory image used to be, minus the flash cost. In v1 a device that could not
mount any slot fell back to a permanent golden image whose only job was to run the OTA flow; a
whole image of flash reserved against a rare event, and useless on boards whose ROMFS is a
single erase sector. v2 puts the flow itself in the firmware, where a bad update cannot erase
it, and reserves nothing.

**It is the only thing standing between a device and a bench visit**, so its rules are
different from the update path's:

* It never gives up. There is nothing else to fall back to, so it retries forever, backing off
  so a fleet that comes up against a dead server does not hammer it.
* It assumes nothing is mounted. ``/rom`` is gone or unbootable -- that is why it is running --
  so it uses only frozen modules and the constants stamped into ``_ota_config``.
* It is allowed to be slow. A recovering device is already out of service; a careful retry that
  takes a minute costs nothing next to a wrong one that bricks it.

Each attempt brings up a network, checks in with the server (``POST /api/v1/check``, the
runtime's request reduced to what the firmware knows), and installs the manifest it offers.

The pure logic here (the retry policy, the interface plan, the check-in request and answer) is
host-tested; the device entry that touches ``network`` and the installer is exercised on
hardware, like every other device entry in this tree.

RAM BUDGET: this module runs inside your application, so its memory is your memory. Every
buffer here has a ceiling. Nothing is sized by a file's length, a response body, a length field
off the wire, or a queue that grows while the network is down: reads use bounded windows of a
few KB, anything larger is streamed, and large data is aliased with memoryview/bytearray_at
rather than copied.
"""

try:
    from openmv_log import log
except ImportError:                    # host / tests / a build without logging
    class _NullLog:
        def debug(self, msg, *a):
            pass

        def info(self, msg, *a):
            pass

        def warning(self, msg, *a):
            pass

        def error(self, msg, *a):
            pass

        def critical(self, msg, *a):
            pass

    log = _NullLog()

# Backoff between attempts, seconds. Starts quick -- most recoveries are a transient server or
# a router that had not finished booting -- then stretches out so a fleet that comes up against
# a genuinely dead server settles into a slow poll rather than a stampede. It CAPS rather than
# growing forever: a device that has been down for a day should still notice the fix within
# minutes of it landing, because by then someone is waiting for it.
BACKOFF_S = (5, 15, 60, 300, 900)


def backoff_for(attempt):
    """Seconds to wait before attempt number ``attempt`` (0-based)."""
    if attempt < 0:
        attempt = 0
    return BACKOFF_S[attempt] if attempt < len(BACKOFF_S) else BACKOFF_S[-1]


def interface_plan(settings, has_wifi, has_eth):
    """The interfaces to try, in order, from the parsed settings and what the board HAS.

    Returns a list of ``"wifi"``/``"eth"``, possibly empty. Two judgements are baked in:

    * **The configured interface goes first, but is not the only one tried.** A device whose
      stored credentials are stale is exactly the device that is stranded; if it also happens
      to have a cable plugged in, trying that costs one attempt and saves a bench visit.
    * **No settings at all means try wired.** A board on a desk with an Ethernet cable and no
      configuration is the common bench case, and DHCP on it needs nothing from the user."""
    order = []
    if settings:
        order.append(settings["interface"])
    if has_eth and "eth" not in order:
        order.append("eth")               # the zero-configuration option, always worth a try
    if settings and settings["interface"] == "eth" and has_wifi and settings.get("ssid"):
        order.append("wifi")
    return [i for i in order if (i == "wifi" and has_wifi) or (i == "eth" and has_eth)]


# Mirror of openmv_netcfg._OBFUSCATED. Duplicated rather than imported because the frozen
# modules are flat on-device and this file must stay importable on the host for its logic to be
# tested; test_recovery pins the two together, the same way boot.py's marker constants are.
_OBFUSCATED = "enc:"


def should_rewrite_psk(cfg):
    """Whether the stored file holds a plaintext PSK that should be rewritten obfuscated.

    Rewriting rather than deleting: the file is exactly what is needed NEXT time, and silently
    removing someone's configuration is surprising. This gets the hygiene without destroying
    the capability -- and it only writes when there is something to change, so the flash wear
    and the crash window both stay near zero."""
    psk = cfg.get("wifi.psk", "")
    return bool(psk) and not psk.startswith(_OBFUSCATED)


# --- the check-in -------------------------------------------------------------
# Recovery asks the server what to install exactly as the runtime does -- POST /api/v1/check --
# because SERVER_URL is the server, not a manifest: the manifest URL is minted per offer (a
# one-time download token), so there is no fixed URL to install from. The request is the
# runtime's check-in reduced to what a device with no image knows: who it is, from the firmware.

_RESP_MAX = 8 * 1024      # the runtime's check-in reply cap (openmv_ota._RESP_MAX)
_ANSWER_COST = 12 * 1024  # the heap it may take parsed (openmv_ota._ANSWER_COST)


def checkin_request(cfg, host, port, board_id, platform, uid, sign=None):
    """The check-in POST, head and body, from the firmware's own constants. There is no image,
    so nothing is installed: payload version 0 (any release is newer), no slots, and
    ``fallback_reason`` says why, which puts a recovering camera on the fleet view. ``stub`` is
    the boot stub boot.py found in its install record (``cfg.last_stub``), as the runtime's
    check-in sends it: a release that needs a newer stub (``min_stub``) is offered only on it.

    ``sign(body)`` gives the body's ``X-OMV-Signature`` value, or None. Only a signed check-in is
    the camera itself to the server (a fleet row -- the recovery on the fleet view); an unsigned
    one still gets the update offer, which is what recovery needs first.

    ``device_id`` is ``omv.board_id()`` or, on the Alif, whose ``board_id()`` is empty, the same
    id rebuilt from ``machine.unique_id()`` (see ``openmv_ota._board_id_fallback``). Anything else
    sends ``""``, which the server refuses with a 422: loud, and logged by the retry loop.

    HTTP/1.0 like the runtime's check-in, so no proxy may chunk the reply."""
    import json
    if not board_id and platform == "alif" and uid and len(uid) <= 12:
        board_id = (bytes(uid) + bytes(12 - len(uid))).hex().upper()
    pid = getattr(cfg, "PRODUCT_ID", 0)
    last = getattr(cfg, "last_stub", None)
    body = json.dumps({"stub": {"version": int(last[0]), "reason": int(last[1])} if last else None,
                       "device_id": board_id or "", "product_id": pid,
                       "account_id": getattr(cfg, "ACCOUNT_ID", ""),
                       "board": getattr(cfg, "BOARD", None), "payload_version": 0,
                       "orders_by_seq": pid == 0, "fallback_reason": "recovery"}).encode()
    sig = sign(body) if sign is not None else None
    if port != 443:
        host = "%s:%d" % (host, port)
    return ("POST /api/v1/check HTTP/1.0\r\nHost: %s\r\nContent-Type: application/json\r\n"
            "%sContent-Length: %d\r\n\r\n" % (host, "X-OMV-Signature: %s\r\n" % sig if sig else "",
                                                len(body))).encode() + body


_MONTHS = (b"jan", b"feb", b"mar", b"apr", b"may", b"jun",
           b"jul", b"aug", b"sep", b"oct", b"nov", b"dec")


def http_date(value):
    """Unix seconds from an HTTP ``Date`` value (``Sun, 06 Nov 1994 08:49:37 GMT``), or None.
    Recovery's own copy of the runtime's parser (``openmv_ota._parse_http_date``): with no image
    there is no runtime, and the reply's Date is what sets a cold board's clock so its next
    check-in can be signed. Days since 1970 by H. Hinnant's algorithm, as there."""
    if isinstance(value, str):
        value = value.encode()
    parts = (value or b"").strip().split()
    if len(parts) != 6 or parts[5].upper() != b"GMT":
        return None
    try:
        d, y = int(parts[1]), int(parts[3])
        m = _MONTHS.index(parts[2].lower()) + 1
        hh, mm, ss = (int(x) for x in parts[4].split(b":"))
    except ValueError:
        return None
    if not (1 <= d <= 31 and 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 60):
        return None
    y -= m <= 2
    era = y // 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    days = era * 146097 + yoe * 365 + yoe // 4 - yoe // 100 + doy - 719468
    return days * 86400 + hh * 3600 + mm * 60 + ss


def _json_cost(b):
    """The heap ``json.loads`` may take, in bytes, to parse ``b``, never less than it takes
    (measured on MicroPython: test_installer). Each value is a slot in its container, each
    string and number an object and its bytes, each container an object, and the parser's
    buffer grows to the longest string or number. A cap on bytes and not on values: 455
    strings of 16 characters, 8 KB sent, are few values and take 24 KB parsed.
    The runtime's ``openmv_ota._json_cost``, duplicated rather than imported because recovery
    runs when the runtime is the thing that is broken."""
    n = 128                                          # the parser's own state
    top = 0                                          # the longest string or number
    run = 0                                          # the number being read, so far
    i = 0
    end = len(b)
    while i < end:
        c = b[i]
        i += 1
        if 48 <= c <= 57 or c == 45 or c == 46 or (run and (c == 43 or c == 69 or c == 101)):
            run += 1                                 # a digit, '-', '.', or '+' 'e' 'E' in one
            continue
        if run:                                      # a number ended: its object and its slot
            n += 32 + (run + 15) // 16 * 16
            top = run if run > top else top
            run = 0
        if c == 34:                                  # '"': one string, skipped to its close
            k = i
            while i < end:                           # unterminated: the parser refuses it
                c = b[i]
                i += 1
                if c == 34:                          # an unescaped quote ends it
                    break
                if c == 92 and i < end:
                    # the parser takes the byte after a `\` as the escape, and four more after
                    # `\u`, whatever they are: a quote among them does not end the string
                    i += 1 + 4 * (b[i] == 117)
            k = i - k                                # its bytes and its close, never fewer
            n += 32 + (k + 15) // 16 * 16
            top = k if k > top else top
        elif c == 91 or c == 123:                    # '[' '{': a container and its slot
            n += 48
        elif c == 116 or c == 102 or c == 110:       # 't' 'f' 'n': a slot
            n += 16
    if run:
        n += 32 + (run + 15) // 16 * 16
        top = run if run > top else top
    return n + (top + 15) // 16 * 32                 # the parser's buffer, grown to the longest


def _answer(raw):
    """The check-in answer, parsed. It is unsigned, and the parser builds an object for each
    bracket and each value: an answer that would take more heap than a real one is refused,
    as the runtime refuses it."""
    import json
    if raw.count(b"[") + raw.count(b"{") > 64 or _json_cost(raw) > _ANSWER_COST:
        raise OSError("check-in answer nests too deep or takes too much heap")
    resp = json.loads(raw)
    if not isinstance(resp, dict):
        raise OSError("check-in answer is not an object")
    return resp


def offered(code, raw):
    """The manifest URL the server offers, or ``None`` when it has nothing for this device (a
    429 is the server pacing a crowd: nothing, for now). Any other status is a refusal and
    raises, so the retry loop logs it and backs off."""
    if code == 429:
        return None
    if code != 200:
        raise OSError("check-in refused: HTTP %d" % code)
    resp = _answer(raw)
    url = resp.get("manifest_url") if resp.get("update") else None
    # an https URL and nothing else, as in the runtime's _offer: the reply is unsigned, and
    # a path would send the installer to a file on the camera
    return url if isinstance(url, str) and url.startswith("https://") else None


def offered_lockbox(raw):
    """The lockbox (hex) that came with an offer, or ``None``: an update encrypted for each
    camera is opened with it (see the installer's ``_lockbox_key``). Read only after
    :func:`offered` has found an offer in the same answer."""
    return _answer(raw).get("lockbox")


# --- device entry -----------------------------------------------------------
# Touches network/vfs/machine and the frozen installer; exercised on hardware.

def _uid():  # pragma: no cover  (device)  # hil-residual-fn: recovery has NO HIL scenario yet -- reaching it needs a board with both slots deliberately unbootable, which the catalog cannot do without a reflash step; it lands with the recovery bench work
    import machine
    try:
        return machine.unique_id()  # hil-residual: bare return of the hardware UID
    except AttributeError:  # hil-residual: no unique_id on this port (every real board has one)
        return b"openmv"  # hil-residual: constant fallback so obfuscation still round-trips


def _read_settings():  # pragma: no cover  (device)  # hil-residual-fn: see _uid -- no recovery scenario on the bench yet; the parsing this wraps is host-tested in test_netcfg
    """The stored settings, or ``None``. Never raises: a missing or unreadable file is the
    normal case on a board that has never been configured."""
    import openmv_netcfg as netcfg

    for path in (netcfg.PATH, netcfg.BACKUP):
        try:
            with open(path) as f:
                text = f.read(netcfg.MAX_BYTES)  # ram-ok: bounded by MAX_BYTES, not the file
        except OSError:  # hil-residual: no credentials file (the unconfigured case)
            continue  # hil-residual: try the backup copy
        cfg = netcfg.parse(text)
        log.info("recovery: read network settings")
        return cfg, netcfg.settings(cfg, _uid())  # hil-residual: bare return of the parsed pair
    log.warning("recovery: no network settings on /flash")
    return {}, None  # hil-residual: bare return (unconfigured -> wired DHCP is still tried)


def _rewrite_psk(cfg):  # pragma: no cover  (device)  # hil-residual-fn: see _uid -- no recovery scenario yet; the decision to rewrite and the obfuscation are host-tested
    """Store the PSK obfuscated, writing the BACKUP first so a crash costs one copy not both."""
    import openmv_netcfg as netcfg

    cfg = dict(cfg)
    cfg["wifi.psk"] = netcfg.obfuscate(cfg["wifi.psk"], _uid())
    text = netcfg.render(cfg)
    for path in (netcfg.BACKUP, netcfg.PATH):
        try:
            with open(path, "w") as f:
                f.write(text)
        except OSError as e:  # hil-residual: /flash is not writable (corrupt FAT); recovery continues regardless
            log.warning("recovery: could not rewrite %s (%r)" % (path, e))
            return  # hil-residual: bail out, leaving the plaintext -- never fatal
    log.info("recovery: stored the network password obfuscated")


def _bring_up(kind, settings, static=False):  # pragma: no cover  (device)  # hil-residual-fn: see _uid -- no recovery scenario yet; the interface ORDER it is handed is host-tested in test_recovery
    """Bring up one interface and wait for an address. Returns True when it is up.

    ``static`` says whether the stored IPv4 settings apply to THIS interface. Credentials
    always travel (wifi cannot associate without them); the static address does not, because
    an address written for the wired network is wrong on the wireless one and would strand a
    device that had a perfectly good DHCP server waiting for it."""
    import time

    import network
    if kind == "eth":
        nic = network.LAN()
        nic.active(True)
    else:
        import openmv_netcfg
        nic = join_wifi(network, settings["ssid"], settings["psk"], openmv_netcfg)
    if static and settings and settings.get("ipv4") == "static":
        nic.ifconfig((settings["address"], settings["netmask"],
                      settings["gateway"], settings["gateway"]))
    for _ in range(300):                     # ~30 s; a cold router can be slow to hand out a lease
        if nic.isconnected():
            log.info("recovery: %s up" % kind)
            return True  # hil-residual: bare return once the link is up
        time.sleep_ms(100)
    log.warning("recovery: %s did not come up" % kind)
    return False  # hil-residual: bare return (this interface failed; the caller tries the next)


def join_wifi(network, ssid, psk, netcfg):
    """Start joining ``ssid`` and return the interface: ``network.WLAN``, or ``network.WINC`` on
    the boards that reach Wi-Fi through the WINC1500 shield (the H7 Plus). CONSTRUCTED, not
    reused: this is what resets a wedged chip (see openmv_ota.run's recover hook).

    The WINC's connect() blocks until it has joined and raises when it cannot, with the key in
    the message: log without the exception and return the interface unjoined, so the caller's
    wait gives up on it like on a WLAN that never joined."""
    if has_wlan(network):
        return netcfg.join_wlan(network, ssid, psk, log.warning)
    nic = network.WINC()
    try:
        nic.connect(ssid, key=psk or None)   # None: an open network
    except OSError:
        log.warning("recovery: wifi join failed")
    return nic


def has_wlan(network):
    """Whether the board's Wi-Fi is ``network.WLAN`` (else it is the WINC1500's ``WINC``)."""
    return hasattr(network, "WLAN")


def has_wifi(network):
    """Whether the board has Wi-Fi at all: ``WLAN``, or the WINC1500 shield's ``WINC``."""
    return has_wlan(network) or hasattr(network, "WINC")


def run(cfg):  # pragma: no cover  (device: the whole point is that nothing else is running)  # hil-residual-fn: see _uid -- no recovery scenario yet; the retry policy is host-tested
    """Recover a device with no bootable slot. **Never returns** -- it installs and reboots, or
    keeps trying.

    Called from ``boot.py`` when every slot was rejected. There is no fallback below this, so
    an exception anywhere in here would leave a board that only a bench can fix; every step is
    therefore wrapped, and the loop simply goes round again."""
    import time

    log.error("recovery: no bootable slot -- entering firmware-resident recovery")
    if not getattr(cfg, "SERVER_URL", ""):
        # Nothing to recover FROM. Say so loudly and stop rather than spinning: this is a build
        # mistake (no server_url in the project config), and no amount of retrying fixes it.
        log.critical("recovery: no SERVER_URL stamped in the firmware -- cannot recover")
        return  # hil-residual: terminal build-misconfiguration path (inject-only)

    attempt = 0
    while True:
        try:
            stored, settings = _read_settings()
            if should_rewrite_psk(stored):
                _rewrite_psk(stored)
            order = interface_plan(settings, _has(cfg, "wifi"), _has(cfg, "eth"))
            for kind in order:
                # Credentials always travel; the STATIC ADDRESS only applies to the interface
                # it was written for. Passing None for a fallback wifi attempt was the earlier
                # shape and it crashed on settings["ssid"] -- wifi cannot associate without
                # credentials, so the thing to withhold is the address, not the whole config.
                if not _bring_up(kind, settings, static=(kind == settings_kind(settings))):
                    continue
                log.info("recovery: checking in with %s" % cfg.SERVER_URL)
                _install(cfg)                # reboots when it installs
                break                        # the server answered: nothing yet, wait and ask again
            if not order:
                log.error("recovery: no usable interface")
        except Exception as e:  # hil-residual: recovery must never die -- there is nothing below it
            log.error("recovery: attempt failed (%r)" % e)
        wait = backoff_for(attempt)
        attempt += 1
        log.info("recovery: retrying in %ds" % wait)
        time.sleep(wait)


def settings_kind(settings):
    """The interface the stored settings describe, or ``None``. Used so a fallback interface is
    brought up with DHCP rather than with credentials meant for a different one."""
    return settings["interface"] if settings else None


def _has(cfg, kind):  # pragma: no cover  (device)  # hil-residual-fn: see _uid -- a capability probe, and no recovery scenario yet
    """Whether this board has an interface of ``kind``. Read from the firmware rather than
    guessed, so a board without WiFi does not spend attempts on it."""
    import network
    if kind == "eth":
        return hasattr(network, "LAN")  # hil-residual: bare capability probe
    return has_wifi(network)  # hil-residual: bare capability probe


def _signer():  # pragma: no cover  (device)  # hil-residual-fn: see _uid -- no recovery scenario in the bench catalog; checked by hand on a board with both slots erased
    """A function signing a check-in body with the camera's identity key, or None with no
    trusted clock (or no keys). A cold board's clock is tried against NTP first -- recovery may
    be slow, and a signed check-in is what puts a recovering camera on the fleet view; failing
    that the reply's Date sets it (_set_clock) and the next attempt signs.

    NTP is asked again on every attempt until a verified server has given the time, and not only
    while the clock is untrusted: NTP is anyone's on the path, and a clock it set years ahead
    reads as trusted while it fails the check-in's TLS (no certificate is valid in 2036), so the
    Date that would correct it never arrives."""
    try:
        import openmv_rtc
        if openmv_rtc.source() != "server":
            openmv_rtc.sync()
        if not openmv_rtc.trusted():
            log.info("recovery: no trusted clock yet; this check-in goes unsigned")
            return None
        from openmv_se import trust
        ts = int(openmv_rtc.now())
    except Exception:  # hil-residual: a firmware without the clock or key modules (the M4) sends unsigned
        return None
    log.info("recovery: signing the check-in")
    return lambda body: trust.checkin_signature(body, ts)


def _set_clock(value, verified):  # pragma: no cover  (device)  # hil-residual-fn: see _signer
    """Set the clock from the server's ``Date``. Where the check-in's TLS ``verified`` the
    server the time is authenticated; where it did not, it only moves the clock forward.
    Never raises: the clock only lets the next check-in be signed."""
    unix = http_date(value)
    if unix is None:
        return
    try:
        import openmv_rtc
        openmv_rtc.server_time(unix, verified)
    except Exception:  # hil-residual: no clock module on this firmware
        pass


def _install(cfg):  # pragma: no cover  (device)  # hil-residual-fn: see _uid -- the request and the answer are host-tested; the connection is the installer's own _connect/_Reader, witnessed by every install scenario
    """Check in with the build-stamped server and install what it offers (which reboots).
    Returns when it offers nothing; raises when it refuses or cannot be reached."""
    import socket
    import ssl
    import sys

    import openmv_installer as inst
    try:
        import omv
        bid = omv.board_id()
    except (ImportError, AttributeError):
        bid = ""
    ca = getattr(cfg, "CA_PEM", b"")
    host, port, _ = inst._parse_url(cfg.SERVER_URL)
    sign = _signer()
    anchors = inst._tls_anchors(ca, cfg)
    sock = inst._connect(host, port, anchors, socket, ssl)
    try:
        sock.write(checkin_request(cfg, host, port, bid, sys.platform, _uid(), sign))
        sock.setblocking(False)                # the installer's reader polls (see _open)
        reader = inst._Reader(sock.readinto)
        code, headers = inst._read_response(reader)
        raw = inst._read_all(inst._make_body(reader, headers), _RESP_MAX)  # ram-ok: capped at _RESP_MAX
    finally:
        sock.close()
    _set_clock(headers.get(b"date"), bool(anchors))
    url = offered(code, raw)
    if not url:
        log.info("recovery: no update offered")
        return
    log.info("recovery: update offered")
    inst.run(url, ca, cfg, offered_lockbox(raw))
