"""Hosted Duitku Pop invoices with a durable, tenant-bound reservation.

Same shape as midtrans_invoices: the reference is reserved (committed) before
any provider call, retries reuse it, and only the verified callback marks a
checkout paid. Duitku has no "get invoice" call; Pop answers a repeated create
for the same merchantOrderId with its cached invoice (~5 min), so an uncertain
create is retried with the same reference and never replaced.
"""
import uuid
from datetime import datetime, timedelta, timezone
from fastapi import HTTPException
from sqlalchemy import select
from config import settings
from models.brand import Brand
from models.bot_rest import Cart, CartStatus
from models.order import Order
from models.duitku_invoice import DuitkuInvoice
from services import duitku_client as client

EXPIRY_MINUTES = 60


def _total(owner, is_cart) -> int:
    raw = (owner.quote_json or {}).get("total_idr") if is_cart else owner.total_idr
    try:
        total = int(raw)
    except (TypeError, ValueError):
        raise HTTPException(409, "Invalid checkout payment amount") from None
    if total < client.MIN_AMOUNT_IDR:
        raise HTTPException(409, f"Duitku needs at least Rp{client.MIN_AMOUNT_IDR:,}".replace(",", "."))
    return total


def _result(inv):
    return {"id": inv.reference, "invoice_url": inv.invoice_url, "expires_at": inv.expires_at.isoformat()}


async def _create(db, owner, *, is_cart, reservation_db, buyer_email=None):
    if reservation_db is None:
        raise RuntimeError("Duitku requires an independent reservation session")
    model = Cart if is_cart else Order
    session = reservation_db
    brand_query = Brand.bpp_id == owner.bpp_id if is_cart else Brand.id == owner.brand_id
    brand = (await session.execute(select(Brand).where(brand_query).with_for_update())).scalar_one_or_none()
    if brand is None or brand.payment_provider != "duitku":
        raise HTTPException(409, "Duitku brand configuration required")
    try:
        config = client.resolve_config(settings)
    except ValueError:
        raise HTTPException(409, "Duitku is not configured") from None
    total = _total(owner, is_cart)
    # Lock order matches the callback: invoice first, then the checkout owner.
    owner_col = DuitkuInvoice.cart_id if is_cart else DuitkuInvoice.order_id
    inv = (await session.execute(select(DuitkuInvoice).where(owner_col == owner.id).with_for_update())).scalar_one_or_none()
    locked = (await session.execute(select(model).where(model.id == owner.id).with_for_update())).scalar_one()
    if _total(locked, is_cart) != total or (is_cart and locked.bpp_id != brand.bpp_id) \
            or (not is_cart and locked.brand_id != brand.id):
        raise HTTPException(409, "Checkout changed before payment reservation")
    if not is_cart and locked.state.value != "CART_REVIEWED":
        raise HTTPException(409, "Checkout no longer awaiting payment")
    if inv is None:
        prior = locked.invoice_id if is_cart else (locked.payment_method_snapshot or {}).get("invoice_id")
        if prior:
            raise HTTPException(409, "Checkout already has another provider invoice")
        inv = DuitkuInvoice(brand_id=brand.id, cart_id=owner.id if is_cart else None,
                            order_id=None if is_cart else owner.id, reference="dk-" + uuid.uuid4().hex,
                            amount_idr=total, environment=config.environment, status="creating",
                            expires_at=datetime.now(timezone.utc) + timedelta(minutes=EXPIRY_MINUTES))
        session.add(inv)
        await session.flush()
    elif inv.amount_idr != total or inv.environment != config.environment or inv.brand_id != brand.id:
        raise HTTPException(409, "Duitku payment reservation does not match checkout")
    if inv.status == "paid":
        if inv.invoice_url:
            return _result(inv)
        raise HTTPException(409, "Checkout payment already completed")
    if inv.expires_at.replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc):
        raise HTTPException(409, "Payment link expired; reconciliation required")
    reference = inv.reference
    if is_cart:
        locked.invoice_id = reference
        locked.invoice_provider = "duitku"
        if not locked.order_id:
            locked.order_id = owner.order_id
        locked.status = CartStatus.CONFIRMED
    else:
        snap = dict(locked.payment_method_snapshot or {})
        snap.update(payment_provider="duitku", type="duitku_pop", invoice_id=reference,
                    invoice_status="ready" if inv.invoice_url else "creating")
        locked.payment_method_snapshot = snap
    await session.commit()

    if not inv.invoice_url:
        email = buyer_email or ((locked.billing_json or {}).get("email") if is_cart else None) \
            or settings.duitku_customer_email
        try:
            response = await client.create_invoice(
                config, reference, total, email=email or "", return_url=settings.duitku_return_url,
                description=f"{brand.name} — pesanan {reference}", expiry_minutes=EXPIRY_MINUTES)
            url = client.payment_url(response.get("paymentUrl"))
        except client.DuitkuError as exc:
            if exc.rejected:
                raise HTTPException(502, "Duitku rejected payment creation") from None
            raise HTTPException(503, "Duitku payment creation pending; retry checkout") from None
        inv = (await session.execute(select(DuitkuInvoice).where(DuitkuInvoice.id == inv.id)
                                     .with_for_update().execution_options(populate_existing=True))).scalar_one()
        inv.invoice_url = url
        inv.duitku_reference = str(response.get("reference") or "")[:64] or None
        if inv.status != "paid":
            inv.status = "ready"
        await session.commit()

    result = _result(inv)
    if is_cart:
        # Never flush stale pending state over a callback that may already have committed.
        with db.no_autoflush:
            await db.refresh(owner, attribute_names=["payment_state", "status", "order_id"])
        owner.invoice_id = reference
        owner.invoice_provider = "duitku"
        owner.qr_image_url = result["invoice_url"]
        owner.qris_image_url = None
        owner.qris_content = None
        owner.expires_at = inv.expires_at
    else:
        await db.refresh(owner, attribute_names=["payment_method_snapshot"])
        snap = dict(owner.payment_method_snapshot or {})
        snap.update(payment_provider="duitku", type="duitku_pop", invoice_id=reference, invoice_status="ready",
                    invoice_url=result["invoice_url"], expires_at=result["expires_at"])
        owner.payment_method_snapshot = snap
    return result


async def create_invoice_for_cart(db, cart, *, reservation_db=None):
    return await _create(db, cart, is_cart=True, reservation_db=reservation_db)


async def create_invoice_for_order(db, order, *, buyer_email=None, reservation_db=None):
    return await _create(db, order, is_cart=False, reservation_db=reservation_db, buyer_email=buyer_email)
