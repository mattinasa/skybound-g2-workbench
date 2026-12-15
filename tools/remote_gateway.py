"""Loopback-only, password-protected gateway for temporary HTTPS demos.

The tunnel must target this gateway, never the unprotected application port.
Credentials are loaded from an ignored local JSON file, never command arguments.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hmac
import http.client
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


def build_handler(username: str, password: str, upstream_port: int):
    expected = (username + ":" + password).encode("utf-8")

    class Gateway(BaseHTTPRequestHandler):
        server_version = "SkyBoundRemote/1"

        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def reply(self, status, body, challenge=False):
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if challenge:
                self.send_header("WWW-Authenticate", 'Basic realm="SkyBound demo", charset="UTF-8"')
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def proxy(self):
            # localhost.run supplies this header. Refuse plaintext public access
            # before issuing a password challenge. Local loopback remains usable.
            if self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "http":
                self.reply(403, b"Use the HTTPS address for this demo.\n")
                return
            try:
                scheme, value = self.headers.get("Authorization", "").split(" ", 1)
                supplied = base64.b64decode(value, validate=True) if scheme.lower() == "basic" else b""
            except (ValueError, TypeError):
                supplied = b""
            if not hmac.compare_digest(supplied, expected):
                self.reply(401, b"Authentication required.\n", challenge=True)
                return
            if not self.path.startswith("/") or self.path.startswith("//"):
                self.reply(400, b"Invalid request target.\n")
                return
            if self.command not in ("GET", "HEAD", "POST"):
                self.reply(405, b"Method not allowed.\n")
                return
            if self.command == "POST":
                origin = self.headers.get("Origin")
                host = self.headers.get("Host", "")
                try:
                    origin_host = urlsplit(origin).netloc if origin else None
                except ValueError:
                    self.reply(403, b"Invalid Origin.\n")
                    return
                if ((origin and origin_host != host)
                        or self.headers.get("Sec-Fetch-Site") == "cross-site"):
                    self.reply(403, b"Cross-site request rejected.\n")
                    return
                if self.path.split("?", 1)[0] != "/api/chat_simulate":
                    self.reply(404, b"Not found.\n")
                    return
            if self.headers.get("Transfer-Encoding"):
                self.reply(400, b"Transfer-Encoding is not supported.\n")
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.reply(400, b"Invalid Content-Length.\n")
                return
            if not 0 <= length <= 262144:
                self.reply(413, b"Request body too large.\n")
                return
            body = self.rfile.read(length) if length else None
            if body is not None and len(body) != length:
                self.reply(400, b"Incomplete request.\n")
                return
            connection = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=900)
            response_started = False
            try:
                headers = {"Accept-Encoding": self.headers.get("Accept-Encoding", "identity")}
                if self.headers.get("Content-Type"):
                    headers["Content-Type"] = self.headers["Content-Type"]
                # The applications implement GET, not HEAD. Return GET headers for HEAD.
                connection.request("GET" if self.command == "HEAD" else self.command,
                                   self.path, body=body, headers=headers)
                response = connection.getresponse()
                data = response.read()
                encoding = response.getheader("Content-Encoding")
                ctype = response.getheader("Content-Type", "")
                if (not encoding and len(data) > 1024
                        and "gzip" in headers["Accept-Encoding"]
                        and any(t in ctype for t in ("text/", "javascript", "json", "svg"))):
                    data = gzip.compress(data, compresslevel=6)
                    encoding = "gzip"
                self.send_response(response.status)
                response_started = True
                for key, value in response.getheaders():
                    if key.lower() == "content-type":
                        self.send_header(key, value)
                if encoding:
                    self.send_header("Content-Encoding", encoding)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "private, no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "same-origin")
                self.send_header("X-Frame-Options", "SAMEORIGIN")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)
            except (OSError, http.client.HTTPException):
                if not response_started:
                    try:
                        self.reply(502, b"Local upstream unavailable or request interrupted.\n")
                    except OSError:
                        pass
            finally:
                connection.close()

        do_GET = proxy
        do_HEAD = proxy
        do_POST = proxy
        do_OPTIONS = proxy

        def log_message(self, fmt, *args):
            # Do not log query strings, request bodies or credentials.
            print(f"[gateway] {self.command} {self.path.split('?', 1)[0]}", flush=True)

    return Gateway


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--upstream-port", type=int, default=8080)
    args = parser.parse_args()
    credentials = json.loads(args.credentials.read_text(encoding="utf-8-sig"))
    if not credentials.get("username") or len(credentials.get("password", "")) < 20:
        parser.error("Use a username and a random password of at least 20 characters")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), build_handler(
        credentials["username"], credentials["password"], args.upstream_port))
    print(f"[gateway] 127.0.0.1:{args.port} -> 127.0.0.1:{args.upstream_port}; authentication required", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
