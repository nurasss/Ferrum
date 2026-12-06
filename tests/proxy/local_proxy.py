"""Local reverse proxy for the Ferrum address scheme check.

Two virtual hosts on one loopback port, routed by the ``Host`` header:

* ``ferrum.nuras.space``       -> static landing placeholder, ``/login`` -> 302
* ``mail.ferrum.nuras.space``  -> streamed proxy to Ferrum (panel, API, SSE)

This is the proxy chosen for the local check (see docs/w0/routing-acceptance.md):
the project ships no reverse-proxy configuration, and loopback-only listening
keeps the check away from the public DNS, the system hosts file and firewall
rules. The production plan uses nginx/Caddy with TLS termination.

Usage:
    python tests/proxy/local_proxy.py --port 18080 --upstream 127.0.0.1:13000
"""

import argparse
import http.client
import os
import socketserver
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

LANDING_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "landing.html")
LANDING_HOST = "ferrum.nuras.space"
MAIL_HOST = "mail.ferrum.nuras.space"
LOGIN_LOCATION = f"https://{MAIL_HOST}/"
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FerrumLocalProxy/1.0"
    sys_version = ""

    upstream = ("127.0.0.1", 13000)

    def log_message(self, fmt, *args):  # noqa: A003 - keep default hook signature
        sys.stderr.write(f"[proxy] {self.command} {self.path} <- {fmt % args}\n")
        sys.stderr.flush()

    def _host(self) -> str:
        return (self.headers.get("Host") or "").split(":")[0].strip().lower()

    def _respond(self, status: int, body: bytes, content_type: str, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _handle_landing(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            with open(LANDING_PATH, "rb") as fh:
                body = fh.read()
            self._respond(200, body, "text/html; charset=utf-8")
        elif path.rstrip("/") == "/login":
            self._respond(
                302,
                b"",
                "text/plain; charset=utf-8",
                extra=(("Location", LOGIN_LOCATION),),
            )
        else:
            self._respond(404, b"not found\n", "text/plain; charset=utf-8")

    def _handle_mail(self):
        host, port = self.upstream
        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in HOP_BY_HOP
        }
        conn = http.client.HTTPConnection(host, port, timeout=3600)
        try:
            conn.request(self.command, self.path, headers=headers)
            resp = conn.getresponse()
        except OSError as exc:
            self._respond(502, f"upstream error: {exc}\n".encode(), "text/plain; charset=utf-8")
            conn.close()
            return

        self.send_response(resp.status)
        for key, value in resp.getheaders():
            if key.lower() in HOP_BY_HOP:
                continue
            self.send_header(key, value)
        # Streamed response (SSE has no Content-Length): delimit by closing.
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            while True:
                # read1 returns whatever has arrived; read(n) would wait for
                # a full n bytes and stall SSE keep-alives and small events.
                chunk = resp.read1(1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            conn.close()

    def _dispatch(self):
        host = self._host()
        if host == LANDING_HOST:
            self._handle_landing()
        elif host == MAIL_HOST:
            self._handle_mail()
        else:
            self._respond(
                404,
                f"unknown host {host!r}; expected {LANDING_HOST} or {MAIL_HOST}\n".encode(),
                "text/plain; charset=utf-8",
            )

    do_GET = _dispatch
    do_HEAD = _dispatch
    do_POST = _dispatch
    do_PUT = _dispatch
    do_DELETE = _dispatch


class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Two-vhost local proxy for the Ferrum address check.")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--upstream", default="127.0.0.1:13000")
    args = parser.parse_args(argv)

    host, _, port = args.upstream.rpartition(":")
    Handler.upstream = (host or "127.0.0.1", int(port))

    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(
        f"proxy on http://{args.bind}:{args.port} | {LANDING_HOST} -> landing | "
        f"{MAIL_HOST} -> {Handler.upstream[0]}:{Handler.upstream[1]}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
