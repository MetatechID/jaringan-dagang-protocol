"""Idempotently add partner callback exchange evidence schema.

Dry-run prints transaction-wrapped SQL. Apply requires DATABASE_URL.
"""
import argparse
import asyncio
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

OLD_INDEX_FIELDS = ("started_at", "delivery_id", "brand_id", "partner_order_id", "external_order_id", "dipay_reference")
DDL = """CREATE TABLE IF NOT EXISTS partner_exchanges (
 id VARCHAR(36) PRIMARY KEY,
 started_at TIMESTAMPTZ NOT NULL, completed_at TIMESTAMPTZ, duration_ms INTEGER,
 direction VARCHAR(16) NOT NULL, integration VARCHAR(32) NOT NULL,
 operation VARCHAR(64) NOT NULL, method VARCHAR(16) NOT NULL,
 endpoint VARCHAR(2048) NOT NULL, status INTEGER, outcome VARCHAR(32) NOT NULL,
 error VARCHAR(64), attempt INTEGER, delivery_id VARCHAR(36),
 brand_id VARCHAR(36), partner_order_id VARCHAR(36), external_order_id VARCHAR(255),
 dipay_reference VARCHAR(255), request JSONB NOT NULL, response JSONB NOT NULL
);"""
NEW_COLUMNS = {
    "request_body_raw": "BYTEA", "response_body_raw": "BYTEA",
    "request_body_json": "JSONB", "response_body_json": "JSONB",
    "error_class": "VARCHAR(32)", "partner_code": "VARCHAR(64)",
    "trace_id": "VARCHAR(32)", "span_id": "VARCHAR(16)", "job_id": "VARCHAR(36)",
    "order_id": "VARCHAR(36)", "cart_id": "VARCHAR(36)", "provider_ref": "VARCHAR(255)",
    "redacted": "BOOLEAN NOT NULL DEFAULT false",
}
COLUMNS = [f"ALTER TABLE partner_exchanges ADD COLUMN IF NOT EXISTS {name} {sql};"
           for name, sql in NEW_COLUMNS.items()]
INDEXES = [f"CREATE INDEX IF NOT EXISTS ix_partner_exchanges_{field} ON partner_exchanges ({field});"
           for field in (*OLD_INDEX_FIELDS, "error_class", "trace_id", "job_id", "order_id", "cart_id", "provider_ref")]
ORDER_COLUMNS = [
    "ALTER TABLE partner_orders ADD COLUMN IF NOT EXISTS callback_delivery_id VARCHAR(36);",
    "ALTER TABLE partner_orders ADD COLUMN IF NOT EXISTS callback_lease_until TIMESTAMPTZ;",
    "ALTER TABLE partner_orders ADD COLUMN IF NOT EXISTS callback_delivered_at TIMESTAMPTZ;",
]
# Reservations lock partner_orders before reading partner_exchanges.
STATEMENTS = ["SET LOCAL lock_timeout = '5s';", *ORDER_COLUMNS, DDL, *COLUMNS, *INDEXES]


async def apply_migration(url):
    engine = create_async_engine(url, echo=False, hide_parameters=True)
    try:
        async with engine.begin() as conn:
            for statement in STATEMENTS:
                await conn.execute(text(statement))
            await _verify(conn)
    finally:
        await engine.dispose()


async def _verify(conn):
    expected = dict(NEW_COLUMNS)
    expected.update({"id": "VARCHAR(36)", "started_at": "TIMESTAMPTZ NOT NULL",
                     "completed_at": "TIMESTAMPTZ", "duration_ms": "INTEGER",
                     "direction": "VARCHAR(16) NOT NULL", "integration": "VARCHAR(32) NOT NULL",
                     "operation": "VARCHAR(64) NOT NULL", "method": "VARCHAR(16) NOT NULL",
                     "endpoint": "VARCHAR(2048) NOT NULL", "status": "INTEGER",
                     "outcome": "VARCHAR(32) NOT NULL", "error": "VARCHAR(64)",
                     "attempt": "INTEGER", "delivery_id": "VARCHAR(36)", "brand_id": "VARCHAR(36)",
                     "partner_order_id": "VARCHAR(36)", "external_order_id": "VARCHAR(255)",
                     "dipay_reference": "VARCHAR(255)", "request": "JSONB NOT NULL", "response": "JSONB NOT NULL"})
    await _verify_columns(conn, "partner_exchanges", expected)
    await _verify_columns(conn, "partner_orders", {
        "callback_delivery_id": "VARCHAR(36)",
        "callback_lease_until": "TIMESTAMPTZ",
        "callback_delivered_at": "TIMESTAMPTZ",
    })


async def _verify_columns(conn, table, expected):
    rows = (await conn.execute(text("""SELECT column_name, data_type, character_maximum_length, is_nullable
                                       FROM information_schema.columns
                                       WHERE table_schema='public' AND table_name=:table"""),
                               {"table": table})).all()
    actual = {name: (typ, length, nullable) for name, typ, length, nullable in rows}
    mismatches = []
    type_aliases = {"character varying": "varchar", "timestamp with time zone": "timestamptz"}
    for name, definition in expected.items():
        if name not in actual:
            mismatches.append(f"{name}: missing")
            continue
        typ, length, nullable = actual[name]
        wanted_type, _, size = definition.split()[0].lower().partition("(")
        wanted_length = int(size[:-1]) if size else None
        if wanted_type != type_aliases.get(typ, typ) or wanted_length != length:
            mismatches.append(f"{name}: expected {definition.split()[0]}, found {typ}({length})")
        required = name == "id" or "NOT NULL" in definition
        if nullable != ("NO" if required else "YES"):
            mismatches.append(f"{name}: expected {'NOT NULL' if required else 'nullable'}")
    if mismatches:
        raise RuntimeError(f"{table} schema drift: " + "; ".join(mismatches))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply:
        if not os.getenv("DATABASE_URL"):
            parser.error("--apply requires DATABASE_URL")
        asyncio.run(apply_migration(os.environ["DATABASE_URL"]))
        print("partner callback evidence schema applied.")
    else:
        print("BEGIN;\n" + "\n".join(STATEMENTS) + "\nCOMMIT;")
