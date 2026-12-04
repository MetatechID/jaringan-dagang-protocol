"""Isolated best-effort writer for partner callback evidence."""
from __future__ import annotations

import asyncio
import logging

from config import settings

_LOG = logging.getLogger("beli_aman_bap.partner_exchange")
_engine = None
_sessionmaker = None


def _pool_options(url: str) -> dict:
    if url.startswith(("postgresql", "postgres")):
        return {"pool_size": 2, "max_overflow": 0, "pool_timeout": 0.5,
                "pool_pre_ping": True, "echo": False, "hide_parameters": True}
    return {"echo": False, "hide_parameters": True}


def _session_factory():
    global _engine, _sessionmaker
    if _sessionmaker is None:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        _engine = create_async_engine(settings.database_url, **_pool_options(settings.database_url))
        _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _sessionmaker


def _fit(table, values: dict) -> dict:
    """Keep only table columns and truncate strings to their declared lengths."""
    result = {}
    for column in table.columns:
        if column.name not in values:
            continue
        value = values[column.name]
        length = getattr(column.type, "length", None)
        if isinstance(value, str) and length:
            value = value[:length]
        result[column.name] = value
    return result


async def write_exchange(record: dict) -> None:
    """Insert a single evidence row without affecting callback delivery."""
    try:
        from models.partner_exchange import PartnerExchange
        from sqlalchemy import JSON
        async with asyncio.timeout(0.75):
            values = _fit(PartnerExchange.__table__, record)
            for side in ("request", "response"):
                if (values.get(side) or {}).get("json_parse_status") == "parsed_null":
                    values[f"{side}_body_json"] = JSON.NULL
            values.setdefault("redacted", False)
            factory = _session_factory()
            async with factory() as session:
                session.add(PartnerExchange(**values))
                await session.commit()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        from sqlalchemy.exc import SQLAlchemyError
        if isinstance(exc, (SQLAlchemyError, OSError, TimeoutError)):
            _LOG.warning("partner callback audit write failed delivery_id=%s attempt=%d",
                         record.get("delivery_id"), record.get("attempt") or 0)
            return
        raise


async def dispose_evidence_engine() -> None:
    """Dispose and reset the lazily created evidence-only pool."""
    global _engine, _sessionmaker
    engine, _engine, _sessionmaker = _engine, None, None
    if engine is not None:
        await engine.dispose()
