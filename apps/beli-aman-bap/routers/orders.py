"""Order CRUD + state-advance endpoints used by the SDK flow."""

from __future__ import annotations

from jaringan_dagang_ops import context
import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Literal

from config import settings
from database import async_session, get_db
from deps import get_current_profile, require_admin_token
from fastapi import APIRouter, Depends, HTTPException
from models.address import Address
from models.brand import Brand
from models.dispute import Dispute
from models.escrow_ledger import EscrowLedger
from models.order import Order, OrderState
from models.order_event import OrderEvent
from models.profile import BeliAmanProfile
from models.payment_method import PaymentMethod
from services.payment_policy import (
    DEMO_PAYMENT_LABEL, is_demo_payment_method, local_payment_mocks_allowed,
    reject_nonlocal_demo_invoice,
)
from pydantic import BaseModel, Field
from services import auto_release
from services import catalog as catalog_service
from services import escrow as escrow_service
from services import pricing, seller_bridge
from services.release_clock import compute_auto_release_at
from services.state_machine import (
    StateTransitionError,
    lock_order_for_update,
    transition,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/api/v1/orders", tags=["orders"])
_LOG = logging.getLogger("beli_aman_bap.orders")

# Courier logo URLs for the AWB label, keyed by Jubelio's numeric courier_id
# (the string codes from `services/jubelio._mock_rates`). Unknown codes map to
# None and the dashboard falls back to a monogram. The host is a placeholder —
# swap in the real assets before release.
_COURIER_LOGO_BY_CODE: dict[str, str] = {
    "11": "https://res.cloudinary.com/jubelio/logo/jne.png",      # JNE
    "13": "https://res.cloudinary.com/jubelio/logo/sicepat.png",  # SiCepat
    "24": "https://res.cloudinary.com/jubelio/logo/lionparcel.png",  # Lion Parcel
}


def _serialize_ledger_entry(e: EscrowLedger) -> dict[str, Any]:
    """Ledger row for API consumers. The fee-split columns are None for
    Xendit/Sento releases (they disburse the full gross) — surfaced as
    null so the dashboard can fall back to gross=net display."""
    return {
        "entry_type": e.entry_type.value,
        "amount_idr": e.amount_idr,
        "description": e.description,
        "created_at": e.created_at.isoformat(),
        "gross_amount_idr": e.gross_amount_idr,
        "platform_fee_idr": e.platform_fee_idr,
        "provider_fee_idr": e.provider_fee_idr,
        "net_amount_idr": e.net_amount_idr,
    }


def _payout_summary(order: Order, brand: Brand | None) -> dict[str, Any]:
    """Fee breakdown for the seller dashboard: config + projection.

    ``projection`` (present only while no RELEASE row exists yet) uses the
    same floor math as the real disbursement (``dipay_disbursements.
    _fee_breakdown``) so held orders can show an accurate "estimasi
    diterima". After release, the ACTUAL numbers come from the escrow
    ledger's fee columns instead.
    """
    from services.dipay_disbursements import _fee_breakdown

    fee_config = {
        "payment_provider": (brand.payment_provider if brand else None) or "xendit",
        "platform_fee_pct_bp": settings.platform_release_fee_pct_bp,
        "dipay_fee_pct_bp": settings.dipay_disbursement_fee_pct_bp,
        "dipay_fee_flat_idr": settings.dipay_disbursement_fee_flat_idr,
    }
    is_dipay = brand is not None and brand.payment_provider == "dipay"
    breakdown = _fee_breakdown(order.total_idr) if is_dipay else None
    return {
        **fee_config,
        # None when the brand is not on Dipay (no fees apply) or when the
        # RELEASE ledger row already exists (actuals win). Key names mirror
        # the ledger columns; _fee_breakdown's ``dipay_fee_idr`` is renamed
        # to ``provider_fee_idr`` so dashboard code reads one vocabulary
        # for both projection and actuals.
        "projection": (
            {
                "gross_idr": breakdown["gross_idr"],
                "platform_fee_idr": breakdown["platform_fee_idr"],
                "provider_fee_idr": breakdown["dipay_fee_idr"],
                "net_idr": breakdown["net_idr"],
            }
            if breakdown is not None
            else None
        ),
    }


# ---------- Schemas ----------


class CartItemIn(BaseModel):
    sku: str
    qty: int = Field(ge=1)


class ShippingChoiceIn(BaseModel):
    courier_code: str
    courier_service_code: str | None = None
    courier_service_name: str | None = None
    price_idr: int = Field(ge=0)
    duration: str | None = None


class CreateOrderIn(BaseModel):
    brand_slug: str
    items: list[CartItemIn]
    shipping: ShippingChoiceIn | None = None
    destination_postal_code: str = Field(pattern=r"^[0-9]{5}$")


def _serialize_order(o: Order) -> dict[str, Any]:
    return {
        "id": o.id,
        "state": o.state.value,
        "brand_id": o.brand_id,
        "items": o.items,
        "subtotal_idr": o.subtotal_idr,
        "shipping_idr": o.shipping_idr,
        "fee_idr": o.fee_idr,
        "total_idr": o.total_idr,
        "shipping_address": o.shipping_address,
        "payment_method_snapshot": o.payment_method_snapshot,
        "bap_id": o.bap_id,
        "bpp_id": o.bpp_id,
        "shipped_at": o.shipped_at.isoformat() if o.shipped_at else None,
        "delivered_at": o.delivered_at.isoformat() if o.delivered_at else None,
        "auto_release_at": o.auto_release_at.isoformat() if o.auto_release_at else None,
        "released_at": o.released_at.isoformat() if o.released_at else None,
        # Fulfillment / carrier (generic across Biteship + Jubelio)
        "carrier": getattr(o, "carrier", None),
        "fulfillment_status": o.fulfillment_status,
        "fulfillment_awb": o.fulfillment_awb,
        "fulfillment_tracking_url": o.fulfillment_tracking_url,
        "created_at": o.created_at.isoformat(),
        "updated_at": o.updated_at.isoformat(),
    }


# ---------- Endpoints ----------


@router.post("")
async def create_order(
    body: CreateOrderIn,
    profile: BeliAmanProfile = Depends(get_current_profile),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create a PRE_AUTH order from a cart (server validates prices vs catalog)."""
    brand_result = await db.execute(select(Brand).where(Brand.slug == body.brand_slug))
    brand = brand_result.scalar_one_or_none()
    if not brand:
        raise HTTPException(404, f"Brand '{body.brand_slug}' not found")

    from services import shipping_quotes
    products = await catalog_service.list_products(brand.slug)
    line_snapshots, shipping_snapshot, shipping_idr = await shipping_quotes.select_shipping(
        brand, body.destination_postal_code, body.items, body.shipping, products,
    )
    breakdown = pricing.compute_breakdown(line_snapshots, shipping_idr=shipping_idr, fee_pct_bp=brand.fee_pct_bp)
    shipping_binding = shipping_quotes.binding(brand, body.destination_postal_code, line_snapshots, shipping_snapshot)
    order = Order(
        profile_id=profile.id,
        brand_id=brand.id,
        items=line_snapshots,
        subtotal_idr=breakdown["subtotal_idr"],
        shipping_idr=breakdown["shipping_idr"],
        fee_idr=breakdown["fee_idr"],
        total_idr=breakdown["total_idr"],
        shipping_address={"courier": shipping_snapshot, "shipping_binding": shipping_binding},
        bap_id=settings.subscriber_id,
        bpp_id=brand.bpp_id,
    )
    db.add(order)
    await db.flush()

    # Genesis event
    db.add(OrderEvent(
        order_id=order.id,
        from_state=None,
        to_state=OrderState.PRE_AUTH,
        actor=f"buyer:{profile.id}",
        payload={"event": "created"},
    ))
    return _serialize_order(order)


@router.get("")
async def list_my_orders(
    profile: BeliAmanProfile = Depends(get_current_profile),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    result = await db.execute(
        select(Order).where(Order.profile_id == profile.id).order_by(Order.created_at.desc())
    )
    return [_serialize_order(o) for o in result.scalars().all()]


@router.get("/{order_id}/admin", dependencies=[Depends(require_admin_token)])
async def get_order_admin(
    order_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Read an order without buyer auth, for the seller dashboard.

    ``GET /{order_id}`` requires the buyer's Firebase bearer, so a seller-side
    tool cannot use it. The seller dashboard needs this to recover the courier
    the buyer chose at checkout (``shipping_address.courier``) — the seller-bpp
    escrow intake carries no courier field, so this is the only path to it.
    Read-only: no lazy auto-release side-effect, unlike the buyer endpoint.
    """
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(404, "Order not found")
    out = _serialize_order(order)

    # Payout/fee breakdown for the seller dashboard (projection while held).
    brand_result = await db.execute(select(Brand).where(Brand.id == order.brand_id))
    out["payout"] = _payout_summary(order, brand_result.scalar_one_or_none())

    # Actuals after release: the dashboard reads the fee split from the
    # RELEASE ledger row (projection is None once it exists).
    ledger_result = await db.execute(
        select(EscrowLedger).where(EscrowLedger.order_id == order.id).order_by(EscrowLedger.created_at)
    )
    out["escrow_ledger"] = [
        _serialize_ledger_entry(e) for e in ledger_result.scalars().all()
    ]
    return out


@router.get("/{order_id}")
async def get_order(
    order_id: str,
    profile: BeliAmanProfile | None = Depends(get_current_profile),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Fetch an order. Side-effect: lazy auto-release if the D+3 window passed."""
    # Plain SELECT — no row lock. The read path must not block on concurrent
    # webhook writes; the lazy auto-release below acquires a lock only when
    # it actually needs to mutate.
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(404, "Order not found")
    if profile and order.profile_id != profile.id:
        raise HTTPException(403, "Not your order")

    # Lazy auto-release: if RECEIVED and auto_release_at is in the past, release now.
    # Acquire the lock only here — a write is actually needed. Re-check state
    # after locking because a concurrent request (or the sweep) may have released.
    if auto_release.is_due(order):
        order = await lock_order_for_update(db, order_id)
        if order and await auto_release.release_if_due(db, order, reason="D+3 elapsed (lazy release on read)"):
            # Best-effort: tell seller-bpp the order moved to RELEASED so
            # the seller's dashboard badge flips to green "Completed".
            asyncio.create_task(
                seller_bridge.patch_escrow_status(
                    order_id=order.id, escrow_status="released",
                )
            )

    # Also include the ledger
    ledger_result = await db.execute(
        select(EscrowLedger).where(EscrowLedger.order_id == order.id).order_by(EscrowLedger.created_at)
    )
    ledger_rows = [
        _serialize_ledger_entry(e)
        for e in ledger_result.scalars().all()
    ]

    # Latest dispute (if any) so the buyer can track its status + resolution
    # without a separate round-trip. The order page already renders the
    # DISPUTED state; this surfaces the reason / status / resolution detail.
    dispute_result = await db.execute(
        select(Dispute)
        .where(Dispute.order_id == order.id)
        .order_by(Dispute.created_at.desc())
    )
    dispute = dispute_result.scalars().first()

    out = _serialize_order(order)
    out["escrow_ledger"] = ledger_rows
    out["dispute"] = (
        {
            "id": dispute.id,
            "reason": dispute.reason.value,
            "status": dispute.status.value,
            "resolution": dispute.resolution,
            "note": dispute.note,
            "created_at": dispute.created_at.isoformat(),
        }
        if dispute is not None
        else None
    )
    return out


# ---------- State-advance endpoints (used by the SDK flow) ----------


class AdvanceWithAddressIn(BaseModel):
    address_id: str | None = None
    address_inline: dict | None = None
    payment_method_id: str | None = None


@router.patch("/{order_id}/auth")
async def advance_to_authed(
    order_id: str,
    body: AdvanceWithAddressIn,
    profile: BeliAmanProfile = Depends(get_current_profile),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """PRE_AUTH → AUTHED. Attaches address + payment method."""
    order = await lock_order_for_update(db, order_id)
    if not order or order.profile_id != profile.id:
        raise HTTPException(404, "Order not found")

    if order.state != OrderState.PRE_AUTH:
        raise HTTPException(409, "Only PRE_AUTH orders can attach an address")

    # Resolve address
    addr_snapshot: dict | None = None
    if body.address_id:
        addr_q = await db.execute(
            select(Address).where(Address.id == body.address_id, Address.profile_id == profile.id)
        )
        addr = addr_q.scalar_one_or_none()
        if not addr:
            raise HTTPException(400, "Address not found")
        addr_snapshot = {
            "recipient_name": addr.recipient_name,
            "phone_e164": addr.phone_e164,
            "line1": addr.line1,
            "line2": addr.line2,
            "kelurahan": addr.kelurahan,
            "kecamatan": addr.kecamatan,
            "kota": addr.kota,
            "provinsi": addr.provinsi,
            "postal_code": addr.postal_code,
        }
    elif body.address_inline:
        addr_snapshot = body.address_inline
    else:
        raise HTTPException(400, "Must provide address_id or address_inline")

    # Resolve and authorize the selected method before mutating the order.
    payment_snapshot = None
    if body.payment_method_id:
        pm = (await db.execute(select(PaymentMethod).where(
            PaymentMethod.id == body.payment_method_id,
            PaymentMethod.profile_id == profile.id,
        ))).scalar_one_or_none()
        if pm is None or (is_demo_payment_method(pm) and not local_payment_mocks_allowed()):
            raise HTTPException(400, "Payment method unavailable")
        payment_snapshot = {"type": pm.type.value, "display_label": pm.display_label}
    elif local_payment_mocks_allowed():
        payment_snapshot = {"type": "virtual_account", "display_label": DEMO_PAYMENT_LABEL}

    # Merge, don't replace: order creation stashes the buyer's courier choice
    # under shipping_address["courier"] (see create_order above), and this PATCH
    # lands milliseconds later in the same checkout flow. A wholesale assignment
    # here silently destroyed that choice, forcing the seller to pick a courier
    # again — and letting them pick one the buyer never paid for. Address keys
    # stay top-level: carriers.py, sento_invoices.py and oy_invoices.py all read
    # recipient_name/email from that level.
    from services import shipping_quotes
    stored = (order.shipping_address or {}).get("shipping_binding")
    brand = await db.get(Brand, order.brand_id)
    if not brand or not stored or stored.get("brand_id") != str(brand.id) or stored.get("bpp_id") != brand.bpp_id or order.bpp_id != brand.bpp_id:
        raise HTTPException(409, "Order shipping must be quoted again")
    destination = shipping_quotes.postal_code(addr_snapshot.get("postal_code"))
    if (destination != stored.get("destination_postal_code") or order.items != stored.get("items")
            or stored.get("origin") != shipping_quotes.origin_context(brand)):
        raise HTTPException(409, "Shipping destination or cart changed; create a new quote")
    courier = stored.get("courier") or {}
    choice = None if courier.get("server_free_shipping") else ShippingChoiceIn(**courier)
    snapshots, refreshed, amount = await shipping_quotes.select_shipping(brand, destination, order.items, choice)
    if snapshots != stored["items"] or refreshed != courier or amount != order.shipping_idr:
        raise HTTPException(409, "Shipping quote changed; create a new order")
    # Only server-generated courier/binding keys survive an inline address.
    order.shipping_address = {
        **{k: v for k, v in addr_snapshot.items() if k not in {"courier", "shipping_binding"}},
        "courier": refreshed, "shipping_binding": stored,
    }
    # Hosted invoice creation chooses the real rail when no saved method is supplied.
    order.payment_method_snapshot = payment_snapshot

    try:
        await transition(db, order, OrderState.AUTHED, actor=f"buyer:{profile.id}")
    except StateTransitionError as e:
        raise HTTPException(409, str(e))
    return _serialize_order(order)


@router.patch("/{order_id}/review")
async def advance_to_reviewed(
    order_id: str,
    profile: BeliAmanProfile = Depends(get_current_profile),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """AUTHED → CART_REVIEWED."""
    order = await lock_order_for_update(db, order_id)
    if not order or order.profile_id != profile.id:
        raise HTTPException(404, "Order not found")
    try:
        await transition(db, order, OrderState.CART_REVIEWED, actor=f"buyer:{profile.id}")
    except StateTransitionError as e:
        raise HTTPException(409, str(e))
    return _serialize_order(order)


class BookShipmentIn(BaseModel):
    courier_code: str
    courier_service_code: str


class CancelShipmentIn(BaseModel):
    reason: str = "Barang belum siap"


@router.post("/{order_id}/ship/cancel", dependencies=[Depends(require_admin_token)])
async def cancel_shipment(
    order_id: str,
    body: CancelShipmentIn,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Cancel a booked shipment for a FULFILLING order.

    Admin-token-auth (same as ``POST /{order_id}/ship``). Dispatches to
    the brand's active carrier via ``services.carriers.cancel``; the
    state-machine then moves the order FULFILLING → ESCROW_HELD so the
    seller can re-book (e.g. with a different courier or service).

    Distinguishable error responses:
      404 — order not found
      409 — not in FULFILLING state, or carrier-rejected the cancellation
            (sub-codes surface in the body: ``courier_refused`` / ``pickup_window_closed``)
      501 — active carrier has no cancel implementation (Biteship today)
      502 — generic carrier-level failure
    """
    from services import carriers as carrier_service

    order = await lock_order_for_update(db, order_id)
    if order is None:
        raise HTTPException(404, "Order not found")
    if order.state != OrderState.FULFILLING:
        raise HTTPException(
            409,
            f"Cannot cancel shipment in state {order.state.value}; "
            "order must be FULFILLING",
        )
    if not order.fulfillment_awb:
        raise HTTPException(
            409, "Order has no AWB; nothing to cancel"
        )

    brand_q = await db.execute(select(Brand).where(Brand.id == order.brand_id))
    brand = brand_q.scalar_one_or_none()

    try:
        result = await carrier_service.cancel(
            brand=brand, order=order, reason=body.reason
        )
    except carrier_service.CourierRejection as e:
        raise HTTPException(
            409, f"courier_refused: {e}"
        )
    except carrier_service.PickupWindowClosed as e:
        raise HTTPException(
            409, f"pickup_window_closed: {e}"
        )
    except carrier_service.CancelNotSupported as e:
        raise HTTPException(501, str(e))
    except carrier_service.ShippingError as e:
        raise HTTPException(502, f"Cancel failed: {e}")

    # Clear AWB / carrier-specific id / shipped_at so re-book finds a
    # clean order. State transition lands us in ESCROW_HELD; the
    # existing state-machine ALLOWED table now permits that edge.
    order.fulfillment_awb = None
    order.fulfillment_tracking_url = None
    order.jubelio_shipment_id = None
    order.biteship_order_id = None
    order.shipped_at = None

    try:
        await transition(
            db, order, OrderState.ESCROW_HELD,
            actor="seller",
            payload={
                "carrier": order.carrier,
                "awb": result.get("awb"),
                "cancel_status": result.get("status"),
                "reason": body.reason,
            },
        )
    except StateTransitionError as e:
        raise HTTPException(409, str(e))

    return _serialize_order(order)


@router.get("/{order_id}/label-data", dependencies=[Depends(require_admin_token)])
async def get_label_data(
    order_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return printer-friendly AWB label envelope for Jubelio-booked orders.

    Uses the same admin-token guard as the other seller-facets. Builds the
    envelope straight from ``Order`` + ``Brand.jubelio_origin_address`` so
    this never round-trips through the Jubelio API itself; that's exactly
    what lets the dashboard render a label without carrier credentials.

    Errors:
      404 — order not found
      409 — unbooked, non-Jubelio carrier, or missing Jubelio origin
    """
    order = await lock_order_for_update(db, order_id)
    if order is None:
        raise HTTPException(404, "Order not found")
    if not order.fulfillment_awb:
        raise HTTPException(
            409,
            f"Order {order_id} has no AWB; book a shipment before printing",
        )
    if order.carrier != "jubelio":
        raise HTTPException(
            409,
            f"Label printer only supports Jubelio shipments "
            f"(active carrier: {order.carrier})",
        )

    brand_q = await db.execute(select(Brand).where(Brand.id == order.brand_id))
    brand = brand_q.scalar_one_or_none()
    origin = (getattr(brand, "jubelio_origin_address", None) or {}) if brand else {}
    if not origin.get("zipcode") or not origin.get("address"):
        raise HTTPException(
            409,
            "Brand has incomplete Jubelio origin address "
            "(`jubelio_origin_address` missing zipcode or address). "
            "Set it in vibe-admin → Payouts & Fulfillment.",
        )

    # Shop logo: Brand has no logo column — use the mirror's storefront logo
    # (hint cache keyed by brand slug) if present. Absence is non-fatal; the
    # dashboard renders a monogram instead.
    shop_logo_url = None
    if brand is not None:
        try:
            from models.mirror import MirrorStore

            store_q = await db.execute(
                select(MirrorStore).where(MirrorStore.slug == brand.slug)
            )
            shop_logo_url = getattr(store_q.scalar_one_or_none(), "logo_url", None)
        except Exception:
            shop_logo_url = None  # mirror table missing/unreachable → monogram

    addr = order.shipping_address or {}
    courier_snap = addr.get("courier") or {}

    def _weight_grams(items: list[dict]) -> int:
        """Sum of item weight × qty for the label.

        Per-item 500g default mirrors the booking/billing services
        (``services/jubelio.py`` ``it.get("weight", 500)`` and
        ``services/carriers.py`` ``i.get("weight_grams") or 500``) — the order
        snapshot doesn't persist weight today, so this reproduces exactly what
        the courier bills.
        """
        total = 0
        for it in items or []:
            try:
                w = int(it.get("weight_grams") or it.get("weight") or 500)
            except (TypeError, ValueError):
                w = 500
            try:
                qty = int(it.get("qty") or it.get("quantity") or 1)
            except (TypeError, ValueError):
                qty = 1
            total += max(1, w) * max(1, qty)
        return total

    def _first(*values: object) -> str | None:
        for v in values:
            if isinstance(v, str):
                stripped = v.strip()
                if stripped:
                    return stripped
        return None

    def _iso(dt: object) -> str | None:
        if dt is None:
            return None
        iso = getattr(dt, "isoformat", None)
        if callable(iso):
            return iso()
        return str(dt)

    line_parts = [
        _first(addr.get("line1")),
        _first(addr.get("line2")),
    ]
    line_address = ", ".join(p for p in line_parts if p)

    return {
        "carrier": "jubelio",
        "awb": order.fulfillment_awb,
        "tracking_url": order.fulfillment_tracking_url,
        "shipment_id": getattr(order, "jubelio_shipment_id", None),
        "order_id": order.id,
        "seller_order_ref": getattr(order, "seller_order_ref", None),
        "created_at": _iso(getattr(order, "created_at", None)),
        "shipped_at": _iso(getattr(order, "shipped_at", None)),
        "sender": {
            "store_name": getattr(brand, "name", None),
            "name": origin.get("name"),
            "phone": origin.get("phone"),
            "email": origin.get("email"),
            "address": origin.get("address"),
            "zipcode": origin.get("zipcode"),
        },
        "recipient": {
            "name": _first(addr.get("recipient_name"), addr.get("name")),
            "phone": _first(addr.get("phone_e164"), addr.get("phone")),
            "address": line_address,
            "line1": addr.get("line1"),
            "line2": addr.get("line2"),
            "kelurahan": addr.get("kelurahan"),
            "kecamatan": addr.get("kecamatan"),
            "kota": addr.get("kota"),
            "provinsi": addr.get("provinsi"),
            "postal_code": _first(
                addr.get("postal_code"),
                addr.get("area_code"),
            ),
        },
        "courier": {
            "courier_code": courier_snap.get("courier_code"),
            "courier_service_code": courier_snap.get("courier_service_code"),
            "courier_service_name": courier_snap.get("courier_service_name"),
            "logo_url": _COURIER_LOGO_BY_CODE.get(
                str(courier_snap.get("courier_code") or "")
            ),
        },
        "items": [
            {
                "sku": i.get("sku") or "",
                "name": i.get("name") or i.get("sku") or "Item",
                "qty": int(i.get("qty") or 1),
            }
            for i in (order.items or [])
        ],
        "is_cod": False,
        "cod_amount_idr": 0,
        "subtotal_idr": int(getattr(order, "subtotal_idr", 0) or 0),
        "shipping_idr": int(getattr(order, "shipping_idr", 0) or 0),
        "total_idr": int(getattr(order, "total_idr", 0) or 0),
        "insurance_fee_idr": 0,  # no insurance sold yet — always 0
        "weight_grams": _weight_grams(order.items or []),
        "shop_logo_url": shop_logo_url,
        "note": None,
    }


@router.post("/{order_id}/tracking/refresh", dependencies=[Depends(require_admin_token)])
async def refresh_tracking(
    order_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Forcibly pull the latest tracking state from the carrier.

    Poll-fallback for when a webhook delivery was missed. Same auth as
    ``/ship`` and ``/ship/cancel`` (admin token). The dispatch rule is
    owned by ``services.shipment_events.apply_shipment_event`` — exactly
    the rule the webhook uses — so this endpoint is interchangeable
    with a delayed webhook delivery.

    Errors:
      404 — order not found
      409 — not in FULFILLING, or no AWB to poll
      502 — carrier returned non-2xx (e.g. AWB gone from their side)
    """
    from services import jubelio as jubelio_service
    from services.shipment_events import apply_shipment_event

    order = await lock_order_for_update(db, order_id)
    if order is None:
        raise HTTPException(404, "Order not found")
    if order.state != OrderState.FULFILLING:
        raise HTTPException(
            409,
            f"Cannot refresh tracking in state {order.state.value}; "
            "order must be FULFILLING",
        )
    if not order.fulfillment_awb:
        raise HTTPException(
            409, "Order has no AWB; nothing to track yet"
        )
    if order.carrier != "jubelio":
        raise HTTPException(
            409,
            f"Tracking refresh is wired for Jubelio only "
            f"(active carrier: {order.carrier})"
        )

    try:
        body = await jubelio_service.get_shipment_by_awb(order.fulfillment_awb)
    except jubelio_service.ShippingError as e:
        raise HTTPException(502, f"Tracking refresh failed: {e}")

    await apply_shipment_event(
        db=db, order=order, body=body, source="refresh",
    )

    return _serialize_order(order)


@router.post("/{order_id}/ship", dependencies=[Depends(require_admin_token)])
async def book_shipment(
    order_id: str,
    body: BookShipmentIn,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Book a shipment for an ESCROW_HELD order via the brand's active carrier.

    Admin-token-auth: the seller dashboard calls this from a Next.js API
    route that holds the BAP admin token server-side. Dispatches to Jubelio
    or Biteship (per ``brand.jubelio_enabled`` / ``settings.default_carrier``),
    transitions the order to FULFILLING, and persists the AWB / tracking URL.
    """
    from services import carriers as carrier_service

    order = await lock_order_for_update(db, order_id)
    if order is None:
        raise HTTPException(404, "Order not found")
    if order.state != OrderState.ESCROW_HELD:
        raise HTTPException(
            409, f"Cannot book shipment in state {order.state.value}"
        )
    # Double-booking guard. The row is FOR UPDATE-locked so two concurrent
    # clicks serialise here; the second sees the AWB the first wrote and
    # returns 409 before the carrier is called. The webhook
    # (shipment_events.apply_shipment_event) also writes fulfillment_awb, so
    # this also catches the case where a webhook arrived before this endpoint
    # returned. A real production incident created three sandbox shipments
    # for one order by missing this check.
    if order.fulfillment_awb:
        raise HTTPException(
            409, f"Order already has AWB {order.fulfillment_awb}"
        )

    brand_q = await db.execute(select(Brand).where(Brand.id == order.brand_id))
    brand = brand_q.scalar_one_or_none()
    if brand is None:
        raise HTTPException(500, "Brand not found for order")

    if not order.shipping_address:
        raise HTTPException(409, "Order has no shipping_address")

    try:
        booking = await carrier_service.book(
            brand=brand,
            order=order,
            courier_code=body.courier_code,
            courier_service_code=body.courier_service_code,
        )
    except carrier_service.ShippingError as e:
        # Structured 502 body: stable code + retryable flag so the seller
        # dashboard can render a real Retry button instead of leaking the
        # carrier's wire format (e.g. {"code":"ECONNABORTED",...}). The
        # original carrier body stays in the BAP log for operator triage.
        if e.retryable:
            message = "The courier service is temporarily busy. Please try again in a moment."
        else:
            message = "The courier could not accept this booking. Try a different service."
        raise HTTPException(
            status_code=502,
            detail={
                "message": message,
                "code": e.code,
                "retryable": e.retryable,
            },
        )

    order.carrier = booking.get("carrier")
    if booking.get("carrier") == carrier_service.JUBELIO:
        order.jubelio_shipment_id = booking.get("external_id")
    else:
        order.biteship_order_id = booking.get("external_id")
    order.fulfillment_awb = booking.get("awb")
    order.fulfillment_tracking_url = booking.get("tracking_url")
    order.shipped_at = datetime.now(timezone.utc)

    try:
        await transition(
            db, order, OrderState.FULFILLING,
            actor="seller",
            payload={
                "carrier": booking.get("carrier"),
                "courier_code": body.courier_code,
                "courier_service_code": body.courier_service_code,
                "external_id": booking.get("external_id"),
            },
        )
    except StateTransitionError as e:
        raise HTTPException(409, str(e))

    return _serialize_order(order)


class SellerFulfillmentIn(BaseModel):
    event: Literal["shipped", "delivered"]


@router.post("/{order_id}/seller-fulfillment", dependencies=[Depends(require_admin_token)])
async def seller_fulfillment(
    order_id: str,
    body: SellerFulfillmentIn,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """The seller marked the order shipped or delivered in its dashboard.

    For orders shipped without a carrier booking (so no tracking events).
    ``delivered`` starts the D+3 clock exactly like a carrier DELIVERED event;
    the buyer can still dispute until it runs out. Idempotent: an order that is
    already further along, disputed or closed is returned unchanged, and an
    existing clock is never moved.
    """
    order = await lock_order_for_update(db, order_id)
    if order is None:
        raise HTTPException(404, "Order not found")
    now = datetime.now(timezone.utc)
    if order.state == OrderState.ESCROW_HELD:
        await transition(db, order, OrderState.FULFILLING, actor="seller:dashboard",
                         payload={"event": "seller_shipped"})
        order.shipped_at = order.shipped_at or now
    if body.event == "delivered" and order.state in (OrderState.FULFILLING, OrderState.RECEIVED):
        if order.state == OrderState.FULFILLING:
            await transition(db, order, OrderState.RECEIVED, actor="seller:dashboard",
                             payload={"event": "seller_delivered"})
        if order.auto_release_at is None:
            order.delivered_at = order.delivered_at or now
            order.auto_release_at = compute_auto_release_at(order.delivered_at, settings.auto_release_days)
    return {
        "id": order.id,
        "state": order.state.value,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
        "auto_release_at": order.auto_release_at.isoformat() if order.auto_release_at else None,
    }


def _serialize_invoice_snapshot(
    order: Order,
    snap: dict,
    provider: str | None = None,
) -> dict:
    resolved_provider = snap.get("payment_provider") or provider
    png_or_url = (
        snap.get("invoice_url")
        or snap.get("checkout_url")
        or snap.get("payment_url")
        or snap.get("qris_image_url")
        or snap.get("qr_image_url")
    )
    return {
        "order_id": order.id,
        "state": order.state.value,
        "provider": resolved_provider,
        "invoice_id": (
            snap.get("invoice_id")
            or snap.get("partner_ref")
            or snap.get("id")
            or snap.get("trx_id")
        ),
        "invoice_url": png_or_url,
        "expires_at": snap.get("expires_at") or snap.get("expiry_date"),
        "qr_image_url": snap.get("qris_image_url") or snap.get("qr_image_url"),
        "qris_image_url": snap.get("qris_image_url") or snap.get("qr_image_url"),
        "qris_content": snap.get("qris_content"),
    }


def _is_invoice_ready(snap: dict | None) -> bool:
    if not snap:
        return False
    provider = str(snap.get("payment_provider") or "").lower()
    if provider == "dipay":
        if snap.get("invoice_status") == "failed":
            return False
        qris_content = snap.get("qris_content")
        return bool(
            isinstance(qris_content, str)
            and qris_content.strip()
            and (snap.get("invoice_url") or snap.get("qris_image_url"))
        )
    return bool(
        snap.get("invoice_url")
        or snap.get("checkout_url")
        or snap.get("payment_url")
    )


@router.post("/{order_id}/invoice")
async def create_invoice(
    order_id: str,
    profile: BeliAmanProfile = Depends(get_current_profile),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create (or return existing) hosted invoice for the order.

    Replaces the legacy ``/confirm-payment`` mock. The SDK polls
    ``GET /orders/{id}`` after this and waits for the webhook to flip
    state to ESCROW_HELD.

    The PSP is per-Brand: ``Brand.payment_provider`` selects Xendit
    (default) or OY Indonesia. The snapshot stores keys under
    vendor-neutral names (``invoice_id``, ``invoice_url``,
    ``payment_provider``).
    """
    from models.brand import Brand
    from services import dipay_invoices, duitku_invoices, midtrans_invoices, oy_invoices, sento_invoices, xendit_invoices
    from services.dipay_client import DipayError

    # Do not retain a row lock over provider I/O. Dipay reserves the
    # deterministic reference in its own short committed transaction below.
    order = (
        await db.execute(select(Order).where(Order.id == order_id))
    ).scalar_one_or_none()
    if not order or order.profile_id != profile.id:
        raise HTTPException(404, "Order not found")

    # Idempotent return if invoice already minted for this order
    snap = order.payment_method_snapshot or {}
    reject_nonlocal_demo_invoice(snap.get("invoice_id"), snap.get("invoice_url"))
    if _is_invoice_ready(snap):
        return _serialize_invoice_snapshot(order, snap)

    if order.state != OrderState.CART_REVIEWED:
        raise HTTPException(409, f"Cannot create invoice in state {order.state.value}")

    # Resolve the brand once to pick the provider — avoids a 500 inside
    # oy_invoices/xendit_invoices when the brand row was deleted.
    brand_q = await db.execute(select(Brand).where(Brand.id == order.brand_id))
    brand = brand_q.scalar_one_or_none()
    provider = (brand.payment_provider if brand is not None else "xendit") or "xendit"
    context.bind_refs(order_id=order.id, brand_id=order.brand_id)

    try:
        if provider == "oy":
            response = await oy_invoices.create_invoice_for_order(db, order)
        elif provider == "sento":
            # ponytail: thread the authenticated buyer's email so the Sento
            # payment link is sent to them — the order's shipping_address
            # snapshot (built by advance_to_authed) doesn't carry an email key,
            # so without this the link gets no buyer email. OY/Xendit have the
            # same latent gap but are out of scope here.
            response = await sento_invoices.create_invoice_for_order(
                db, order, buyer_email=profile.email,
            )
        elif provider == "midtrans":
            async with async_session() as reservation_db:
                response = await midtrans_invoices.create_invoice_for_order(
                    db, order, reservation_db=reservation_db,
                )
        elif provider == "duitku":
            async with async_session() as reservation_db:
                response = await duitku_invoices.create_invoice_for_order(
                    db, order, buyer_email=profile.email, reservation_db=reservation_db,
                )
        elif provider == "dipay":
            # Same buyer-email threading as the Sento path — QRIS MPM generate
            # itself takes no email, but the snapshot stores it for ops parity.
            async with async_session() as reservation_db:
                response = await dipay_invoices.create_invoice_for_order(
                    db,
                    order,
                    buyer_email=profile.email,
                    reservation_db=reservation_db,
                )
        else:
            response = await xendit_invoices.create_invoice_for_order(db, order)
    except HTTPException:
        raise
    except DipayError as exc:
        code = None
        if isinstance(getattr(exc, "body", None), dict):
            code = exc.body.get("responseCode")
        _LOG.warning(
            "Dipay invoice creation failed for order %s (status=%s, code=%s)",
            order.id,
            exc.status_code,
            code,
        )
        raise HTTPException(
            status_code=502,
            detail="Payment provider temporarily unavailable",
        ) from None
    except Exception:
        _LOG.exception("%s invoice creation failed for order %s", provider, order.id)
        raise HTTPException(
            status_code=502,
            detail="Payment provider temporarily unavailable",
        ) from None

    return {
        "order_id": order.id,
        "state": order.state.value,
        "provider": provider,
        "invoice_id": response.get("id") or response.get("trx_id") or response.get("invoice_id"),
        "invoice_url": (
            response.get("invoice_url")
            or response.get("checkout_url")
            or response.get("payment_url")
        ),
        "expires_at": response.get("expires_at") or response.get("expiry_date"),
        "qr_image_url": response.get("qris_image_url") or response.get("qr_image_url"),
        "qris_image_url": response.get("qris_image_url") or response.get("qr_image_url"),
        "qris_content": response.get("qris_content"),
    }


# ---------- Ad-attribution capture ----------


# Whitelist of attribution fields we accept from the storefront. Anything
# else in the body is dropped — defence against a buyer crafting arbitrary
# JSON to bloat the column or leak through to Meta unfiltered.
_ATTRIBUTION_ALLOWED_KEYS = {
    "fbc",
    "fbp",
    "fbclid",
    "user_agent",
    "ip",
    "landing_url",
    "ctwa_clid",
}


class AttributionIn(BaseModel):
    fbc: str | None = None
    fbp: str | None = None
    fbclid: str | None = None
    user_agent: str | None = None
    landing_url: str | None = None
    ctwa_clid: str | None = None


@router.post("/{order_id}/attribution")
async def post_order_attribution(
    order_id: str,
    body: AttributionIn,
    profile: BeliAmanProfile = Depends(get_current_profile),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Attach ad-attribution snapshot to an order.

    Called by the storefront right after order creation (and again on the
    /orders/{id} page as a backstop). The CAPI Purchase event fired from
    mark_order_paid reads from this column to give Meta enough matching
    data to credit the order back to the originating ad.

    Idempotent: re-posting merges new non-null fields over existing ones.
    Owner-authed: only the buyer who owns the order can set their own
    attribution.
    """
    order = await lock_order_for_update(db, order_id)
    if not order:
        raise HTTPException(404, "Order not found")
    if order.profile_id != profile.id:
        raise HTTPException(403, "Not your order")

    # IP is captured server-side (X-Forwarded-For honoured by upstream
    # Caddy). The browser shouldn't pick its own IP.
    # NB: we read the request via Starlette's contextvar machinery — but
    # to keep this simple and not add a Request param to the signature
    # mid-router, we skip IP capture for now. Meta CAPI matching is fine
    # with fbc + UA + fbclid as the primary signals.

    existing: dict = dict(order.attribution or {})
    incoming = body.model_dump(exclude_none=True)
    # Drop empty strings — caller meant "not set"
    incoming = {k: v for k, v in incoming.items() if isinstance(v, str) and v.strip()}
    # Defense-in-depth: only keep whitelisted keys
    incoming = {k: v for k, v in incoming.items() if k in _ATTRIBUTION_ALLOWED_KEYS}
    # Length caps so a malicious client can't blow up the column
    incoming = {k: v[:1024] for k, v in incoming.items()}

    existing.update(incoming)
    order.attribution = existing
    await db.flush()
    return {"order_id": order.id, "attribution": order.attribution}
