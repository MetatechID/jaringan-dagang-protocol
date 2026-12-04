"""Brand catalog + per-brand payouts/fulfillment admin endpoints."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from deps import get_current_profile, require_admin_token
from models.brand import Brand
from models.partner_exchange import PartnerExchange
from models.partner_order import PartnerOrder
from models.payout_bank_account import PayoutBankAccount
from models.profile import BeliAmanProfile
from models.store_membership import StoreMembership
from services import bank_codes
from services import catalog as catalog_service
from services import partner_webhook
from routers.partner import PartnerAdminOrderOut, query_partner_admin_orders

router = APIRouter(prefix="/api/v1/brands", tags=["brands"])


class _NoStoreRoute(APIRoute):
    """Keep credentials and internal metadata out of HTTP caches, even on errors."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def no_store_handler(request: Request):
            try:
                response = await handler(request)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
                raise
            except RequestValidationError:
                # Validation details can echo submitted credentials or payloads.
                response = JSONResponse(status_code=422, content={"detail": "Invalid request"})
            response.headers["Cache-Control"] = "no-store"
            return response

        return no_store_handler


_internal_router = APIRouter(
    prefix="/internal/partner-integration",
    route_class=_NoStoreRoute,
    dependencies=[Depends(require_admin_token)],
)


class PartnerIntegrationRevealIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bpp_id: str = Field(strict=True, min_length=1)
    fields: list[Literal["api_key", "webhook_secret"]] = Field(min_length=1, max_length=2)

    @field_validator("fields")
    @classmethod
    def unique_fields(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("fields must be unique")
        return value


async def _partner_brand(db: AsyncSession, bpp_id: str) -> Brand:
    # bpp_id is not unique in the schema. Never guess a tenant or fall back
    # to a slug, prefix, case-insensitive match, or the first database row.
    brands = (
        await db.execute(select(Brand).where(Brand.bpp_id == bpp_id).limit(2))
    ).scalars().all()
    if not brands:
        raise HTTPException(404, "Partner integration not found")
    if len(brands) != 1:
        raise HTTPException(409, "Ambiguous BPP mapping")
    return brands[0]


def _partner_integration_metadata(brand: Brand) -> dict:
    return {
        "brand_id": brand.id,
        "brand_slug": brand.slug,
        "bpp_id": brand.bpp_id,
        "payment_provider": brand.payment_provider,
        "callback_url": brand.partner_callback_url,
        "api_key_configured": bool(brand.partner_api_key),
        "webhook_secret_configured": bool(brand.partner_callback_secret),
    }


@_internal_router.get("")
async def get_partner_integration(
    bpp_id: str = Query(..., min_length=1),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return _partner_integration_metadata(await _partner_brand(db, bpp_id))


@_internal_router.post("/reveal")
async def reveal_partner_integration(
    body: PartnerIntegrationRevealIn,
    db: AsyncSession = Depends(get_db),
) -> dict:
    brand = await _partner_brand(db, body.bpp_id)
    result = _partner_integration_metadata(brand)
    secret_columns = {
        "api_key": "partner_api_key",
        "webhook_secret": "partner_callback_secret",
    }
    for field in body.fields:
        result[field] = getattr(brand, secret_columns[field]) or None
    return result


class CallbackAttemptOut(BaseModel):
    id: str
    delivery_id: str | None = None
    attempt: int | None = None
    started_at: str
    duration_ms: int | None = None
    status: int | None = None
    error: Literal["non_2xx", "timeout", "transport_error", "dns_timeout", "dns_failed", "dns_empty",
                   "destination_rejected", "response_capture_incomplete", "unexpected_error"] | None = None


class CallbackHistoryOut(BaseModel):
    state: Literal["not_paid", "delivered", "in_progress", "not_configured", "ready"]
    attempts: list[CallbackAttemptOut]
    has_more: bool


class CallbackRetryOut(BaseModel):
    delivery_id: UUID


@_internal_router.get("/orders", response_model=list[PartnerAdminOrderOut])
async def list_store_partner_orders(
    bpp_id: str = Query(..., min_length=1),
    status: Literal["pending", "paid", "expired"] | None = None,
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
) -> list[PartnerAdminOrderOut]:
    try:
        brand = await _partner_brand(db, bpp_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            return []
        raise
    return await query_partner_admin_orders(db, brand_id=brand.id, status=status, limit=limit)


async def _owned_callback_order(db: AsyncSession, *, order_id: str, brand: Brand) -> PartnerOrder:
    order = (await db.execute(select(PartnerOrder).where(
        PartnerOrder.id == order_id, PartnerOrder.brand_id == brand.id,
    ))).scalar_one_or_none()
    if order is None:
        raise HTTPException(404, "order_not_found")
    return order


@_internal_router.get("/orders/{order_id}/callback/history", response_model=CallbackHistoryOut)
async def get_partner_callback_history(
    order_id: str = Path(..., pattern=r"^[A-Za-z0-9_-]{1,36}$"),
    bpp_id: str = Query(..., min_length=1),
    db: AsyncSession = Depends(get_db),
) -> CallbackHistoryOut:
    try:
        brand = await _partner_brand(db, bpp_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(404, "order_not_found") from None
        raise
    order = await _owned_callback_order(db, order_id=order_id, brand=brand)
    now = await db.scalar(select(func.clock_timestamp()))
    state = await partner_webhook.callback_state(db, order=order, brand=brand, now=now)
    rows = (await db.execute(select(
        PartnerExchange.id, PartnerExchange.delivery_id, PartnerExchange.attempt,
        PartnerExchange.started_at, PartnerExchange.duration_ms, PartnerExchange.status,
        PartnerExchange.error,
    ).where(
        PartnerExchange.brand_id == brand.id,
        PartnerExchange.partner_order_id == order.id,
        PartnerExchange.direction == "outbound",
        PartnerExchange.integration == "partner",
        PartnerExchange.operation == "payment.paid",
    ).order_by(PartnerExchange.started_at.desc(), PartnerExchange.id.desc()).limit(51))).all()
    valid_errors = {"non_2xx", "timeout", "transport_error", "dns_timeout", "dns_failed", "dns_empty",
                    "destination_rejected", "response_capture_incomplete", "unexpected_error"}
    attempts = [CallbackAttemptOut(
        id=str(row.id), delivery_id=row.delivery_id, attempt=row.attempt,
        started_at=row.started_at.isoformat(), duration_ms=row.duration_ms, status=row.status,
        error=row.error if row.error in valid_errors else ("unexpected_error" if row.error else None),
    ) for row in rows[:50]]
    return CallbackHistoryOut(state=state, attempts=attempts, has_more=len(rows) > 50)


@_internal_router.post("/orders/{order_id}/callback/retry", response_model=CallbackRetryOut, status_code=202)
async def retry_partner_callback(
    request: Request,
    order_id: str = Path(..., pattern=r"^[A-Za-z0-9_-]{1,36}$"),
    bpp_id: str = Query(..., min_length=1),
    db: AsyncSession = Depends(get_db),
) -> CallbackRetryOut:
    if await request.body():
        raise HTTPException(422, "Invalid request")
    try:
        brand = await _partner_brand(db, bpp_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(404, "order_not_found") from None
        raise
    delivery_id, denial = await partner_webhook.reserve_delivery(db, order_id=order_id, brand_id=brand.id)
    if denial:
        raise HTTPException(404 if denial == "order_not_found" else 409, denial)
    await db.commit()
    partner_webhook.schedule_partner_paid(order_id, delivery_id=delivery_id)
    return CallbackRetryOut(delivery_id=delivery_id)


class PartnerIntegrationCallbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    bpp_id: str = Field(min_length=1)
    callback_url: str | None


@_internal_router.patch("/callback")
async def update_partner_callback(
    body: PartnerIntegrationCallbackIn,
    db: AsyncSession = Depends(get_db),
) -> dict:
    from services.partner_callback_url import CallbackURLRejected, validate_callback_url

    brand = await _partner_brand(db, body.bpp_id)
    if body.callback_url is not None:
        try:
            await validate_callback_url(body.callback_url)
        except CallbackURLRejected:
            raise HTTPException(422, "Invalid callback URL") from None
    brand.partner_callback_url = body.callback_url
    await db.flush()
    return _partner_integration_metadata(brand)


# Register internal paths before the public dynamic brand routes.
router.include_router(_internal_router)


@router.get("")
async def list_brands(db: AsyncSession = Depends(get_db)) -> list[dict]:
    result = await db.execute(select(Brand).order_by(Brand.slug))
    return [
        {
            "id": b.id,
            "slug": b.slug,
            "name": b.name,
            "bpp_id": b.bpp_id,
        }
        for b in result.scalars().all()
    ]


@router.get("/{slug}")
async def get_brand(slug: str, db: AsyncSession = Depends(get_db)) -> dict:
    result = await db.execute(select(Brand).where(Brand.slug == slug))
    brand = result.scalar_one_or_none()
    if not brand:
        raise HTTPException(404, f"Brand '{slug}' not found")
    return {
        "id": brand.id,
        "slug": brand.slug,
        "name": brand.name,
        "bpp_id": brand.bpp_id,
        "default_warehouse_address": brand.default_warehouse_address,
    }


@router.get("/{slug}/products")
async def list_products(slug: str) -> list[dict]:
    try:
        return await catalog_service.list_products(slug)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@router.get("/{slug}/products/{product_slug}")
async def get_product(slug: str, product_slug: str) -> dict:
    try:
        product = await catalog_service.get_product(slug, product_slug)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    if not product:
        raise HTTPException(404, f"Product '{product_slug}' not found in brand '{slug}'")
    return product


# ----- Payouts & Fulfillment (vibe-admin) -----


ALLOWED_PAYMENT_PROVIDERS = {"xendit", "sento", "dipay", "oy"}


class BankAccountIn(BaseModel):
    """One entry in ``PayoutsIn.bank_accounts``.

    - With ``id``: edit that row. ``account_number`` None/omitted keeps the
      stored number (it's write-only — GET returns only the masked form);
      explicit empty string clears... nothing: the field is NOT NULL, so an
      empty string is normalized to None = keep. Use delete to remove.
    - Without ``id``: create a new row (``account_number`` required).
    - ``bank_code`` is the CANONICAL BI numeric code ("014" = BCA) —
      translated per payment gateway at disbursement time
      (services/bank_codes.py).
    """

    id: str | None = None
    bank_code: str | None = None
    account_number: str | None = None
    holder_name: str | None = None


class PayoutsOut(BaseModel):
    slug: str
    bank_accounts: list[dict]
    # Shared bank picker for the UI: canonical codes + which gateways
    # accept each (services/bank_codes.py).
    bank_keys: list[dict]
    xendit_sub_account_id: str | None = None
    dipay_client_key_masked: str | None = None
    dipay_client_key_configured: bool
    dipay_client_secret_configured: bool
    dipay_private_key_configured: bool
    dipay_merchant_id: str | None = None
    biteship_origin_address: dict | None = None
    biteship_default_courier: str | None = None
    payment_provider: str
    courier_provider: str
    jubelio_origin_address: dict | None = None


class PayoutsIn(BaseModel):
    # Bank accounts: create (no id) / edit (with id). The active row is
    # chosen via ``active_bank_account_id``; rows to remove go in
    # ``delete_bank_account_ids``.
    bank_accounts: list[BankAccountIn] | None = None
    delete_bank_account_ids: list[str] | None = None
    active_bank_account_id: str | None = None
    xendit_sub_account_id: str | None = None
    # Dipay (SNAP v2.1) — client key/secret + RSA private key (base64 PEM)
    # for request signing, merchant id for QRIS. Credentials stay on Brand;
    # only the bank account moved to payout_bank_accounts.
    dipay_client_key: str | None = None
    dipay_client_secret: str | None = None
    dipay_private_key_b64: str | None = None
    dipay_merchant_id: str | None = None
    biteship_origin_address: dict | None = None
    biteship_default_courier: str | None = None
    payment_provider: str | None = None
    courier_provider: str | None = None
    jubelio_origin_address: dict | None = None


def _masked(account_number: str | None) -> str | None:
    """Mask an account number — only the last 4 digits go to the client."""
    if not account_number:
        return None
    return f"•••• {account_number[-4:]}" if len(account_number) > 4 else account_number


def _bank_accounts_view(brand: Brand, accounts: list[PayoutBankAccount]) -> list[dict]:
    label_by_code = {b["code"]: b["label"] for b in bank_codes.BANKS}
    return [
        {
            "id": a.id,
            "bank_code": a.bank_code,
            "bank_label": label_by_code.get(a.bank_code, a.bank_code),
            "account_number_masked": _masked(a.account_number),
            "holder_name": a.holder_name,
            "is_active": a.is_active,
            # Which gateways can pay out to this bank (for UI badges).
            "supported_providers": bank_codes.supported_providers(a.bank_code),
        }
        for a in accounts
    ]


async def _brand_accounts(db: AsyncSession, brand_id: str) -> list[PayoutBankAccount]:
    q = await db.execute(
        select(PayoutBankAccount)
        .where(PayoutBankAccount.brand_id == brand_id)
        .order_by(PayoutBankAccount.created_at)
    )
    return list(q.scalars().all())


def _payouts_view(brand: Brand, accounts: list[PayoutBankAccount]) -> dict:
    return {
        "slug": brand.slug,
        "bank_accounts": _bank_accounts_view(brand, accounts),
        "bank_keys": [
            {
                "code": b["code"],
                "label": b["label"],
                "supported": bank_codes.supported_providers(b["code"]),
            }
            for b in bank_codes.BANKS
        ],
        "xendit_sub_account_id": brand.xendit_sub_account_id,
        # Dipay identifiers — never echo the secret or the RSA private key.
        # ``dipay_client_key`` is the public X-CLIENT-KEY; only the last 4
        # chars come back so admins can tell which key is configured.
        "dipay_merchant_id": brand.dipay_merchant_id,
        "dipay_client_key_masked": (
            "•••• " + brand.dipay_client_key[-4:]
            if brand.dipay_client_key and len(brand.dipay_client_key) > 4
            else brand.dipay_client_key
        ),
        "dipay_client_key_configured": bool(brand.dipay_client_key),
        "dipay_client_secret_configured": bool(brand.dipay_client_secret),
        "dipay_private_key_configured": bool(brand.dipay_private_key_b64),
        "biteship_origin_address": brand.biteship_origin_address,
        "biteship_default_courier": brand.biteship_default_courier,
        "payment_provider": (brand.payment_provider or "xendit")
        if (brand.payment_provider or "xendit") in ALLOWED_PAYMENT_PROVIDERS
        else "xendit",
        "courier_provider": "jubelio" if brand.jubelio_enabled else "biteship",
        "jubelio_origin_address": brand.jubelio_origin_address,
    }


_JUBELIO_ORIGIN_KEYS = {
    "name", "phone", "email", "address", "area_id", "zipcode", "coordinate",
}


def _validate_jubelio_origin(value: dict | None) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise HTTPException(422, "jubelio_origin_address must be an object")
    extra = set(value.keys()) - _JUBELIO_ORIGIN_KEYS
    if extra:
        raise HTTPException(422, f"jubelio_origin_address has unknown keys: {sorted(extra)}")
    coord = value.get("coordinate")
    if coord is not None:
        if not isinstance(coord, list) or len(coord) != 2:
            raise HTTPException(422, "jubelio_origin_address.coordinate must be a 2-element list")
        try:
            lat = float(coord[0])
            lng = float(coord[1])
        except (TypeError, ValueError):
            raise HTTPException(422, "jubelio_origin_address.coordinate must be numeric")
        # math.isfinite catches "NaN" and "Infinity" / "-Infinity" strings,
        # which float() otherwise accepts silently.
        import math
        if not (math.isfinite(lat) and math.isfinite(lng)):
            raise HTTPException(422, "jubelio_origin_address.coordinate must be finite")
    return value


async def _resolve_brand_for_edit(
    slug: str, profile: BeliAmanProfile, db: AsyncSession
) -> Brand:
    brand = (
        await db.execute(select(Brand).where(Brand.slug == slug))
    ).scalar_one_or_none()
    if brand is None:
        raise HTTPException(404, f"Brand '{slug}' not found")
    if not profile.is_super_admin:
        membership = (
            await db.execute(
                select(StoreMembership)
                .where(StoreMembership.profile_id == profile.id)
                .where(StoreMembership.store_slug == slug)
            )
        ).scalar_one_or_none()
        if membership is None:
            raise HTTPException(403, f"Not a member of store '{slug}'")
    return brand


@router.get("/{slug}/payouts", response_model=PayoutsOut)
async def get_payouts(
    slug: str,
    profile: BeliAmanProfile = Depends(get_current_profile),
    db: AsyncSession = Depends(get_db),
) -> dict:
    brand = await _resolve_brand_for_edit(slug, profile, db)
    return _payouts_view(brand, await _brand_accounts(db, brand.id))


@router.put("/{slug}/payouts", response_model=PayoutsOut)
async def put_payouts(
    slug: str,
    body: PayoutsIn,
    profile: BeliAmanProfile = Depends(get_current_profile),
    db: AsyncSession = Depends(get_db),
) -> dict:
    brand = await _resolve_brand_for_edit(slug, profile, db)

    def _normalize(v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    # --- payout bank accounts: delete → create/update → set active ---
    existing = {a.id: a for a in await _brand_accounts(db, brand.id)}

    if body.delete_bank_account_ids:
        for account_id in body.delete_bank_account_ids:
            account = existing.get(account_id)
            if account is None:
                raise HTTPException(404, f"Bank account '{account_id}' not found")
            await db.delete(account)
            del existing[account_id]
        # Flush so the partial unique index sees deleted rows gone before
        # anything else activates in the same transaction.
        await db.flush()

    if body.bank_accounts:
        for entry in body.bank_accounts:
            bank_code = _normalize(entry.bank_code)
            if bank_code is not None and bank_code not in {
                b["code"] for b in bank_codes.BANKS
            }:
                raise HTTPException(422, f"Unknown bank_code '{bank_code}'")
            if entry.id is not None:
                account = existing.get(entry.id)
                if account is None:
                    raise HTTPException(404, f"Bank account '{entry.id}' not found")
                if bank_code is not None:
                    account.bank_code = bank_code
                if entry.holder_name is not None:
                    account.holder_name = _normalize(entry.holder_name) or account.holder_name
                # account_number: write-only. None/omitted keeps the stored
                # number; a non-empty string replaces it.
                new_number = _normalize(entry.account_number)
                if new_number:
                    account.account_number = new_number
            else:
                account_number = _normalize(entry.account_number)
                if not account_number:
                    raise HTTPException(
                        422, "account_number is required when adding a bank account"
                    )
                if bank_code is None:
                    raise HTTPException(
                        422, "bank_code is required when adding a bank account"
                    )
                account = PayoutBankAccount(
                    brand_id=brand.id,
                    bank_code=bank_code,
                    account_number=account_number,
                    holder_name=(
                        _normalize(entry.holder_name) or brand.name or brand.slug
                    ),
                    is_active=False,
                )
                db.add(account)
                await db.flush()
                existing[account.id] = account

    if body.active_bank_account_id is not None:
        if body.active_bank_account_id != "":
            account = existing.get(body.active_bank_account_id)
            if account is None:
                raise HTTPException(
                    404, f"Bank account '{body.active_bank_account_id}' not found"
                )
            # Deactivate others FIRST, then flush, then activate — the
            # partial unique index (brand_id) WHERE is_active rejects two
            # active rows in one flush otherwise.
            for other in existing.values():
                if other.id != account.id:
                    other.is_active = False
            await db.flush()
            account.is_active = True
            await db.flush()

    if body.xendit_sub_account_id is not None:
        brand.xendit_sub_account_id = _normalize(body.xendit_sub_account_id)
    # Dipay rotation contract: omitted and JSON null preserve; explicit empty
    # strings clear. model_fields_set distinguishes omission from null.
    dipay_fields = (
        "dipay_client_key",
        "dipay_client_secret",
        "dipay_private_key_b64",
        "dipay_merchant_id",
    )
    for field in dipay_fields:
        if field in body.model_fields_set:
            value = getattr(body, field)
            if value is not None:
                setattr(brand, field, _normalize(value))
    if body.biteship_origin_address is not None:
        brand.biteship_origin_address = body.biteship_origin_address or None
    if body.biteship_default_courier is not None:
        brand.biteship_default_courier = _normalize(body.biteship_default_courier)
    if body.payment_provider is not None:
        normalized_pp = _normalize(body.payment_provider)
        if normalized_pp not in ALLOWED_PAYMENT_PROVIDERS:
            raise HTTPException(422, "Unsupported payment_provider")
        if normalized_pp == "dipay":
            from services.dipay_client import DipayError, resolve_config
            try:
                resolve_config(brand)
            except DipayError as exc:
                raise HTTPException(
                    422, "Complete Dipay credentials are required"
                ) from exc
            # The gateway pays out to the ACTIVE unified bank account.
            accounts = await _brand_accounts(db, brand.id)
            if not any(a.is_active for a in accounts):
                raise HTTPException(
                    422, "An active payout bank account is required"
                )
        brand.payment_provider = normalized_pp
    if body.courier_provider is not None:
        brand.jubelio_enabled = _normalize(body.courier_provider) == "jubelio"
    # Preserve an omitted origin, while an explicit JSON null or empty object
    # clears it. ``model_fields_set`` is the authoritative omission signal.
    if "jubelio_origin_address" in body.model_fields_set:
        brand.jubelio_origin_address = _validate_jubelio_origin(
            body.jubelio_origin_address if body.jubelio_origin_address
            else None
        )

    await db.flush()
    return _payouts_view(brand, await _brand_accounts(db, brand.id))
