#!/usr/bin/env python3
"""Upload receiver for a laptop or server.

Run this file on the machine that should receive the screenshots. It needs
only Python 3.8 or newer and no other part of this project:

    python3 receiver.py --dir ~/ScreenTimeline --port 8765 --token-file token.txt

Then add an "http" destination on the phone with the URL
``http://<this machine>:8765`` and the same token. Every upload is checked
against its SHA-256 before it is moved into place, so a broken transfer can
never leave a damaged file behind.

Requests
    PUT  /<session id>/<relative path>   store one file (POST works as well)
    GET  /health                         check reachability and the token

Use ``--cert`` and ``--key`` to serve HTTPS when the phone connects over a
network you do not control. Without TLS the token travels in clear text.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import ssl
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

SAFE_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DEFAULT_MAX_BYTES = 2 * 1024 * 1024 * 1024
MIN_TOKEN_LENGTH = 16
# A connection that sends nothing for this long is dead: a phone that lost
# its Wi-Fi mid-upload must not hold a thread and a temp file for ever.
IDLE_TIMEOUT_S = 120


def split_path(raw_path: str) -> list[str] | None:
    """Decode and validate a request path. Returns None for anything unsafe."""
    parts = [unquote(part) for part in urlsplit(raw_path).path.split("/") if part]
    if not 2 <= len(parts) <= 6:
        return None
    for part in parts:
        if not SAFE_PART.match(part) or part in (".", "..") or part.endswith(".partial"):
            return None
    return parts


class Receiver(BaseHTTPRequestHandler):
    server_version = "screen-timeline-receiver/1"
    protocol_version = "HTTP/1.1"
    timeout = IDLE_TIMEOUT_S
    root: Path = Path(".")
    token: str = ""
    max_bytes: int = DEFAULT_MAX_BYTES
    quiet: bool = False
    _log_lock = threading.Lock()

    def log_message(self, format: str, *args: object) -> None:
        if not self.quiet:
            with self._log_lock:
                sys.stderr.write("%s %s\n" % (self.log_date_time_string(), format % args))

    def _reply(self, status: int, payload: dict[str, object], close: bool = False) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        supplied = header[7:] if header.startswith("Bearer ") else ""
        return hmac.compare_digest(supplied.encode("utf-8"), self.token.encode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802 - name required by http.server
        if not self._authorized():
            self._reply(401, {"ok": False, "error": "missing or wrong token"})
            return
        if urlsplit(self.path).path.rstrip("/") == "/health":
            self._reply(200, {"ok": True, "service": "screen-timeline-receiver"})
        else:
            self._reply(404, {"ok": False, "error": "not found"})

    def do_PUT(self) -> None:  # noqa: N802
        self._store()

    def do_POST(self) -> None:  # noqa: N802
        self._store()

    def _store(self) -> None:
        if not self._authorized():
            self._reply(401, {"ok": False, "error": "missing or wrong token"}, close=True)
            return
        parts = split_path(self.path)
        if parts is None:
            self._reply(400, {"ok": False, "error": "path must be <session>/<file> with plain names"}, close=True)
            return
        length_header = self.headers.get("Content-Length", "")
        if not length_header.isdigit():
            self._reply(411, {"ok": False, "error": "Content-Length is required"}, close=True)
            return
        length = int(length_header)
        if length > self.max_bytes:
            self._reply(413, {"ok": False, "error": f"larger than the limit of {self.max_bytes} bytes"}, close=True)
            return
        expected = self.headers.get("X-Content-SHA256", "").strip().lower()
        if not expected:
            # Without a digest the transfer cannot be checked, and a damaged
            # file would be moved into place as if it were confirmed. The
            # sender this receiver is built for always sends the header.
            self._reply(400, {"ok": False, "error": "X-Content-SHA256 is required"}, close=True)
            return
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            self._reply(400, {"ok": False, "error": "X-Content-SHA256 is not a SHA-256 hex digest"}, close=True)
            return

        target = self.root.joinpath(*parts)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            handle = tempfile.NamedTemporaryFile(
                dir=str(target.parent), prefix=f".{target.name}.", suffix=".partial", delete=False
            )
        except OSError as error:
            self._reply(507, {"ok": False, "error": f"cannot write here: {error}"}, close=True)
            return
        digest = hashlib.sha256()
        remaining = length
        try:
            with handle:
                while remaining > 0:
                    block = self.rfile.read(min(remaining, 1 << 20))
                    if not block:
                        break
                    handle.write(block)
                    digest.update(block)
                    remaining -= len(block)
                handle.flush()
                os.fsync(handle.fileno())
            if remaining:
                raise ConnectionError("the upload ended early")
            actual = digest.hexdigest()
            if expected and actual != expected:
                os.unlink(handle.name)
                self._reply(422, {"ok": False, "error": "checksum mismatch", "sha256": actual})
                return
            os.replace(handle.name, target)
            # The 201 tells the sender the file is confirmed, and the phone
            # then deletes its own copy: the directory entry has to be on
            # the storage before that, or a power cut here loses the file
            # everywhere at once.
            dir_fd = os.open(str(target.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except (OSError, ConnectionError) as error:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
            self._reply(500, {"ok": False, "error": str(error)}, close=True)
            return
        self._reply(201, {"ok": True, "path": "/".join(parts), "bytes": length, "sha256": actual})


def sweep_partials(directory: Path, max_age_s: float = 3600.0) -> int:
    """Delete temporary upload files that an interrupted request left behind."""
    cutoff = time.time() - max_age_s
    removed = 0
    for path in directory.rglob(".*.partial"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def read_token(args: argparse.Namespace) -> str:
    if args.token_file:
        token = Path(args.token_file).expanduser().read_text(encoding="utf-8").strip()
    else:
        token = os.environ.get("SCREEN_TIMELINE_TOKEN", "").strip()
    if len(token) < MIN_TOKEN_LENGTH:
        raise SystemExit(
            f"A token of at least {MIN_TOKEN_LENGTH} characters is required. Put it in a file and pass "
            "--token-file, or set SCREEN_TIMELINE_TOKEN. One way to create it:\n"
            "  python3 -c \"import secrets; print(secrets.token_urlsafe(32))\" > token.txt"
        )
    return token


def make_server(directory: Path, host: str, port: int, token: str, max_bytes: int = DEFAULT_MAX_BYTES,
                cert: str = "", key: str = "", quiet: bool = False) -> ThreadingHTTPServer:
    directory.mkdir(parents=True, exist_ok=True)
    handler = type("ConfiguredReceiver", (Receiver,), {
        "root": directory.resolve(), "token": token, "max_bytes": max_bytes, "quiet": quiet,
    })
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key or None)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Receive screen timeline uploads.")
    parser.add_argument("--dir", required=True, help="folder that receives the session folders")
    parser.add_argument("--host", default="0.0.0.0", help="address to listen on (default: all interfaces)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--token-file", default="", help="file holding the shared token")
    parser.add_argument("--max-mb", type=int, default=DEFAULT_MAX_BYTES // (1024 * 1024), help="largest accepted file")
    parser.add_argument("--cert", default="", help="TLS certificate (PEM) to serve HTTPS")
    parser.add_argument("--key", default="", help="TLS private key (PEM)")
    parser.add_argument("--quiet", action="store_true", help="do not log requests")
    args = parser.parse_args(argv)
    if args.max_mb <= 0:
        parser.error("--max-mb must be a positive number of megabytes")
    token = read_token(args)
    root = Path(args.dir).expanduser()
    stale = sweep_partials(root)
    if stale:
        print(f"Removed {stale} interrupted upload file(s) left by earlier requests.", flush=True)
    server = make_server(
        root, args.host, args.port, token, args.max_mb * 1024 * 1024,
        args.cert, args.key, args.quiet,
    )
    scheme = "https" if args.cert else "http"
    print(f"Receiving into {Path(args.dir).expanduser().resolve()} on {scheme}://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
