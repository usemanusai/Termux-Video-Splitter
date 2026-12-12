def test_a_sink_cannot_take_a_name_already_in_use(monkeypatch, capsys):
    """Two destinations must not share a name: it is their delivery identity."""
    from screen_timeline import wizard
    from screen_timeline.config import Config

    config = Config()
    config.sinks = [
        {"name": "vault", "type": "http", "enabled": True, "url": "https://files.local/ingest"},
        {"name": "mirror", "type": "http", "enabled": True, "url": "https://mirror.local/ingest"},
    ]
    answers = iter(["a", "1", "vault", "b"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    wizard._destinations_menu(config)

    assert [entry["name"] for entry in config.sinks] == ["vault", "mirror"], "the duplicate was refused"
    assert "already in use" in capsys.readouterr().out
