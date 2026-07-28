#!/usr/bin/env python3
"""
armsim TCP serve loop -- minimal pattern mirroring stdlib/http_server.rail.
Per request: write raw bytes to /tmp/armsim_req.txt, exec the compiled Rail
handler at /tmp/armsim_handler, stream stdout back to the client.

Security:
  * Binds 127.0.0.1 by default. Set ARMSIM_BIND=0.0.0.0 (or a Tailscale IP)
    to expose it -- but then a token is REQUIRED (see below).
  * Mutating/actuating routes (move the arm, load poses, run programs, RELEASE
    the e-stop) require a shared secret X-Arm-Token when a token is configured
    OR when the server is bound to a non-loopback address. Token source:
    ARMSIM_TOKEN env, else ~/.fleet/arm_token. Bound remotely with no token ->
    mutating routes are refused (fail closed) rather than left open.
  * /estop (ACTIVATE the safety stop) is intentionally NOT gated -- triggering
    a stop must never require a credential. /clear (RELEASE) IS gated.

Usage:  python3 serve.py [port]
"""
import os, socket, subprocess, sys, threading, hmac, tempfile, contextlib

BIND = os.environ.get("ARMSIM_BIND", "127.0.0.1")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 7071
HANDLER = "/tmp/armsim_handler"
# H2: the handler now takes its request path from ARMSIM_REQ (a per-request temp
# file), so we no longer serialize every request behind a single shared req file.
# MUTATE_LOCK is held ONLY for chain/state-mutating routes (the MUTATING set), to
# prevent two concurrent mutations from forking the attestation chain. /estop and
# read-only routes run lock-free, so an e-stop never waits behind a slow in-flight
# mutation (e.g. /anchor). Chain-fork risk on a lock-free /estop that lands exactly
# during a mutation is accepted: a fast physical HALT outranks chain linearity.
MUTATE_LOCK = threading.Lock()

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
IS_REMOTE = BIND not in LOOPBACK

# Routes that actuate the arm or release the safety latch.
MUTATING = {
    "/pose", "/reach", "/nozzle", "/suction", "/home",
    "/poses/save", "/poses/load", "/poses/delete",
    "/clear", "/program", "/program/stop", "/attest_observed",
}

_UNAUTH = (
    b"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\n"
    b"Connection: close\r\n\r\n{\"ok\":false,\"reason\":\"missing or invalid X-Arm-Token\"}"
)


def load_token():
    t = os.environ.get("ARMSIM_TOKEN")
    if t:
        return t.strip()
    p = os.path.expanduser("~/.fleet/arm_token")
    if os.path.exists(p):
        s = open(p).read().strip()
        if s:
            return s
    return None


TOKEN = load_token()


def _hdr(lines, name):
    """First value of header `name` (bytes, lowercased key), or None."""
    pfx = name + b":"
    for h in lines:
        if h.lower().startswith(pfx):
            return h.split(b":", 1)[1].strip().decode("latin-1")
    return None


def req_meta(data):
    """(plain_path, token, sec_fetch_site, origin, host) from raw request bytes."""
    try:
        head = data.split(b"\r\n\r\n", 1)[0]
        lines = head.split(b"\r\n")
        target = lines[0].split(b" ")[1] if lines and len(lines[0].split(b" ")) >= 2 else b"/"
        plain = target.split(b"?", 1)[0].decode("latin-1")
        rest = lines[1:]
        tok = _hdr(rest, b"x-arm-token")
        sfs = _hdr(rest, b"sec-fetch-site")
        origin = _hdr(rest, b"origin")
        host = _hdr(rest, b"host")
        return plain, tok, sfs, origin, host
    except Exception:
        return "/", None, None, None, None


def _netloc(origin):
    i = origin.find("://")
    return origin[i + 3:] if i >= 0 else origin


def _csrf_ok(sfs, origin, host):
    """Block browser cross-origin drive-by on mutating routes (H1), independent
    of the token/loopback logic. A malicious page CANNOT set Sec-Fetch-Site nor
    forge a matching Origin, and cannot attach a custom X-Arm-Token cross-origin
    without a preflight we never grant. Non-browser clients (curl, the program
    runner) send neither header -> allowed here, still subject to the token gate."""
    if sfs is not None:
        # Browser-supplied and unspoofable by page JS. Same-origin = the viewer;
        # none = a direct navigation / user-typed URL. Anything else is cross-site.
        return sfs in ("same-origin", "none")
    if origin is not None:
        # Older browsers without Sec-Fetch: fall back to Origin == Host (works for
        # any bind address, loopback or Tailscale, without a hardcoded allowlist).
        return host is not None and _netloc(origin).lower() == host.lower()
    return True


def authorized(data):
    plain, provided, sfs, origin, host = req_meta(data)
    if plain not in MUTATING:
        return True  # read-only + /estop (activate) are open
    if not _csrf_ok(sfs, origin, host):
        return False  # cross-origin browser drive-by -> refused before any actuation
    if TOKEN:
        return provided is not None and hmac.compare_digest(provided, TOKEN)
    # No token configured: allow only loopback-local callers; a remotely-bound
    # arm with no auth on actuation is refused rather than left open.
    return not IS_REMOTE


def handle(conn):
    reqfile = None
    try:
        data = conn.recv(16384)
        if not data:
            return
        if not authorized(data):
            conn.sendall(_UNAUTH)
            return
        plain = req_meta(data)[0]
        # H2: a PER-REQUEST temp file (not one shared path) means /estop and reads
        # never contend for a lock. We only serialize chain/state mutations so two
        # concurrent moves can't fork the attestation chain.
        fd, reqfile = tempfile.mkstemp(prefix="armsim_req_", dir="/tmp")
        os.write(fd, data)
        os.close(fd)
        env = dict(os.environ, ARMSIM_REQ=reqfile)
        lock = MUTATE_LOCK if plain in MUTATING else contextlib.nullcontext()
        with lock:
            r = subprocess.run([HANDLER], capture_output=True, timeout=30, env=env)
        conn.sendall(r.stdout)
    except Exception as exc:
        body = f"500 armsim error: {exc}".encode()
        conn.sendall(
            b"HTTP/1.1 500 Internal Server Error\r\n"
            b"Content-Type: text/plain\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n\r\n" + body
        )
    finally:
        if reqfile is not None:
            try:
                os.unlink(reqfile)
            except Exception:
                pass
        try:
            conn.close()
        except Exception:
            pass


def main():
    if not os.path.exists(HANDLER):
        print(f"armsim: handler missing at {HANDLER}", file=sys.stderr)
        sys.exit(1)
    if IS_REMOTE and not TOKEN:
        print("armsim: WARNING bound to non-loopback with no ARMSIM_TOKEN -- "
              "mutating routes will be REFUSED. Set ~/.fleet/arm_token to enable.",
              file=sys.stderr)
    elif not TOKEN:
        print("armsim: NOTE loopback-only, no token set -- local callers trusted.",
              file=sys.stderr)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((BIND, PORT))
    s.listen(32)
    print(f"armsim listening on {BIND}:{PORT}", flush=True)
    while True:
        conn, addr = s.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
