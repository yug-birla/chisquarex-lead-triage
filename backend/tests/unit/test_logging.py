import json
import logging

from app.observability.logging import JsonFormatter, redact_text


def format_record(msg, **extra):
    record = logging.makeLogRecord({"name": "t", "levelname": "INFO", "msg": msg, **extra})
    return json.loads(JsonFormatter().format(record))


def test_url_query_and_credentials_are_redacted():
    text = redact_text(
        "posting to https://discord.com/api/webhooks/1/abc?token=xyz via "
        "postgresql://user:hunter2@host:5432/db with Bearer abc.def"
    )
    assert "xyz" not in text and "hunter2" not in text and "abc.def" not in text


def test_sensitive_extra_keys_are_redacted():
    out = format_record("calling provider", api_key="AIzaREAL", operator_secret="s3cr3t", n=3)
    assert out["api_key"] == "***"
    assert out["operator_secret"] == "***"
    assert out["n"] == 3


def test_nested_sensitive_values_are_redacted():
    out = format_record("x", metadata={"headers": {"Authorization": "Bearer zzz"}, "ok": 1})
    assert out["metadata"]["headers"]["Authorization"] == "***"
    assert out["metadata"]["ok"] == 1


def test_log_line_is_json_with_request_id():
    out = format_record("hello", request_id="req_1")
    assert out["msg"] == "hello" and out["request_id"] == "req_1" and out["level"] == "INFO"
