"""Opt-in PostgreSQL proof for callback delivery evidence and retry coordination.

The test URL must refer to the disposable PostgreSQL fixture provisioned by the
plan harness. No database, callback, DNS, or provider work happens at import time.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.engine import make_url

_BAP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BAP_DIR not in sys.path:
    sys.path.insert(0, _BAP_DIR)

_DB_URL = os.environ.get("PARTNER_CALLBACK_TEST_DB_URL")
pytestmark = pytest.mark.skipif(not _DB_URL, reason="PARTNER_CALLBACK_TEST_DB_URL is not set")

from config import settings  # noqa: E402
from database import async_session, engine, get_db  # noqa: E402
from models.brand import Brand  # noqa: E402
from models.partner_exchange import PartnerExchange  # noqa: E402
from models.partner_order import PartnerOrder  # noqa: E402
from routers import brands, webhooks_xendit  # noqa: E402
from services import partner_orders, partner_webhook  # noqa: E402
from services.partner_exchange import dispose_evidence_engine  # noqa: E402

_ADMIN_TOKEN = "postgres-callback-admin-fixture"
_XENDIT_TOKEN = "postgres-callback-xendit-fixture"
_SECRET = "callback-test-secret-never-persist"
_CALLBACK_URL = "https://partner.example/private-token?token=query-marker"


class _Stream(httpx.AsyncByteStream):
    def __init__(self, body: bytes):
        self.body = body
        self.closed = False

    async def __aiter__(self):
        yield self.body

    async def aclose(self):
        self.closed = True


class _CallbackTransport:
    """In-process transport; tests replace only the callback network boundary."""

    def __init__(self, handler):
        self.handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def handle_async_request(self, request):
        return await self.handler(request)


async def _response(status: int, body: bytes = b"{}") -> httpx.Response:
    return httpx.Response(status, headers={"content-type": "application/json"}, stream=_Stream(body))


def _app(*, include_webhook: bool = False) -> FastAPI:
    app = FastAPI()

    app.include_router(brands.router)
    if include_webhook:
        app.include_router(webhooks_xendit.router)
    return app


async def _dispose():
    await dispose_evidence_engine()
    await engine.dispose()


async def _seed_brand(*, brand_id: str | None = None, slug: str | None = None,
                      bpp_id: str = "partner-callback-test", configured: bool = True) -> Brand:
    brand = Brand(
        id=brand_id or str(uuid.uuid4()), slug=slug or f"callback-{uuid.uuid4().hex[:12]}",
        name="Callback fixture", bpp_id=bpp_id, payment_provider="xendit",
        partner_callback_url=_CALLBACK_URL if configured else None,
        partner_callback_secret=_SECRET if configured else None,
    )
    async with async_session() as db:
        db.add(brand)
        await db.commit()
    return brand


async def _seed_order(brand: Brand, *, order_id: str | None = None, status: str = "pending",
                      external_order_id: str | None = None, configured: bool | None = None,
                      lease_until: datetime | None = None) -> PartnerOrder:
    if configured is not None:
        async with async_session() as db:
            db_brand = await db.get(Brand, brand.id)
            db_brand.partner_callback_url = _CALLBACK_URL if configured else None
            db_brand.partner_callback_secret = _SECRET if configured else None
            await db.commit()
    order = PartnerOrder(
        id=order_id or str(uuid.uuid4()), brand_id=brand.id,
        external_order_id=external_order_id or f"sale-{uuid.uuid4().hex}",
        amount_idr=100000, description="Test", status=status,
        invoice_provider="xendit", invoice_id="inv-test", paid_at=(datetime.now(timezone.utc) if status == "paid" else None),
        callback_lease_until=lease_until,
    )
    async with async_session() as db:
        db.add(order)
        await db.commit()
    return order


async def _rows(order_id: str) -> list[PartnerExchange]:
    async with async_session() as db:
        return list((await db.scalars(select(PartnerExchange).where(
            PartnerExchange.partner_order_id == order_id,
        ).order_by(PartnerExchange.attempt))).all())


async def _run_disposed(coro):
    try:
        await coro
    finally:
        await _dispose()


def _patch_network(monkeypatch, handler, *, fake_sleep=True):
    monkeypatch.setattr(partner_webhook, "callback_destination", lambda _url: ("partner.example", 443))
    monkeypatch.setattr(partner_webhook, "CallbackTransport", lambda: _CallbackTransport(handler))
    if fake_sleep:
        async def sleep_without_waiting(_seconds):
            return None
        monkeypatch.setattr(partner_webhook, "sleep", sleep_without_waiting)


async def _assert_disposable_db_url():
    assert _DB_URL and engine.url == make_url(_DB_URL)
    assert engine.url.host in {"127.0.0.1", "localhost", "::1"}


def test_xendit_paid_ack_and_partner_callback_retries_are_audited(monkeypatch):
    async def scenario():
        await _assert_disposable_db_url()
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []
        completed = asyncio.Event()
        monkeypatch.setattr(settings, "database_url", _DB_URL)
        monkeypatch.setattr(settings, "xendit_webhook_token", _XENDIT_TOKEN)
        brand = await _seed_brand()
        order = await _seed_order(brand, order_id="po-callback-test", external_order_id="sale-callback-test")

        async def transport(request):
            calls.append(request)
            if len(calls) == 1:
                started.set()
                await release.wait()
                return await _response(503, b'{"error":"try later","api_key":"response-key"}')
            return await _response(200, b'{"ok":true}')

        _patch_network(monkeypatch, transport)
        original_bg = partner_webhook.notify_partner_paid_bg
        async def tracked_bg(*args, **kwargs):
            try:
                await original_bg(*args, **kwargs)
            finally:
                completed.set()
        monkeypatch.setattr(partner_webhook, "notify_partner_paid_bg", tracked_bg)

        app = _app(include_webhook=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/webhooks/xendit/invoice", headers={
                "x-callback-token": _XENDIT_TOKEN,
            }, json={"id": "inv-test", "external_id": "partner-po-callback-test", "status": "PAID"})
            assert response.status_code == 200
            assert await asyncio.wait_for(started.wait(), 2)
            async with async_session() as db:
                committed = await db.get(PartnerOrder, order.id)
                assert committed.status == "paid"
                assert committed.invoice_id == "inv-test"
            assert len(calls) == 1
            release.set()
            await asyncio.wait_for(completed.wait(), 5)

        rows = await _rows(order.id)
        assert [(row.attempt, row.status, row.error_class) for row in rows] == [
            (1, 503, "retryable"), (2, 200, "ok"),
        ]
        assert rows[0].delivery_id and rows[0].delivery_id == rows[1].delivery_id
        assert all(row.brand_id == brand.id and row.provider_ref == "inv-test" for row in rows)
        assert all(row.request_body_json["order_id"] == "sale-callback-test" for row in rows)
        assert rows[0].response_body_json == {"error": "try later", "api_key": "[redacted]"}
        assert rows[1].response_body_json == {"ok": True}
        assert all(row.endpoint == "https://partner.example" for row in rows)
        assert all(row.request_body_raw is None and row.response_body_raw is None for row in rows)
        assert all(row.request_body_json["order_id"] == "sale-callback-test" for row in rows)
        assert all(row.request["headers"] == {"content-type": "application/json"} for row in rows)
        assert all(row.response["headers"] == {"content-type": "application/json"} for row in rows)

    asyncio.run(_run_disposed(scenario()))


def test_manual_retry_history_leases_and_bounded_history(monkeypatch):
    async def scenario():
        await _assert_disposable_db_url()
        await dispose_evidence_engine()
        monkeypatch.setattr(settings, "database_url", _DB_URL)
        monkeypatch.setattr(settings, "admin_token", _ADMIN_TOKEN)
        brand = await _seed_brand(bpp_id="shared-partner-identity", slug="shared-label-one")
        second_brand = await _seed_brand(bpp_id="distinct-partner-identity", slug="shared-label-two")
        paid = await _seed_order(brand, order_id="po-manual-callback", status="paid", external_order_id="sale-manual")
        pending = await _seed_order(brand, order_id="po-pending-callback")
        disabled_brand = await _seed_brand(bpp_id="disabled-partner-identity", configured=False)
        disabled = await _seed_order(disabled_brand, order_id="po-disabled-callback", status="paid")
        foreign = await _seed_order(second_brand, order_id="po-foreign-callback", status="paid")
        app = _app()

        # Exact BPP mapping is required; matching presentation labels are not
        # used as tenant identity. A duplicate exact mapping is rejected.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            path = "/api/v1/brands/internal/partner-integration/orders"
            missing = await client.post(f"{path}/{paid.id}/callback/retry?bpp_id={brand.bpp_id}")
            assert missing.status_code == 403
            foreign_response = await client.post(
                f"{path}/{foreign.id}/callback/retry?bpp_id={brand.bpp_id}",
                headers={"X-Admin-Token": _ADMIN_TOKEN},
            )
            assert foreign_response.status_code == 404
            listing = await client.get(path, params={"bpp_id": brand.bpp_id}, headers={"X-Admin-Token": _ADMIN_TOKEN})
            assert listing.status_code == 200
            assert {row["id"] for row in listing.json()} == {paid.id, pending.id}
        duplicate = await _seed_brand(bpp_id=brand.bpp_id, slug="duplicate-exact-bpp")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            ambiguous = await client.post(
                f"{path}/{paid.id}/callback/retry?bpp_id={brand.bpp_id}",
                headers={"X-Admin-Token": _ADMIN_TOKEN},
            )
            assert ambiguous.status_code == 409
        async with async_session() as db:
            await db.delete(await db.get(Brand, duplicate.id))
            await db.commit()

        gate_started = asyncio.Event()
        gate_release = asyncio.Event()
        calls = []
        async def transport(request):
            order_id = json.loads(request.content)["order_id"]
            calls.append((order_id, request))
            if order_id == "sale-manual":
                gate_started.set()
                await gate_release.wait()
                return await _response(200, b'{"ok":true}')
            if order_id == "sale-terminal-retry":
                return await _response(400, b'{"error":"rejected"}')
            return await _response(200, b'{"ok":true}')

        _patch_network(monkeypatch, transport)

        headers = {"X-Admin-Token": _ADMIN_TOKEN}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            async def retry(order_id):
                return await client.post(
                    f"{path}/{order_id}/callback/retry?bpp_id={brand.bpp_id}", headers=headers,
                )
            pending_response = await retry(pending.id)
            assert pending_response.status_code == 409 and pending_response.json()["detail"] == "order_not_paid"
            disabled_response = await client.post(
                f"{path}/{disabled.id}/callback/retry?bpp_id={disabled_brand.bpp_id}", headers=headers,
            )
            assert disabled_response.status_code == 409
            assert disabled_response.json()["detail"] == "callback_not_configured"
            assert calls == []

            one, two = await asyncio.gather(retry(paid.id), retry(paid.id))
            accepted = one if one.status_code == 202 else two
            denied = two if one.status_code == 202 else one
            assert accepted.status_code == 202
            assert denied.status_code == 409 and denied.json()["detail"] == "callback_in_progress"
            delivery_id = accepted.json()["delivery_id"]
            await asyncio.wait_for(gate_started.wait(), 3)
            async with async_session() as db:
                current = await db.get(PartnerOrder, paid.id)
                assert current.status == "paid"
                assert current.callback_delivery_id == delivery_id
            history = await client.get(
                f"{path}/{paid.id}/callback/history?bpp_id={brand.bpp_id}", headers=headers,
            )
            assert history.status_code == 200 and history.json()["state"] == "in_progress"
            gate_release.set()
            for _ in range(100):
                await asyncio.sleep(0.02)
                async with async_session() as db:
                    current = await db.get(PartnerOrder, paid.id)
                    if current.callback_delivered_at is not None:
                        break
            assert current.callback_delivered_at is not None
            rows = await _rows(paid.id)
            assert len(rows) == 1 and rows[0].delivery_id == delivery_id and rows[0].status == 200
            history = await client.get(
                f"{path}/{paid.id}/callback/history?bpp_id={brand.bpp_id}", headers=headers,
            )
            result = history.json()
            assert result["state"] == "delivered"
            assert result["attempts"][0]["delivery_id"] == delivery_id
            assert not any(key in str(result).lower() for key in ("body", "https://", "headers"))
            already = await retry(paid.id)
            assert already.status_code == 409
            assert already.json()["detail"] == "callback_already_delivered"

            terminal = await _seed_order(brand, order_id="po-terminal-retry", external_order_id="sale-terminal-retry", status="paid")
            first = await retry(terminal.id)
            assert first.status_code == 202
            for _ in range(100):
                await asyncio.sleep(0.02)
                async with async_session() as db:
                    current = await db.get(PartnerOrder, terminal.id)
                    if current.callback_delivery_id is None:
                        break
            assert current.callback_delivery_id is None and current.callback_lease_until is None
            second = await retry(terminal.id)
            assert second.status_code == 202
            assert second.json()["delivery_id"] != first.json()["delivery_id"]
            for _ in range(100):
                await asyncio.sleep(0.02)
                async with async_session() as db:
                    current = await db.get(PartnerOrder, terminal.id)
                    if current.callback_delivery_id is None:
                        break
            assert len(await _rows(terminal.id)) == 2

            expired_lease = await _seed_order(brand, order_id="po-expired-lease", status="paid",
                                               lease_until=datetime.now(timezone.utc) - timedelta(seconds=1))
            expired = await retry(expired_lease.id)
            assert expired.status_code == 202
            for _ in range(100):
                await asyncio.sleep(0.02)
                async with async_session() as db:
                    current = await db.get(PartnerOrder, expired_lease.id)
                    if current.callback_delivered_at is not None:
                        break
            assert current.callback_delivered_at is not None

            # Use the genuine evidence writer but point its lazily-created pool
            # at an unreachable loopback port for this one delivery. A valid
            # callback must still finalize as delivered despite audit failure.
            audit_order = await _seed_order(brand, order_id="po-audit-failure", status="paid")
            await dispose_evidence_engine()
            monkeypatch.setattr(settings, "database_url", "postgresql+asyncpg://cbtest:cbtest@127.0.0.1:1/cbtest")
            audit_response = await retry(audit_order.id)
            assert audit_response.status_code == 202
            for _ in range(150):
                await asyncio.sleep(0.02)
                async with async_session() as db:
                    current = await db.get(PartnerOrder, audit_order.id)
                    if current.callback_delivered_at is not None:
                        break
            assert current.callback_delivered_at is not None
            assert await _rows(audit_order.id) == []
            await dispose_evidence_engine()
            monkeypatch.setattr(settings, "database_url", _DB_URL)

            # History is newest-first with deterministic ID tie-breaking and
            # excludes rows for other brand/order/operation scopes.
            many = await _seed_order(brand, order_id="po-many-history", status="paid")
            stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
            async with async_session() as db:
                db.add_all([PartnerExchange(
                    id=f"00000000-0000-0000-0000-{index:012d}", started_at=stamp,
                    completed_at=stamp, duration_ms=1, direction="outbound", integration="partner",
                    operation="payment.paid", method="POST", endpoint="https://partner.example",
                    status=400, outcome="http_error", error="non_2xx", error_class="rejected",
                    attempt=index + 1, delivery_id=str(uuid.uuid4()), brand_id=brand.id,
                    partner_order_id=many.id, external_order_id=many.external_order_id,
                    request={}, response={}, redacted=False,
                ) for index in range(51)])
                db.add_all([
                    PartnerExchange(
                        started_at=stamp, direction="outbound", integration="partner", operation="payment.paid",
                        method="POST", endpoint="https://partner.example", status=200, outcome="response",
                        error_class="ok", attempt=1, delivery_id=str(uuid.uuid4()), brand_id=second_brand.id,
                        partner_order_id=many.id, request={}, response={}, redacted=False,
                    ),
                    PartnerExchange(
                        started_at=stamp, direction="outbound", integration="partner", operation="payment.failed",
                        method="POST", endpoint="https://partner.example", status=200, outcome="response",
                        error_class="ok", attempt=1, delivery_id=str(uuid.uuid4()), brand_id=brand.id,
                        partner_order_id=many.id, request={}, response={}, redacted=False,
                    ),
                    PartnerExchange(
                        started_at=stamp, direction="inbound", integration="partner", operation="payment.paid",
                        method="POST", endpoint="https://partner.example", status=200, outcome="response",
                        error_class="ok", attempt=1, delivery_id=str(uuid.uuid4()), brand_id=brand.id,
                        partner_order_id=many.id, request={}, response={}, redacted=False,
                    ),
                    PartnerExchange(
                        started_at=stamp, direction="outbound", integration="partner", operation="payment.paid",
                        method="POST", endpoint="https://partner.example", status=200, outcome="response",
                        error_class="ok", attempt=1, delivery_id=str(uuid.uuid4()), brand_id=brand.id,
                        partner_order_id=paid.id, request={}, response={}, redacted=False,
                    ),
                ])
                await db.commit()
            result = (await client.get(
                f"{path}/{many.id}/callback/history?bpp_id={brand.bpp_id}", headers=headers,
            )).json()
            assert result["state"] == "ready"
            assert result["has_more"] is True and len(result["attempts"]) == 50
            assert [item["id"] for item in result["attempts"]] == [
                f"00000000-0000-0000-0000-{index:012d}" for index in range(50, 0, -1)
            ]

    asyncio.run(_run_disposed(scenario()))


def test_shutdown_persists_acknowledged_callback_without_audit(monkeypatch):
    async def scenario():
        await _assert_disposable_db_url()
        brand = await _seed_brand(bpp_id=f"shutdown-{uuid.uuid4().hex}")
        paid = await _seed_order(brand, status="paid")
        monkeypatch.setattr(settings, "admin_token", _ADMIN_TOKEN)
        reading = asyncio.Event()
        calls = []

        class BlockingStream(_Stream):
            async def __aiter__(self):
                reading.set()
                await asyncio.Future()
                yield self.body

        stream = BlockingStream(b"{}")

        async def transport(request):
            calls.append(request.method)
            return httpx.Response(200, stream=stream)

        _patch_network(monkeypatch, transport)
        path = f"/api/v1/brands/internal/partner-integration/orders/{paid.id}/callback"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app()), base_url="http://test",
            headers={"X-Admin-Token": _ADMIN_TOKEN}, params={"bpp_id": brand.bpp_id},
        ) as client:
            try:
                assert (await client.post(f"{path}/retry")).status_code == 202
                await asyncio.wait_for(reading.wait(), 2)
            finally:
                await asyncio.wait_for(partner_webhook.stop_partner_paid_tasks(), 5)
            assert stream.closed
            await _assert_delivered_order(paid)
            assert await _rows(paid.id) == []
            history = await client.get(f"{path}/history")
            assert history.status_code == 200
            assert history.json()["state"] == "delivered" and history.json()["attempts"] == []
            denied = await client.post(f"{path}/retry")
            assert denied.status_code == 409 and denied.json() == {"detail": "callback_already_delivered"}
            assert calls == ["POST"]

    asyncio.run(_run_disposed(scenario()))


async def _assert_delivered_order(paid):
    async with async_session() as db:
        current = await db.get(PartnerOrder, paid.id)
        assert current.status == "paid" and current.paid_at == paid.paid_at
        assert current.callback_delivered_at is not None
        assert current.callback_delivery_id is None and current.callback_lease_until is None


def test_shutdown_waits_for_started_success_finalization(monkeypatch):
    async def scenario():
        await _assert_disposable_db_url()
        paid = await _seed_order(await _seed_brand(), status="paid")
        started, release = asyncio.Event(), asyncio.Event()
        finalize = partner_webhook._finalize_delivery

        async def gated_finalize(*args, **kwargs):
            started.set()
            await release.wait()
            await finalize(*args, **kwargs)

        async def transport(_request):
            return await _response(200)

        _patch_network(monkeypatch, transport)
        monkeypatch.setattr(partner_webhook, "_finalize_delivery", gated_finalize)
        partner_webhook.schedule_partner_paid(paid.id)
        shutdown = None
        try:
            await asyncio.wait_for(started.wait(), 2)
            worker, = partner_webhook._pending_partner_paid
            shutdown = asyncio.create_task(partner_webhook.stop_partner_paid_tasks())
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(shutdown), 0.05)
            assert worker.cancelling()
        finally:
            release.set()
            await asyncio.wait_for(shutdown or partner_webhook.stop_partner_paid_tasks(), 5)
        assert worker.cancelled()
        await _assert_delivered_order(paid)

    asyncio.run(_run_disposed(scenario()))


def test_stale_expiry_cannot_overwrite_committed_payment():
    async def scenario():
        await _assert_disposable_db_url()
        brand = await _seed_brand()
        pending = await _seed_order(brand)
        async with async_session() as expiry_db:
            stale = await expiry_db.get(PartnerOrder, pending.id)
            assert stale.status == "pending"
            async with async_session() as payment_db:
                paid = await payment_db.get(PartnerOrder, pending.id)
                await partner_orders.mark_partner_order_paid(order=paid, invoice_id=paid.invoice_id)
                await payment_db.commit()
            result = await partner_orders.mark_partner_order_expired(expiry_db, stale)
            assert result.status == "paid" and result.paid_at == paid.paid_at
            await expiry_db.commit()

        async with async_session() as db:
            current = await db.get(PartnerOrder, pending.id)
            assert current.status == "paid" and current.paid_at == paid.paid_at
            delivery_id, denial = await partner_webhook.reserve_delivery(db, order_id=pending.id)
            assert delivery_id and denial is None
            await db.commit()

        unpaid = await _seed_order(brand)
        async with async_session() as db:
            current = await db.get(PartnerOrder, unpaid.id)
            result = await partner_orders.mark_partner_order_expired(db, current)
            assert result.status == "expired" and result.paid_at is None
            await db.commit()
        async with async_session() as db:
            assert (await db.get(PartnerOrder, unpaid.id)).status == "expired"

    asyncio.run(_run_disposed(scenario()))
