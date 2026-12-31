"""In-site notifications ("Bildirimler"): what customers read and the panel writes."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.customer_notification import ALL
from app.services.customer_notifications import GROUPS, MAX_VALID_DAYS

Category = Literal["price_drop", "price_rise", "back_in_stock", "new_product", "vip_offer", "announcement"]


class NotificationText(BaseModel):
    title: str = Field(min_length=2, max_length=120)
    body: str = Field(default="", max_length=600)


class NotificationTexts(BaseModel):
    """The text for the English and Arabic pages; a missing one shows the Turkish."""

    en: NotificationText | None = None
    ar: NotificationText | None = None


class NotificationRead(BaseModel):
    """One notification as a customer sees it."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    body: str
    translations: NotificationTexts | None = None
    category: str
    product_id: uuid.UUID | None
    cta_label: str | None
    cta_url: str | None
    old_price: Decimal | None
    new_price: Decimal | None
    published_at: datetime | None
    expires_at: datetime | None
    read_at: datetime | None = None


class NotificationList(BaseModel):
    unread: int
    items: list[NotificationRead]


class UnreadCount(BaseModel):
    unread: int


class NotificationWrite(BaseModel):
    """The panel's form: a manual notification, or an automatic draft edited."""

    title: str = Field(min_length=2, max_length=120)
    body: str = Field(default="", max_length=600)
    #: Left out: kept while the Turkish text is unchanged, dropped once it is.
    translations: NotificationTexts | None = None
    category: Category
    target_groups: list[str] = Field(min_length=1, max_length=5)
    product_id: uuid.UUID | None = None
    cta_label: str | None = Field(default=None, max_length=40)
    cta_url: str | None = Field(default=None, max_length=500)
    old_price: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    new_price: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    valid_days: int = Field(default=30, ge=1, le=MAX_VALID_DAYS)

    @field_validator("title", "body", mode="before")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("cta_label", "cta_url", mode="before")
    @classmethod
    def _blank_is_none(cls, value):
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @field_validator("target_groups")
    @classmethod
    def _groups(cls, value: list[str]) -> list[str]:
        codes = list(dict.fromkeys(v.strip().upper() for v in value))
        unknown = [c for c in codes if c != ALL and c not in GROUPS]
        if unknown:
            raise ValueError(f"Bilinmeyen müşteri grubu: {', '.join(unknown)}")
        # "Tümü" alone stands for everyone; with it, the rest are redundant.
        return [ALL] if ALL in codes else [g for g in GROUPS if g in codes]

    @field_validator("cta_url")
    @classmethod
    def _url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not (value.startswith("/") and not value.startswith("//")) and not value.startswith("https://"):
            raise ValueError("Bağlantı site içi bir yol (/...) ya da https:// adresi olmalı")
        return value

    @model_validator(mode="after")
    def _prices(self):
        if (self.old_price is None) != (self.new_price is None):
            raise ValueError("Eski ve yeni fiyat birlikte girilmeli")
        if self.old_price is None:
            return self
        if self.category == "price_rise":
            if self.new_price <= self.old_price:
                raise ValueError("“Fiyat Güncellendi” bildiriminde yeni fiyat eski fiyattan yüksek olmalı")
        elif self.new_price >= self.old_price:
            raise ValueError("Yeni fiyat eski fiyattan düşük olmalı")
        return self


class AdminNotification(NotificationRead):
    target_groups: list[str]
    status: str
    source: str
    rejected: bool
    created_at: datetime
    updated_at: datetime
    valid_days: int
    read_count: int = 0
    product_name: str | None = None
    #: The signed-in admin's own "okundu" (another admin's never shows here).
    is_read: bool = True
    admin_read_at: datetime | None = None


class AdminNotificationList(BaseModel):
    items: list[AdminNotification]
    total: int
    #: The signed-in admin's unread count, for the menu badge.
    unread: int = 0


class AutoSettings(BaseModel):
    mode: Literal["queue", "publish"]
    #: Retired: every price change is a draft now. Still answered, and ignored in
    #: a save, for a panel page that was open before the release.
    min_drop_pct: Decimal | None = None
    #: "Yeni Ürün" drafts, on or off. Left out of a save, it stays as it was.
    new_products: bool | None = None


class BulkIds(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=200)


class Counts(BaseModel):
    #: Automatic drafts waiting for approval: the team's one queue.
    pending: int
    #: Unread for the signed-in admin alone: the menu badge.
    unread: int = 0


class ScanResult(BaseModel):
    skipped: bool
    bulk: bool = False
    created: int
    updated: int
    seen: int
