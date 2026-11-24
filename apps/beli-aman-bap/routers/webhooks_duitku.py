"""Duitku Pop callback. The signed form is a hint; the status query decides.

Order of checks (all before any write): decode → signature → known reference →
environment + signed amount match the reservation → authoritative status →
lock → apply once.
"""
import asyncio
import logging
from urllib.parse import parse_qsl
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from config import settings
from database import get_db
from models.brand import Brand
from models.bot_rest import Cart, CartStatus
from models.order import Order, OrderState
from models.escrow_ledger import EscrowLedger, EscrowEntryType, EscrowEntryStatus
from models.duitku_invoice import DuitkuInvoice
from services.partner_exchange import bind_reference
from services import duitku_client as client, order_paid

router = APIRouter(prefix="/webhooks", tags=["duitku"])
_LOG = logging.getLogger(__name__)
OK = {"ok": True}  # Duitku only needs HTTP 200


@router.post("/duitku")
async def duitku_callback(request: Request, db: AsyncSession = Depends(get_db)):
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 65536:
            raise HTTPException(413, "Callback too large")
    form = dict(parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True))
    try:
        config = client.resolve_config(settings)
    except ValueError:
        raise HTTPException(503, "Payment verification unavailable") from None
    if not client.verify_callback(form, config):
        raise HTTPException(403, "Invalid Duitku signature")
    reference = form["merchantOrderId"]
    inv = (await db.execute(select(DuitkuInvoice).where(DuitkuInvoice.reference == reference))).scalar_one_or_none()
    if inv is None:
        raise HTTPException(404, "Payment reference not found")
    brand = (await db.execute(select(Brand).where(Brand.id == inv.brand_id))).scalar_one()
    bind_reference(None, provider_ref=reference, brand=brand)
    try:
        if config.environment != inv.environment or client.amount_idr(form["amount"]) != inv.amount_idr:
            raise ValueError
        status = await client.get_status(config, reference)
        if status["reference"] != reference or (status["paid"] and status["amount"] != inv.amount_idr):
            raise ValueError
    except client.DuitkuError:
        raise HTTPException(503, "Payment verification unavailable") from None
    except ValueError:
        raise HTTPException(403, "Payment verification mismatch") from None
    if not status["paid"]:
        return OK  # pending / cancelled: nothing to apply; the reservation stays for review

    # Re-read under lock after the HTTP call; another callback may have applied it.
    inv = (await db.execute(select(DuitkuInvoice).where(DuitkuInvoice.id == inv.id)
                            .with_for_update().execution_options(populate_existing=True))).scalar_one()
    if inv.status == "paid":
        return OK
    order = None
    if inv.order_id:
        order = (await db.execute(select(Order).where(Order.id == inv.order_id).with_for_update())).scalar_one()
        if order.brand_id != inv.brand_id or order.total_idr != inv.amount_idr:
            raise HTTPException(409, "Checkout changed after payment reservation")
        if order.state != OrderState.CART_REVIEWED:
            # Already paid / advanced / cancelled: a second HOLD would double-count.
            inv.status = "needs_reconciliation"
            await db.commit()
            _LOG.warning("Duitku paid %s for order %s in state %s", reference, order.id, order.state.value)
            return OK
        order = await order_paid.mark_order_paid(db, order_id=order.id, invoice_id=reference,
                                                 actor="system:duitku_callback", schedule_effects=False)
        if order.state != OrderState.ESCROW_HELD:
            raise HTTPException(409, "Paid transition requires reconciliation")
    else:
        cart = (await db.execute(select(Cart).where(Cart.id == inv.cart_id).with_for_update())).scalar_one()
        if int((cart.quote_json or {}).get("total_idr") or 0) != inv.amount_idr or not cart.order_id:
            raise HTTPException(409, "Checkout changed after payment reservation")
        if cart.payment_state == "paid":
            inv.status = "needs_reconciliation"
            await db.commit()
            return OK
        cart.payment_state = "paid"
        cart.status = CartStatus.CONFIRMED
        cart.invoice_provider = "duitku"
        held = (await db.execute(select(EscrowLedger).where(
            EscrowLedger.order_id == cart.order_id, EscrowLedger.entry_type == EscrowEntryType.HOLD))).scalars().first()
        if held is None:
            db.add(EscrowLedger(order_id=cart.order_id, external_ref=reference, entry_type=EscrowEntryType.HOLD,
                                amount_idr=inv.amount_idr, status=EscrowEntryStatus.COMPLETED,
                                description=f"Duitku funds held — {reference}"))
    inv.status = "paid"
    await db.commit()
    # Seller dispatch / attribution only after the paid state is committed.
    if order is not None:
        asyncio.create_task(order_paid._dispatch_to_seller(order))
        asyncio.create_task(order_paid._fire_capi_purchase_bg(order.id))
    return OK
