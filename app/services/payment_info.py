"""The guest's havale page: what to pay and where, without signing in.

A guest checkout ("Üye olmadan devam et") has no password, so the reminder
link to /orders/{id}/confirmation (app.services.transfer_reminders) ended on
the sign-in screen. A guest's reminder links instead to
/order/payment-info?token=…, where the token is an HMAC of the order's id under
the server's SECRET_KEY: it names one order, cannot be made up for another,
and opens nothing but this read-only summary — the order number, the amount
to transfer, the shop's accounts, the status and the time left. Never the
address, the phone, the identity number or the invoice details.

No expiry: the page only ever shows the order as it is now (paid, cancelled,
still waiting), and the summary is what the SMS itself already carries.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from app.core.config import settings
from app.models.order import Order, OrderStatus, PaymentMethod

#: Separates this token's HMAC from every other use of SECRET_KEY.
_PURPOSE = b"nm-payment-info:v1:"
_SIG_BYTES = 16  # 128 bits


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sig(order_id: uuid.UUID) -> bytes:
    return hmac.new(settings.SECRET_KEY.encode(), _PURPOSE + order_id.bytes, hashlib.sha256).digest()[:_SIG_BYTES]


def token_for(order_id: uuid.UUID) -> str:
    """The link's token for this order: its id and the id's signature."""
    return f"{_b64(order_id.bytes)}.{_b64(_sig(order_id))}"


def order_id_from(token: str) -> uuid.UUID | None:
    """The order a token names, or None for anything not signed here."""
    try:
        head, sig = token.split(".", 1)
        order_id = uuid.UUID(bytes=_unb64(head))
        given = _unb64(sig)
    except (ValueError, binascii.Error):
        return None
    return order_id if hmac.compare_digest(given, _sig(order_id)) else None


def payment_info_link(order: Order) -> str:
    return f"{settings.SHOP_URL.rstrip('/')}/order/payment-info?token={token_for(order.id)}"


#: A transfer order is cancelled this long after it was placed (or recovered):
#: app.services.order_tasks.SLA_HOURS.
def deadline(order: Order) -> datetime:
    from app.services.order_tasks import SLA_HOURS

    return (order.recovered_at or order.created_at) + timedelta(hours=SLA_HOURS)


def state(order: Order) -> str:
    """awaiting | paid | cancelled | other: all the page tells of the status."""
    if order.status == OrderStatus.AWAITING_TRANSFER:
        return "awaiting"
    if order.status in (OrderStatus.APPROVED, OrderStatus.SHIPPED, OrderStatus.DELIVERED):
        return "paid"
    if order.status == OrderStatus.CANCELLED:
        return "cancelled"
    return "other"


def is_transfer(order: Order) -> bool:
    return order.payment_method == PaymentMethod.BANK_TRANSFER and not order.is_quote


def payable(order: Order) -> Decimal:
    from app.services.transfer_reminders import payable as amount

    return amount(order)
