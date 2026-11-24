"""Duitku Pop: hosted invoices (create) + authoritative status. Server-only credentials.

Wire contract from docs.duitku.com (pop/id "Create Invoice", "Callback";
api/id "Cek Transaksi"). Every signature is lower-case hex
``HMAC_SHA256(stringToSign, apiKey)``:

    create   header x-duitku-signature   merchantCode + timestamp(ms)
    status   body   signature            merchantCode + merchantOrderId
    callback form   signature            merchantCode + amount + merchantOrderId

The buyer picks VA / QRIS / e-wallet / retail on Duitku's page. A callback is
only a hint; the status query decides. Duitku blocks callers that poll the
status endpoint, so it is queried only from the callback handler.
"""
from dataclasses import dataclass, field
import hashlib
import hmac
import re
import time
from urllib.parse import urlparse

import httpx
from jaringan_dagang_ops import exchanges
from jaringan_dagang_ops.http import instrument

MIN_AMOUNT_IDR = 10_000
HOSTS = {  # environment → (pop host for create, api host for status)
    "sandbox": ("https://api-sandbox.duitku.com", "https://sandbox.duitku.com"),
    "production": ("https://api-prod.duitku.com", "https://passport.duitku.com"),
}


class DuitkuError(Exception):
    """``rejected`` = Duitku certainly created nothing (400/401/404 or refused locally)."""

    def __init__(self, message: str, *, rejected: bool = False):
        self.rejected = rejected
        super().__init__(message)


@dataclass(frozen=True)
class DuitkuConfig:
    merchant_code: str
    api_key: str = field(repr=False)
    environment: str = "sandbox"
    callback_url: str = ""

    def __post_init__(self):
        if not self.merchant_code.strip() or not self.api_key.strip() or self.environment not in HOSTS:
            raise ValueError("Incomplete Duitku configuration")


def resolve_config(settings) -> DuitkuConfig:
    base = (getattr(settings, "duitku_callback_base_url", "") or "").rstrip("/")
    return DuitkuConfig(
        (getattr(settings, "duitku_merchant_code", "") or "").strip(),
        (getattr(settings, "duitku_api_key", "") or "").strip(),
        (getattr(settings, "duitku_environment", "") or "").strip(),
        f"{base}/webhooks/duitku",
    )


def sign(api_key: str, *parts: str) -> str:
    return hmac.new(api_key.encode(), "".join(parts).encode(), hashlib.sha256).hexdigest()


def verify_callback(form: dict, config: DuitkuConfig) -> bool:
    """Signed values are checked exactly as received; another project's code never passes."""
    code, amount, order_id = (form.get(k) or "" for k in ("merchantCode", "amount", "merchantOrderId"))
    presented = (form.get("signature") or "").strip().lower()
    if not (amount and order_id and presented) or code != config.merchant_code:
        return False
    return hmac.compare_digest(sign(config.api_key, code, amount, order_id), presented)


def amount_idr(raw) -> int:
    """``"100000"`` / ``"100000.00"`` → 100000; any fraction or junk → ValueError."""
    m = re.fullmatch(r"(\d+)(?:\.0{1,2})?", str(raw).strip())
    if not m:
        raise ValueError("Invalid Duitku amount")
    return int(m.group(1))


def payment_url(value) -> str:
    """The buyer is sent here, so it must be Duitku's own HTTPS page."""
    parsed = urlparse(value or "")
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not (host == "duitku.com" or host.endswith(".duitku.com")):
        raise DuitkuError("Duitku returned an unexpected payment URL")
    return value


async def _post(config: DuitkuConfig, url: str, body: dict, operation: str, headers: dict | None = None):
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            instrument(client, "duitku", operation)
            response = await client.post(url, json=body, headers={"Accept": "application/json", **(headers or {})})
        return response.status_code, response.json() if response.content else {}
    except (httpx.HTTPError, ValueError) as exc:
        raise DuitkuError(f"Duitku request failed: {type(exc).__name__}") from None


async def create_invoice(config: DuitkuConfig, reference: str, total: int, *, email: str,
                         return_url: str, description: str, expiry_minutes: int) -> dict:
    if not 1 <= len(reference) <= 50 or total < MIN_AMOUNT_IDR or not email or not return_url:
        raise DuitkuError("Duitku invoice refused locally", rejected=True)
    ts = str(int(time.time() * 1000))
    status, data = await _post(config, HOSTS[config.environment][0] + "/api/merchant/createInvoice", {
        "paymentAmount": total, "merchantOrderId": reference, "productDetails": description[:255],
        "email": email, "callbackUrl": config.callback_url, "returnUrl": return_url,
        "expiryPeriod": expiry_minutes,
    }, exchanges.path_operation("POST", "/api/merchant/createInvoice"), {
        "x-duitku-merchantcode": config.merchant_code, "x-duitku-timestamp": ts,
        "x-duitku-signature": sign(config.api_key, config.merchant_code, ts),
    })
    if status in (400, 401, 404):
        raise DuitkuError(f"Duitku rejected the invoice ({status})", rejected=True)
    if not 200 <= status < 300 or not isinstance(data, dict) or not data.get("paymentUrl"):
        raise DuitkuError(f"Duitku invoice outcome unknown ({status})")
    return data


async def get_status(config: DuitkuConfig, reference: str) -> dict:
    """``{"paid": bool, "expired": bool, "amount": int|None, "reference": str}``; failures are ambiguous."""
    status, data = await _post(config, HOSTS[config.environment][1] + "/webapi/api/merchant/transactionStatus", {
        "merchantCode": config.merchant_code, "merchantOrderId": reference,
        "signature": sign(config.api_key, config.merchant_code, reference),
    }, exchanges.path_operation("POST", "/webapi/api/merchant/transactionStatus"))
    if not 200 <= status < 300 or not isinstance(data, dict):
        raise DuitkuError(f"Duitku status unavailable ({status})")
    code = str(data.get("statusCode") or "").strip()
    amount = amount_idr(data["amount"]) if str(data.get("amount") or "").strip() else None
    if code == "00" and not amount:
        raise DuitkuError("Duitku reported paid without an amount")
    return {"paid": code == "00", "expired": code == "02", "amount": amount,
            "reference": str(data.get("merchantOrderId") or "")}
