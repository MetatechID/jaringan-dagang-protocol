"""Durable Duitku Pop invoice: one per checkout owner (order or bot cart)."""
from datetime import datetime
from sqlalchemy import String, Integer, ForeignKey, DateTime, CheckConstraint
from sqlalchemy.orm import Mapped, mapped_column
from .base import Base, UUIDPrimaryKeyMixin, TimestampMixin


class DuitkuInvoice(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "duitku_invoices"
    __table_args__ = (
        CheckConstraint("(order_id IS NULL) <> (cart_id IS NULL)", name="duitku_one_owner"),
        CheckConstraint("amount_idr > 0", name="duitku_positive_amount"),
    )
    brand_id: Mapped[str] = mapped_column(ForeignKey("brands.id"), index=True)
    order_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id"), unique=True)
    cart_id: Mapped[str | None] = mapped_column(ForeignKey("bot_carts.id"), unique=True)
    # Our merchantOrderId; Duitku's own id is kept in duitku_reference.
    reference: Mapped[str] = mapped_column(String(50), unique=True)
    amount_idr: Mapped[int] = mapped_column(Integer)
    environment: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(24), default="creating")  # creating|ready|paid|needs_reconciliation
    invoice_url: Mapped[str | None] = mapped_column(String(1024))
    duitku_reference: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
