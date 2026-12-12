"""Configuration: defaults, validation, persistence and secret handling."""

from __future__ import annotations

import json
import os

import pytest

from screen_timeline.config import (
    Config,
    ConfigError,
    config_path,
    from_dict,
    load,
    redacted,
    save,
    state_dir,
    validate,
)
from screen_timeline.sinks import build_sinks

BOT_TOKEN = "123456789:" + "A" * 35


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREEN_TIMELINE_CONFIG", str(tmp_path / "config" / "config.json"))
    monkeypatch.setenv("SCREEN_TIMELINE_STATE_DIR", str(tmp_path / "state"))
    return tmp_path


def every_destination(tmp_path) -> list[dict]:
    return [
        {"name": "phone", "type": "local", "enabled": True, "path": str(tmp_path / "out")},
        {"name": "cloud", "type": "rclone", "enabled": True, "remote": "gdrive:shots"},
        {"name": "laptop", "type": "ssh", "enabled": True, "target": "me@host:/tmp/shots"},
        {"name": "server", "type": "http", "enabled": True, "url": "http://127.0.0.1:9/", "token": "a" * 20},
        {"name": "tg", "type": "telegram", "enabled": True, "bot_token": BOT_TOKEN, "chat_id": "@chan"},
        {"name": "mail", "type": "email", "enabled": True, "smtp_host": "smtp.x.org",
         "sender": "a@x.org", "recipients": ["b@x.org"], "password": "secret"},
    ]


def test_paths_follow_the_environment(home):
    assert config_path() == home / "config" / "config.json"
    assert state_dir() == home / "state"


def test_missing_file_yields_defaults(home):
    config = load()
    assert isinstance(config, Config)
    assert config.capture.method == "adb"
    assert config.sinks == []


def test_every_destination_survives_a_save_and_load(home):
    config = Config()
    config.sinks = every_destination(home)
    save(config)

    reloaded = load()
    assert [entry["name"] for entry in reloaded.sinks] == [entry["name"] for entry in config.sinks]
    built = build_sinks(reloaded.sinks)
    assert [sink.name for sink in built] == ["phone", "cloud", "laptop", "server", "tg", "mail"]
    assert [sink.type_name for sink in built] == ["local", "rclone", "ssh", "http", "telegram", "email"]


def test_the_config_file_is_owner_only(home):
    save(Config())
    mode = os.stat(config_path()).st_mode & 0o777
    assert mode == 0o600, f"credentials file must not be group/world readable, got {oct(mode)}"


def test_secrets_are_masked_for_display(home):
    config = Config()
    config.sinks = every_destination(home)
    shown = redacted(config)
    by_name = {entry["name"]: entry for entry in shown["sinks"]}
    assert by_name["server"]["token"] == "***"
    assert by_name["tg"]["bot_token"] == "***"
    assert by_name["mail"]["password"] == "***"
    assert by_name["cloud"]["remote"] == "gdrive:shots", "non-secret settings stay readable"


def test_defaults_validate():
    assert validate(Config()) == []


def test_out_of_range_values_are_reported_together():
    config = Config()
    config.detection.settle_ms = 5
    config.output.quality = 500
    problems = validate(config)
    assert len(problems) >= 2
    assert any("settle_ms" in problem for problem in problems)
    assert any("quality" in problem for problem in problems)


def test_hard_floor_above_soft_floor_is_refused():
    config = Config()
    config.storage.soft_free_min_mb = 100
    config.storage.hard_free_min_mb = 500
    assert any("hard free-space floor" in problem for problem in validate(config))


def test_burst_threshold_below_settled_threshold_is_refused():
    config = Config()
    config.detection.min_change_settled = 0.01
    config.detection.min_change_burst = 0.001
    assert any("min_change_burst" in problem for problem in validate(config))


def test_duplicate_destination_names_are_refused(home):
    config = Config()
    config.sinks = [
        {"name": "same", "type": "local", "path": str(home / "a")},
        {"name": "same", "type": "local", "path": str(home / "b")},
    ]
    assert any("used twice" in problem for problem in validate(config))


def test_a_local_destination_inside_the_sessions_folder_is_refused(home):
    """Copying a frame onto itself makes the recorder delete its only copy."""
    config = Config()
    config.storage.data_dir = str(home / "sessions")
    config.sinks = [{"name": "phone", "type": "local", "path": str(home / "sessions")}]
    assert any("sessions folder" in problem for problem in validate(config))

    config.sinks = [{"name": "phone", "type": "local", "path": str(home / "sessions" / "nested")}]
    assert any("sessions folder" in problem for problem in validate(config))

    config.sinks = [{"name": "phone", "type": "local", "path": str(home / "delivered")}]
    assert validate(config) == []


def test_unknown_setting_is_refused(home):
    data = {"sinks": [{"name": "x", "type": "local", "path": str(home), "bogus": 1}]}
    with pytest.raises(ConfigError) as error:
        from_dict(data)
    assert any("bogus" in problem for problem in error.value.problems)


def test_a_bad_destination_type_is_refused(home):
    data = {"sinks": [{"name": "x", "type": "ftp"}]}
    with pytest.raises(ConfigError) as error:
        from_dict(data)
    assert any("type" in problem for problem in error.value.problems)


def test_a_future_schema_version_is_refused():
    with pytest.raises(ConfigError) as error:
        from_dict({"version": 99})
    assert any("version" in problem for problem in error.value.problems)


def test_broken_json_is_reported_with_the_file_name(home):
    config_path().parent.mkdir(parents=True, exist_ok=True)
    config_path().write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        load()
    assert str(config_path()) in str(error.value)


def test_saving_an_invalid_config_is_refused(home):
    config = Config()
    config.output.quality = 0
    with pytest.raises(ConfigError):
        save(config)
    assert not config_path().exists(), "an invalid configuration must not be written"


def test_values_are_coerced_or_reported():
    data = {"detection": {"settle_ms": "400"}}
    with pytest.raises(ConfigError) as error:
        from_dict(data)
    assert any("settle_ms" in problem for problem in error.value.problems)


def test_a_partial_file_keeps_the_other_defaults():
    config = from_dict({"output": {"image_format": "webp"}})
    assert config.output.image_format == "webp"
    assert config.output.quality == Config().output.quality
    assert config.capture.method == Config().capture.method


def test_ignore_regions_must_be_inside_the_screen():
    config = Config()
    config.detection.ignore_regions = [[0.5, 0.5, 0.4, 0.6]]
    assert any("ignore_regions[0]" in problem for problem in validate(config))


def test_the_written_file_is_valid_json(home):
    save(Config())
    json.loads(config_path().read_text(encoding="utf-8"))
