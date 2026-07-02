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
import os, socket, subprocess, sys, threading, hmac

BIND = os.environ.get("ARMSIM_BIND", "127.0.0.1")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 7071
HANDLER = "/tmp/armsim_handler"
REQ_FILE = "/tmp/armsim_req.txt"
REQ_LOCK = threading.Lock()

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


def req_meta(data):
    """(plain_path, provided_token) from the raw request bytes."""
    try:
        head = data.split(b"\r\n\r\n", 1)[0]
        lines = head.split(b"\r\n")
        target = lines[0].split(b" ")[1] if lines and len(lines[0].split(b" ")) >= 2 else b"/"
        plain = target.split(b"?", 1)[0].decode("latin-1")
        tok = None
        for h in lines[1:]:
            if h.lower().startswith(b"x-arm-token:"):
                tok = h.split(b":", 1)[1].strip().decode("latin-1")
                break
        return plain, tok
    except Exception:
        return "/", None


def authorized(data):
    plain, provided = req_meta(data)
    if plain not in MUTATING:
        return True  # read-only + /estop (activate) are open
    if TOKEN:
        return provided is not None and hmac.compare_digest(provided, TOKEN)
    # No token configured: allow only loopback-local callers; a remotely-bound
    # arm with no auth on actuation is refused rather than left open.
    return not IS_REMOTE


def handle(conn):
    try:
        data = conn.recv(16384)
        if not data:
            return
        if not authorized(data):
            conn.sendall(_UNAUTH)
            return
        with REQ_LOCK:
            with open(REQ_FILE, "wb") as fh:
                fh.write(data)
            r = subprocess.run([HANDLER], capture_output=True, timeout=30)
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
