"""Bot-facing REST: ``/api/v1/checkout/*`` (Task B3a).

  POST /api/v1/checkout/{cart_id}/confirm — Beckn /confirm, mints an Order
  GET  /api/v1/checkout/{cart_id}/status  — payment / order state

All endpoints require ``Authorization: Bearer <BOT_API_TOKEN>``.

The /confirm endpoint reuses ``services.order_flow.confirm_order_v2`` — the
exact same call site that ``routers/payments.py::confirm_payment`` uses. We
do NOT re-implement the envelope; we shape the bot's cart into the
``order_dict`` shape ``confirm_order_v2`` expects and let it sign + POST.
"""

from __future__ import annotations

from jaringan_dagang_ops import context
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.bot_auth import require_bot
from config import settings
from database import async_session, get_db
from models.bot_rest import Cart, CartStatus
from models.brand import Brand
from services import order_flow
from services import xendit_invoices

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/checkout", tags=["bot-rest"])


# ---------- Schemas ----------


class ConfirmIn(BaseModel):
    quote_token: str | None = None
    payment_proof: dict[str, Any] | None = None


class ConfirmPaymentBlock(BaseModel):
    invoice_url: str | None = None
    qr_image_url: str | None = None
    qris_image_url: str | None = None
    qris_content: str | None = None
    expires_at: str | None = None


class ConfirmOut(BaseModel):
    cart_id: str
    order_id: str | None
    status: str
    payment: ConfirmPaymentBlock


class StatusOut(BaseModel):
    cart_id: str
    order_id: str | None
    payment_state: str
    status: str
    # Surface the payment-page URL so the bot's payment_status tool
    # can show it. Populated either by the seller's /on_confirm
    # callback (when delivery works) or by the post-confirm
    # backchannel poll below (Vercel/network workaround).
    invoice_url: str | None = None
    qr_image_url: str | None = None
    qris_image_url: str | None = None
    qris_content: str | None = None


# ---------- Endpoints ----------


@router.post(
    "/{cart_id}/confirm",
    dependencies=[Depends(require_bot)],
    response_model=ConfirmOut,
)
async def confirm_cart(
    cart_id: str,
    body: ConfirmIn,
    db: AsyncSession = Depends(get_db),
) -> ConfirmOut:
    """Send Beckn /confirm; extract QR/invoice from the seller's response."""
    cart = (
        await db.execute(select(Cart).where(Cart.id == cart_id))
    ).scalar_one_or_none()
    if cart is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Cart not found")
    context.bind_refs(cart_id=cart.id)
    from services.payment_policy import invoice_mock_mode, reject_nonlocal_demo_invoice

    reject_nonlocal_demo_invoice(cart.invoice_id, cart.qr_image_url)
    if cart.status == CartStatus.CONFIRMED:
        if cart.invoice_provider in {"midtrans", "duitku"} and not cart.qr_image_url:
            from services import duitku_invoices, midtrans_invoices
            mod = midtrans_invoices if cart.invoice_provider == "midtrans" else duitku_invoices
            async with async_session() as reservation_db:
                await mod.create_invoice_for_cart(db, cart, reservation_db=reservation_db)
        # Idempotent — return the existing handle.
        return ConfirmOut(
            cart_id=cart.id,
            order_id=cart.order_id,
            status=cart.status.value,
            payment=ConfirmPaymentBlock(
                invoice_url=cart.qr_image_url,
                qr_image_url=cart.qr_image_url,
                qris_image_url=cart.qris_image_url,
                qris_content=cart.qris_content,
            ),
        )
    if cart.status not in (CartStatus.DRAFTED, CartStatus.QUOTED, CartStatus.OPEN):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Cart in state {cart.status.value} — cannot /confirm",
        )

    # Preflight before Beckn confirmation and before changing cart state.
    brand_q = await db.execute(select(Brand).where(Brand.bpp_id == cart.bpp_id))
    brand = brand_q.scalars().first()
    provider = (brand.payment_provider if brand is not None else "xendit") or "xendit"
    if provider == "midtrans":
        from services.midtrans_client import resolve_config
        try:
            resolve_config(brand, settings)
        except ValueError:
            raise HTTPException(409, "Invalid Midtrans configuration") from None
    if provider == "duitku":
        from services.duitku_client import resolve_config as duitku_config
        try:
            duitku_config(settings)
        except ValueError:
            raise HTTPException(409, "Invalid Duitku configuration") from None
    if provider not in {"dipay", "midtrans", "duitku"}:
        invoice_mock_mode(provider if provider in {"oy", "sento"} else "xendit", brand)

    quote_token = body.quote_token or cart.quote_token
    pseudo_order_id = str(uuid.uuid4())

    order_dict = {
        "order_id": pseudo_order_id,
        "bap_id": settings.subscriber_id,
        "bpp_id": cart.bpp_id,
        "transaction_id": cart.transaction_id,
        "buyer": cart.billing_json or {},
        "items": cart.items_json or [],
        "shipping_address": cart.shipping_json,
        "total_idr": (
            int((cart.quote_json or {}).get("total_idr", 0))
            if cart.quote_json
            else 0
        ),
        "escrow_status": "held",
    }

    try:
        await order_flow.confirm_order_v2(
            order_dict=order_dict, quote_token=quote_token
        )
    except Exception:
        logger.exception("confirm_order_v2 failed for cart %s", cart.id)

    cart.status = CartStatus.CONFIRMED
    cart.order_id = pseudo_order_id
    cart.payment_state = "pending"

    # Mint the brand provider's payment surface. Hosted providers return a
    # checkout page; Dipay returns a durable QRIS renderer URL plus raw QRIS
    # content. Only a verified provider webhook can mark the cart paid.
    context.bind_refs(cart_id=cart.id)
    try:
        if provider == "oy":
            from services import oy_invoices as _invoice_mod
        elif provider == "sento":
            from services import sento_invoices as _invoice_mod
        elif provider == "midtrans":
            from services import midtrans_invoices as _invoice_mod
        elif provider == "duitku":
            from services import duitku_invoices as _invoice_mod
        elif provider == "dipay":
            from services import dipay_invoices as _invoice_mod
        else:
            _invoice_mod = xendit_invoices
        if provider in {"dipay", "midtrans", "duitku"}:
            async with async_session() as reservation_db:
                await _invoice_mod.create_invoice_for_cart(
                    db, cart, reservation_db=reservation_db,
                )
        else:
            await _invoice_mod.create_invoice_for_cart(db, cart)
    except HTTPException:
        raise
    except Exception:
        logger.exception("%s invoice creation failed for cart %s", provider, cart.id)
        raise HTTPException(
            502, f"Could not create {provider} invoice — see logs"
        )

    return ConfirmOut(
        cart_id=cart.id,
        order_id=cart.order_id,
        status=cart.status.value,
        payment=ConfirmPaymentBlock(
            invoice_url=cart.qr_image_url,
            qr_image_url=cart.qr_image_url,
            qris_image_url=cart.qris_image_url,
            qris_content=cart.qris_content,
        ),
    )


@router.get(
    "/{cart_id}/status",
    dependencies=[Depends(require_bot)],
    response_model=StatusOut,
)
async def checkout_status(
    cart_id: str,
    db: AsyncSession = Depends(get_db),
) -> StatusOut:
    cart = (
        await db.execute(select(Cart).where(Cart.id == cart_id))
    ).scalar_one_or_none()
    if cart is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Cart not found")

    expires_at = (
        cart.expires_at.replace(tzinfo=timezone.utc)
        if cart.expires_at and cart.expires_at.tzinfo is None
        else cart.expires_at
    )
    if (
        expires_at is not None
        and expires_at <= datetime.now(timezone.utc)
        and cart.status != CartStatus.CONFIRMED
    ):
        cart.status = CartStatus.EXPIRED
        if cart.payment_state == "pending":
            cart.payment_state = "expired"

    # Xendit's ``invoice.paid`` webhook (routers/webhooks_xendit.py) is the
    # authoritative signal that flips cart.payment_state to "paid". No
    # lazy-backfill here — if the webhook hasn't fired yet the bot just
    # sees payment_state="pending" and polls again.

    return StatusOut(
        cart_id=cart.id,
        order_id=cart.order_id,
        payment_state=cart.payment_state,
        status=cart.status.value,
        invoice_url=cart.qr_image_url,
        qr_image_url=cart.qr_image_url,
        qris_image_url=cart.qris_image_url,
        qris_content=cart.qris_content,
    )
