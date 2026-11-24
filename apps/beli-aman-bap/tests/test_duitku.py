"""Duitku Pop: signatures, wire calls, reservation and callback (network-free, fake DB)."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException

from models.order import OrderState
from services import duitku_client as client
from services import duitku_invoices as invoices

KEY, CODE, REF = "api-key", "DS1234", "dk-abc"
CONFIG = client.DuitkuConfig(CODE, KEY, "sandbox", "https://bap.test/webhooks/duitku")
SETTINGS = SimpleNamespace(duitku_merchant_code=CODE, duitku_api_key=KEY, duitku_environment="sandbox",
                           duitku_callback_base_url="https://bap.test/", duitku_customer_email="ops@test.id",
                           duitku_return_url="https://shop.test/")


def form(amount="150000", **changes):
    f = {"merchantCode": CODE, "amount": amount, "merchantOrderId": REF, "resultCode": "00",
         "reference": "DK-REF-1"}
    f["signature"] = client.sign(KEY, CODE, amount, REF)
    f.update(changes)
    return f


# --- client -------------------------------------------------------------------


def test_config_requires_code_key_and_known_environment():
    assert client.resolve_config(SETTINGS).callback_url == "https://bap.test/webhooks/duitku"
    for bad in ({"duitku_api_key": ""}, {"duitku_merchant_code": " "}, {"duitku_environment": "staging"}):
        with pytest.raises(ValueError):
            client.resolve_config(SimpleNamespace(**{**vars(SETTINGS), **bad}))


def test_callback_signature():
    assert client.verify_callback(form(), CONFIG)
    assert not client.verify_callback({**form(), "amount": "1"}, CONFIG)  # tampered after signing
    assert not client.verify_callback(form(merchantCode="OTHER"), CONFIG)  # another project
    assert not client.verify_callback(form(signature=""), CONFIG)
    assert client.verify_callback(form(signature=form()["signature"].upper()), CONFIG)


@pytest.mark.parametrize("raw,ok", [("150000", 150000), ("150000.00", 150000), ("150000.0", 150000),
                                    ("150000.50", None), ("-1", None), ("", None), ("1e5", None)])
def test_amount_idr(raw, ok):
    if ok is None:
        with pytest.raises(ValueError):
            client.amount_idr(raw)
    else:
        assert client.amount_idr(raw) == ok


@pytest.mark.parametrize("url,ok", [("https://app-sandbox.duitku.com/redirect_checkout?reference=X", True),
                                    ("https://duitku.com/x", True), ("http://app-sandbox.duitku.com/x", False),
                                    ("https://duitku.com.evil.test/x", False), ("https://evil.test/duitku.com", False),
                                    (None, False)])
def test_payment_url_must_be_duitku(url, ok):
    if ok:
        assert client.payment_url(url) == url
    else:
        with pytest.raises(client.DuitkuError):
            client.payment_url(url)


@pytest.mark.asyncio
async def test_create_sends_signed_headers_and_body(monkeypatch):
    seen = {}

    async def post(config, url, body, operation, headers=None):
        seen.update(url=url, body=body, headers=headers)
        return 200, {"paymentUrl": "https://app-sandbox.duitku.com/x", "reference": "DK1"}

    monkeypatch.setattr(client, "_post", post)
    await client.create_invoice(CONFIG, REF, 150000, email="b@test.id", return_url="https://shop.test/",
                                description="Toko — pesanan", expiry_minutes=60)
    h = seen["headers"]
    assert seen["url"] == "https://api-sandbox.duitku.com/api/merchant/createInvoice"
    assert h["x-duitku-merchantcode"] == CODE
    assert h["x-duitku-signature"] == client.sign(KEY, CODE, h["x-duitku-timestamp"])
    assert seen["body"] == {"paymentAmount": 150000, "merchantOrderId": REF, "productDetails": "Toko — pesanan",
                            "email": "b@test.id", "callbackUrl": CONFIG.callback_url,
                            "returnUrl": "https://shop.test/", "expiryPeriod": 60}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,data,rejected", [(400, {}, True), (401, {}, True), (404, {}, True),
                                                  (409, {}, False), (500, {}, False), (200, {}, False)])
async def test_create_classification(monkeypatch, status, data, rejected):
    async def post(*a, **k): return status, data
    monkeypatch.setattr(client, "_post", post)
    with pytest.raises(client.DuitkuError) as exc:
        await client.create_invoice(CONFIG, REF, 150000, email="b@test.id", return_url="x",
                                    description="d", expiry_minutes=60)
    assert exc.value.rejected is rejected


@pytest.mark.asyncio
async def test_create_refuses_below_minimum_without_calling(monkeypatch):
    async def post(*a, **k): raise AssertionError("no call")
    monkeypatch.setattr(client, "_post", post)
    with pytest.raises(client.DuitkuError) as exc:
        await client.create_invoice(CONFIG, REF, 9999, email="b@test.id", return_url="x",
                                    description="d", expiry_minutes=60)
    assert exc.value.rejected


@pytest.mark.asyncio
@pytest.mark.parametrize("code,paid,expired", [("00", True, False), ("01", False, False), ("02", False, True)])
async def test_status_mapping_and_signature(monkeypatch, code, paid, expired):
    async def post(config, url, body, operation, headers=None):
        assert url == "https://sandbox.duitku.com/webapi/api/merchant/transactionStatus"
        assert body["signature"] == client.sign(KEY, CODE, REF)
        return 200, {"merchantOrderId": REF, "amount": "150000", "statusCode": code}
    monkeypatch.setattr(client, "_post", post)
    s = await client.get_status(CONFIG, REF)
    assert (s["paid"], s["expired"], s["amount"]) == (paid, expired, 150000)


@pytest.mark.asyncio
async def test_paid_without_amount_is_an_error(monkeypatch):
    async def post(*a, **k): return 200, {"merchantOrderId": REF, "statusCode": "00"}
    monkeypatch.setattr(client, "_post", post)
    with pytest.raises(client.DuitkuError):
        await client.get_status(CONFIG, REF)


# --- reservation --------------------------------------------------------------


class Result:
    def __init__(self, value): self.value = value
    def scalar_one(self): return self.value
    def scalar_one_or_none(self): return self.value
    def scalars(self): return self
    def first(self): return self.value


class Session:
    def __init__(self, results): self.results = iter(results); self.commits = 0; self.added = []
    @property
    def no_autoflush(self): return nullcontext()
    async def execute(self, query):
        # Past the scripted rows, a re-read returns the row this session added.
        return Result(next(self.results, None) or (self.added[0] if self.added else None))
    async def commit(self): self.commits += 1
    async def flush(self): pass
    async def refresh(self, owner, **kwargs): pass
    def add(self, value): self.added.append(value)


@pytest.fixture(autouse=True)
def duitku_settings(monkeypatch):
    from routers import webhooks_duitku
    monkeypatch.setattr(invoices, "settings", SETTINGS)
    monkeypatch.setattr(webhooks_duitku, "settings", SETTINGS)


def order_setup(existing=None, total=150000):
    brand = SimpleNamespace(id="brand", name="Safiya", payment_provider="duitku")
    owner = SimpleNamespace(id="order", brand_id="brand", total_idr=total, state=OrderState.CART_REVIEWED,
                            payment_method_snapshot={})
    return brand, owner, Session([brand, existing, owner])


@pytest.mark.asyncio
async def test_order_reserves_before_calling_and_stores_url(monkeypatch):
    brand, owner, session = order_setup()

    async def create(config, reference, total, **kw):
        assert session.commits == 1  # reservation committed first
        assert reference.startswith("dk-") and total == 150000 and kw["email"] == "buyer@test.id"
        return {"paymentUrl": "https://app-sandbox.duitku.com/pay", "reference": "DK1"}

    monkeypatch.setattr(invoices.client, "create_invoice", create)
    out = await invoices.create_invoice_for_order(Session([]), owner, buyer_email="buyer@test.id",
                                                  reservation_db=session)
    inv = session.added[0]
    assert out["invoice_url"] == "https://app-sandbox.duitku.com/pay" and inv.status == "ready"
    assert inv.duitku_reference == "DK1" and session.commits == 2
    assert owner.payment_method_snapshot["payment_provider"] == "duitku"


@pytest.mark.asyncio
async def test_uncertain_create_is_retryable_and_keeps_reference(monkeypatch):
    inv = SimpleNamespace(id="i", brand_id="brand", amount_idr=150000, environment="sandbox", reference="dk-stable",
                          invoice_url=None, status="creating",
                          expires_at=datetime.now(timezone.utc) + timedelta(minutes=30))
    _, owner, session = order_setup(inv)

    async def create(config, reference, total, **kw):
        assert reference == "dk-stable"
        raise client.DuitkuError("timeout")
    monkeypatch.setattr(invoices.client, "create_invoice", create)
    with pytest.raises(HTTPException) as exc:
        await invoices.create_invoice_for_order(Session([]), owner, reservation_db=session)
    assert exc.value.status_code == 503 and session.commits == 1


@pytest.mark.asyncio
async def test_rejected_create_is_502(monkeypatch):
    _, owner, session = order_setup()
    async def create(*a, **k): raise client.DuitkuError("bad", rejected=True)
    monkeypatch.setattr(invoices.client, "create_invoice", create)
    with pytest.raises(HTTPException) as exc:
        await invoices.create_invoice_for_order(Session([]), owner, reservation_db=session)
    assert exc.value.status_code == 502


@pytest.mark.asyncio
async def test_below_minimum_and_other_provider_refused():
    _, owner, session = order_setup(total=5000)
    with pytest.raises(HTTPException) as exc:
        await invoices.create_invoice_for_order(Session([]), owner, reservation_db=session)
    assert exc.value.status_code == 409
    brand = SimpleNamespace(id="brand", payment_provider="midtrans")
    with pytest.raises(HTTPException):
        await invoices.create_invoice_for_order(Session([]), owner, reservation_db=Session([brand]))


# --- callback -----------------------------------------------------------------


def request(f):
    from starlette.requests import Request
    body = urlencode(f).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    return Request({"type": "http", "method": "POST", "path": "/webhooks/duitku", "headers": []}, receive)


def cb_fixtures():
    inv = SimpleNamespace(id="i", brand_id="brand", reference=REF, amount_idr=150000, environment="sandbox",
                          cart_id=None, order_id="order", status="ready")
    brand = SimpleNamespace(id="brand", slug="safiya")
    order = SimpleNamespace(id="order", brand_id="brand", total_idr=150000, state=OrderState.CART_REVIEWED)
    return inv, brand, order


def paid_status(**ch):
    return {"paid": True, "expired": False, "amount": 150000, "reference": REF, **ch}


@pytest.mark.asyncio
async def test_paid_order_applied_once_effects_after_commit(monkeypatch):
    from routers import webhooks_duitku as webhook
    inv, brand, order = cb_fixtures()
    db = Session([inv, brand, inv, order])

    async def status(*a): return paid_status()

    async def mark_paid(*a, **kw):
        assert kw["schedule_effects"] is False and kw["invoice_id"] == REF
        order.state = OrderState.ESCROW_HELD
        return order
    scheduled = []

    def schedule(coro):
        assert db.commits == 1
        scheduled.append(coro)
        coro.close()
    monkeypatch.setattr(webhook.client, "get_status", status)
    monkeypatch.setattr(webhook.order_paid, "mark_order_paid", mark_paid)
    monkeypatch.setattr(webhook.asyncio, "create_task", schedule)
    assert await webhook.duitku_callback(request(form()), db) == {"ok": True}
    assert inv.status == "paid" and len(scheduled) == 2
    replay = Session([inv, brand, inv])
    assert await webhook.duitku_callback(request(form()), replay) == {"ok": True}
    assert replay.commits == 0


@pytest.mark.asyncio
async def test_cart_paid_creates_one_hold(monkeypatch):
    from models.escrow_ledger import EscrowLedger
    from routers import webhooks_duitku as webhook
    inv, brand, _ = cb_fixtures()
    inv.order_id, inv.cart_id = None, "cart"
    cart = SimpleNamespace(id="cart", order_id="cart-order", quote_json={"total_idr": 150000},
                           payment_state="pending", status=None, invoice_provider="duitku")

    async def status(*a): return paid_status()
    monkeypatch.setattr(webhook.client, "get_status", status)
    db = Session([inv, brand, inv, cart, None])
    await webhook.duitku_callback(request(form()), db)
    assert cart.payment_state == "paid" and inv.status == "paid"
    assert len([r for r in db.added if isinstance(r, EscrowLedger)]) == 1


@pytest.mark.asyncio
async def test_invalid_signature_never_queries(monkeypatch):
    from routers import webhooks_duitku as webhook

    async def forbidden(*a): raise AssertionError("unauthenticated query")
    monkeypatch.setattr(webhook.client, "get_status", forbidden)
    with pytest.raises(HTTPException) as exc:
        await webhook.duitku_callback(request({**form(), "amount": "1"}), Session([]))
    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("f,st", [(form(amount="140000"), paid_status()),           # signed amount ≠ reservation
                                  (form(), paid_status(amount=140000)),             # query amount ≠ reservation
                                  (form(), paid_status(reference="dk-other"))])     # query is for another order
async def test_mismatch_is_403_and_writes_nothing(monkeypatch, f, st):
    from routers import webhooks_duitku as webhook
    inv, brand, _ = cb_fixtures()

    async def status(*a): return st
    monkeypatch.setattr(webhook.client, "get_status", status)
    db = Session([inv, brand])
    with pytest.raises(HTTPException) as exc:
        await webhook.duitku_callback(request(f), db)
    assert exc.value.status_code == 403 and db.commits == 0 and inv.status == "ready"


@pytest.mark.asyncio
async def test_pending_status_changes_nothing(monkeypatch):
    from routers import webhooks_duitku as webhook
    inv, brand, _ = cb_fixtures()

    async def status(*a): return paid_status(paid=False, amount=None)
    monkeypatch.setattr(webhook.client, "get_status", status)
    db = Session([inv, brand])
    assert await webhook.duitku_callback(request(form()), db) == {"ok": True}
    assert inv.status == "ready" and db.commits == 0


@pytest.mark.asyncio
async def test_unknown_reference_404_and_unavailable_query_503(monkeypatch):
    from routers import webhooks_duitku as webhook
    with pytest.raises(HTTPException) as exc:
        await webhook.duitku_callback(request(form()), Session([None]))
    assert exc.value.status_code == 404
    inv, brand, _ = cb_fixtures()

    async def down(*a): raise client.DuitkuError("down")
    monkeypatch.setattr(webhook.client, "get_status", down)
    with pytest.raises(HTTPException) as exc:
        await webhook.duitku_callback(request(form()), Session([inv, brand]))
    assert exc.value.status_code == 503
