from __future__ import annotations

import getpass
import hashlib
import json
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from screen_timeline import receiver
from screen_timeline.store import Artifact
from screen_timeline.sinks import (
    EmailSink,
    _redirect_allowed,
    HttpSink,
    LocalSink,
    RcloneSink,
    SinkError,
    SinkUnavailable,
    SshSink,
    TelegramSink,
    build_sinks,
    split_ssh_target,
    validate_sink_options,
)

TOKEN = "test-token-0123456789abcdef"
BOT_TOKEN = "123456789:" + "A" * 35


def make_items(
    folder: Path, count: int = 3, session: str = "20260101-000000-abcd", id_offset: int = 0,
) -> list[Artifact]:
    session_dir = folder / "sessions" / session
    (session_dir / "frames").mkdir(parents=True, exist_ok=True)
    items = []
    for index in range(count):
        rel = f"frames/f{index + 1:06d}.jpg"
        payload = b"\xff\xd8" + bytes([index]) * (2000 + index) + b"\xff\xd9"
        (session_dir / rel).write_bytes(payload)
        items.append(
            Artifact(
                id=index + 1 + id_offset, session_id=session, session_dir=str(session_dir), kind="frame",
                rel_path=rel,
                bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest(), captured_ms=1000 + index,
                caption=f"f{index + 1:06d} | +00:00:0{index}.000 | state | 12 % changed",
            )
        )
    return items


def test_validation_reports_each_problem():
    assert validate_sink_options({"name": "x", "type": "nope"})
    assert validate_sink_options({"name": "x", "type": "local"}) == ["path: is required"]
    assert validate_sink_options({"name": "x", "type": "local", "path": "relative/dir"})
    assert validate_sink_options({"name": "x", "type": "local", "path": "/abs", "colour": 1})
    assert validate_sink_options({"name": "x", "type": "http", "url": "ftp://host/x"})
    assert validate_sink_options({"name": "x", "type": "http", "url": "https://host/x?a=1"})
    assert not validate_sink_options({"name": "x", "type": "http", "url": "https://host/ingest"})
    assert validate_sink_options({"name": "x", "type": "telegram", "bot_token": "abc", "chat_id": "-1001"})
    assert validate_sink_options({"name": "x", "type": "telegram", "bot_token": BOT_TOKEN, "chat_id": "my chat"})
    assert not validate_sink_options({"name": "x", "type": "telegram", "bot_token": BOT_TOKEN, "chat_id": "-1001234567890"})
    assert not validate_sink_options({"name": "x", "type": "telegram", "bot_token": BOT_TOKEN, "chat_id": "@my_channel"})
    assert validate_sink_options(
        {"name": "x", "type": "email", "smtp_host": "smtp.example.com", "sender": "me", "recipients": ["a@b.co"]}
    )
    assert validate_sink_options(
        {"name": "x", "type": "email", "smtp_host": "smtp.example.com", "sender": "me@b.co", "recipients": []}
    )
    assert not validate_sink_options(
        {"name": "x", "type": "email", "smtp_host": "smtp.example.com", "sender": "me@b.co", "recipients": ["a@b.co"]}
    )
    assert validate_sink_options({"name": "x", "type": "ssh", "target": "no-path-here"})
    assert not validate_sink_options({"name": "x", "type": "ssh", "target": "me@10.0.0.2:/srv/shots"})
    assert validate_sink_options({"name": "x", "type": "rclone", "remote": "missingcolon"})
    assert not validate_sink_options({"name": "x", "type": "rclone", "remote": "gdrive:Screen Timeline"})
    assert validate_sink_options({"name": "x", "type": "local", "path": "/abs", "kinds": ["video"]})


def test_ssh_target_parsing():
    assert split_ssh_target("me@host:/srv/x") == ("me@host", "/srv/x")
    assert split_ssh_target("me@[fe80::1]:/srv/x") == ("me@[fe80::1]", "/srv/x")
    assert split_ssh_target("host:relative/dir") == ("host", "relative/dir")


def test_local_sink_copies_and_reports_missing(tmp_path):
    items = make_items(tmp_path)
    sink = LocalSink({"name": "phone", "type": "local", "path": str(tmp_path / "shared")})
    assert "writable" in sink.check()
    Path(items[2].path).unlink()
    results = sink.send(items)
    assert results[1].ok and results[2].ok
    assert not results[3].ok and results[3].permanent
    copied = tmp_path / "shared" / items[0].session_id / items[0].rel_path
    assert copied.read_bytes() == Path(items[0].path).read_bytes()
    assert not list((tmp_path / "shared").rglob("*.partial"))


def test_local_sink_refuses_to_copy_a_file_onto_itself(tmp_path):
    """A destination inside the session folder must not be reported as a copy."""
    items = make_items(tmp_path)
    sink = LocalSink({"name": "phone", "type": "local", "path": str(tmp_path / "sessions")})
    results = sink.send(items)
    assert not results[1].ok and results[1].permanent
    assert "own session folder" in results[1].error
    assert Path(items[0].path).read_bytes() == b"\xff\xd8" + bytes([0]) * 2000 + b"\xff\xd9"


def test_local_sink_check_fails_for_unwritable_folder(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    sink = LocalSink({"name": "phone", "type": "local", "path": str(blocker / "sub")})
    with pytest.raises(SinkError):
        sink.check()


@pytest.fixture()
def upload_server(tmp_path):
    server = receiver.make_server(tmp_path / "received", "127.0.0.1", 0, TOKEN, quiet=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", tmp_path / "received"
    server.shutdown()
    server.server_close()


def test_http_sink_uploads_to_the_receiver(tmp_path, upload_server):
    url, received = upload_server
    items = make_items(tmp_path)
    sink = HttpSink({"name": "server", "type": "http", "url": url + "/", "token": TOKEN})
    assert "HTTP 200" in sink.check()
    results = sink.send(items)
    assert all(result.ok for result in results.values())
    for item in items:
        assert (received / item.session_id / item.rel_path).read_bytes() == Path(item.path).read_bytes()
    assert not list(received.rglob("*.partial"))


@pytest.fixture()
def redirect_server():
    """An HTTP server that redirects PUTs once, then accepts them."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Redirector(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        requests: list[str] = []
        authorizations: list[str] = []
        location = "/real/upload?signature=abc123"

        def log_message(self, *args):
            pass

        def do_PUT(self):  # noqa: N802
            self.requests.append(self.path)
            self.authorizations.append(self.headers.get("Authorization", ""))
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path.startswith("/moved"):
                self.send_response(307)
                self.send_header("Location", self.location)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Redirector)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    Redirector.requests.clear()
    Redirector.authorizations.clear()
    port = server.server_address[1]
    yield port, Redirector
    server.shutdown()
    server.server_close()


def test_a_same_host_redirect_keeps_the_token_path_and_query(tmp_path, redirect_server):
    port, handler = redirect_server
    # The upload lands under /moved/... so the server answers with a redirect.
    sink = HttpSink({"name": "server", "type": "http", "url": f"http://127.0.0.1:{port}/moved", "token": TOKEN})
    items = make_items(tmp_path, 1)

    results = sink.send(items)

    assert results[1].ok
    assert handler.requests[0].startswith("/moved/")
    # The Location resolves against the request URL and its query string
    # survives: the file went to the signed path the server named.
    assert handler.requests[1] == "/real/upload?signature=abc123"
    assert handler.authorizations == [f"Bearer {TOKEN}", f"Bearer {TOKEN}"], "the token travels with the redirect"


def test_a_cross_origin_redirect_is_never_followed(tmp_path, redirect_server):
    port, handler = redirect_server
    other = receiver.make_server(tmp_path / "other", "127.0.0.1", 0, TOKEN, quiet=True)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    try:
        # The "redirect" points at the receiver on another port: another
        # origin that must never see the token or the file.
        handler.location = f"http://127.0.0.1:{other.server_address[1]}/steal"
        sink = HttpSink({"name": "server", "type": "http", "url": f"http://127.0.0.1:{port}/moved", "token": TOKEN})
        results = sink.send(make_items(tmp_path, 1))

        assert not results[1].ok and results[1].permanent
        assert "not followed" in results[1].error
        assert handler.requests == ["/moved/20260101-000000-abcd/frames/f000001.jpg"], "only the original request ran"
        assert not list((tmp_path / "other").rglob("*.jpg")), "nothing reached the other host"
    finally:
        other.shutdown()
        other.server_close()


def test_the_waiting_set_survives_a_restart_beyond_the_error_truncation(tmp_path):
    """The refused recipients are kept as state, not parsed from a trimmed text."""
    from screen_timeline.store import Store

    store = Store(tmp_path / "queue.db")
    session_dir = tmp_path / "sessions" / "s1"
    (session_dir / "frames").mkdir(parents=True, exist_ok=True)
    store.create_session("s1", "live", session_dir, 1000)
    rel = "frames/f000001.jpg"
    payload = b"\xff\xd8 frame"
    (session_dir / rel).write_bytes(payload)
    artifact_id = store.add_artifact(
        "s1", "frame", rel, len(payload), "d" * 64, 1000, "caption", "held"
    )
    store.release([artifact_id], {"frame": ["mail"]})

    many = [f"person{index:04d}@example.com" for index in range(30)]
    # The diagnostic the queue keeps is truncated at 500 characters, which
    # cuts the list after roughly twenty addresses; the structured state
    # holds the complete set.
    truncated_error = "mail server refused " + ", ".join(many)
    assert len(truncated_error) > 500
    store.mark_retry(
        artifact_id, "mail", truncated_error, retry_after_s=600,
        pending_state=json.dumps({"refused_recipients": many}),
    )

    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "security": "none",
        "sender": "phone@example.com", "recipients": many, "max_batch_mb": 1,
    })
    queued = store.pending("mail", 10, 10**13)
    sink._seed_pending(queued)

    assert sink._pending[artifact_id] == frozenset(many), "all 30 refused recipients are waiting again"
    store.close()


def test_the_waiting_set_falls_back_to_the_error_text_for_old_queues(tmp_path):
    """Items queued by an older build are still seeded from the diagnostic."""
    from screen_timeline.store import Store

    store = Store(tmp_path / "queue.db")
    session_dir = tmp_path / "sessions" / "s1"
    (session_dir / "frames").mkdir(parents=True, exist_ok=True)
    store.create_session("s1", "live", session_dir, 1000)
    rel = "frames/f000001.jpg"
    (session_dir / rel).write_bytes(b"\xff\xd8 frame")
    artifact_id = store.add_artifact("s1", "frame", rel, 11, "d" * 64, 1000, "caption", "held")
    store.release([artifact_id], {"frame": ["mail"]})
    store.mark_retry(artifact_id, "mail", "mail server refused other@example.com; may be delivered twice")

    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "other@example.com"], "max_batch_mb": 1,
    })
    queued = store.pending("mail", 10, 10**13)
    sink._seed_pending(queued)

    assert sink._pending[artifact_id] == frozenset({"other@example.com"})
    store.close()


def test_a_transient_send_failure_keeps_the_waiting_set(tmp_path):
    """A failure that carries no verdict must not clear the durable state."""
    from screen_timeline.store import Store

    store = Store(tmp_path / "queue.db")
    session_dir = tmp_path / "sessions" / "s1"
    (session_dir / "frames").mkdir(parents=True, exist_ok=True)
    store.create_session("s1", "live", session_dir, 1000)
    (session_dir / "frames" / "f000001.jpg").write_bytes(b"\xff\xd8 frame")
    artifact_id = store.add_artifact("s1", "frame", "frames/f000001.jpg", 11, "d" * 64, 1000, "caption", "held")
    store.release([artifact_id], {"frame": ["mail"]})

    controller_module = pytest.importorskip("aiosmtpd.controller")

    class Refuse:
        def __init__(self):
            self.refusing = {"other@example.com"}

        async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
            if address in self.refusing:
                return "452 4.2.2 mailbox full"
            envelope.rcpt_tos.append(address)
            return "250 OK"

        async def handle_DATA(self, server, session, envelope):
            return "250 OK"

    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    handler = Refuse()
    controller = controller_module.Controller(handler, hostname="127.0.0.1", port=port, ready_timeout=10)
    controller.start()

    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "other@example.com"], "max_batch_mb": 1,
    })
    # First attempt: me accepted, other refused temporarily.
    first = sink.send(make_items(tmp_path, 1))
    assert not first[1].ok and first[1].state == {"refused_recipients": ["other@example.com"]}
    store.mark_retry(artifact_id, "mail", first[1].error, first[1].retry_after_s,
                     pending_state=json.dumps(first[1].state))

    # Second attempt: the server is gone entirely. No delivery happened, so
    # the waiting set travels with the result unchanged.
    controller.stop()
    second = sink.send(make_items(tmp_path, 1))
    assert not second[1].ok
    assert second[1].state == {"refused_recipients": ["other@example.com"]}
    store.mark_retry(artifact_id, "mail", second[1].error, second[1].retry_after_s,
                     pending_state=json.dumps(second[1].state))

    # A restart must still wait for other@example.com only.
    restarted = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "other@example.com"], "max_batch_mb": 1,
    })
    restarted._seed_pending(store.pending("mail", 10, 10**13))
    assert restarted._pending[artifact_id] == frozenset({"other@example.com"}), (
        "the transient failure must not widen the retry back to everyone"
    )

    # A retry result without a verdict clears the stored set: the sink says
    # nothing is waiting, and a stale set (a recipient removed and later
    # re-added) must never narrow a later attempt. The sink itself carries
    # the set on every retry that means one.
    store.mark_retry(artifact_id, "mail", "sending failed: connection dropped", 60)
    assert store.pending("mail", 10, 10**13)[0].pending_state == "", (
        "an empty verdict clears the waiting set so it cannot go stale"
    )
    store.close()


def test_the_state_survives_even_a_very_long_refusal_list(tmp_path):
    """The durable set is stored whole, whatever its size."""
    from screen_timeline.store import Store

    store = Store(tmp_path / "queue.db")
    session_dir = tmp_path / "sessions" / "s1"
    (session_dir / "frames").mkdir(parents=True, exist_ok=True)
    store.create_session("s1", "live", session_dir, 1000)
    (session_dir / "frames" / "f000001.jpg").write_bytes(b"\xff\xd8 frame")
    artifact_id = store.add_artifact("s1", "frame", "frames/f000001.jpg", 11, "d" * 64, 1000, "caption", "held")
    store.release([artifact_id], {"frame": ["mail"]})

    many = [f"person{index:04d}@example.com" for index in range(700)]
    state = json.dumps({"refused_recipients": many})
    assert len(state) > 16384, "the test needs a set the old cap would have truncated"
    store.mark_retry(artifact_id, "mail", "mail server refused many", 600.0, pending_state=state)

    queued = store.pending("mail", 10, 10**13)
    assert queued[0].pending_state == state, "the stored state is byte-identical"
    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "security": "none",
        "sender": "phone@example.com", "recipients": many, "max_batch_mb": 1,
    })
    sink._seed_pending(queued)
    assert sink._pending[artifact_id] == frozenset(many)
    store.close()


def test_a_transient_failure_of_a_full_group_claims_no_refusals(tmp_path):
    """Nothing was delivered, so the waiting set is the configured list as it is then."""
    from screen_timeline.store import Store

    store = Store(tmp_path / "queue.db")
    session_dir = tmp_path / "sessions" / "s1"
    (session_dir / "frames").mkdir(parents=True, exist_ok=True)
    store.create_session("s1", "live", session_dir, 1000)
    (session_dir / "frames" / "f000001.jpg").write_bytes(b"\xff\xd8 frame")
    artifact_id = store.add_artifact("s1", "frame", "frames/f000001.jpg", 11, "d" * 64, 1000, "caption", "held")
    store.release([artifact_id], {"frame": ["mail"]})

    controller_module = pytest.importorskip("aiosmtpd.controller")

    class Gone:
        async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
            raise AssertionError("no connection should reach the server")

        async def handle_DATA(self, server, session, envelope):
            return "250 OK"

    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    controller = controller_module.Controller(Gone(), hostname="127.0.0.1", port=port, ready_timeout=10)
    controller.start()
    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "other@example.com"], "max_batch_mb": 1,
    })
    first = sink.send(make_items(tmp_path, 1))
    controller.stop()

    assert not first[1].ok
    assert first[1].state is None, "nobody refused: the item is not waiting on a subset"
    store.mark_retry(artifact_id, "mail", first[1].error, first[1].retry_after_s,
                     pending_state=json.dumps(first[1].state) if first[1].state else "")
    assert store.pending("mail", 10, 10**13)[0].pending_state == ""

    # A recipient added while the item waited must still receive it.
    wider = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "security": "none",
        "sender": "phone@example.com",
        "recipients": ["me@example.com", "other@example.com", "new@example.com"], "max_batch_mb": 1,
    })
    queued = store.pending("mail", 10, 10**13)
    wider._seed_pending(queued)
    assert wider._pending.get(artifact_id) is None, "the item goes to the whole current list"
    store.close()


def test_a_data_phase_4xx_on_a_partial_group_keeps_its_waiting_set(tmp_path):
    """A retry result that means something carries the set it means."""
    from screen_timeline.store import Store

    store = Store(tmp_path / "queue.db")
    session_dir = tmp_path / "sessions" / "s1"
    (session_dir / "frames").mkdir(parents=True, exist_ok=True)
    store.create_session("s1", "live", session_dir, 1000)
    (session_dir / "frames" / "f000001.jpg").write_bytes(b"\xff\xd8 frame")
    artifact_id = store.add_artifact("s1", "frame", "frames/f000001.jpg", 11, "d" * 64, 1000, "caption", "held")
    store.release([artifact_id], {"frame": ["mail"]})

    controller_module = pytest.importorskip("aiosmtpd.controller")

    class Flaky:
        def __init__(self):
            self.refusing = {"other@example.com"}
            self.fail_data = False

        async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
            if address in self.refusing:
                return "452 4.2.2 mailbox full"
            envelope.rcpt_tos.append(address)
            return "250 OK"

        async def handle_DATA(self, server, session, envelope):
            if self.fail_data:
                return "421 4.2.1 service not available"
            return "250 OK"

    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    handler = Flaky()
    controller = controller_module.Controller(handler, hostname="127.0.0.1", port=port, ready_timeout=10)
    controller.start()

    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "other@example.com"], "max_batch_mb": 1,
    })
    # First attempt: me accepted, other refused temporarily.
    first = sink.send(make_items(tmp_path, 1))
    assert first[1].state == {"refused_recipients": ["other@example.com"]}
    store.mark_retry(artifact_id, "mail", first[1].error, first[1].retry_after_s,
                     pending_state=json.dumps(first[1].state))

    # Second attempt: the retry to other@example.com gets past RCPT (the
    # refusal has cleared) but the message itself is rejected with a
    # temporary 421.
    handler.refusing = set()
    handler.fail_data = True
    second = sink.send(make_items(tmp_path, 1))
    assert not second[1].ok and not second[1].permanent
    assert second[1].state == {"refused_recipients": ["other@example.com"]}, (
        "the retry still waits for the refused recipient, nobody else"
    )
    store.mark_retry(artifact_id, "mail", second[1].error, second[1].retry_after_s,
                     pending_state=json.dumps(second[1].state))
    controller.stop()

    restarted = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "other@example.com"], "max_batch_mb": 1,
    })
    restarted._seed_pending(store.pending("mail", 10, 10**13))
    assert restarted._pending[artifact_id] == frozenset({"other@example.com"}), (
        "a restart must not mail the attachment to me@example.com a second time"
    )
    store.close()


def test_the_redirect_guard_rules():
    import urllib.parse

    https = urllib.parse.urlsplit("https://shots.example.com/ingest")
    http = urllib.parse.urlsplit("http://shots.example.com/ingest")
    assert _redirect_allowed(http, urllib.parse.urlsplit("https://shots.example.com/ingest/x"))
    assert _redirect_allowed(http, urllib.parse.urlsplit("http://shots.example.com:80/ingest/x?signature=1"))
    assert not _redirect_allowed(https, urllib.parse.urlsplit("http://shots.example.com/ingest/x")), "no TLS downgrade"
    assert not _redirect_allowed(https, urllib.parse.urlsplit("https://other.example.com/ingest/x")), "no other host"
    assert not _redirect_allowed(http, urllib.parse.urlsplit("http://shots.example.com:9/ingest/x")), "no other port"
    assert not _redirect_allowed(http, urllib.parse.urlsplit("ftp://shots.example.com/x"))


def test_http_sink_wrong_token_pauses_the_destination(tmp_path, upload_server):
    url, received = upload_server
    sink = HttpSink({"name": "server", "type": "http", "url": url, "token": "wrong-token-000000000"})
    with pytest.raises(SinkError):
        sink.check()
    with pytest.raises(SinkUnavailable):
        sink.send(make_items(tmp_path, 1))
    assert not received.exists() or not any(received.rglob("*.jpg"))


def test_http_sink_unreachable_server_is_unavailable(tmp_path):
    sink = HttpSink({"name": "server", "type": "http", "url": "http://127.0.0.1:9", "timeout_s": 2})
    with pytest.raises(SinkUnavailable):
        sink.send(make_items(tmp_path, 1))


def test_receiver_rejects_bad_checksum_and_unsafe_paths(tmp_path, upload_server):
    import http.client
    from urllib.parse import urlsplit

    url, received = upload_server
    host = urlsplit(url)

    def put(path: str, body: bytes, digest: str | None = None, token: str = TOKEN):
        connection = http.client.HTTPConnection(host.hostname, host.port, timeout=10)
        headers = {"Authorization": f"Bearer {token}", "Content-Length": str(len(body))}
        if digest is not None:
            headers["X-Content-SHA256"] = digest
        connection.request("PUT", path, body=body, headers=headers)
        response = connection.getresponse()
        payload = json.loads(response.read())
        connection.close()
        return response.status, payload

    assert put("/s1/frames/a.jpg", b"data", hashlib.sha256(b"data").hexdigest())[0] == 201
    assert put("/s1/frames/b.jpg", b"data", "0" * 64)[0] == 422
    assert not (received / "s1" / "frames" / "b.jpg").exists()
    assert put("/s1/%2e%2e/%2e%2e/escape.jpg", b"data")[0] == 400
    assert put("/onlyonepart", b"data")[0] == 400
    assert put("/s1/.hidden", b"data")[0] == 400
    assert put("/s1/frames/c.jpg", b"data", token="nope")[0] == 401
    assert not (tmp_path / "escape.jpg").exists()
    assert receiver.split_path("/a/b/../c") is None
    assert receiver.split_path("/sess/frames/f000001.jpg") == ["sess", "frames", "f000001.jpg"]


@pytest.mark.skipif(shutil.which("rclone") is None, reason="rclone is not installed")
def test_rclone_sink_copies_with_real_rclone(tmp_path):
    items = make_items(tmp_path)
    remote = f":local:{tmp_path / 'cloud'}"
    sink = RcloneSink({"name": "cloud", "type": "rclone", "remote": remote})
    assert "reachable" in sink.check()
    results = sink.send(items)
    assert all(result.ok for result in results.values())
    for item in items:
        assert (tmp_path / "cloud" / item.session_id / item.rel_path).read_bytes() == Path(item.path).read_bytes()


@pytest.mark.skipif(shutil.which("rclone") is None, reason="rclone is not installed")
def test_rclone_sink_unknown_remote_is_unavailable(tmp_path):
    sink = RcloneSink({"name": "cloud", "type": "rclone", "remote": "no_such_remote_xyz:folder"})
    with pytest.raises(SinkUnavailable):
        sink.send(make_items(tmp_path, 1))
    with pytest.raises(SinkError):
        sink.check()


@pytest.fixture()
def ssh_server(tmp_path):
    sshd = shutil.which("sshd") or "/usr/sbin/sshd"
    if not Path(sshd).exists() or shutil.which("rsync") is None or shutil.which("ssh-keygen") is None:
        pytest.skip("sshd, rsync or ssh-keygen is not available")
    folder = tmp_path / "sshd"
    folder.mkdir()
    for name in ("host_key", "client_key"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(folder / name)], check=True)
    shutil.copy(folder / "client_key.pub", folder / "authorized_keys")
    (folder / "authorized_keys").chmod(0o600)
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (folder / "sshd_config").write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {folder}/host_key\nPidFile {folder}/sshd.pid\n"
        f"AuthorizedKeysFile {folder}/authorized_keys\nPasswordAuthentication no\nUsePAM no\nStrictModes no\n"
    )
    started = subprocess.run([sshd, "-f", str(folder / "sshd_config"), "-E", str(folder / "sshd.log")])
    if started.returncode != 0:
        pytest.skip("sshd could not be started here")
    time.sleep(0.6)
    yield port, folder / "client_key"
    try:
        subprocess.run(["kill", (folder / "sshd.pid").read_text().strip()])
    except OSError:
        pass


def test_ssh_sink_transfers_with_rsync(tmp_path, ssh_server):
    port, key = ssh_server
    items = make_items(tmp_path)
    target = f"{getpass.getuser()}@127.0.0.1:{tmp_path / 'laptop'}"
    sink = SshSink({"name": "laptop", "type": "ssh", "target": target, "port": port, "identity_file": str(key)})
    assert "writable" in sink.check()
    results = sink.send(items)
    assert all(result.ok for result in results.values()), results
    for item in items:
        assert (tmp_path / "laptop" / item.session_id / item.rel_path).read_bytes() == Path(item.path).read_bytes()


def test_ssh_sink_unreachable_host_is_unavailable(tmp_path):
    if shutil.which("rsync") is None or shutil.which("ssh") is None:
        pytest.skip("rsync or ssh is not available")
    sink = SshSink({"name": "laptop", "type": "ssh", "target": "nobody@127.0.0.1:/tmp/x", "port": 9})
    with pytest.raises(SinkUnavailable):
        sink.send(make_items(tmp_path, 1))


class BotApi(BaseHTTPRequestHandler):
    """Answers like the Telegram Bot API for the calls the destination makes."""

    calls: list[tuple[str, int, bytes]] = []
    script: list[tuple[int, dict]] = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        method = self.path.rsplit("/", 1)[-1]
        assert self.path.startswith(f"/bot{BOT_TOKEN}/")
        type(self).calls.append((method, body.count(b'filename="'), body))
        if type(self).script:
            status, payload = type(self).script.pop(0)
        elif method == "getMe":
            status, payload = 200, {"ok": True, "result": {"username": "shots_bot"}}
        elif method == "getChat":
            status, payload = 200, {"ok": True, "result": {"type": "supergroup", "title": "Shots"}}
        else:
            status, payload = 200, {"ok": True, "result": {}}
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture()
def bot_api():
    BotApi.calls, BotApi.script = [], []
    server = ThreadingHTTPServer(("127.0.0.1", 0), BotApi)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def telegram(api_base: str, **extra) -> TelegramSink:
    options = {"name": "tg", "type": "telegram", "bot_token": BOT_TOKEN, "chat_id": "-1001234567890", "api_base": api_base}
    options.update(extra)
    assert validate_sink_options(options) == []
    return TelegramSink(options)


def test_telegram_groups_frames_into_albums_and_sends_docs_singly(tmp_path, bot_api):
    items = make_items(tmp_path, 5)
    doc_path = Path(items[0].session_dir) / "README.md"
    doc_path.write_text("# bundle")
    doc = Artifact(99, items[0].session_id, items[0].session_dir, "doc", "README.md", doc_path.stat().st_size,
                   "x", 5000, "README.md of session")
    sink = telegram(bot_api, group_size=4)
    assert "shots_bot" in sink.check()
    BotApi.calls.clear()
    results = sink.send(items + [doc])
    assert all(result.ok for result in results.values()) and len(results) == 6
    assert [(method, files) for method, files, _ in BotApi.calls] == [
        ("sendMediaGroup", 4), ("sendDocument", 1), ("sendDocument", 1),
    ]
    album = BotApi.calls[0][2]
    assert b'"type": "document"' in album and b"attach://file0" in album and b"-1001234567890" in album


def test_telegram_rate_limit_keeps_items_queued_and_pauses(tmp_path, bot_api):
    items = make_items(tmp_path, 3)
    sink = telegram(bot_api)
    BotApi.script = [(429, {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 7",
                            "parameters": {"retry_after": 7}})]
    before = time.time() * 1000
    assert sink.send(items) == {}
    assert 6000 <= sink.resume_at_ms - before <= 8500


def test_telegram_own_budget_defers_instead_of_hitting_the_limit(tmp_path, bot_api):
    items = make_items(tmp_path, 5)
    sink = telegram(bot_api, max_items_per_minute=3, group_size=10)
    first = sink.send(items)
    assert len(first) == 3 and all(result.ok for result in first.values())
    assert sink.send(items[3:]) == {}
    assert sink.resume_at_ms > time.time() * 1000 + 30_000


def test_telegram_bad_chat_or_token_pauses_and_never_leaks_the_token(tmp_path, bot_api):
    items = make_items(tmp_path, 1)
    sink = telegram(bot_api)
    BotApi.script = [(400, {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"})]
    with pytest.raises(SinkUnavailable):
        sink.send(items)
    BotApi.script = [(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})]
    with pytest.raises(SinkUnavailable) as caught:
        sink.send(items)
    assert BOT_TOKEN not in str(caught.value)
    unreachable = telegram("http://127.0.0.1:9")
    with pytest.raises(SinkUnavailable) as caught:
        unreachable.send(items)
    assert BOT_TOKEN not in str(caught.value)


def test_telegram_rejected_file_is_isolated(tmp_path, bot_api):
    items = make_items(tmp_path, 3)
    sink = telegram(bot_api)
    bad = {"ok": False, "error_code": 400, "description": "Bad Request: file must be non-empty"}
    BotApi.script = [(400, bad), (200, {"ok": True, "result": {}}), (400, bad), (200, {"ok": True, "result": {}})]
    results = sink.send(items)
    assert [results[i].ok for i in (1, 2, 3)] == [True, False, True]
    assert results[2].permanent


def test_telegram_refuses_files_over_the_bot_limit(tmp_path, bot_api):
    items = make_items(tmp_path, 1)
    big = Artifact(1, items[0].session_id, items[0].session_dir, "frame", items[0].rel_path,
                   51 * 1024 * 1024, "x", 1, "")
    sink = telegram(bot_api)
    # Size is checked against the queue record before anything is read or sent.
    result = sink.send([big])[1]
    assert not result.ok and result.permanent
    assert BotApi.calls == []


@pytest.fixture()
def smtp_server():
    controller_module = pytest.importorskip("aiosmtpd.controller")

    class Collect:
        def __init__(self):
            self.messages = []

        async def handle_DATA(self, server, session, envelope):
            self.messages.append((envelope.mail_from, envelope.rcpt_tos, envelope.content))
            return "250 OK"

    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    handler = Collect()
    controller = controller_module.Controller(handler, hostname="127.0.0.1", port=port, ready_timeout=10)
    controller.start()
    yield port, handler
    controller.stop()


def test_email_sink_batches_attachments_within_the_size_limit(tmp_path, smtp_server):
    import email
    from email import policy

    port, handler = smtp_server
    items = make_items(tmp_path, 4)
    options = {
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com"], "max_batch_mb": 1,
    }
    assert validate_sink_options(options) == []
    sink = EmailSink(options)
    assert "accepted" in sink.check()
    sink._limit_bytes = items[0].bytes + items[1].bytes + 10
    first = sink.send(items)
    assert sorted(first) == [1, 2] and all(result.ok for result in first.values())
    second = sink.send(items[2:])
    assert sorted(second) == [3, 4]
    assert len(handler.messages) == 2
    sender, recipients, content = handler.messages[0]
    assert sender == "phone@example.com" and recipients == ["me@example.com"]
    message = email.message_from_bytes(content, policy=policy.default)
    attachments = list(message.iter_attachments())
    assert [a.get_filename() for a in attachments] == ["frames_f000001.jpg", "frames_f000002.jpg"]
    assert attachments[0].get_payload(decode=True) == Path(items[0].path).read_bytes()
    assert items[0].session_id in message["Subject"]


@pytest.fixture()
def refusing_smtp_server():
    """A mail server that refuses one recipient, permanently or temporarily."""
    controller_module = pytest.importorskip("aiosmtpd.controller")

    class Refuse:
        def __init__(self):
            self.messages = []
            self.code = "550 5.1.1 no such user"
            self.refusing = True

        async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
            if address == "bad@example.com" and self.refusing:
                return self.code
            envelope.rcpt_tos.append(address)
            return "250 OK"

        async def handle_DATA(self, server, session, envelope):
            self.messages.append((envelope.mail_from, list(envelope.rcpt_tos), envelope.content))
            return "250 OK"

    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    handler = Refuse()
    controller = controller_module.Controller(handler, hostname="127.0.0.1", port=port, ready_timeout=10)
    controller.start()
    yield port, handler
    controller.stop()


def test_email_sink_does_not_call_a_partial_refusal_delivered(tmp_path, refusing_smtp_server):
    port, handler = refusing_smtp_server
    items = make_items(tmp_path, 2)
    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "bad@example.com"], "max_batch_mb": 1,
    })
    results = sink.send(items)
    assert sorted(results) == [1, 2]
    for result in results.values():
        assert not result.ok, "a refused recipient means the files did not reach everyone"
        assert "bad@example.com" in result.error
    assert handler.messages and handler.messages[0][1] == ["me@example.com"]


def test_email_sink_retries_only_the_recipients_that_refused(tmp_path, refusing_smtp_server):
    """A temporary refusal must not re-mail the recipients that already have the files."""
    port, handler = refusing_smtp_server
    handler.code = "452 4.2.2 mailbox full"
    items = make_items(tmp_path, 1)
    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "bad@example.com"], "max_batch_mb": 1,
    })
    first = sink.send(items)
    assert not first[1].ok and not first[1].permanent
    assert handler.messages[0][1] == ["me@example.com"]

    handler.refusing = False
    handler.messages.clear()
    retried = sink.send(items)
    assert retried[1].ok
    assert handler.messages[0][1] == ["bad@example.com"], "only the refused recipient is retried"

    handler.messages.clear()
    fresh = make_items(tmp_path, 1, session="20260102-000000-abcd", id_offset=1)
    result = sink.send(fresh)
    assert result[fresh[0].id].ok
    assert set(handler.messages[-1][1]) == {"me@example.com", "bad@example.com"}, "the full list is used again"


def test_email_sink_new_items_reach_everyone_while_a_retry_is_waiting(tmp_path, refusing_smtp_server):
    """Files queued after a refusal must still go to every recipient."""
    port, handler = refusing_smtp_server
    handler.code = "452 4.2.2 mailbox full"
    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "bad@example.com"], "max_batch_mb": 1,
    })
    stuck = make_items(tmp_path, 1)
    sink.send(stuck)

    later = make_items(tmp_path, 1, session="20260102-000000-abcd", id_offset=1)
    handler.refusing = False
    later_result = sink.send(later)
    assert later_result[later[0].id].ok, "a new item is not held back by an unrelated refusal"
    assert set(handler.messages[-1][1]) == {"me@example.com", "bad@example.com"}

    handler.messages.clear()
    done = sink.send(stuck)
    assert done[stuck[0].id].ok
    assert handler.messages[0][1] == ["bad@example.com"], "the refused item still retries alone"
    assert sink.recipients == ["me@example.com", "bad@example.com"]


def test_email_sink_split_batches_go_to_their_own_recipients(tmp_path, refusing_smtp_server):
    """Items with different waiting sets cannot share one message."""
    port, handler = refusing_smtp_server
    handler.code = "452 4.2.2 mailbox full"
    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "bad@example.com"], "max_batch_mb": 1,
    })
    first = make_items(tmp_path, 1)
    sink.send(first)
    second = make_items(tmp_path, 1, session="20260102-000000-abcd", id_offset=1)
    handler.refusing = False
    sink.send(second)
    done = sink.send(first)
    assert done[first[0].id].ok
    assert handler.messages[-1][1] == ["bad@example.com"]


def test_email_sink_keeps_earlier_group_results_when_a_later_group_fails(tmp_path, smtp_server, monkeypatch):
    """A group that failed must not unsend the groups that succeeded before it."""
    port, handler = smtp_server
    items = make_items(tmp_path, 2)
    waiting, fresh = items
    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "other@example.com"], "max_batch_mb": 1,
    })
    # One message went out before and one recipient refused it temporarily, so
    # that item waits for that address alone while the next one is brand new.
    sink._pending[waiting.id] = frozenset({"other@example.com"})
    real_connect = sink._connect
    calls: list[int] = []

    def flaky_connect():
        calls.append(1)
        if len(calls) == 2:
            from screen_timeline.sinks import SinkUnavailable
            raise SinkUnavailable("cannot reach the mail server: connection dropped", retry_after_s=60)
        return real_connect()

    monkeypatch.setattr(sink, "_connect", flaky_connect)

    results = sink.send(items)

    assert results[waiting.id].ok, "the group that finished first keeps its delivery"
    assert not results[fresh.id].ok
    assert results[fresh.id].retry_after_s == 60
    # The failed group went to every recipient, so nothing was refused: the
    # next attempt goes to the whole list again, not to a frozen subset.
    assert sink._pending.get(fresh.id) is None
    assert sink._pending.get(waiting.id) is None


def test_email_sink_remembers_refused_recipients_across_a_restart(tmp_path, refusing_smtp_server):
    """The refusal is stored with the item, so a restart cannot re-mail everyone."""
    from screen_timeline.store import Store

    port, handler = refusing_smtp_server
    handler.code = "452 4.2.2 mailbox full"
    items = make_items(tmp_path, 1)
    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "bad@example.com"], "max_batch_mb": 1,
    })
    first = sink.send(items)
    assert not first[1].ok and not first[1].permanent
    assert "bad@example.com" in first[1].error

    # The queue recorded the refusal on the item; a new sink (as after a
    # restart) must pick it up instead of starting from the full list.
    store = Store(tmp_path / "queue.db")
    session_dir = items[0].session_dir
    try:
        store.create_session("s1", "live", session_dir, 0)
    except Exception:
        pass  # the artifact row below reuses the session row
    artifact_id = store.add_artifact(
        "s1", "frame", items[0].rel_path, items[0].bytes, items[0].sha256, 0, "", "ready"
    )
    store.release([artifact_id], {"frame": ["mail"]})
    store.mark_retry(artifact_id, "mail", first[1].error, 0)
    record = store.pending("mail", 10, 10**15)[0]
    store.close()
    assert "bad@example.com" in record.last_error

    restarted = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com", "bad@example.com"], "max_batch_mb": 1,
    })
    handler.refusing = False
    handler.messages.clear()
    retried = restarted.send([record])
    assert retried[record.id].ok
    assert handler.messages[0][1] == ["bad@example.com"], "only the refused recipient is mailed after a restart"


def test_http_sink_follows_one_redirect(tmp_path):
    """A moved server is not a permanent failure for every file."""
    import http.server
    import threading

    moved = http.server.BaseHTTPRequestHandler
    hits: list[str] = []

    class Redirect(moved):
        def do_PUT(self):
            hits.append(self.path)
            if self.path.startswith("/moved/"):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                self.send_response(201)
                self.end_headers()
                self.wfile.write(b"ok")
                return
            self.send_response(301)
            self.send_header("Location", "/moved" + self.path)
            self.end_headers()

    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Redirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        items = make_items(tmp_path, 1)
        sink = HttpSink({
            "name": "server", "type": "http", "url": f"http://127.0.0.1:{port}/ingest", "token": "t" * 20,
        })
        results = sink.send(items)
        assert results[1].ok, "the redirect is followed and the file lands"
        assert hits.count("/moved/ingest/20260101-000000-abcd/frames/f000001.jpg") == 1
    finally:
        server.shutdown()
        server.server_close()


def test_email_sink_unreachable_server_is_unavailable(tmp_path):
    """An unreachable server is a retry, and the connectivity check still fails."""
    sink = EmailSink({
        "name": "mail", "type": "email", "smtp_host": "127.0.0.1", "smtp_port": 9, "security": "none",
        "sender": "phone@example.com", "recipients": ["me@example.com"],
    })
    results = sink.send(make_items(tmp_path, 1))
    assert not results[1].ok and not results[1].permanent and results[1].retry_after_s == 60
    with pytest.raises(SinkError):
        sink.check()


def test_build_sinks_skips_disabled_entries(tmp_path):
    sinks = build_sinks([
        {"name": "a", "type": "local", "path": str(tmp_path / "a")},
        {"name": "b", "type": "local", "path": str(tmp_path / "b"), "enabled": False},
        {"name": "c", "type": "local", "path": str(tmp_path / "c"), "kinds": ["doc"]},
    ])
    assert [sink.name for sink in sinks] == ["a", "c"]
    assert sinks[1].accepts("doc") and not sinks[1].accepts("frame")


def test_a_partial_refusal_is_remembered_in_full_after_a_restart(tmp_path):
    """A refusal list the diagnostic text cannot hold must not lose recipients."""
    from screen_timeline.store import Store

    many = [f"person{i:04d}@example.com" for i in range(120)]
    config = {
        "name": "alerts", "type": "email",
        "smtp_host": "mail.example.com", "recipients": many,
        "sender": "recorder@example.com",
    }
    assert EmailSink.validate(config) == []
    store = Store(tmp_path / "queue.db")
    session_dir = tmp_path / "sessions" / "s1"
    (session_dir / "frames").mkdir(parents=True, exist_ok=True)
    store.create_session("s1", "live", session_dir, 1000)
    (session_dir / "frames" / "f000001.jpg").write_bytes(b"\xff\xd8 frame")
    artifact = store.add_artifact("s1", "frame", "frames/f000001.jpg", 11, "d" * 64, 1000, "caption", "held")
    store.release([artifact], {"frame": [config["name"]]})
    # The diagnostic the queue keeps is truncated at 500 characters, which
    # holds barely twenty of the 120 addresses; the structured state carries
    # the complete set.
    store.mark_retry(
        artifact, config["name"], "mail server refused " + ", ".join(many), 600.0,
        pending_state=json.dumps({"refused_recipients": many}),
    )

    restarted = EmailSink(config)
    items = store.pending(config["name"], 1, 10**13)
    restarted._seed_pending(items)

    waiting = restarted._pending[artifact]
    assert waiting == set(many), f"{len(waiting)} of {len(many)} refused addresses remembered"
    store.close()


def test_retry_after_headers_translate_safely():
    """A Retry-After of 0 must not bypass the backoff, a huge one must be capped."""
    from screen_timeline.sinks import _retry_after_s

    assert _retry_after_s("") is None
    assert _retry_after_s("0") is None
    assert _retry_after_s("120") == 120.0
    assert _retry_after_s("100000") == 3600.0
    assert _retry_after_s("nonsense") is None
    import datetime

    at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=5)
    header = at.strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert 200.0 < _retry_after_s(header) <= 301.0


def test_a_telegram_outage_mid_batch_keeps_the_verdicts_already_earned(tmp_path, bot_api):
    """Frames posted before an outage stay posted; only the rest is retried."""
    items = make_items(tmp_path, 8)
    sink = telegram(bot_api, group_size=4)
    BotApi.script = [
        (200, {"ok": True, "result": {}}),
        (401, {"ok": False, "error_code": 401, "description": "Unauthorized"}),
    ]
    results = sink.send(items)
    assert set(results) == {1, 2, 3, 4}, "the album that went out keeps its verdicts"
    assert all(results[index].ok for index in (1, 2, 3, 4))
    assert sink.resume_at_ms > time.time() * 1000, "the outage pauses the destination"
