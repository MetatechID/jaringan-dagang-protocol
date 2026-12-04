"""Signed payment callback to external partners (e.g. consumerland.id).

When a partner order is paid we POST a JSON callback to the partner's
``partner_callback_url`` with an HMAC-SHA256 signature header:

    x-oito-signature: t=<unix_ts>,v1=<hex>

where ``v1 = HMAC-SHA256(partner_callback_secret, "<t>.<raw_body>")``.
The partner recomputes the digest over the raw body bytes and compares.

Failure is non-fatal (mirrors ``services/seller_bridge.py``): the money
is already taken — the partner can also poll ``GET /api/v1/partner/orders/{id}``
or flip the order in their admin.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from asyncio import sleep
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import unquote_plus, urlsplit

import httpcore
import httpx
from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.brand import Brand
from models.partner_exchange import PartnerExchange
from models.partner_order import PartnerOrder, PartnerOrderStatus

from services.partner_callback_url import CallbackTransport, CallbackURLRejected, callback_destination
from services.partner_exchange_capture import Capture, redact_json
from services.partner_exchange import write_exchange

_LOG = logging.getLogger("beli_aman_bap.partner_webhook")

_TIMEOUT_SECONDS = 30.0
_RETRY_DELAYS = (5.0, 15.0, 30.0, 60.0, 120.0)
_MAX_ATTEMPTS = len(_RETRY_DELAYS) + 1
_TRANSIENT_DNS_REASONS = frozenset({"dns_timeout", "dns_failed", "dns_empty"})


def _sign(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256)
    return mac.hexdigest()


def build_callback_payload(order) -> dict:
    """Canonical payload consumerland's ``handleOitoWebhook`` expects.
    ``order`` is a PartnerOrder with its Brand loaded (``order.brand``)."""
    return {
        "event": "payment.paid",
        "order_id": order.external_order_id,
        "status": "paid",
        "amount": order.amount_idr,
        "reference": order.invoice_id or "",
        "paid_at": order.paid_at.isoformat() if order.paid_at else None,
    }


def build_signature_header(secret: str, body: bytes, *, timestamp: int | None = None) -> str:
    """Build the ``x-oito-signature`` header value. Exposed for tests."""
    t = int(time.time()) if timestamp is None else timestamp
    return f"t={t},v1={_sign(secret, t, body)}"


def _endpoint(host: str, port: int) -> str:
    authority = f"[{host}]" if ":" in host else host
    return f"https://{authority}" if port == 443 else f"https://{authority}:{port}"


def _response_headers(headers, echo_literals: set[str]) -> dict[str, str]:
    retained: dict[str, str] = {}
    content_type = headers.get("content-type")
    if content_type:
        media_type = content_type.split(";", 1)[0].strip().lower()
        if (len(media_type) <= 128
                and re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", media_type)):
            retained["content-type"] = media_type
    content_length = headers.get("content-length")
    if content_length and re.fullmatch(r"[0-9]{1,20}", content_length):
        retained["content-length"] = content_length
    encoding = (headers.get("content-encoding") or "").strip().lower()
    if encoding in {"identity", "gzip", "deflate", "br", "zstd"}:
        retained["content-encoding"] = encoding
    return {
        key: value for key, value in retained.items()
        if not any(literal in value for literal in echo_literals)
    }


def _echo_literals(url: str, secret: str, signature: str) -> set[str]:
    literals = {url, secret, signature}
    try:
        parsed = urlsplit(url)
        path_query = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        if path_query != "/":
            literals.add(path_query)
        for pair in parsed.query.split("&"):
            raw_value = pair.partition("=")[2]
            if raw_value:
                literals.add(raw_value)
                decoded = unquote_plus(raw_value, errors="replace")
                if decoded:
                    literals.add(decoded)
        digest = signature.partition("v1=")[2]
        if digest:
            literals.add(digest)
    except ValueError:
        pass
    return {literal for literal in literals if literal}


def _has_echo(value, literals: set[str]) -> bool:
    if isinstance(value, dict):
        return any(_has_echo(key, literals) or _has_echo(item, literals) for key, item in value.items())
    if isinstance(value, list):
        return any(_has_echo(item, literals) for item in value)
    return isinstance(value, str) and any(literal in value for literal in literals)


def _response_projection(capture: Capture, *, encoded: bool, incomplete: bool,
                         echo_literals: set[str]) -> tuple[object | None, str, bool]:
    value, parse_status = capture.parsed_json()
    if incomplete:
        return None, "incomplete", False
    if encoded:
        return None, "encoded", False
    if parse_status not in {"parsed", "parsed_null"}:
        return None, parse_status, False
    redacted_value, changed = redact_json(value)
    if _has_echo(value, echo_literals):
        return None, "sensitive_echo", True
    return redacted_value, parse_status, changed


def _retryable_transport(exc: Exception) -> bool:
    return isinstance(exc, (
        TimeoutError, httpx.TimeoutException, httpx.TransportError,
        httpcore.TimeoutException, httpcore.NetworkError, httpcore.RemoteProtocolError,
    ))


def _classify(status: int | None, failure: Exception | None) -> tuple[bool, bool, str, str, str | None]:
    """Return (success, retry, outcome, error_class, fixed_error)."""
    if status is not None:
        if 200 <= status < 300:
            return True, False, "response", "ok", None
        retry = status in {408, 429} or 500 <= status < 600
        return False, retry, "http_error", "retryable" if retry else "rejected", "non_2xx"
    if isinstance(failure, CallbackURLRejected):
        reason = str(failure)
        if reason in _TRANSIENT_DNS_REASONS:
            return False, True, "transport_error", "retryable", reason
        return False, False, "destination_rejected", "local_error", "destination_rejected"
    if failure is not None and _retryable_transport(failure):
        reason = "timeout" if isinstance(failure, (TimeoutError, httpx.TimeoutException, httpcore.TimeoutException)) else "transport_error"
        return False, True, "transport_error", "retryable", reason
    return False, False, "transport_error", "local_error", "unexpected_error"


async def send_payment_callback(*, url: str, secret: str, payload: dict,
                                brand_id: str | None = None, partner_order_id: str | None = None,
                                invoice_provider: str | None = None,
                                delivery_id: str | None = None,
                                on_acknowledged: Callable[[], None] | None = None) -> bool:
    """POST one stable signed business event, retaining bounded evidence per attempt."""
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    delivery_id = delivery_id or str(uuid.uuid4())
    provider_ref = payload.get("reference") or None
    request_fields = {key: payload[key] for key in ("event", "order_id", "status", "amount", "reference", "paid_at") if key in payload}
    projection_capture = Capture(limit=65536)
    projection_capture.feed(json.dumps(request_fields, separators=(",", ":")).encode("utf-8"))
    projection_capture.complete = True
    request_json, request_parse_status = projection_capture.parsed_json()
    request_redacted = False
    if request_parse_status in {"parsed", "parsed_null"}:
        request_json, request_redacted = redact_json(request_json)
    request_capture = Capture(limit=65536)
    request_capture.feed(body)
    request_capture.complete = True
    request_snapshot = request_capture.snapshot({"content-type": "application/json"})
    request_snapshot.update(json_parse_status=request_parse_status, redacted=request_redacted)

    for attempt in range(1, _MAX_ATTEMPTS + 1):
        started_at = datetime.now(timezone.utc)
        started_mono = time.monotonic()
        status: int | None = None
        endpoint = "[invalid endpoint]"
        response_capture = Capture(limit=65536)
        response_snapshot = response_capture.snapshot()
        response_snapshot["body_read_failed"] = False
        response_json = None
        response_redacted = False
        body_read_failed = False
        failure: Exception | None = None
        response = None
        safe_headers: dict[str, str] = {}
        signature = build_signature_header(secret, body)
        headers = {"Content-Type": "application/json", "x-oito-signature": signature}
        echo_literals = _echo_literals(url, secret, signature)
        deadline = asyncio.get_running_loop().time() + _TIMEOUT_SECONDS
        try:
            host, port = callback_destination(url)
            endpoint = _endpoint(host, port)
            async with asyncio.timeout_at(deadline), CallbackTransport() as transport:
                request = httpx.Request("POST", url, content=body, headers=headers)
                request.extensions["timeout"] = {
                    phase: _TIMEOUT_SECONDS for phase in ("connect", "read", "write", "pool")
                }
                response = await transport.handle_async_request(request)
                status = response.status_code
                try:
                    if on_acknowledged is not None and 200 <= status < 300:
                        on_acknowledged()
                    safe_headers = _response_headers(response.headers, echo_literals)
                    async with asyncio.timeout_at(deadline):
                        async for chunk in response.aiter_raw():
                            remaining = response_capture.limit + 1 - response_capture.length
                            response_capture.feed(chunk[:remaining])
                            if response_capture.length > response_capture.limit:
                                break
                        else:
                            response_capture.consumed = True
                            response_capture.complete = True
                finally:
                    async with asyncio.timeout_at(deadline):
                        await response.aclose()
            encoded = (response.headers.get("content-encoding") or "").strip().lower() not in {"", "identity"}
            response_json, parse_status, response_redacted = _response_projection(
                response_capture, encoded=encoded, incomplete=False, echo_literals=echo_literals,
            )
            response_snapshot = response_capture.snapshot(safe_headers)
            response_snapshot.update(json_parse_status=parse_status, body_read_failed=False, redacted=response_redacted)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = exc
            if status is not None:
                body_read_failed = True
                response_snapshot = response_capture.snapshot(safe_headers)
                response_snapshot.update(json_parse_status="incomplete", body_read_failed=True, redacted=False)

        success, retry, outcome, error_class, error = _classify(status, failure)
        if status is not None and body_read_failed:
            error = "response_capture_incomplete"
        record = {
            "started_at": started_at,
            "completed_at": datetime.now(timezone.utc),
            "duration_ms": max(0, int((time.monotonic() - started_mono) * 1000)),
            "direction": "outbound", "integration": "partner", "operation": "payment.paid",
            "method": "POST", "endpoint": endpoint, "status": status, "outcome": outcome,
            "error_class": error_class, "error": error, "attempt": attempt, "delivery_id": delivery_id,
            "brand_id": brand_id, "partner_order_id": partner_order_id,
            "external_order_id": payload.get("order_id"), "provider_ref": provider_ref,
            "dipay_reference": provider_ref if invoice_provider == "dipay" else None,
            "redacted": request_redacted or response_redacted,
            "request": request_snapshot, "response": response_snapshot,
            "request_body_json": request_json, "response_body_json": response_json,
        }
        try:
            await write_exchange(record)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.warning("partner callback audit write failed delivery_id=%s attempt=%d", delivery_id, attempt)

        if success:
            _LOG.info("partner callback ok delivery_id=%s attempt=%d status=%s", delivery_id, attempt, status)
            return True
        _LOG.warning(
            "partner callback failed reason=%s delivery_id=%s attempt=%d status=%s",
            error, delivery_id, attempt, status,
        )
        if not retry or attempt == _MAX_ATTEMPTS:
            break
        await sleep(_RETRY_DELAYS[attempt - 1])
    return False


async def notify_partner_paid(order, brand, *, delivery_id: str | None = None,
                              on_acknowledged: Callable[[], None] | None = None) -> bool:
    """Fire-and-forget wrapper used from webhook handlers. Signature timing
    uses the payload built at call time (paid_at already stamped)."""
    if not brand.partner_callback_url or not brand.partner_callback_secret:
        _LOG.warning("partner callback skipped reason=callback_not_configured")
        return False
    payload = build_callback_payload(order)
    return await send_payment_callback(
        url=brand.partner_callback_url,
        secret=brand.partner_callback_secret,
        payload=payload,
        brand_id=str(brand.id), partner_order_id=str(order.id),
        invoice_provider=order.invoice_provider, delivery_id=delivery_id,
        on_acknowledged=on_acknowledged,
    )


async def callback_state(
    db: AsyncSession, *, order: PartnerOrder, brand: Brand | None, now: datetime,
) -> Literal["not_paid", "delivered", "in_progress", "not_configured", "ready"]:
    if order.status != PartnerOrderStatus.PAID:
        return "not_paid"
    if order.callback_delivered_at is not None:
        return "delivered"
    delivered_exists = exists(select(1).where(
        PartnerExchange.brand_id == order.brand_id,
        PartnerExchange.partner_order_id == order.id,
        PartnerExchange.direction == "outbound",
        PartnerExchange.integration == "partner",
        PartnerExchange.operation == "payment.paid",
        PartnerExchange.status.between(200, 299),
    ))
    if await db.scalar(select(delivered_exists)):
        return "delivered"
    if order.callback_lease_until is not None and order.callback_lease_until > now:
        return "in_progress"
    if brand is None or not brand.partner_callback_url or not brand.partner_callback_secret:
        return "not_configured"
    return "ready"


async def reserve_delivery(db: AsyncSession, *, order_id: str,
                           brand_id: str | None = None) -> tuple[str | None, str | None]:
    statement = select(PartnerOrder).where(PartnerOrder.id == order_id).with_for_update()
    if brand_id is not None:
        statement = statement.where(PartnerOrder.brand_id == brand_id)
    order = (await db.execute(statement)).scalar_one_or_none()
    if order is None:
        return None, "order_not_found"
    now = await db.scalar(select(func.clock_timestamp()))
    brand = (await db.execute(select(Brand).where(Brand.id == order.brand_id))).scalar_one_or_none()
    state = await callback_state(db, order=order, brand=brand, now=now)
    denial = {
        "not_paid": "order_not_paid", "delivered": "callback_already_delivered",
        "in_progress": "callback_in_progress", "not_configured": "callback_not_configured",
    }
    if state in denial:
        return None, denial[state]
    delivery_id = str(uuid.uuid4())
    await db.execute(update(PartnerOrder).where(PartnerOrder.id == order.id).values(
        callback_delivery_id=delivery_id,
        callback_lease_until=now + timedelta(minutes=8),
        updated_at=PartnerOrder.updated_at,
    ))
    return delivery_id, None


async def _finalize_delivery(partner_order_id: str, claimed_id: str, *, delivered: bool) -> None:
    from database import async_session

    try:
        async with asyncio.timeout(2.0):
            async with async_session() as session:
                values = {
                    "callback_delivery_id": None,
                    "callback_lease_until": None,
                    "updated_at": PartnerOrder.updated_at,
                }
                if delivered:
                    values["callback_delivered_at"] = func.clock_timestamp()
                await session.execute(update(PartnerOrder).where(
                    PartnerOrder.id == partner_order_id,
                    PartnerOrder.callback_delivery_id == claimed_id,
                ).values(**values))
                await session.commit()
    except Exception:
        _LOG.warning("partner callback finalization failed delivery_id=%s", claimed_id)


async def notify_partner_paid_bg(partner_order_id: str, *, delivery_id: str | None = None) -> None:
    """Deliver from a short-lived claimed lease; never hold a business session over I/O."""
    from database import async_session

    claimed_id = delivery_id
    if claimed_id is None:
        try:
            async with async_session() as session:
                claimed_id, denial = await reserve_delivery(session, order_id=partner_order_id)
                if denial:
                    await session.rollback()
                    return
                await session.commit()
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.warning("partner callback reservation failed")
            return

    delivered = False

    def acknowledge() -> None:
        nonlocal delivered
        delivered = True

    try:
        async with async_session() as session:
            order = (await session.execute(select(PartnerOrder).where(
                PartnerOrder.id == partner_order_id
            ).with_for_update())).scalar_one_or_none()
            now = await session.scalar(select(func.clock_timestamp()))
            if (order is None or order.status != PartnerOrderStatus.PAID
                    or order.callback_delivery_id != claimed_id
                    or order.callback_lease_until is None or order.callback_lease_until <= now):
                await session.rollback()
                return
            brand = (await session.execute(select(Brand).where(Brand.id == order.brand_id))).scalar_one_or_none()
            if brand is None or not brand.partner_callback_url or not brand.partner_callback_secret:
                await session.rollback()
                return
            await session.execute(update(PartnerOrder).where(PartnerOrder.id == order.id).values(
                callback_lease_until=func.clock_timestamp() + timedelta(minutes=8),
                updated_at=PartnerOrder.updated_at,
            ))
            await session.commit()

        if await notify_partner_paid(order, brand, delivery_id=claimed_id, on_acknowledged=acknowledge):
            acknowledge()
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOG.warning("partner callback background failed reason=background_error")
    finally:
        if claimed_id is not None:
            if delivered:
                # Keep shutdown waiting for the bounded write, even on repeated cancellation.
                finalizer = asyncio.create_task(_finalize_delivery(partner_order_id, claimed_id, delivered=True))
                try:
                    await asyncio.shield(finalizer)
                except asyncio.CancelledError:
                    while not finalizer.done():
                        try:
                            await asyncio.shield(finalizer)
                        except asyncio.CancelledError:
                            continue
                    raise
            else:
                await _finalize_delivery(partner_order_id, claimed_id, delivered=False)


_pending_partner_paid: set[asyncio.Task[None]] = set()


def schedule_partner_paid(partner_order_id: str, *, delivery_id: str | None = None) -> None:
    task = asyncio.create_task(
        notify_partner_paid_bg(partner_order_id) if delivery_id is None
        else notify_partner_paid_bg(partner_order_id, delivery_id=delivery_id)
    )
    _pending_partner_paid.add(task)
    task.add_done_callback(_pending_partner_paid.discard)


async def stop_partner_paid_tasks() -> None:
    tasks = tuple(_pending_partner_paid)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
