"""The web dashboard, driven with real session bundles and a real server."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

import screens as S
from conftest import make_frame, small

from dashboard import (
    Dashboard,
    dataset_jsonl,
    find_session,
    load_sessions,
    make_server,
    skill_document,
    unpack_session_zip,
)
from screen_timeline.config import Config
from screen_timeline.delivery import DeliveryManager
from screen_timeline.session import SessionWriter
from screen_timeline.sinks import build_sinks
from screen_timeline.store import Store

TOKEN = "dashboard-test-token-0123456789"


@pytest.fixture()
def store_dir(tmp_path):
    return tmp_path / "received"


def record_session(store_dir: Path, session_id: str, touches: bool = True) -> Path:
    """A real bundle, produced by the same session writer the phone runs."""
    config = Config()
    config.storage.data_dir = str(store_dir)
    store = Store(store_dir.parent / f"{session_id}.queue.db")
    delivery = DeliveryManager(store, build_sinks([]))
    writer = SessionWriter(config, store, delivery, session_id, True, 0)
    writer.begin(device={"model": "Pixel", "release": "13", "sdk": 33}, touch_log="available" if touches else "unavailable")
    states = [
        ["User: run the test suite"],
        ["User: run the test suite", "Agent: reading the repository"],
        ["User: run the test suite", "Agent: reading the repository", "Agent: editing tests/test_x.py"],
    ]
    for index, lines in enumerate(states):
        writer.on_frame(make_frame(small(S.chat(lines)), index * 4000))
        writer.tick(index * 4000 + 500)
        if touches and index > 0:
            # A tap just before the screen changes, so the timeline records it
            # as the cause of the next state.
            writer.add_touch("tap", index * 4000 - 800, index * 4000 - 700, 0.5, 0.4, 0.5, 0.4)
    writer.finish(20_000, "stopped")
    store.close()
    return store_dir / session_id


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """One dashboard over a folder with two real sessions."""
    root = tmp_path_factory.mktemp("store")
    record_session(root, "20260101-090000-aabb")
    record_session(root, "20260102-100000-ccdd", touches=False)
    instance = make_server(root, "127.0.0.1", 0, TOKEN, quiet=True)
    thread = __import__("threading").Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    yield root, f"http://127.0.0.1:{instance.server_address[1]}"
    instance.shutdown()
    instance.server_close()


def get(url: str, token: str = TOKEN, raw: bool = False):
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read()
            return response.status, body if raw else body.decode("utf-8")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")


def test_sessions_are_listed_from_their_manifests(server):
    root, base = server
    status, page = get(base + "/")
    assert status == 200
    assert "20260101-090000-aabb" in page and "20260102-100000-ccdd" in page
    status, payload = get(base + "/api/sessions")
    data = json.loads(payload)
    ids = [entry["session_id"] for entry in data["sessions"]]
    assert ids == ["20260102-100000-ccdd", "20260101-090000-aabb"], "newest first"


def test_the_viewer_serves_the_timeline_with_frames(server):
    root, base = server
    status, page = get(base + "/session/20260101-090000-aabb")
    assert status == 200 and "timeline" in page
    session = find_session(root, "20260101-090000-aabb")
    frames = [r for r in session.timeline() if r["type"] == "frame"]
    assert frames, "the recorded session kept screenshots"
    frame = frames[0]
    status, raw = get(base + "/file/20260101-090000-aabb/" + frame["file"], raw=True)
    assert status == 200
    assert raw == (session.directory / frame["file"]).read_bytes()


def test_unsafe_file_paths_are_refused(server):
    root, base = server
    assert get(base + "/file/20260101-090000-aabb/../queue.db")[0] == 400
    assert get(base + "/file/..%2F..%2Fetc/passwd")[0] in (400, 404)
    assert get(base + "/file/20260101-090000-aabb/frames/%2e%2e/secret")[0] in (400, 404)


def test_the_dataset_export_lists_frames_touches_and_ocr(server, tmp_path):
    root, base = server
    session = find_session(root, "20260101-090000-aabb")
    first_frame = next(r for r in session.timeline() if r["type"] == "frame")
    ocr_dir = session.directory / "ocr"
    ocr_dir.mkdir(exist_ok=True)
    (ocr_dir / f"{first_frame['id']}.txt").write_text("User: run the test suite\n", encoding="utf-8")

    status, body = get(base + "/api/session/20260101-090000-aabb/dataset")
    lines = [json.loads(line) for line in body.splitlines()]
    frames = [line for line in lines if line["type"] == "frame"]
    touches = [line for line in lines if line["type"] == "touch"]
    assert status == 200 and frames and touches
    assert frames[0]["ocr"] == "User: run the test suite"
    assert all(line["session_id"] == "20260101-090000-aabb" for line in lines)
    assert dataset_jsonl(session) == body, "the module and the server agree"


def test_the_skill_export_reconstructs_states_and_transitions(server):
    root, base = server
    session = find_session(root, "20260101-090000-aabb")
    status, document = get(base + "/api/session/20260101-090000-aabb/skill")
    assert status == 200
    assert session.session_id in document
    assert "## States" in document and "## Actions and transitions" in document
    # The two taps the session recorded each changed the screen, so both must
    # appear as transitions between the states around them.
    assert document.count("->") >= 2
    assert "Android 13" in document
    assert "ocr/" in document
    assert skill_document(session) == document
    # A session without touches says so instead of inventing actions.
    plain = skill_document(find_session(root, "20260102-100000-ccdd"))
    assert "No touch had a visible effect" in plain


def test_a_wrong_token_is_refused(server):
    root, base = server
    assert get(base + "/", token="wrong-token-wrong-token")[0] == 401
    assert get(base + "/api/sessions", token="")[0] == 401


def test_a_query_token_earns_a_cookie(server):
    root, base = server
    request = urllib.request.Request(base + f"/?token={TOKEN}")
    with urllib.request.urlopen(request, timeout=15) as response:
        cookie = response.headers.get("Set-Cookie", "")
        assert "screen_timeline_token=" in cookie


def test_upload_accepts_a_real_bundle_zip(server, tmp_path):
    root, base = server
    source = record_session(tmp_path / "fresh", "20260103-110000-eeff")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in source.rglob("*"):
            if path.is_file():
                archive.write(path, path.relative_to(source))
    payload = buffer.getvalue()

    request = urllib.request.Request(
        base + "/upload", data=payload, method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/zip"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        result = json.loads(response.read())
    assert result["ok"] is True and result["session_id"] == "20260103-110000-eeff"
    assert find_session(root, "20260103-110000-eeff") is not None
    assert (root / "20260103-110000-eeff" / "manifest.json").is_file()

    # A second upload of the same session is refused unless replace is asked.
    request = urllib.request.Request(
        base + "/upload", data=payload, method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    try:
        urllib.request.urlopen(request, timeout=30)
        raise AssertionError("the duplicate upload should have been refused")
    except urllib.error.HTTPError as error:
        assert error.code == 422

    request = urllib.request.Request(
        base + "/upload", data=payload, method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}", "X-Replace": "1"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        assert json.loads(response.read())["ok"] is True


def test_upload_rejects_broken_archives(server):
    root, base = server
    request = urllib.request.Request(
        base + "/upload", data=b"not a zip", method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    try:
        urllib.request.urlopen(request, timeout=15)
        raise AssertionError("a broken archive should have been refused")
    except urllib.error.HTTPError as error:
        assert error.code == 422 and "not a zip" in error.read().decode()


def test_upload_refuses_an_archive_that_messes_with_paths(server, tmp_path):
    root, base = server
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("manifest.json", json.dumps({"session_id": "evil-session"}))
        archive.writestr("../escape.txt", "nope")
    request = urllib.request.Request(
        base + "/upload", data=buffer.getvalue(), method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    try:
        urllib.request.urlopen(request, timeout=15)
        raise AssertionError("an unsafe archive should have been refused")
    except urllib.error.HTTPError as error:
        assert error.code == 422
    assert not (root / "escape.txt").exists()


def test_the_module_level_unpacker_matches_the_server(server, tmp_path):
    root, _base = server
    source = record_session(tmp_path / "second", "20260104-120000-ffaa")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in source.rglob("*"):
            if path.is_file():
                archive.write(path, path.relative_to(source))
    session_id, manifest = unpack_session_zip(root, buffer.getvalue())
    assert session_id == "20260104-120000-ffaa"
    assert manifest["session_id"] == session_id
    assert load_sessions(root)[0].session_id == session_id


def test_a_browser_style_multipart_upload_lands(server, tmp_path):
    root, base = server
    source = record_session(tmp_path / "third", "20260105-130000-aabb")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in source.rglob("*"):
            if path.is_file():
                archive.write(path, path.relative_to(source))
    boundary = "dashtestboundary12345"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="session"; filename="session.zip"\r\n'
        "Content-Type: application/zip\r\n\r\n"
    ).encode("utf-8") + buffer.getvalue() + f"\r\n--{boundary}--\r\n".encode("utf-8")
    request = urllib.request.Request(
        base + "/upload", data=body, method="POST",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        result = json.loads(response.read())
    assert result["ok"] and result["session_id"] == "20260105-130000-aabb"


def test_interrupted_and_battery_sessions_show_their_end(server, tmp_path):
    """The library is where a recovery or a battery stop is visible at a glance."""
    from screen_timeline.session import recover_sessions

    root = tmp_path / "ends"
    config = Config()
    config.storage.data_dir = str(root)
    store = Store(root.parent / "ends.queue.db")
    delivery = DeliveryManager(store, build_sinks([]))
    writer = SessionWriter(config, store, delivery, "20260106-140000-bbcc", True, 0)
    writer.begin()
    writer.on_frame(make_frame(small(S.chat(["User: hello"])), 0))
    writer.tick(500)
    recover_sessions(config, store, delivery)
    store.close()

    session = find_session(root, "20260106-140000-bbcc")
    assert session is not None
    assert session.manifest["end_reason"] == "interrupted"
    assert session.manifest["complete"] is False
    page = _viewer_html(session)
    assert "interrupted" in page


def _viewer_html(session) -> str:
    from dashboard import _viewer_page

    return _viewer_page(session)


def test_the_handler_is_a_real_dashboard_handler():
    from http.server import BaseHTTPRequestHandler

    assert issubclass(Dashboard, BaseHTTPRequestHandler)
