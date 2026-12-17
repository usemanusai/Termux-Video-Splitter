"""Destinations for stored files.

Six kinds are built in:

* ``local``    copy into a folder on the phone (shared storage, SD card)
* ``rclone``   any cloud storage rclone supports (Drive, S3, Dropbox, ...)
* ``ssh``      a laptop or server reachable over SSH, using rsync
* ``http``     a server pipeline that accepts authenticated HTTP uploads
* ``telegram`` a bot posting to a chat, group or channel
* ``email``    SMTP messages with the files attached

Every destination receives ``<session id>/<relative path>``, so the bundle
has the same layout everywhere. A destination reports each file as delivered,
as a temporary failure (retried with backoff) or as a permanent failure.
"""

from __future__ import annotations

import datetime
import email.utils
import http.client
import json
import logging
import mimetypes
import os
import re
import shlex
import shutil
import smtplib
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from .durable import fsync_directory
from .store import Artifact

log = logging.getLogger("screen_timeline.sinks")

SECRET_OPTIONS = frozenset({"bot_token", "password", "token"})
KINDS = ("frame", "doc")

_EMAIL = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
_TELEGRAM_TOKEN = re.compile(r"^[0-9]{6,12}:[A-Za-z0-9_-]{30,64}$")
_TELEGRAM_CHAT = re.compile(r"^(-?[0-9]{1,20}|@[A-Za-z][A-Za-z0-9_]{3,31})$")
_RCLONE_REMOTE = re.compile(r"^:?[A-Za-z0-9][A-Za-z0-9_ .+@-]*:.*$")
_SSH_TARGET = re.compile(r"^(?:[A-Za-z0-9_.-]+@)?(?:\[[0-9A-Fa-f:.%]+\]|[A-Za-z0-9_.-]+):.+$")
_HOSTNAME = re.compile(r"^[A-Za-z0-9_.:\[\]-]+$")

TELEGRAM_DOCUMENT_LIMIT = 50 * 1024 * 1024
TELEGRAM_PHOTO_LIMIT = 10 * 1024 * 1024
TELEGRAM_CAPTION_LIMIT = 1024


class SinkError(RuntimeError):
    """A destination is misconfigured or its connectivity test failed."""


class SinkUnavailable(RuntimeError):
    """The whole destination cannot be used right now; try again later."""

    def __init__(self, message: str, retry_after_s: float = 60.0):
        super().__init__(message)
        self.retry_after_s = retry_after_s


@dataclass
class Result:
    ok: bool
    error: str = ""
    permanent: bool = False
    retry_after_s: float | None = None
    # Structured delivery state to keep with the queued item across restarts.
    # The email sink stores the full set of refused recipients here, because
    # the queue truncates the diagnostic text the set was parsed from before.
    state: dict[str, object] | None = None


@dataclass(frozen=True)
class Option:
    kind: type
    default: Any
    required: bool = False
    help: str = ""


def _tail(text: str, lines: int = 2) -> str:
    parts = [line.strip() for line in text.strip().splitlines() if line.strip()]
    return " | ".join(parts[-lines:])


class Sink:
    """Base class. Subclasses declare ``OPTIONS`` and implement ``send`` and ``check``."""

    type_name = ""
    label = ""
    OPTIONS: dict[str, Option] = {}
    batch_size = 1
    requires: tuple[str, ...] = ()

    def __init__(self, options: dict[str, Any]):
        self.name: str = options["name"]
        self.options = {key: options.get(key, spec.default) for key, spec in self.OPTIONS.items()}
        self.kinds: list[str] = list(options.get("kinds") or KINDS)
        self.min_batch_age_s: float = 0.0
        self.resume_at_ms = 0
        self.last_error = ""

    @classmethod
    def validate(cls, options: dict[str, Any]) -> list[str]:
        return []

    def accepts(self, kind: str) -> bool:
        return kind in self.kinds

    def missing_programs(self) -> list[str]:
        return [program for program in self.requires if shutil.which(program) is None]

    def send(self, items: list[Artifact]) -> dict[int, Result]:
        """Deliver files. Items left out of the result stay queued untouched."""
        raise NotImplementedError

    def check(self) -> str:
        """Test connectivity and credentials. Returns a short description."""
        raise NotImplementedError

    def close(self) -> None:
        """Release connections held between batches."""

    def _pause(self, error: SinkUnavailable) -> None:
        """Record a whole-destination outage without losing verdicts already earned."""
        self.resume_at_ms = int(time.time() * 1000 + error.retry_after_s * 1000)
        self.last_error = str(error)

    def describe_location(self, session_id: str) -> str:
        """Where a session ends up at this destination, for status output."""
        return self.label


def _missing(item: Artifact) -> Result | None:
    try:
        size = item.path.stat().st_size
    except OSError:
        return Result(False, "local file is missing", permanent=True)
    if size != item.bytes:
        return Result(False, f"local file has {size} bytes, expected {item.bytes}", permanent=True)
    return None


class LocalSink(Sink):
    type_name = "local"
    label = "Folder on this phone"
    OPTIONS = {
        "path": Option(str, "", True, "Folder, for example /storage/emulated/0/Documents/ScreenTimeline"),
    }
    batch_size = 50

    @classmethod
    def validate(cls, options: dict[str, Any]) -> list[str]:
        path = options.get("path", "")
        if isinstance(path, str) and path and not os.path.isabs(os.path.expanduser(path)):
            return ["path: must be an absolute folder path"]
        return []

    @property
    def root(self) -> Path:
        return Path(os.path.expanduser(self.options["path"]))

    def describe_location(self, session_id: str) -> str:
        return str(self.root / session_id)

    def send(self, items: list[Artifact]) -> dict[int, Result]:
        results: dict[int, Result] = {}
        for item in items:
            problem = _missing(item)
            if problem:
                results[item.id] = problem
                continue
            target = self.root / item.session_id / item.rel_path
            if target.resolve() == item.path.resolve():
                # The destination is the recorder's own folder. Copying would
                # only rewrite the source, and the watchdog would then treat
                # this as a confirmed copy and delete the only one.
                results[item.id] = Result(False, f"{self.root} is the recorder's own session folder", permanent=True)
                continue
            partial = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.partial")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(item.path, partial)
                if partial.stat().st_size != item.bytes:
                    raise OSError("copy is incomplete")
                # The queue is about to call this delivered and the watchdog
                # may then delete the only other copy, so the copy has to be
                # on the storage for good before the verdict is reported.
                handle = os.open(partial, os.O_RDONLY)
                try:
                    os.fsync(handle)
                finally:
                    os.close(handle)
                os.replace(partial, target)
                fsync_directory(target.parent)
                results[item.id] = Result(True)
            except OSError as error:
                try:
                    partial.unlink()
                except OSError:
                    pass
                results[item.id] = Result(False, f"copy failed: {error}")
        return results

    def check(self) -> str:
        root = self.root
        try:
            root.mkdir(parents=True, exist_ok=True)
            probe = root / f".write-test-{uuid.uuid4().hex[:8]}"
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError as error:
            raise SinkError(f"cannot write to {root}: {error}") from error
        free = shutil.disk_usage(root).free
        return f"{root} is writable, {free // (1024 * 1024)} MB free"


def _group_by_session(items: list[Artifact]) -> dict[tuple[str, str], list[Artifact]]:
    groups: dict[tuple[str, str], list[Artifact]] = {}
    for item in items:
        groups.setdefault((item.session_id, item.session_dir), []).append(item)
    return groups


class _CommandSink(Sink):
    """Shared logic for destinations driven by a file-transfer program."""

    def _transfer(self, session_id: str, session_dir: str, list_path: str) -> subprocess.CompletedProcess:
        raise NotImplementedError

    def _classify(self, process: subprocess.CompletedProcess) -> None:
        """Raise SinkUnavailable when the failure affects the whole destination."""

    def _run_group(self, session_id: str, session_dir: str, items: list[Artifact]) -> subprocess.CompletedProcess:
        handle = tempfile.NamedTemporaryFile(
            "w", prefix="screen-timeline-", suffix=".list", delete=False, encoding="utf-8"
        )
        try:
            with handle:
                for item in items:
                    handle.write(item.rel_path + "\n")
            return self._transfer(session_id, session_dir, handle.name)
        finally:
            try:
                os.unlink(handle.name)
            except OSError:
                pass

    def send(self, items: list[Artifact]) -> dict[int, Result]:
        missing = self.missing_programs()
        if missing:
            raise SinkUnavailable(f"{missing[0]} is not installed", retry_after_s=300)
        results: dict[int, Result] = {}
        present: list[Artifact] = []
        for item in items:
            problem = _missing(item)
            if problem:
                results[item.id] = problem
            else:
                present.append(item)
        for (session_id, session_dir), group in _group_by_session(present).items():
            # An outage here must not throw away the verdicts the groups
            # before it already earned: those files were transferred and a
            # retry from scratch would transfer them a second time.
            try:
                process = self._run_group(session_id, session_dir, group)
                if process.returncode != 0:
                    self._classify(process)
            except subprocess.TimeoutExpired:
                error = SinkUnavailable("transfer timed out", retry_after_s=60)
                if not results:
                    raise error from None
                self._pause(error)
                break
            except OSError as error:
                wrapped = SinkUnavailable(f"cannot run transfer: {error}", retry_after_s=300)
                if not results:
                    raise wrapped from error
                self._pause(wrapped)
                break
            except SinkUnavailable as error:
                if not results:
                    raise
                self._pause(error)
                break
            if process.returncode == 0:
                for item in group:
                    results[item.id] = Result(True)
                continue
            if len(group) == 1:
                results[group[0].id] = Result(False, _tail(process.stderr) or f"exit status {process.returncode}")
                continue
            # A batch failed for a reason tied to some file: send one by one
            # so a single bad file cannot hold back the others.
            stop = False
            for item in group:
                try:
                    single = self._run_group(session_id, session_dir, [item])
                    if single.returncode != 0:
                        self._classify(single)
                except subprocess.TimeoutExpired:
                    results[item.id] = Result(False, "transfer timed out")
                    continue
                except SinkUnavailable as error:
                    if not results:
                        raise
                    self._pause(error)
                    stop = True
                    break
                if single.returncode == 0:
                    results[item.id] = Result(True)
                else:
                    results[item.id] = Result(False, _tail(single.stderr) or f"exit status {single.returncode}")
            if stop:
                break
        return results


class RcloneSink(_CommandSink):
    type_name = "rclone"
    label = "Cloud storage (rclone)"
    OPTIONS = {
        "remote": Option(str, "", True, "rclone remote and folder, for example gdrive:ScreenTimeline"),
        "extra_args": Option(list, [], False, "Additional rclone arguments"),
    }
    batch_size = 25
    requires = ("rclone",)

    @classmethod
    def validate(cls, options: dict[str, Any]) -> list[str]:
        problems: list[str] = []
        remote = options.get("remote", "")
        if isinstance(remote, str) and remote and not _RCLONE_REMOTE.match(remote):
            problems.append("remote: use the form name:folder with a remote configured in rclone")
        extra = options.get("extra_args", [])
        if isinstance(extra, list) and not all(isinstance(arg, str) for arg in extra):
            problems.append("extra_args: must be a list of strings")
        return problems

    def _destination(self, session_id: str) -> str:
        remote = self.options["remote"]
        return remote + session_id if remote.endswith((":", "/")) else f"{remote}/{session_id}"

    def describe_location(self, session_id: str) -> str:
        return self._destination(session_id)

    def _transfer(self, session_id: str, session_dir: str, list_path: str) -> subprocess.CompletedProcess:
        argv = [
            "rclone", "copy", session_dir, self._destination(session_id),
            "--files-from-raw", list_path, "--no-traverse",
            "--retries", "1", "--low-level-retries", "3",
            "--contimeout", "15s", "--timeout", "120s",
            *self.options["extra_args"],
        ]
        return subprocess.run(argv, capture_output=True, text=True, timeout=1800, stdin=subprocess.DEVNULL)

    def _classify(self, process: subprocess.CompletedProcess) -> None:
        text = process.stderr.lower()
        if "didn't find section in config file" in text or "failed to create file system" in text:
            raise SinkUnavailable(_tail(process.stderr) or "rclone remote is not configured", retry_after_s=300)

    def check(self) -> str:
        missing = self.missing_programs()
        if missing:
            raise SinkError("rclone is not installed. Run: pkg install rclone, then: rclone config")
        try:
            process = subprocess.run(
                ["rclone", "mkdir", self.options["remote"], "--contimeout", "15s", "--timeout", "30s",
                 "--retries", "1", *self.options["extra_args"]],
                capture_output=True, text=True, timeout=90, stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SinkError(f"rclone did not answer: {error}") from error
        if process.returncode != 0:
            raise SinkError(_tail(process.stderr) or f"rclone exit status {process.returncode}")
        return f"{self.options['remote']} is reachable"


def split_ssh_target(target: str) -> tuple[str, str]:
    """Split ``user@host:/path`` into the SSH host part and the remote path."""
    if target.startswith("[") or "@[" in target:
        end = target.index("]:")
        return target[: end + 1], target[end + 2 :]
    host, _, path = target.partition(":")
    return host, path


class SshSink(_CommandSink):
    type_name = "ssh"
    label = "Laptop or server over SSH (rsync)"
    OPTIONS = {
        "target": Option(str, "", True, "user@host:/folder, for example me@192.168.1.20:/home/me/ScreenTimeline"),
        "port": Option(int, 22, False, "SSH port"),
        "identity_file": Option(str, "", False, "Private key file, empty for the default key"),
    }
    batch_size = 50
    requires = ("rsync", "ssh")

    @classmethod
    def validate(cls, options: dict[str, Any]) -> list[str]:
        problems: list[str] = []
        target = options.get("target", "")
        if isinstance(target, str) and target and not _SSH_TARGET.match(target):
            problems.append("target: use the form user@host:/folder")
        port = options.get("port", 22)
        if isinstance(port, int) and not isinstance(port, bool) and not 1 <= port <= 65535:
            problems.append("port: must be between 1 and 65535")
        return problems

    def describe_location(self, session_id: str) -> str:
        return f"{self.options['target'].rstrip('/')}/{session_id}"

    def _ssh_options(self) -> list[str]:
        args = [
            "-p", str(self.options["port"]),
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
        ]
        if self.options["identity_file"]:
            args += ["-i", os.path.expanduser(self.options["identity_file"])]
        return args

    def _transfer(self, session_id: str, session_dir: str, list_path: str) -> subprocess.CompletedProcess:
        host, path = split_ssh_target(self.options["target"])
        destination = f"{host}:{path.rstrip('/')}/{session_id}/"
        argv = [
            "rsync", "-a", "--mkpath", "--timeout=60", "--partial",
            f"--files-from={list_path}",
            "-e", shlex.join(["ssh", *self._ssh_options()]),
            session_dir.rstrip("/") + "/", destination,
        ]
        return subprocess.run(argv, capture_output=True, text=True, timeout=1800, stdin=subprocess.DEVNULL)

    def _classify(self, process: subprocess.CompletedProcess) -> None:
        # 255: ssh could not connect. 10/12/30/35: socket, protocol and timeout errors.
        if process.returncode in (255, 10, 12, 30, 35):
            raise SinkUnavailable(_tail(process.stderr) or "cannot reach the SSH host", retry_after_s=60)

    def check(self) -> str:
        missing = self.missing_programs()
        if missing:
            raise SinkError(f"{missing[0]} is not installed. Run: pkg install rsync openssh")
        host, path = split_ssh_target(self.options["target"])
        command = "mkdir -p " + shlex.quote(path) + " && echo screen-timeline-ok"
        try:
            process = subprocess.run(
                ["ssh", *self._ssh_options(), host, command],
                capture_output=True, text=True, timeout=45, stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SinkError(f"ssh did not answer: {error}") from error
        if process.returncode != 0 or "screen-timeline-ok" not in process.stdout:
            raise SinkError(_tail(process.stderr) or f"ssh exit status {process.returncode}")
        return f"{host} accepts key login and {path} is writable"


def _http_connection(url: urllib.parse.SplitResult, timeout: float, verify_tls: bool) -> http.client.HTTPConnection:
    port = url.port
    if url.scheme == "https":
        context = ssl.create_default_context()
        if not verify_tls:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return http.client.HTTPSConnection(url.hostname, port, timeout=timeout, context=context)
    return http.client.HTTPConnection(url.hostname, port, timeout=timeout)


class HttpSink(Sink):
    """Uploads each file with one authenticated request.

    The request is ``PUT <url>/<session id>/<relative path>`` with the file
    as the body. Metadata travels in headers, so any server, proxy or
    function that can store a request body can act as the receiving end.
    ``receiver.py`` in this package is a ready-made receiver.
    """

    type_name = "http"
    label = "Server pipeline (HTTP upload)"
    OPTIONS = {
        "url": Option(str, "", True, "Base URL, for example https://example.com/ingest"),
        "token": Option(str, "", False, "Bearer token sent in the Authorization header"),
        "method": Option(str, "PUT", False, "PUT or POST"),
        "timeout_s": Option(int, 60, False, "Seconds before a request is abandoned"),
        "verify_tls": Option(bool, True, False, "Check the server certificate"),
    }
    batch_size = 20

    @classmethod
    def validate(cls, options: dict[str, Any]) -> list[str]:
        problems: list[str] = []
        url = options.get("url", "")
        if isinstance(url, str) and url:
            parts = urllib.parse.urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                problems.append("url: must start with http:// or https:// and name a host")
            if parts.query or parts.fragment:
                problems.append("url: must not contain a query string or fragment")
        if options.get("method", "PUT") not in ("PUT", "POST"):
            problems.append("method: must be PUT or POST")
        timeout = options.get("timeout_s", 60)
        if isinstance(timeout, int) and not isinstance(timeout, bool) and not 1 <= timeout <= 3600:
            problems.append("timeout_s: must be between 1 and 3600")
        return problems

    def describe_location(self, session_id: str) -> str:
        return f"{self.options['url'].rstrip('/')}/{session_id}"

    def _headers(self) -> dict[str, str]:
        headers = {"User-Agent": "screen-timeline/1"}
        if self.options["token"]:
            headers["Authorization"] = "Bearer " + self.options["token"]
        return headers

    def _upload(self, item: Artifact) -> Result:
        base = urllib.parse.urlsplit(self.options["url"])
        path = "/".join(
            [base.path.rstrip("/"), urllib.parse.quote(item.session_id, safe="")]
            + [urllib.parse.quote(part, safe="") for part in item.rel_path.split("/")]
        )
        query = base.query
        headers = self._headers()
        headers.update(
            {
                "Content-Type": mimetypes.guess_type(item.rel_path)[0] or "application/octet-stream",
                "Content-Length": str(item.bytes),
                "X-Content-SHA256": item.sha256,
                "X-Screen-Timeline-Session": item.session_id,
                "X-Screen-Timeline-Kind": item.kind,
                "X-Screen-Timeline-Captured-Ms": str(item.captured_ms),
                "X-Screen-Timeline-Caption": urllib.parse.quote(item.caption, safe=" ,.:;()+-=/%#"),
            }
        )
        # One redirect is followed: a server moved to https or a new path
        # must not turn into a permanent failure for every file.
        for attempt in range(2):
            connection = _http_connection(base, float(self.options["timeout_s"]), bool(self.options["verify_tls"]))
            try:
                with open(item.path, "rb") as body:
                    target = path + (f"?{query}" if query else "")
                    connection.request(self.options["method"], target, body=body, headers=headers)
                    response = connection.getresponse()
                    detail = response.read(400).decode("utf-8", "replace").strip()
            except (OSError, http.client.HTTPException) as error:
                raise SinkUnavailable(f"cannot reach {base.hostname}: {error}", retry_after_s=30) from error
            finally:
                connection.close()
            if response.status in (301, 302, 307, 308) and attempt == 0:
                location = response.getheader("Location", "")
                current = urllib.parse.urlunsplit((base.scheme, base.netloc, path, query, ""))
                target = urllib.parse.urljoin(current, location)
                parts = urllib.parse.urlsplit(target)
                # The next request reuses the headers, bearer token included,
                # so it may only go to the destination the user configured.
                if _redirect_allowed(base, parts):
                    base, path, query = parts, parts.path or "/", parts.query
                    continue
                detail = f"redirected to {location or 'an unspecified address'}; not followed"
                break
            break
        status = response.status
        if 200 <= status < 300:
            return Result(True)
        message = f"HTTP {status}" + (f": {detail[:160]}" if detail else "")
        if status in (401, 403):
            raise SinkUnavailable(f"{message} (check the token)", retry_after_s=300)
        if status in (408, 425, 429) or status >= 500:
            retry_after = _retry_after_s(response.getheader("Retry-After", ""))
            return Result(False, message, retry_after_s=retry_after)
        return Result(False, message, permanent=True)

    def send(self, items: list[Artifact]) -> dict[int, Result]:
        results: dict[int, Result] = {}
        for item in items:
            problem = _missing(item)
            if problem:
                results[item.id] = problem
                continue
            try:
                results[item.id] = self._upload(item)
            except SinkUnavailable as error:
                if not results:
                    raise
                # The uploads before the outage are done; only the rest is
                # left queued for when the destination answers again.
                self._pause(error)
                break
        return results

    def check(self) -> str:
        base = urllib.parse.urlsplit(self.options["url"])
        connection = _http_connection(base, min(20.0, float(self.options["timeout_s"])), bool(self.options["verify_tls"]))
        try:
            connection.request("GET", (base.path.rstrip("/") or "") + "/health", headers=self._headers())
            response = connection.getresponse()
            response.read(200)
        except (OSError, http.client.HTTPException) as error:
            raise SinkError(f"cannot reach {base.hostname}: {error}") from error
        finally:
            connection.close()
        if response.status in (401, 403):
            raise SinkError(f"the server rejected the token (HTTP {response.status})")
        if response.status >= 500:
            raise SinkError(f"the server answered HTTP {response.status}")
        return f"{base.hostname} answered HTTP {response.status}"


def _retry_after_s(header: str) -> float | None:
    """Seconds from a Retry-After header, or None to let the queue back off.

    A delay of zero means "retry immediately" for the server but would
    bypass the queue's exponential backoff and hammer it every second, so
    it is treated as no advice at all. Absurdly large values are capped so
    one hostile header cannot park the queue for days.
    """
    header = header.strip()
    if not header:
        return None
    seconds: float | None = None
    if header.isdigit():
        seconds = float(header)
    else:
        try:
            at = email.utils.parsedate_to_datetime(header)
        except (TypeError, ValueError):
            return None
        if at is not None:
            if at.tzinfo is None:
                at = at.replace(tzinfo=datetime.timezone.utc)
            seconds = (at - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    if seconds is None or seconds <= 0:
        return None
    return min(seconds, 3600.0)


def _redirect_allowed(base: urllib.parse.SplitResult, target: urllib.parse.SplitResult) -> bool:
    """May an authenticated upload follow this redirect?

    The next request reuses the headers, bearer token included, so a redirect
    may only stay within the destination the user configured: the same host,
    never down from HTTPS to plain HTTP. An upgrade to HTTPS on the same host
    is allowed on any port (the token is encrypted on the way), and a
    redirect within the same scheme must also keep the effective port.
    Anything else would hand the credentials and the recording to another
    party.
    """
    if target.scheme not in ("http", "https") or not target.hostname:
        return False
    if base.scheme == "https" and target.scheme == "http":
        return False  # a downgrade would send the token in the clear
    if target.scheme != base.scheme:
        return target.hostname == base.hostname  # an upgrade: TLS protects it
    default = 443 if target.scheme == "https" else 80
    same_port = (target.port or default) == (base.port or default)
    return target.hostname == base.hostname and same_port


def _multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    """Encode form fields and files as multipart/form-data."""
    boundary = "----screen-timeline-" + uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
            + value.encode("utf-8") + b"\r\n"
        )
    for name, (filename, content, content_type) in files.items():
        safe_name = filename.replace('"', "_").replace("\r", "_").replace("\n", "_")
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{safe_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
            + content + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class _TelegramRejected(Exception):
    """The Bot API answered with ok=false."""

    def __init__(self, code: int, description: str, retry_after: float | None):
        super().__init__(description)
        self.code = code
        self.description = description
        self.retry_after = retry_after


class TelegramSink(Sink):
    """Posts files to a chat, group or channel through a bot.

    Frames are sent as documents by default because Telegram recompresses
    photos and shrinks them, which hurts later text recognition. Nearby
    frames are grouped into albums to stay inside the Bot API limits of
    about 20 messages per minute in a group.
    """

    type_name = "telegram"
    label = "Telegram bot (chat, group or channel)"
    OPTIONS = {
        "bot_token": Option(str, "", True, "Token from @BotFather"),
        "chat_id": Option(str, "", True, "Numeric chat id, or @channelname"),
        "message_thread_id": Option(int, 0, False, "Forum topic id, 0 for none"),
        "send_as": Option(str, "document", False, "document keeps full quality, photo shows inline previews"),
        "group_size": Option(int, 10, False, "Files per album, 1 to 10"),
        "max_items_per_minute": Option(int, 18, False, "Upper bound that keeps the bot under Telegram limits"),
        "batch_wait_s": Option(int, 5, False, "Seconds to collect frames into one album"),
        "api_base": Option(str, "https://api.telegram.org", False, "Bot API server"),
    }
    batch_size = 10

    def __init__(self, options: dict[str, Any]):
        super().__init__(options)
        self.batch_size = int(self.options["group_size"])
        self.min_batch_age_s = float(self.options["batch_wait_s"])
        self._sent: deque[float] = deque()

    @classmethod
    def validate(cls, options: dict[str, Any]) -> list[str]:
        problems: list[str] = []
        token = options.get("bot_token", "")
        if isinstance(token, str) and token and not _TELEGRAM_TOKEN.match(token):
            problems.append("bot_token: does not look like a BotFather token (digits, a colon, then the secret)")
        chat = options.get("chat_id", "")
        if isinstance(chat, str) and chat and not _TELEGRAM_CHAT.match(chat):
            problems.append("chat_id: use the numeric id (groups and channels start with -100) or @channelname")
        if options.get("send_as", "document") not in ("document", "photo"):
            problems.append("send_as: must be document or photo")
        group = options.get("group_size", 10)
        if isinstance(group, int) and not isinstance(group, bool) and not 1 <= group <= 10:
            problems.append("group_size: must be between 1 and 10")
        rate = options.get("max_items_per_minute", 18)
        if isinstance(rate, int) and not isinstance(rate, bool) and not 1 <= rate <= 60:
            problems.append("max_items_per_minute: must be between 1 and 60")
        wait = options.get("batch_wait_s", 5)
        if isinstance(wait, int) and not isinstance(wait, bool) and not 0 <= wait <= 3600:
            problems.append("batch_wait_s: must be between 0 and 3600")
        base = options.get("api_base", "https://api.telegram.org")
        if isinstance(base, str):
            parts = urllib.parse.urlsplit(base)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                problems.append("api_base: must be an http(s) URL")
        return problems

    def describe_location(self, session_id: str) -> str:
        return f"Telegram chat {self.options['chat_id']}"

    def _scrub(self, text: str) -> str:
        return text.replace(self.options["bot_token"], "<token>")

    def _call(self, method: str, fields: dict[str, str], files: dict[str, tuple[str, bytes, str]] | None = None) -> Any:
        url = f"{self.options['api_base'].rstrip('/')}/bot{self.options['bot_token']}/{method}"
        if files:
            body, content_type = _multipart(fields, files)
        else:
            body = urllib.parse.urlencode(fields).encode("utf-8")
            content_type = "application/x-www-form-urlencoded"
        request = urllib.request.Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                payload = json.loads(error.read().decode("utf-8"))
            except (ValueError, OSError):
                payload = {"ok": False, "error_code": error.code, "description": error.reason}
        except (urllib.error.URLError, socket.timeout, OSError, ValueError) as error:
            raise SinkUnavailable(self._scrub(f"cannot reach Telegram: {error}"), retry_after_s=30) from None
        if payload.get("ok"):
            return payload.get("result")
        parameters = payload.get("parameters") or {}
        retry_after = parameters.get("retry_after")
        raise _TelegramRejected(
            int(payload.get("error_code") or 0),
            self._scrub(str(payload.get("description") or "request rejected")),
            float(retry_after) if isinstance(retry_after, (int, float)) else None,
        )

    def _base_fields(self) -> dict[str, str]:
        fields = {"chat_id": self.options["chat_id"]}
        if self.options["message_thread_id"]:
            fields["message_thread_id"] = str(self.options["message_thread_id"])
        return fields

    def _budget(self) -> int:
        """How many more files may be sent in the current one-minute window."""
        cutoff = time.monotonic() - 60.0
        while self._sent and self._sent[0] < cutoff:
            self._sent.popleft()
        return int(self.options["max_items_per_minute"]) - len(self._sent)

    def _pause_for_budget(self) -> None:
        wait_s = 60.0 - (time.monotonic() - self._sent[0]) if self._sent else 1.0
        self.resume_at_ms = int(time.time() * 1000 + max(1.0, wait_s) * 1000)

    def _media_type(self, item: Artifact) -> str:
        if item.kind == "frame" and self.options["send_as"] == "photo" and item.bytes <= TELEGRAM_PHOTO_LIMIT:
            return "photo"
        return "document"

    def _handle_rejection(self, error: _TelegramRejected) -> Result | None:
        """Translate a Bot API error. Returns None when the item should stay queued."""
        if error.code == 429:
            wait_s = error.retry_after or 30.0
            self.resume_at_ms = int(time.time() * 1000 + wait_s * 1000)
            return None
        text = error.description.lower()
        if error.code in (401, 403, 404) or "chat not found" in text or "bot was kicked" in text:
            raise SinkUnavailable(f"Telegram refused the bot or chat: {error.description}", retry_after_s=300)
        if error.code >= 500:
            return Result(False, error.description)
        return Result(False, error.description, permanent=True)

    def _send_single(self, item: Artifact, force_document: bool = False) -> Result | None:
        media_type = "document" if force_document else self._media_type(item)
        fields = self._base_fields()
        fields["caption"] = item.caption[:TELEGRAM_CAPTION_LIMIT]
        content_type = mimetypes.guess_type(item.rel_path)[0] or "application/octet-stream"
        files = {media_type: (os.path.basename(item.rel_path), item.path.read_bytes(), content_type)}
        try:
            self._call("sendPhoto" if media_type == "photo" else "sendDocument", fields, files)
        except _TelegramRejected as error:
            if media_type == "photo" and error.code == 400:
                # Telegram rejects photos by dimensions or ratio; documents have no such rule.
                return self._send_single(item, force_document=True)
            return self._handle_rejection(error)
        self._sent.append(time.monotonic())
        return Result(True)

    def _send_group(self, items: list[Artifact]) -> dict[int, Result]:
        media_type = self._media_type(items[0])
        media: list[dict[str, str]] = []
        files: dict[str, tuple[str, bytes, str]] = {}
        for index, item in enumerate(items):
            key = f"file{index}"
            content_type = mimetypes.guess_type(item.rel_path)[0] or "application/octet-stream"
            files[key] = (os.path.basename(item.rel_path), item.path.read_bytes(), content_type)
            media.append({"type": media_type, "media": f"attach://{key}", "caption": item.caption[:TELEGRAM_CAPTION_LIMIT]})
        fields = self._base_fields()
        fields["media"] = json.dumps(media)
        try:
            self._call("sendMediaGroup", fields, files)
        except _TelegramRejected as error:
            if error.code == 400:
                # One file in the album is unacceptable: find it by sending singly.
                results: dict[int, Result] = {}
                for item in items:
                    if self._budget() <= 0:
                        self._pause_for_budget()
                        break
                    outcome = self._send_single(item, force_document=True)
                    if outcome is None:
                        break
                    results[item.id] = outcome
                return results
            outcome = self._handle_rejection(error)
            return {} if outcome is None else {item.id: outcome for item in items}
        stamp = time.monotonic()
        self._sent.extend([stamp] * len(items))
        return {item.id: Result(True) for item in items}

    def send(self, items: list[Artifact]) -> dict[int, Result]:
        results: dict[int, Result] = {}
        sendable: list[Artifact] = []
        for item in items:
            problem = _missing(item)
            if problem:
                results[item.id] = problem
            elif item.bytes > TELEGRAM_DOCUMENT_LIMIT:
                results[item.id] = Result(False, "larger than the 50 MB Telegram bot limit", permanent=True)
            else:
                sendable.append(item)
        budget = self._budget()
        if sendable and budget <= 0:
            self._pause_for_budget()
            return results
        sendable = sendable[:budget]

        group_size = int(self.options["group_size"])
        frames = [item for item in sendable if item.kind == "frame"]
        others = [item for item in sendable if item.kind != "frame"]
        chunks: list[list[Artifact]] = [frames[i : i + group_size] for i in range(0, len(frames), group_size)]
        for chunk in chunks:
            if len(chunk) >= 2 and len({self._media_type(item) for item in chunk}) == 1:
                try:
                    outcome = self._send_group(chunk)
                except SinkUnavailable as error:
                    if not results:
                        raise
                    self._pause(error)
                    return results
                results.update(outcome)
                if len(outcome) < len(chunk):
                    return results
            else:
                for item in chunk:
                    try:
                        single = self._send_single(item)
                    except SinkUnavailable as error:
                        if not results:
                            raise
                        self._pause(error)
                        return results
                    if single is None:
                        return results
                    results[item.id] = single
        for item in others:
            try:
                single = self._send_single(item, force_document=True)
            except SinkUnavailable as error:
                if not results:
                    raise
                self._pause(error)
                return results
            if single is None:
                return results
            results[item.id] = single
        return results

    def check(self) -> str:
        try:
            bot = self._call("getMe", {})
            chat = self._call("getChat", {"chat_id": self.options["chat_id"]})
        except _TelegramRejected as error:
            raise SinkError(f"Telegram answered: {error.description}") from None
        except SinkUnavailable as error:
            raise SinkError(str(error)) from None
        title = chat.get("title") or chat.get("username") or chat.get("first_name") or self.options["chat_id"]
        return f"bot @{bot.get('username', '?')} can see {chat.get('type', 'chat')} '{title}'"


class EmailSink(Sink):
    """Sends files as attachments in batched messages over SMTP."""

    type_name = "email"
    label = "Email (SMTP)"
    OPTIONS = {
        "smtp_host": Option(str, "", True, "SMTP server, for example smtp.gmail.com"),
        "smtp_port": Option(int, 465, False, "465 for SSL, 587 for STARTTLS"),
        "security": Option(str, "ssl", False, "ssl, starttls or none"),
        "username": Option(str, "", False, "Login name, empty for no login"),
        "password": Option(str, "", False, "Password or app password"),
        "sender": Option(str, "", True, "From address"),
        "recipients": Option(list, [], True, "List of To addresses"),
        "max_batch_mb": Option(int, 18, False, "Largest total attachment size per message"),
        "flush_interval_s": Option(int, 300, False, "Seconds to collect files into one message"),
        "subject_prefix": Option(str, "Screen timeline", False, "Start of the subject line"),
    }
    batch_size = 60

    def __init__(self, options: dict[str, Any]):
        super().__init__(options)
        self.min_batch_age_s = float(self.options["flush_interval_s"])
        self._limit_bytes = int(self.options["max_batch_mb"]) * 1024 * 1024
        self._part = 0
        # Per item, the recipients that have not confirmed that item yet.
        # A retry goes only to those addresses, so nobody receives the same
        # files twice, and items queued later still reach everyone.
        self._pending: dict[int, frozenset[str]] = {}

    @staticmethod
    def _refused_from_error(item: Artifact) -> frozenset[str]:
        """The recipients a previous attempt could not deliver this item to.

        The refusal is stored with the queued item (its delivery error), so
        it survives a restart of the whole recorder. The wording is written
        by :meth:`_send_group` and the addresses are validated on save, which
        makes the parse safe.
        """
        error = item.last_error
        marker = "mail server refused "
        if marker not in error:
            return frozenset()
        addresses = error[error.index(marker) + len(marker) :].split(";")[0].strip()
        return frozenset(
            address.strip() for address in addresses.split(",") if address.strip() and _EMAIL.match(address.strip())
        )

    def _seed_pending(self, items: list[Artifact], sink_name: str = "") -> None:
        """Restore the waiting sets of items this sink has not seen since a restart.

        The structured state written with the last retry is the source of
        truth: it holds the complete refused set, where the diagnostic text
        the queue keeps may be truncated. The parse of that text stays as a
        fallback for items queued by older builds.
        """
        for item in items:
            if item.id in self._pending:
                continue
            refused: frozenset[str] = frozenset()
            if item.pending_state:
                try:
                    data = json.loads(item.pending_state)
                except ValueError:
                    # The state is present but unreadable. Guessing from the
                    # truncated diagnostic could seed a partial set and mark
                    # the item done while recipients were missed, so it is
                    # left alone: the next attempt goes to everyone, which
                    # duplicates instead of losing.
                    log.warning(
                        "unreadable delivery state for %s at %s; retrying to every recipient",
                        item.rel_path, sink_name,
                    )
                    continue
                if isinstance(data, dict) and isinstance(data.get("refused_recipients"), list):
                    refused = frozenset(
                        address for address in data["refused_recipients"]
                        if isinstance(address, str) and _EMAIL.match(address)
                    )
            if not refused:
                refused = self._refused_from_error(item)
            if refused and set(refused) <= set(self.recipients):
                self._pending[item.id] = refused

    @property
    def recipients(self) -> list[str]:
        return list(self.options["recipients"])

    @classmethod
    def validate(cls, options: dict[str, Any]) -> list[str]:
        problems: list[str] = []
        host = options.get("smtp_host", "")
        if isinstance(host, str) and host and not _HOSTNAME.match(host):
            problems.append("smtp_host: is not a valid host name")
        port = options.get("smtp_port", 465)
        if isinstance(port, int) and not isinstance(port, bool) and not 1 <= port <= 65535:
            problems.append("smtp_port: must be between 1 and 65535")
        if options.get("security", "ssl") not in ("ssl", "starttls", "none"):
            problems.append("security: must be ssl, starttls or none")
        sender = options.get("sender", "")
        if isinstance(sender, str) and sender and not _EMAIL.match(sender):
            problems.append("sender: is not an email address")
        recipients = options.get("recipients", [])
        if isinstance(recipients, list):
            for address in recipients:
                if not isinstance(address, str) or not _EMAIL.match(address):
                    problems.append(f"recipients: {address!r} is not an email address")
        size = options.get("max_batch_mb", 18)
        if isinstance(size, int) and not isinstance(size, bool) and not 1 <= size <= 150:
            problems.append("max_batch_mb: must be between 1 and 150")
        interval = options.get("flush_interval_s", 300)
        if isinstance(interval, int) and not isinstance(interval, bool) and not 0 <= interval <= 86400:
            problems.append("flush_interval_s: must be between 0 and 86400")
        return problems

    def describe_location(self, session_id: str) -> str:
        return "email to " + ", ".join(self.recipients)

    def _connect(self) -> smtplib.SMTP:
        host, port = self.options["smtp_host"], int(self.options["smtp_port"])
        try:
            if self.options["security"] == "ssl":
                client: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=60, context=ssl.create_default_context())
            else:
                client = smtplib.SMTP(host, port, timeout=60)
                if self.options["security"] == "starttls":
                    client.starttls(context=ssl.create_default_context())
            if self.options["username"]:
                client.login(self.options["username"], self.options["password"])
        except smtplib.SMTPAuthenticationError as error:
            raise SinkUnavailable(f"the mail server rejected the login ({error.smtp_code})", retry_after_s=600) from None
        except (smtplib.SMTPException, OSError) as error:
            raise SinkUnavailable(f"cannot reach the mail server: {error}", retry_after_s=60) from None
        return client

    def send(self, items: list[Artifact]) -> dict[int, Result]:
        self._seed_pending(items, str(self.options.get("name", "")))
        results: dict[int, Result] = {}
        chosen: list[Artifact] = []
        total = 0
        for item in items:
            problem = _missing(item)
            if problem:
                results[item.id] = problem
                continue
            if item.bytes > self._limit_bytes:
                results[item.id] = Result(False, "larger than the configured message size", permanent=True)
                continue
            if chosen and total + item.bytes > self._limit_bytes:
                break
            chosen.append(item)
            total += item.bytes
        if not chosen:
            return results

        session_id = chosen[0].session_id
        chosen = [item for item in chosen if item.session_id == session_id]
        # One message carries one session, so the size that decides the
        # message-size fallback is the size of the message that is sent.
        total = sum(item.bytes for item in chosen)
        # Items an earlier batch left waiting go to the addresses that refused
        # them; everything else goes to every configured recipient. Items with
        # different recipient sets cannot share one message.
        groups: dict[frozenset[str], list[Artifact]] = {}
        for item in chosen:
            groups.setdefault(self._pending.get(item.id, frozenset(self.recipients)), []).append(item)

        for addresses, group in groups.items():
            try:
                results.update(self._send_group(session_id, group, sorted(addresses), total))
            except SinkUnavailable as error:
                # One group failing must not throw away the verdicts the
                # groups before it already earned: those items were sent and
                # must not be mailed to everyone again on the next attempt.
                # The waiting set travels with the result, but only when it
                # is a real subset: a group that went to every recipient was
                # delivered to nobody, so the right restart behaviour is the
                # configured list as it is then, new recipients included.
                waiting = frozenset(addresses)
                if waiting >= frozenset(self.recipients):
                    waiting = frozenset()
                for item in group:
                    if waiting:
                        self._pending[item.id] = waiting
                    else:
                        self._pending.pop(item.id, None)
                    results[item.id] = Result(
                        False, str(error), retry_after_s=error.retry_after_s,
                        state={"refused_recipients": sorted(waiting)} if waiting else None,
                    )
        return results

    def _send_group(self, session_id: str, group: list[Artifact], addresses: list[str], total: int) -> dict[int, Result]:
        """One message to one recipient set, with the group's verdicts."""
        results: dict[int, Result] = {}
        self._part += 1
        message = EmailMessage()
        message["From"] = self.options["sender"]
        message["To"] = ", ".join(addresses)
        message["Subject"] = f"{self.options['subject_prefix']} {session_id} part {self._part} ({len(group)} files)"
        lines = [f"Session {session_id}", f"{len(group)} attached files:", ""]
        lines += [f"{item.rel_path}  {item.caption}" for item in group]
        message.set_content("\n".join(lines) + "\n")
        for item in group:
            content_type = mimetypes.guess_type(item.rel_path)[0] or "application/octet-stream"
            maintype, _, subtype = content_type.partition("/")
            message.add_attachment(
                item.path.read_bytes(), maintype=maintype, subtype=subtype or "octet-stream",
                filename=item.rel_path.replace("/", "_"),
            )

        client = self._connect()
        refused: dict[str, tuple[int, bytes]] = {}
        try:
            # A partial refusal comes back as a dict instead of an exception,
            # so it has to be checked rather than caught.
            refused = client.send_message(message)
        except smtplib.SMTPRecipientsRefused as error:
            # Nothing reached anyone: every address refused this message.
            for item in group:
                self._pending[item.id] = frozenset(addresses)
            raise SinkUnavailable(f"recipients refused: {list(error.recipients)}", retry_after_s=600) from None
        except smtplib.SMTPSenderRefused as error:
            for item in group:
                self._pending[item.id] = frozenset(addresses)
            raise SinkUnavailable(f"sender refused ({error.smtp_code})", retry_after_s=600) from None
        except smtplib.SMTPResponseException as error:
            if error.smtp_code in (552, 523, 554) and len(group) > 1:
                # The server enforces a smaller message size than configured.
                self._limit_bytes = max(1024 * 1024, total // 2)
                return results
            permanent = 500 <= error.smtp_code < 600 and len(group) == 1
            detail = f"SMTP {error.smtp_code}"
            # A DATA-phase rejection delivered nothing to this group. When the
            # group is a subset of the recipients (an earlier partial refusal
            # narrowed it), the other recipients already have the files, so
            # the waiting set travels with the retry; a group that was the
            # whole list records none, because the configured list as it is
            # then is exactly who has not received the message.
            waiting = frozenset(addresses)
            if waiting >= frozenset(self.recipients):
                waiting = frozenset()
            carried = {"refused_recipients": sorted(waiting)} if waiting and not permanent else None
            return {
                item.id: Result(False, detail, permanent=permanent, state=carried)
                for item in group
            }
        except (smtplib.SMTPException, OSError) as error:
            raise SinkUnavailable(f"sending failed: {error}", retry_after_s=60) from None
        finally:
            try:
                client.quit()
            except (smtplib.SMTPException, OSError):
                pass
        if refused:
            # The recipients that took the message have their copy; only they
            # are dropped from the next attempt for these items.
            detail = f"mail server refused {', '.join(sorted(refused))}; not delivered to everyone"
            retry = any(code // 100 == 4 for code, _ in refused.values())
            waiting = frozenset(refused)
            carried = {"refused_recipients": sorted(waiting)} if retry else None
            for item in group:
                if retry:
                    self._pending[item.id] = waiting
                else:
                    self._pending.pop(item.id, None)
                results[item.id] = Result(
                    False, detail, permanent=not retry, retry_after_s=600 if retry else None,
                    state=carried,
                )
            return results
        for item in group:
            self._pending.pop(item.id, None)
            results[item.id] = Result(True)
        return results

    def check(self) -> str:
        try:
            client = self._connect()
        except SinkUnavailable as error:
            raise SinkError(str(error)) from None
        try:
            code, _ = client.noop()
        except (smtplib.SMTPException, OSError) as error:
            raise SinkError(f"the mail server dropped the connection: {error}") from None
        finally:
            try:
                client.quit()
            except (smtplib.SMTPException, OSError):
                pass
        if code != 250:
            raise SinkError(f"the mail server answered {code}")
        return f"{self.options['smtp_host']} accepted the connection" + (" and login" if self.options["username"] else "")


SINK_TYPES: dict[str, type[Sink]] = {
    cls.type_name: cls for cls in (LocalSink, RcloneSink, SshSink, HttpSink, TelegramSink, EmailSink)
}

_COMMON_KEYS = {"name", "type", "enabled", "kinds"}


def validate_sink_options(options: dict[str, Any]) -> list[str]:
    """Problems in one destination entry of the configuration."""
    problems: list[str] = []
    type_name = options.get("type")
    cls = SINK_TYPES.get(type_name) if isinstance(type_name, str) else None
    if cls is None:
        return [f"type: must be one of {', '.join(SINK_TYPES)}"]
    if not isinstance(options.get("enabled", True), bool):
        problems.append("enabled: must be true or false")
    kinds = options.get("kinds", list(KINDS))
    if not isinstance(kinds, list) or not kinds or any(kind not in KINDS for kind in kinds):
        problems.append(f"kinds: must be a non-empty list taken from {', '.join(KINDS)}")
    for key in options:
        if key not in _COMMON_KEYS and key not in cls.OPTIONS:
            problems.append(f"{key}: unknown setting for a {type_name} destination")
    for key, spec in cls.OPTIONS.items():
        value = options.get(key, spec.default)
        valid_type = isinstance(value, spec.kind) and not (spec.kind is int and isinstance(value, bool))
        if not valid_type:
            problems.append(f"{key}: expected {spec.kind.__name__}")
        elif spec.required and not value:
            problems.append(f"{key}: is required")
    if not problems:
        problems.extend(cls.validate(options))
    return problems


def build_sinks(entries: list[dict[str, Any]]) -> list[Sink]:
    """Instantiate every enabled destination from validated configuration."""
    sinks: list[Sink] = []
    for entry in entries:
        if entry.get("enabled", True):
            sinks.append(SINK_TYPES[entry["type"]](entry))
    return sinks
