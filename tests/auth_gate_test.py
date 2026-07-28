#!/usr/bin/env python3
"""Regression for serve.py's request auth gate. Mutating/actuating routes
(incl. /clear e-stop release) must require a token when one is configured or
when bound remotely; read-only routes and /estop (activate) stay open."""
import os, sys, importlib.util

spec = importlib.util.spec_from_file_location(
    "serve", os.path.join(os.path.dirname(__file__), "..", "serve.py"))
serve = importlib.util.module_from_spec(spec); spec.loader.exec_module(serve)


def req(path, token=None, sec_fetch_site=None, origin=None, host="x"):
    hdr = f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
    if token is not None:
        hdr += f"X-Arm-Token: {token}\r\n"
    if sec_fetch_site is not None:
        hdr += f"Sec-Fetch-Site: {sec_fetch_site}\r\n"
    if origin is not None:
        hdr += f"Origin: {origin}\r\n"
    return (hdr + "\r\n").encode()


def run():
    fail = 0
    def chk(name, cond):
        nonlocal fail
        print(("PASS " if cond else "FAIL ") + name)
        if not cond: fail = 1

    # Read-only + safety-activate stay open in every config.
    serve.TOKEN, serve.IS_REMOTE = None, False
    chk("read-only /state open", serve.authorized(req("/state")))
    chk("/estop (activate) open even remote+notoken",
        (setattr(serve, "IS_REMOTE", True) or serve.authorized(req("/estop"))))
    serve.IS_REMOTE = False

    # Token configured: mutating routes require the exact token.
    serve.TOKEN, serve.IS_REMOTE = "secret123", False
    chk("/clear with correct token -> allow", serve.authorized(req("/clear", "secret123")))
    chk("/clear with wrong token -> deny", not serve.authorized(req("/clear", "nope")))
    chk("/clear with no token -> deny", not serve.authorized(req("/clear")))
    chk("/pose with correct token -> allow", serve.authorized(req("/pose?p1=1", "secret123")))

    # No token, loopback: local trust (mutating allowed).
    serve.TOKEN, serve.IS_REMOTE = None, False
    chk("/clear loopback no-token -> allow (local trust)", serve.authorized(req("/clear")))

    # No token, remote: fail closed on mutating routes.
    serve.TOKEN, serve.IS_REMOTE = None, True
    chk("/clear remote no-token -> DENY (fail closed)", not serve.authorized(req("/clear")))
    chk("/program remote no-token -> DENY", not serve.authorized(req("/program?name=x")))
    chk("/state remote no-token -> allow (read-only)", serve.authorized(req("/state")))

    # H1 CSRF guard: a browser cross-origin drive-by must be refused on mutating
    # routes even in the trusting loopback-no-token config.
    serve.TOKEN, serve.IS_REMOTE = None, False
    chk("/pose cross-site Sec-Fetch -> DENY (drive-by)",
        not serve.authorized(req("/pose?p1=880", sec_fetch_site="cross-site")))
    chk("/pose same-origin Sec-Fetch -> allow (viewer)",
        serve.authorized(req("/pose?p1=880", sec_fetch_site="same-origin")))
    chk("/pose Sec-Fetch none (user-typed URL) -> allow",
        serve.authorized(req("/pose?p1=880", sec_fetch_site="none")))
    chk("/pose no-SecFetch Origin!=Host -> DENY (old-browser fallback)",
        not serve.authorized(req("/pose?p1=880", origin="http://evil.example", host="127.0.0.1:7071")))
    chk("/pose no-SecFetch Origin==Host -> allow",
        serve.authorized(req("/pose?p1=880", origin="http://127.0.0.1:7071", host="127.0.0.1:7071")))
    chk("/pose plain curl (no browser headers) -> allow (loopback)",
        serve.authorized(req("/pose?p1=880")))
    chk("/estop cross-site -> allow (safety activate never gated)",
        serve.authorized(req("/estop", sec_fetch_site="cross-site")))
    # Even a correct token can't rescue a cross-site browser request (custom
    # header can't be attached cross-origin without a preflight we deny anyway).
    serve.TOKEN, serve.IS_REMOTE = "secret123", True
    chk("/clear cross-site WITH token -> DENY (CSRF outranks token)",
        not serve.authorized(req("/clear", "secret123", sec_fetch_site="cross-site")))
    chk("/clear same-origin WITH token -> allow",
        serve.authorized(req("/clear", "secret123", sec_fetch_site="same-origin")))

    print("ALL PASS" if fail == 0 else "FAILURES")
    return fail


if __name__ == "__main__":
    sys.exit(run())
