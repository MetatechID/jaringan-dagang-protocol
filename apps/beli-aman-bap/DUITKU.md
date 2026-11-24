# Duitku Pop

Optional hosted payment collection next to Xendit, OY, Sento, Dipay and Midtrans. The buyer pays on Duitku's page (VA, QRIS, e-wallet, retail). Like Midtrans there is no automatic payout or refund: escrow release is recorded as a manual payout and a refund as a manual refund (`services/escrow.py`, `HOSTED_MANUAL`).

## Setup (operator)

1. Dry-run `scripts/add-duitku-table.py`, back up, then apply with `--apply` (adds `duitku_invoices`). No startup migration.
2. Set the platform project in `bap.env`: `DUITKU_MERCHANT_CODE`, `DUITKU_API_KEY`, `DUITKU_ENVIRONMENT` (`sandbox` | `production`), `DUITKU_CUSTOMER_EMAIL`, optionally `DUITKU_CALLBACK_BASE_URL` / `DUITKU_RETURN_URL`. One project serves every brand; there are no per-brand Duitku credentials.
3. A seller picks **Duitku** in Settings → Payouts (seller dashboard) or the storefront admin. Saving fails with 422 while the platform project is incomplete, and a switch away is refused (409) while a Duitku invoice is still payable.

## Flow

- `POST /api/v1/orders/{id}/invoice` and bot cart `/confirm` reserve a `dk-<hex>` reference (committed) before calling Pop `createInvoice` (60-minute expiry, minimum Rp10.000). An uncertain create returns 503 and the retry reuses the same reference; Pop answers a repeated reference with its cached invoice.
- `POST /webhooks/duitku` (form-encoded): HMAC-SHA256 signature over `merchantCode + amount + merchantOrderId`, the merchant code must be ours, the signed amount must match the reservation, then `transactionStatus` is queried and must say `00` with the same amount and reference. Only then is the order marked paid (ESCROW_HELD) or the cart's HOLD written, once. Seller dispatch and Meta CAPI run after the commit.
- The status endpoint is only called from the callback; Duitku blocks clients that poll it.

## Limits

Wire contract from docs.duitku.com as recorded in the OITO repo (`services/core/internal/duitku`, read 2026-11-20); no live sandbox run yet. The payment URL is accepted only on `https://*.duitku.com`. Offline tests: `python -m pytest -q tests/test_duitku.py tests/test_brands_payouts.py`.
