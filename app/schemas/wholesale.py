"""The /toptan-satis form (app.api.v1.wholesale) and its admin view."""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.models.wholesale import STATUSES

BUSINESS_TYPES = ("CAFE", "RETAIL", "WHOLESALE", "ECOMMERCE", "OTHER")
#: The product groups a business can tick: keys, labelled by the storefront.
PRODUCT_GROUPS = (
    "nargile-takimlari",
    "luleler",
    "marpuclar",
    "komurler",
    "kozlukler",
    "siseler",
    "malzemeler",
    "bitkisel-urunler",
)
VOLUME_BANDS = ("lt10k", "10k-50k", "50k-150k", "gt150k")

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
Optional60 = Annotated[str, StringConstraints(strip_whitespace=True, max_length=60)]


def phone_digits(raw: str) -> str | None:
    """A phone as digits with the country code: a Turkish mobile or landline
    ('0212 …', '0532 …', '+90 …' → '90…'), or any international number of 10–15
    digits given with '+'/'00'; None otherwise."""
    text = (raw or "").strip()
    digits = re.sub(r"\D", "", text)
    if text.startswith("+") or digits.startswith("00"):
        digits = digits[2:] if digits.startswith("00") else digits
        return digits if 10 <= len(digits) <= 15 else None
    if digits.startswith("90") and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    return f"90{digits}" if len(digits) == 10 and digits[0] in "2345" else None


class WholesaleApplicationCreate(BaseModel):
    company_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=200)]
    contact_name: Short
    phone: str = Field(min_length=7, max_length=30)
    email: str = Field(min_length=5, max_length=254)
    city: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=60)]
    district: Optional60 | None = None
    business_type: Literal["CAFE", "RETAIL", "WHOLESALE", "ECOMMERCE", "OTHER"]
    #: No longer asked by the page (2026-12-08); still taken, so an old tab's send works.
    product_groups: list[str] = Field(default_factory=list, max_length=len(PRODUCT_GROUPS))
    monthly_volume: Literal["lt10k", "10k-50k", "50k-150k", "gt150k"] | None = None
    tax_number: str | None = Field(default=None, max_length=20)
    tax_office: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] | None = None
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None
    consent: bool
    locale: Literal["tr", "en", "ar"] = "tr"
    utm_source: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = None
    utm_medium: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = None
    utm_campaign: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = None
    referrer: str | None = Field(default=None, max_length=1000)
    #: The honeypot: a field no person sees or fills (the page hides it). Anything in it = a bot.
    website: str | None = Field(default=None, max_length=500)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        digits = phone_digits(v)
        if digits is None:
            raise ValueError("Geçerli bir telefon numarası yazın.")
        return digits

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip().lower()
        if not _EMAIL.match(v):
            raise ValueError("Geçerli bir e-posta adresi yazın.")
        return v

    @field_validator("product_groups", mode="before")
    @classmethod
    def _no_groups(cls, v):
        return [] if v is None else v

    @field_validator("monthly_volume", mode="before")
    @classmethod
    def _no_volume(cls, v):
        return v or None

    @field_validator("product_groups")
    @classmethod
    def _groups(cls, v: list[str]) -> list[str]:
        unknown = [g for g in v if g not in PRODUCT_GROUPS]
        if unknown:
            raise ValueError("Bilinmeyen ürün grubu.")
        return [g for g in PRODUCT_GROUPS if g in v]  # each once, in the page's order

    @field_validator("tax_number")
    @classmethod
    def _tax_number(cls, v: str | None) -> str | None:
        digits = re.sub(r"\D", "", v or "")
        if not digits:
            return None
        if len(digits) not in (10, 11):
            raise ValueError("Vergi numarası 10 (VKN) veya 11 (TCKN) haneli olmalı.")
        return digits

    @field_validator("district", "tax_office", "note", "utm_source", "utm_medium", "utm_campaign")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        return v or None

    @field_validator("referrer")
    @classmethod
    def _referrer(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v[:300] if v.startswith(("http://", "https://")) else None


class WholesaleApplicationAck(BaseModel):
    ok: bool = True


class WholesaleApplicationRead(BaseModel):
    id: uuid.UUID
    company_name: str
    contact_name: str
    phone: str
    email: str
    city: str
    district: str | None
    business_type: str
    product_groups: list[str]
    monthly_volume: str | None
    tax_number: str | None
    tax_office: str | None
    note: str | None
    locale: str
    utm_source: str | None
    utm_medium: str | None
    utm_campaign: str | None
    referrer: str | None
    status: str
    admin_note: str | None
    consent_at: datetime
    created_at: datetime
    updated_at: datetime | None
    updated_by_name: str | None = None


class WholesaleApplicationPage(BaseModel):
    items: list[WholesaleApplicationRead]
    total: int
    #: How many are still "Yeni", whatever the filter (the sidebar's badge).
    new_count: int


class WholesaleApplicationUpdate(BaseModel):
    status: Literal["NEW", "REVIEWING", "APPROVED", "REJECTED"] | None = None
    admin_note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)] | None = None


assert set(STATUSES) == {"NEW", "REVIEWING", "APPROVED", "REJECTED"}
