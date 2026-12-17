"""The web dashboard, driven with real session bundles and a real server."""

from __future__ import annotations

import html as html_module
import io
import json
import os
import re
import shutil
import time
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
from dashboard import clean_upload_litter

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
    _SERVER[0] = root
    _SERVER[1] = f"http://127.0.0.1:{instance.server_address[1]}"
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


def _server_root() -> Path:
    return _urls()[0]


def _base_url() -> str:
    return _urls()[1]


def _urls() -> tuple[Path, str]:
    return _SERVER[0], _SERVER[1]


_SERVER: list = [None, None]  # filled by the server fixture


def zip_of(source: Path) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in source.rglob("*"):
            if path.is_file():
                archive.write(path, path.relative_to(source))
    return buffer.getvalue()


def test_a_failed_replacement_keeps_the_original_session(server, tmp_path):
    """A corrupt archive must not destroy the session it was meant to replace."""
    root, base = server
    source = record_session(tmp_path / "keep", "20260107-150000-bbbb")
    good = zip_of(source)
    request = urllib.request.Request(
        base + "/upload", data=good, method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        assert json.loads(response.read())["ok"], "the original session must exist first"
    payload = bytearray(zip_of(source))
    # Corrupt one stored frame so extraction fails on the CRC check.
    names = zipfile.ZipFile(io.BytesIO(bytes(payload))).namelist()
    frame_name = next(name for name in names if "frames/" in name and name.endswith(".jpg"))
    with zipfile.ZipFile(io.BytesIO(bytes(payload))) as archive:
        info = archive.getinfo(frame_name)
        offset = info.header_offset + 30 + len(info.filename)
    payload[offset + 5] ^= 0xFF

    request = urllib.request.Request(
        base + "/upload", data=bytes(payload), method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}", "X-Replace": "1"},
    )
    try:
        urllib.request.urlopen(request, timeout=30)
        raise AssertionError("the corrupt archive should have been refused")
    except urllib.error.HTTPError as error:
        assert error.code == 422

    kept = find_session(root, "20260107-150000-bbbb")
    assert kept is not None, "the original session survived the failed replacement"
    assert (kept.directory / "manifest.json").is_file()
    frames = sorted((kept.directory / "frames").glob("*.jpg"))
    assert frames, "the original frames are untouched"
    assert not list(root.glob(".20260107-150000-bbbb*")), "no staging or backup litter is left behind"


def test_metadata_cannot_inject_html(server, tmp_path):
    """A crafted manifest is data, never markup."""
    root = _server_root()
    source = record_session(root, "20260108-16000-cccc")
    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["end_reason"] = "stopped' onmouseover='alert(1)"
    manifest["counts"] = {**manifest["counts"], "touches": "<img src=x onerror=alert(2)>"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    status, page = get(_base_url() + "/session/20260108-16000-cccc")

    assert status == 200
    assert "' onmouseover=" not in page, "the apostrophe must be escaped inside attributes"
    assert "<img src=x onerror" not in page, "counts must be escaped like any other field"
    assert "&lt;img src=x onerror" in page
    match = re.search(r'data-payload="([^"]*)"', page)
    assert match, "the timeline payload attribute is still present"
    payload = json.loads(html_module.unescape(match.group(1)))
    assert payload["manifest"]["end_reason"].startswith("stopped")


def test_ocr_reads_stay_inside_the_session(server, tmp_path):
    """A crafted frame id cannot turn the OCR lookup into an arbitrary read."""
    root, base = server
    session_dir = root / "20260109-170000-dddd"
    source = record_session(tmp_path / "ocrsrc", "20260109-170000-dddd")
    shutil.copytree(source, session_dir)
    (session_dir / "ocr").mkdir(exist_ok=True)  # the folder the lookup walks out of
    timeline = session_dir / "timeline.jsonl"
    lines = timeline.read_text(encoding="utf-8").splitlines()
    poisoned = []
    for line in lines:
        event = json.loads(line)
        if event.get("type") == "frame":
            event["id"] = "../../queue"
        poisoned.append(json.dumps(event))
    timeline.write_text("\n".join(poisoned) + "\n", encoding="utf-8")
    # The traversal from <session>/ocr/../../queue.txt lands here; it must
    # not be read.
    (root / "queue.txt").write_text("secret", encoding="utf-8")

    status, body = get(base + "/api/session/20260109-170000-dddd/dataset")
    frames = [json.loads(line) for line in body.splitlines() if json.loads(line)["type"] == "frame"]
    assert status == 200 and frames
    assert all(frame["ocr"] is None for frame in frames), "a non-frame id reads as no text"

    status, document = get(base + "/api/session/20260109-170000-dddd/skill")
    assert "secret" not in document
    assert (root / "queue.txt").read_text(encoding="utf-8") == "secret", "the file was never read"


def test_a_return_resolves_the_action_that_led_back(server, tmp_path):
    """A touch that goes back to an earlier state is a transition to it."""
    root, base = server
    session_dir = root / "20260110-180000-eeee"
    session_dir.mkdir(parents=True)
    timeline = [
        {"t_ms": 0, "type": "frame", "id": "f000001", "file": "frames/f000001.jpg", "class": "state",
         "trigger": "initial", "change_pct": 100.0},
        {"t_ms": 2000, "type": "touch", "gesture": "tap", "x": 0.5, "y": 0.5, "x_end": 0.5, "y_end": 0.5,
         "duration_ms": 100, "effect": "screen_changed"},
        {"t_ms": 4000, "type": "frame", "id": "f000002", "file": "frames/f000002.jpg", "class": "state",
         "trigger": "settled", "change_pct": 3.0},
        {"t_ms": 6000, "type": "touch", "gesture": "tap", "x": 0.2, "y": 0.2, "x_end": 0.2, "y_end": 0.2,
         "duration_ms": 100, "effect": "screen_changed"},
        {"t_ms": 8000, "type": "return", "same_as": "f000001", "away_ms": 4000},
        {"t_ms": 9000, "type": "touch", "gesture": "tap", "x": 0.3, "y": 0.3, "x_end": 0.3, "y_end": 0.3,
         "duration_ms": 100, "effect": "none"},
        {"t_ms": 12000, "type": "frame", "id": "f000003", "file": "frames/f000003.jpg", "class": "state",
         "trigger": "settled", "change_pct": 2.0},
    ]
    (session_dir / "timeline.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in timeline), encoding="utf-8"
    )
    (session_dir / "manifest.json").write_text(
        json.dumps({"schema": 1, "session_id": "20260110-180000-eeee", "source": "live",
                    "duration_ms": 12000, "complete": True, "end_reason": "stopped",
                    "counts": {"frames": 3, "state_frames": 3, "sample_frames": 0, "touches": 3}}),
        encoding="utf-8",
    )

    status, document = get(base + "/api/session/20260110-180000-eeee/skill")
    assert status == 200
    # f000002 -> f000001 through the return, and the no-effect touch after it
    # is not stolen by the later state.
    assert "On `f000002`, tap at (20 %, 20 %) -> `f000001`" in document
    assert "On `f000001`, tap at (30 %, 30 %)" not in document


def test_the_browser_replace_checkbox_is_honoured(server, tmp_path):
    root, base = server
    source = record_session(tmp_path / "again", "20260111-190000-ffff")
    payload = zip_of(source)

    def multipart(with_replace: bool) -> tuple[bytes, str]:
        boundary = "replaceboundary6789"
        parts = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="session"; filename="session.zip"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode("utf-8") + payload
        if with_replace:
            parts += (
                f"\r\n--{boundary}\r\n"
                'Content-Disposition: form-data; name="replace"\r\n\r\n1'
            ).encode("utf-8")
        parts += f"\r\n--{boundary}--\r\n".encode("utf-8")
        return parts, f"multipart/form-data; boundary={boundary}"

    body, content_type = multipart(False)
    request = urllib.request.Request(
        base + "/upload", data=body, method="POST",
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": content_type},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        assert json.loads(response.read())["ok"]

    body, content_type = multipart(True)
    request = urllib.request.Request(
        base + "/upload", data=body, method="POST",
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": content_type},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        assert json.loads(response.read())["ok"], "the checked box replaces the session"


def test_keyboard_stepping_targets_the_rendered_frames(server):
    viewer = _viewer_html(find_session(_server_root(), "20260101-090000-aabb"))
    assert ".record.state, .record.sample" in viewer, "stepping must select the rendered classes"
    assert ".record.frame" not in viewer, "the old, never-rendered class must be gone"


def test_corrupt_deflate_and_truncated_archives_are_client_errors(server, tmp_path):
    """A broken stream is a 422 with a reason, never a dropped connection."""
    root, base = server
    source = record_session(tmp_path / "deflate", "20260112-200000-gggg")

    # A deflate entry whose compressed bytes are garbage.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in source.rglob("*"):
            if path.is_file():
                archive.write(path, path.relative_to(source))
    raw = bytearray(buffer.getvalue())
    names = zipfile.ZipFile(io.BytesIO(bytes(raw))).namelist()
    frame_name = next(name for name in names if "frames/" in name and name.endswith(".jpg"))
    with zipfile.ZipFile(io.BytesIO(bytes(raw))) as archive:
        info = archive.getinfo(frame_name)
        offset = info.header_offset + 30 + len(info.filename) + len(info.extra)
    raw[offset + 2] ^= 0xFF

    request = urllib.request.Request(
        base + "/upload", data=bytes(raw), method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    try:
        urllib.request.urlopen(request, timeout=30)
        raise AssertionError("a corrupt deflate stream must be refused")
    except urllib.error.HTTPError as error:
        assert error.code == 422
        assert "corrupt entry" in error.read().decode("utf-8")

    # An archive that ends in the middle of an entry.
    truncated = zip_of(source)[:-200]
    request = urllib.request.Request(
        base + "/upload", data=truncated, method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}", "X-Replace": "1"},
    )
    try:
        urllib.request.urlopen(request, timeout=30)
        raise AssertionError("a truncated archive must be refused")
    except urllib.error.HTTPError as error:
        assert error.code == 422
    assert find_session(root, "20260112-200000-gggg") is None, "nothing half-arrived was kept"


def test_the_viewer_coerces_every_bundle_number(server, tmp_path):
    """Numbers from the bundle reach the page only through numeric coercion."""
    root, base = server
    session_dir = root / "20260113-210000-hhhh"
    source = record_session(tmp_path / "xss", "20260113-210000-hhhh")
    shutil.copytree(source, session_dir)
    timeline = session_dir / "timeline.jsonl"
    poison = '<img src=x onerror=alert(1)>'
    lines = []
    for line in timeline.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event.get("type") == "touch":
            event["duration_ms"] = poison
            event["x"] = poison
        if event.get("type") == "frame":
            event["t_ms"] = poison
        lines.append(json.dumps(event))
    timeline.write_text("\n".join(lines) + "\n", encoding="utf-8")

    status, page = get(base + "/session/20260113-210000-hhhh")

    assert status == 200
    script = page[page.index("<script>") : page.index("</script>")]
    for field in ("duration_ms", "frames_not_stored", "frames_removed", "percent", "t_ms", "x", "y"):
        assert f"+ r.{field}" not in script, f"{field} must go through num()"
        assert f"num(r.{field})" in script
    assert "num = v =>" in script
    # The poisoned values are still delivered as data (they render as 0), but
    # never as markup: the payload attribute is escaped server-side.
    assert "&lt;img src=x" in page and "<img src=x onerror" not in page


def test_dataset_frame_urls_work_on_this_server(server):
    root, base = server
    status, body = get(base + "/api/session/20260101-090000-aabb/dataset")
    frames = [json.loads(line) for line in body.splitlines() if json.loads(line)["type"] == "frame"]
    assert frames and all(frame["url"].startswith("/file/") for frame in frames)
    for frame in frames[:2]:
        fetch_status, raw = get(base + frame["url"], raw=True)
        assert fetch_status == 200
        assert raw == (find_session(root, "20260101-090000-aabb").directory / frame["file"]).read_bytes()


def test_a_corrupt_manifest_entry_is_a_client_error(server, tmp_path):
    """A zip whose manifest.json entry itself is broken gets a 422, not a dropped connection."""
    root, base = server
    source = record_session(tmp_path / "badmanifest", "20260117-010000-llll")
    payload = bytearray(zip_of(source))
    with zipfile.ZipFile(io.BytesIO(bytes(payload))) as archive:
        info = archive.getinfo("manifest.json")
        # ZIP_STORED payload starts right after the 30-byte local header and its name.
        offset = info.header_offset + 30 + len(info.filename)
    payload[offset] ^= 0xFF

    request = urllib.request.Request(
        base + "/upload", data=bytes(payload), method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    try:
        urllib.request.urlopen(request, timeout=30)
        raise AssertionError("a corrupt manifest entry must be refused")
    except urllib.error.HTTPError as error:
        assert error.code == 422
        assert "manifest" in error.read().decode("utf-8")
    assert find_session(root, "20260117-010000-llll") is None


def test_hostile_bundle_metadata_cannot_crash_the_pages(server):
    """Strings where numbers or objects belong are coerced, never a 500."""
    root, base = server
    session_dir = root / "20260118-020000-mmmm"
    session_dir.mkdir(parents=True)
    (session_dir / "manifest.json").write_text(json.dumps({
        "schema": 1, "session_id": "20260118-020000-mmmm", "source": {"deep": True},
        "duration_ms": "forever", "complete": "yes", "end_reason": {"a": []},
        "device": "Pixel", "screen": 1080, "counts": ["not", "a", "dict"],
        "detection": 7, "resumed_from": 17,
    }), encoding="utf-8")
    (session_dir / "timeline.jsonl").write_text("\n".join([
        json.dumps({"t_ms": "early", "type": "frame", "id": "f000001", "file": "frames/f000001.jpg",
                    "class": "state", "trigger": "initial", "change_pct": "lots", "dwell_ms": "ages"}),
        json.dumps({"t_ms": 5, "type": "touch", "gesture": {"x": 1}, "x": "left", "y": None,
                    "duration_ms": "ages", "effect": []}),
        json.dumps({"t_ms": {}, "type": "capture_gap", "duration_ms": "long", "reason": 5}),
        json.dumps({"t_ms": 9, "type": "return", "same_as": 3, "away_ms": "a while"}),
    ]) + "\n", encoding="utf-8")

    for path in ("/", "/session/20260118-020000-mmmm", "/api/session/20260118-020000-mmmm/skill",
                 "/api/session/20260118-020000-mmmm/dataset", "/api/sessions"):
        result = get(base + path)
        assert result[0] == 200, f"{path} must survive hostile metadata"
    _status, document = get(base + "/api/session/20260118-020000-mmmm/skill")
    assert "0 s" in document and "unknown" in document, "hostile fields fall back to safe values"


def test_a_large_upload_is_streamed_to_disk(server, tmp_path):
    """The upload body never sits in memory as one blob."""
    root, base = server
    source = record_session(tmp_path / "big", "20260119-030000-nnnn")
    # Pad the frames so the archive is far larger than any reasonable buffer.
    frames = sorted((source / "frames").iterdir())
    for frame in frames:
        frame.write_bytes(frame.read_bytes() + b"\x00" * (4 * 1024 * 1024))
    payload = zip_of(source)
    assert len(payload) > 8 * 1024 * 1024

    request = urllib.request.Request(
        base + "/upload", data=payload, method="PUT",
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/zip"},
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        result = json.loads(response.read())
    assert result["ok"] and result["bytes"] == len(payload)
    session = find_session(root, "20260119-030000-nnnn")
    assert session is not None
    stored = (session.directory / "frames" / frames[0].name).read_bytes()
    assert stored == (source / "frames" / frames[0].name).read_bytes(), "bytes survive the stream"


def test_stale_upload_folders_are_cleaned_on_startup(server, tmp_path):
    root, base = server
    litter = root / ".20260101-090000-aabb.previous"
    litter.mkdir()
    (litter / "manifest.json").write_text('{"session_id": "20260101-090000-aabb"}', encoding="utf-8")
    old = time.time() - 7200
    os.utime(litter, (old, old))

    fresh = root / ".20260199-999999-zzzz.uploading"
    fresh.mkdir()

    from dashboard import clean_upload_litter
    removed = clean_upload_litter(root)

    assert removed == 1
    assert not litter.exists(), "an abandoned replacement copy must not linger (or show in the library)"
    assert fresh.exists(), "an in-flight upload folder is younger than the cutoff and stays"


def test_a_displaced_backup_is_restored_not_deleted(server, tmp_path):
    """A .previous folder whose session is gone is the only copy there is."""
    root = _server_root()
    source = record_session(tmp_path / "backup", "20260140-040000-oooo")
    backup = root / ".20260140-040000-oooo.previous"
    shutil.copytree(source, backup)
    # Make it look old, the way a crash from yesterday would.
    import os
    old = time.time() - 7200
    os.utime(backup, (old, old))

    clean_upload_litter(root)

    assert (root / "20260140-040000-oooo" / "manifest.json").is_file(), "the backup came back as the session"
    assert not backup.exists()


def test_a_committed_replacement_clears_its_backup(server, tmp_path):
    root = _server_root()
    source = record_session(tmp_path / "twice", "20260141-050000-pppp")
    shutil.copytree(source, root / "20260141-050000-pppp")
    backup = root / ".20260141-050000-pppp.previous"
    shutil.copytree(source, backup)
    import os
    old = time.time() - 7200
    os.utime(backup, (old, old))

    clean_upload_litter(root)

    assert (root / "20260141-050000-pppp" / "manifest.json").is_file()
    assert not backup.exists(), "the backup is litter once the replacement is committed"


def test_non_finite_counts_cannot_break_the_library(server, tmp_path):
    """A manifest count of 1e309 parses to infinity and must read as a default."""
    root = _server_root()
    source = record_session(tmp_path / "inf", "20260142-060000-qqqq")
    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["counts"]["state_frames"] = 1e309
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    shutil.copytree(source, root / "20260142-060000-qqqq")

    status, page = get(_base_url() + "/")
    assert status == 200, "the library still renders with a poisoned count"
    assert "20260142-060000-qqqq" in page
    status, document = get(_base_url() + "/api/session/20260142-060000-qqqq/skill")
    assert status == 200


def test_huge_integer_counts_cannot_break_the_library(server, tmp_path):
    """A count with more digits than a float can hold is still just a count."""
    root = _server_root()
    source = record_session(tmp_path / "huge", "20260143-070000-rrrr")
    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["counts"]["state_frames"] = int("1" + "0" * 400)
    manifest["counts"]["touches"] = 1e309  # parses to infinity
    manifest["duration_ms"] = int("3" + "0" * 311)  # exact int, beyond float range
    manifest["timeline"] = None
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    shutil.copytree(source, root / "20260143-070000-rrrr")

    for path in ("/", "/session/20260143-070000-rrrr",
                 "/api/session/20260143-070000-rrrr", "/api/session/20260143-070000-rrrr/skill",
                 "/api/session/20260143-070000-rrrr/dataset"):
        result = get(_base_url() + path)
        assert result[0] == 200, f"{path} must survive an unrepresentable duration"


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


def test_a_head_request_sends_headers_only(server):
    """A HEAD answer must not leak its body onto a keep-alive connection."""
    import http.client
    from urllib.parse import urlsplit

    parts = urlsplit(_base_url())
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
    try:
        connection.request("HEAD", "/", headers={"Authorization": f"Bearer {TOKEN}"})
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200
        assert body == b"", "a HEAD response carries no body"
        assert int(response.headers["Content-Length"]) > 0
        # The connection stays usable: the next answer begins with a status line.
        connection.request("GET", "/help", headers={"Authorization": f"Bearer {TOKEN}"})
        follow_up = connection.getresponse()
        assert follow_up.status == 200
        follow_up.read()
    finally:
        connection.close()
