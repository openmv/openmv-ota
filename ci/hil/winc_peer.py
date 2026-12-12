"""The node-side peer for the ``winc_sockets`` scenario: what the H7 Plus's WINC1500 talks to.

The scenario's bench app exercises the WINC socket contract the OTA/cloud runtime relies on --
non-blocking connect, ``poll()`` readiness, asyncio over TLS, listen/accept, ``send()`` into
full buffers -- and every one of those needs a peer that behaves a specific way (never reads,
closes after a greeting, dials back). Public services can't do that, so the runner hosts this
one on the node for the run, like the per-run update server (bench_server), on ports no other
bench service uses:

  7000  echo         TCP echo.
  7001  hello_close  writes b"hi" then closes (the EOF latch).
  7002  control      reads "dial <port>\\n" and connects BACK to the address the request came
                     from (the board's listener), sends b"dialback", expects it echoed, then
                     answers b"ok\\n" / b"fail <why>\\n".
  7003  stall        accepts and NEVER reads: the WINC's TX buffers fill, send() must EAGAIN, and
                     poll() must stop reporting WR until the module drains.
  7004  blast        writes 16 KiB on connect and holds: left UNREAD by the board to reproduce the
                     "unread sockets starve the WINC" mechanism (bench 2026-10-18) and its recovery.
  7443  tls_echo     TLS echo on a self-signed cert generated in the run's directory.

Run as a script it IS the peer; the harness drives it through :func:`start` / :func:`stop`.
"""
import asyncio
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import time

PORTS = (7000, 7001, 7002, 7003, 7004, 7443)
HOLD_S = 90
READY = "WINC-PEER-UP"


def _log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


async def _echo(reader, writer):
    try:
        while True:
            data = await reader.read(4096)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception as e:
        _log("echo:", repr(e))
    finally:
        writer.close()


async def _hello_close(reader, writer):
    writer.write(b"hi")
    await writer.drain()
    writer.close()


async def _control(reader, writer):
    peer = writer.get_extra_info("peername")
    try:
        line = (await asyncio.wait_for(reader.readline(), 10)).decode().split()
        if len(line) != 2 or line[0] != "dial":
            writer.write(b"fail bad-request\n")
            await writer.drain()
            return
        ip, port = peer[0], int(line[1])          # dial the BOARD back, where the request came from
        _log("control: dialing back", ip, port)
        try:
            r2, w2 = await asyncio.wait_for(asyncio.open_connection(ip, port), 10)
            w2.write(b"dialback")
            await w2.drain()
            back = await asyncio.wait_for(r2.readexactly(8), 10)
            w2.close()
            writer.write(b"ok\n" if back == b"dialback" else b"fail echo=%r\n" % back)
        except Exception as e:
            writer.write(("fail %r\n" % (e,)).encode())
        await writer.drain()
    except Exception as e:
        _log("control:", repr(e))
    finally:
        writer.close()


async def _stall(reader, writer):
    try:
        await asyncio.sleep(HOLD_S)               # accept, never read
    finally:
        writer.close()


async def _blast(reader, writer):
    try:
        writer.write(b"x" * 16384)
        await writer.drain()
        await asyncio.sleep(HOLD_S)
    except Exception as e:
        _log("blast:", repr(e))
    finally:
        writer.close()


def _ensure_cert(cert="winc-peer-cert.pem", key="winc-peer-key.pem"):
    if not (os.path.exists(cert) and os.path.exists(key)):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3",
                        "-subj", "/CN=winc-peer", "-keyout", key, "-out", cert],
                       check=True, capture_output=True)
    return cert, key


async def _serve(host):
    """Listen on ``host`` only -- the node's bench-LAN address, the one the board dials -- not on
    every interface (the node is on the tailnet too)."""
    cert, key = _ensure_cert()
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    servers = [
        await asyncio.start_server(_echo, host, 7000),
        await asyncio.start_server(_hello_close, host, 7001),
        await asyncio.start_server(_control, host, 7002),
        await asyncio.start_server(_stall, host, 7003),
        await asyncio.start_server(_blast, host, 7004),
        await asyncio.start_server(_echo, host, 7443, ssl=tls),
    ]
    _log(READY, host, "ports", ",".join(str(p) for p in PORTS))
    await asyncio.gather(*(s.serve_forever() for s in servers))


# --- harness side ------------------------------------------------------------------------------

def start(python, log=print, timeout=30):
    """Bring the peer up on this node for the run. Returns a handle for :func:`stop`, carrying
    ``ip`` (the node's LAN address, for the bench app to dial) and the run's directory."""
    import bench_server                            # node_ip(): the same address the OTA server uses
    for p in PORTS:                                # a peer a killed run left behind
        subprocess.run(["fuser", "-k", "%d/tcp" % p], check=False, capture_output=True)
    ip = bench_server.node_ip()
    d = tempfile.mkdtemp(prefix="hil-wincpeer-")
    out = open(os.path.join(d, "peer.log"), "w")
    proc = subprocess.Popen([python, os.path.abspath(__file__), ip], cwd=d, stdout=out, stderr=out)
    handle = {"ip": ip, "dir": d, "procs": [proc]}
    deadline = time.time() + timeout
    while time.time() < deadline:
        with open(os.path.join(d, "peer.log")) as f:
            if READY in f.read():
                log("winc-peer: %s ports %s" % (handle["ip"], ",".join(str(p) for p in PORTS)))
                return handle
        if proc.poll() is not None:
            break
        time.sleep(0.5)
    stop(handle)
    raise RuntimeError("winc peer did not come up (see %s/peer.log)" % d)


def stop(handle):
    if not handle:
        return
    for p in handle.get("procs", []):
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    d = handle.get("dir")
    if d and os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    # start() passes the node's LAN address; run by hand with none, listen on loopback only.
    try:
        asyncio.run(_serve(sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"))
    except KeyboardInterrupt:
        sys.exit(0)
