"""Launcher helpers (no network, no installs)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("launch", ROOT / "launch.py")
assert _spec is not None and _spec.loader is not None
launch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(launch)

TOKEN = "987654321:" + "Ab_-" * 9


def test_example_placeholder_is_not_a_token() -> None:
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert launch.read_token(text) is None


def test_token_is_asked_once_and_other_settings_kept(tmp_path, monkeypatch) -> None:
    (tmp_path / ".env.example").write_text(
        "TELEGRAM_BOT_TOKEN=123456789:replace-with-your-bot-token\nBOT_LANGUAGE=ar\n", encoding="utf-8"
    )
    monkeypatch.setattr(launch, "ROOT", tmp_path)
    monkeypatch.setattr(launch, "ENV_FILE", tmp_path / ".env")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    answers = iter(["wrong", TOKEN])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    assert launch.ensure_token()
    saved = (tmp_path / ".env").read_text(encoding="utf-8")
    assert launch.read_token(saved) == TOKEN
    assert "BOT_LANGUAGE=ar" in saved
    assert launch.ensure_token()  # second run does not prompt (the iterator is exhausted)
