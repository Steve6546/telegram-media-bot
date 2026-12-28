"""Token-redaction tests: no token may reach any log sink."""
from __future__ import annotations

import io
import logging

from mediabot.logging_setup import SecretRedactionFilter, setup_logging

FAKE_TOKEN = "123456789:AAFakeTokenValue_abcdefghijklmnopqrstuv"


def test_filter_redacts_exact_secret_and_token_shapes() -> None:
    f = SecretRedactionFilter([FAKE_TOKEN])
    text = (
        f"token={FAKE_TOKEN} url=https://api.telegram.org/bot{FAKE_TOKEN}/getMe "
        "other=bot987654321:ZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZ "
        "TELEGRAM_BOT_TOKEN=some_value_here Authorization: Bearer abc"
    )
    redacted = f.redact(text)
    assert FAKE_TOKEN not in redacted
    assert "ZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZ" not in redacted
    assert "some_value_here" not in redacted
    assert "<REDACTED>" in redacted


def test_filter_redacts_logged_arguments_and_exceptions() -> None:
    f = SecretRedactionFilter([FAKE_TOKEN])
    record = logging.LogRecord(
        "test", logging.ERROR, __file__, 1, "failed with %s", (FAKE_TOKEN,), None
    )
    assert f.filter(record) is True
    assert FAKE_TOKEN not in record.getMessage()

    try:
        raise RuntimeError(f"boom at https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage")
    except RuntimeError:
        import sys

        record2 = logging.LogRecord(
            "test", logging.ERROR, __file__, 2, "request failed", (), sys.exc_info()
        )
    assert f.filter(record2) is True
    formatter = logging.Formatter("%(message)s\n%(exc_text)s")
    output = formatter.format(record2)
    assert FAKE_TOKEN not in output
    assert "<REDACTED>" in output


def test_setup_logging_redacts_console_output() -> None:
    stream = io.StringIO()
    setup_logging(level="DEBUG", token=FAKE_TOKEN, stream=stream, replace_handlers=True)
    logger = logging.getLogger("mediabot.test.redaction")
    logger.info("connecting with %s", FAKE_TOKEN)
    logger.info("GET https://api.telegram.org/bot%s/getMe", FAKE_TOKEN)
    try:
        raise ValueError(f"secret={FAKE_TOKEN}")
    except ValueError:
        logger.exception("unexpected error")
    output = stream.getvalue()
    assert FAKE_TOKEN not in output
    assert "AAFakeTokenValue" not in output
    assert "<REDACTED>" in output
    assert "unexpected error" in output
    # Restore a quiet root logger for the rest of the test session.
    setup_logging(level="WARNING", replace_handlers=True)


def test_file_log_handler_also_redacts_token(tmp_path) -> None:
    log_path = tmp_path / "logs" / "bot.log"
    setup_logging(level="INFO", token=FAKE_TOKEN, log_file=log_path, replace_handlers=True)
    logger = logging.getLogger("mediabot.test.file_redaction")
    logger.info("token=%s url=https://api.telegram.org/bot%s/getMe", FAKE_TOKEN, FAKE_TOKEN)
    for handler in logging.getLogger().handlers:
        handler.flush()
    content = log_path.read_text(encoding="utf-8")
    assert FAKE_TOKEN not in content
    assert "AAFakeTokenValue" not in content
    assert "<REDACTED>" in content
    setup_logging(level="WARNING", replace_handlers=True)


def test_filter_keeps_normal_messages_intact() -> None:
    f = SecretRedactionFilter([FAKE_TOKEN])
    assert f.redact("job 123 finished in 1.2s") == "job 123 finished in 1.2s"


def test_filter_redacts_user_urls() -> None:
    f = SecretRedactionFilter([FAKE_TOKEN])
    out = f.redact("analyzed https://example.com/watch?v=private123&token=abc via Youtube")
    assert "https://" not in out
    assert "private123" not in out
    assert "<URL>" in out
    assert "via Youtube" in out
