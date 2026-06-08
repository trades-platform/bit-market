import structlog
from fastapi.testclient import TestClient

import pytest

from app.core.timing import log_timing
from app.main import app

client = TestClient(app)


def _timing_lines(entries: list[dict]) -> list[dict]:
    return [e for e in entries if e.get("event") == "timing"]


# --- log_timing primitive -------------------------------------------------


def test_emits_single_ok_line_with_fields():
    with structlog.testing.capture_logs() as cap:
        with log_timing("test.op", threshold_ms=0, foo="bar"):
            pass
    lines = _timing_lines(cap)
    assert len(lines) == 1
    e = lines[0]
    assert e["op"] == "test.op"
    assert e["outcome"] == "ok"
    assert isinstance(e["duration_ms"], int)
    assert e["foo"] == "bar"
    assert e["log_level"] == "info"  # threshold_ms=0 -> always >= threshold


def test_below_threshold_logs_debug():
    with structlog.testing.capture_logs() as cap:
        with log_timing("test.fast", threshold_ms=10_000):
            pass
    assert _timing_lines(cap)[0]["log_level"] == "debug"


def test_error_outcome_logs_warning_and_reraises():
    with structlog.testing.capture_logs() as cap:
        with pytest.raises(ValueError):
            with log_timing("test.boom", threshold_ms=0):
                raise ValueError("boom")
    e = _timing_lines(cap)[0]
    assert e["outcome"] == "error"
    assert e["log_level"] == "warning"


def test_block_can_attach_late_dimension():
    with structlog.testing.capture_logs() as cap:
        with log_timing("test.span", threshold_ms=0) as span:
            span["matched"] = 7
    assert _timing_lines(cap)[0]["matched"] == 7


# --- request-timing middleware --------------------------------------------


def test_generates_and_echoes_request_id_when_absent():
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.headers.get("x-request-id")


def test_reuses_inbound_request_id():
    resp = client.get("/api/v1/health", headers={"X-Request-ID": "abc-123"})
    assert resp.headers.get("x-request-id") == "abc-123"


def test_emits_one_http_request_line():
    with structlog.testing.capture_logs() as cap:
        client.get("/openapi.json")
    http_lines = [e for e in cap if e.get("op") == "http.request"]
    assert len(http_lines) == 1
    e = http_lines[0]
    assert e["log_level"] == "info"
    assert e["method"] == "GET"
    assert e["path"] == "/openapi.json"
    assert e["status"] == 200
    assert isinstance(e["duration_ms"], int)


def test_excluded_path_skips_http_request_line():
    # /api/v1/health is in the default exclusion list: no timing line, but the
    # request id is still generated and echoed.
    with structlog.testing.capture_logs() as cap:
        resp = client.get("/api/v1/health")
    assert resp.headers.get("x-request-id")
    assert [e for e in cap if e.get("op") == "http.request"] == []


def test_request_id_not_leaked_after_request():
    client.get("/api/v1/health")
    assert "request_id" not in structlog.contextvars.get_contextvars()
