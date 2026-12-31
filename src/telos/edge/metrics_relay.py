"""Tiny Prometheus relay: merges several upstream /metrics endpoints behind one listener.

Open5GS binds each network function's metrics server to a loopback address inside its container; running this relay in
the same network namespace (compose ``network_mode: service:5gc``) re-exposes them on one reachable port.
"""

from __future__ import annotations

import argparse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telos.ran.core5g import require_http_url


def make_handler(upstreams: list[str], timeout: float = 2.0) -> type[BaseHTTPRequestHandler]:
    for url in upstreams:
        require_http_url(url)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.split("?")[0] not in ("/metrics", "/"):
                self.send_error(404)
                return
            parts: list[str] = []
            for url in upstreams:
                try:
                    # schemes checked in make_handler
                    with urllib.request.urlopen(url, timeout=timeout) as r:  # nosec B310
                        parts.append(r.read().decode("utf-8", errors="replace"))
                except Exception as exc:
                    parts.append(f"# upstream {url} unavailable: {type(exc).__name__}\n")
            body = "\n".join(parts).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return None

    return Handler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("upstream", nargs="+", help="upstream metrics URLs")
    ap.add_argument("--listen", default="127.0.0.1:9091", help="host:port (loopback by default)")
    a = ap.parse_args(argv)
    host, _, port = a.listen.rpartition(":")
    ThreadingHTTPServer((host or "127.0.0.1", int(port)), make_handler(a.upstream)).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
