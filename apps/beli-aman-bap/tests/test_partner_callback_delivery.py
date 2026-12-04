"""Isolated delivery-loop tests; no DNS, network, or database access."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sys
from pathlib import Path

import httpcore
import httpx
import pytest

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

from services import partner_callback_url as policy
from services import partner_webhook as webhook

URL = "https://partner.example/hook?token=url-secret"
SECRET = "signing-secret"
PAYLOAD = {"event": "payment.paid", "order_id": "order-1", "reference": "ref-1"}


class Response:
    def __init__(self, status=200, body=b"", headers=None, *, chunks=None, stalled=None):
        self.status_code = status
        self.headers = httpx.Headers(headers or {"content-type": "application/json"})
        self.body, self.chunks, self.stalled = body, chunks, stalled
        self.closed = False
        self.consumed_chunks = 0

    async def aiter_raw(self, chunk_size=None):
        if self.stalled is not None:
            await self.stalled.wait()
            return
        values = self.chunks if self.chunks is not None else ([self.body] if self.body else [])
        for chunk in values:
            self.consumed_chunks += 1
            yield chunk

    async def aclose(self):
        self.closed = True


class Transport:
    def __init__(self, actions):
        self.actions = list(actions)
        self.requests = []
        self.responses = []
        self.timeouts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def handle_async_request(self, request):
        self.requests.append(request)
        self.timeouts.append(dict(request.extensions["timeout"]))
        action = self.actions.pop(0)
        if isinstance(action, BaseException):
            raise action
        self.responses.append(action)
        return action


class Collector:
    def __init__(self):
        self.rows = []

    async def __call__(self, record):
        self.rows.append(record)


def install(monkeypatch, actions):
    transport = Transport(actions)
    collector = Collector()
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(webhook, "CallbackTransport", lambda: transport)
    monkeypatch.setattr(webhook, "write_exchange", collector)
    monkeypatch.setattr(webhook, "sleep", sleep, raising=False)
    monkeypatch.setattr(webhook, "callback_destination", lambda _url: ("partner.example", 443))
    return transport, collector, sleeps


def invoke():
    return asyncio.run(webhook.send_payment_callback(url=URL, secret=SECRET, payload=PAYLOAD))


def signature_timestamp(request):
    value = request.headers["x-oito-signature"]
    timestamp, digest = value.split(",v1=")
    timestamp = int(timestamp.removeprefix("t="))
    body = request.content
    assert hmac.compare_digest(digest, hmac.new(SECRET.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest())
    return timestamp


def test_retry_schedule_statuses_body_signature_and_evidence(monkeypatch):
    responses = [httpcore.ReadTimeout("read"), *(Response(status) for status in (408, 429, 500, 503, 204))]
    transport, audit, sleeps = install(monkeypatch, responses)
    ticks = iter(range(1_800_000_000, 1_800_000_010))
    monkeypatch.setattr(webhook, "time", type("Clock", (), {
        "time": staticmethod(lambda: next(ticks)),
        "monotonic": staticmethod(webhook.time.monotonic),
    }))
    assert invoke() is True
    assert len(transport.requests) == 6
    assert sleeps == [5, 15, 30, 60, 120]
    bodies = [request.content for request in transport.requests]
    assert bodies == [bodies[0]] * 6
    assert [signature_timestamp(request) for request in transport.requests] == list(range(1_800_000_000, 1_800_000_006))
    assert len({row["delivery_id"] for row in audit.rows}) == 1
    assert [row["status"] for row in audit.rows] == [None, 408, 429, 500, 503, 204]


def test_six_retryable_statuses_exhaust_retries(monkeypatch):
    transport, audit, sleeps = install(monkeypatch, [Response(503) for _ in range(6)])
    assert invoke() is False
    assert len(transport.requests) == len(audit.rows) == 6
    assert sleeps == [5, 15, 30, 60, 120]


@pytest.mark.parametrize("status", [302, 400, 409])
def test_terminal_status_does_not_retry(monkeypatch, status):
    transport, audit, sleeps = install(monkeypatch, [Response(status)])
    assert invoke() is False
    assert len(transport.requests) == len(audit.rows) == 1
    assert sleeps == []


def test_http_timeout_fields(monkeypatch):
    transport, _, _ = install(monkeypatch, [Response(204)])
    assert invoke() is True
    assert transport.timeouts == [{name: 30.0 for name in ("connect", "read", "write", "pool")}]


@pytest.mark.parametrize("reason,retries", [("dns_timeout", True), ("dns_failed", True), ("dns_empty", True), ("private_address", False)])
def test_dns_policy_failure_classification(monkeypatch, reason, retries):
    transport, audit, sleeps = install(monkeypatch, [Response(204) for _ in range(6)])
    calls = 0

    def destination(_url):
        nonlocal calls
        calls += 1
        if retries and calls == 6:
            return ("partner.example", 443)
        raise policy.CallbackURLRejected(reason)

    monkeypatch.setattr(webhook, "callback_destination", destination)
    result = invoke()
    assert result is retries
    assert len(transport.requests) == (1 if retries else 0)
    assert len(audit.rows) == (6 if retries else 1)
    assert sleeps == ([5, 15, 30, 60, 120] if retries else [])
    assert calls == len(audit.rows)


def test_unexpected_error_stops_and_is_audited(monkeypatch):
    transport, audit, sleeps = install(monkeypatch, [RuntimeError("private detail")])
    assert invoke() is False
    assert len(transport.requests) == 1
    assert sleeps == []
    assert len(audit.rows) == 1


def test_cancellation_propagates_without_audit(monkeypatch):
    monkeypatch.setattr(webhook, "CallbackTransport", lambda: Transport([asyncio.CancelledError()]))
    audit = Collector()
    monkeypatch.setattr(webhook, "write_exchange", audit)
    monkeypatch.setattr(webhook, "callback_destination", lambda _url: ("partner.example", 443))
    with pytest.raises(asyncio.CancelledError):
        invoke()
    assert audit.rows == []


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_deadline_is_audited_and_status_controls_result(monkeypatch, phase):
    monkeypatch.setattr(webhook, "_TIMEOUT_SECONDS", 0.02)
    never = asyncio.Event()
    if phase == "headers":
        action = None

        class StalledTransport(Transport):
            async def handle_async_request(self, request):
                self.requests.append(request)
                self.timeouts.append(dict(request.extensions["timeout"]))
                await never.wait()

        transport = StalledTransport([])
        audit, sleeps = Collector(), []
        async def sleep(seconds): sleeps.append(seconds)
        monkeypatch.setattr(webhook, "CallbackTransport", lambda: transport)
        monkeypatch.setattr(webhook, "write_exchange", audit)
        monkeypatch.setattr(webhook, "sleep", sleep, raising=False)
        monkeypatch.setattr(webhook, "callback_destination", lambda _url: ("partner.example", 443))
        assert invoke() is False
        assert len(audit.rows) == 6
        assert all(row["status"] is None for row in audit.rows)
    else:
        response = Response(200, stalled=never)
        transport, audit, sleeps = install(monkeypatch, [response])
        assert invoke() is True
        assert len(audit.rows) == 1
        assert response.closed
        assert audit.rows[0]["error"] == "response_capture_incomplete"
        assert sleeps == []


def test_response_capture_redacts_nested_secrets_and_filters_headers(monkeypatch):
    response = Response(200, json.dumps({"nested": {"api_key": "secret-value", "ok": 1}}).encode(), {
        "Content-Type": "Application/JSON; charset=utf-8", "Set-Cookie": "session=private",
        "Location": "https://evil.example/", "Content-Length": "42", "Content-Encoding": "identity",
    })
    _, audit, _ = install(monkeypatch, [response])
    assert invoke() is True
    row = audit.rows[0]
    assert row["response"]["headers"] == {"content-type": "application/json", "content-length": "42", "content-encoding": "identity"}
    assert row["response_body_json"]["nested"]["api_key"] != "secret-value"
    assert "request_body_raw" not in row or row["request_body_raw"] is None
    assert row.get("response_body_raw") is None


@pytest.mark.parametrize("body", [b"", b"\xff", b"null"])
def test_empty_invalid_and_null_json(monkeypatch, body):
    _, audit, _ = install(monkeypatch, [Response(204, body)])
    assert invoke() is True
    row = audit.rows[0]
    assert row.get("response_body_raw") is None
    assert row.get("response_body_json") is None or row.get("response_body_json") == __import__("sqlalchemy").JSON.NULL


def test_encoded_response_and_echoes_withhold_projection(monkeypatch):
    encoded = Response(200, b'{"ok":true}', {"content-type": "application/json", "content-encoding": "gzip"})
    _, audit, _ = install(monkeypatch, [encoded])
    assert invoke() is True
    assert audit.rows[0].get("response_body_json") is None
    signature_echo = Response(200, b'{"value":"placeholder"}')
    transport, audit, _ = install(monkeypatch, [signature_echo])
    # Signature is generated immediately before transport; echo the exact value from that request.
    original = transport.handle_async_request
    async def echo(request):
        signature_echo.body = json.dumps({"signature": request.headers["x-oito-signature"]}).encode()
        return await original(request)
    monkeypatch.setattr(transport, "handle_async_request", echo)
    assert invoke() is True
    assert audit.rows[0].get("response_body_json") is None


def test_oversize_body_stops_and_closes(monkeypatch):
    response = Response(200, chunks=[b"x" * 65537, b"unread"])
    _, audit, _ = install(monkeypatch, [response])
    assert invoke() is True
    assert response.closed
    assert response.consumed_chunks == 1
    assert audit.rows[0].get("response_body_json") is None


def test_query_credential_echo_omits_projection(monkeypatch):
    _, audit, _ = install(monkeypatch, [Response(200, b'{"message":"echo url-secret"}')])
    assert invoke() is True
    assert audit.rows[0]["response_body_json"] is None
    assert audit.rows[0]["response"]["json_parse_status"] == "sensitive_echo"


def test_audit_failure_does_not_block_delivery(monkeypatch, caplog):
    from sqlalchemy.exc import OperationalError
    from services import partner_exchange

    def unavailable():
        raise OperationalError("private statement", {}, OSError("private connection"))

    transport, _, sleeps = install(monkeypatch, [Response(503), Response(200)])
    monkeypatch.setattr(partner_exchange, "_session_factory", unavailable)
    monkeypatch.setattr(webhook, "write_exchange", partner_exchange.write_exchange)
    assert invoke() is True
    assert len(transport.requests) == 2 and sleeps == [5]
    assert caplog.text.count("partner callback audit write failed") == 2
    assert "private statement" not in caplog.text and "private connection" not in caplog.text
