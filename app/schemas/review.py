"""Müşteri yorumları and /rehber: request and response shapes."""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

Comment = Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, max_length=60)]


class ReviewCreate(BaseModel):
    product_id: uuid.UUID
    rating: int = Field(ge=1, le=5)
    comment: Comment
    author_name: Name | None = None
    locale: Literal["tr", "en", "ar"] = "tr"
    #: The honeypot: a field no person sees. Anything in it = a bot.
    website: str | None = Field(default=None, max_length=500)


class ReviewPublic(BaseModel):
    id: int
    author_name: str
    rating: int
    comment: str
    is_verified_purchase: bool
    admin_reply: str | None
    created_at: datetime


class ReviewSummary(BaseModel):
    product_id: uuid.UUID
    average: Decimal | None
    count: int
    reviews: list[ReviewPublic]


class ReviewAck(BaseModel):
    ok: bool = True
    status: str = "pending"


class OrderReviewProduct(BaseModel):
    product_id: uuid.UUID
    name: str
    slug: str
    image_url: str | None
    reviewed: bool


class OrderReviewInfo(BaseModel):
    order_number: str
    author_name: str
    products: list[OrderReviewProduct]


class AdminReviewRead(BaseModel):
    id: int
    product_id: uuid.UUID
    product_name: str
    product_slug: str
    author_name: str
    rating: int
    comment: str
    is_verified_purchase: bool
    status: str
    admin_reply: str | None
    order_number: str | None
    created_at: datetime
    approved_at: datetime | None


class AdminReviewPage(BaseModel):
    items: list[AdminReviewRead]
    total: int
    pending_count: int


class AdminReviewUpdate(BaseModel):
    status: Literal["pending", "approved", "rejected"] | None = None
    admin_reply: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None


# ── /rehber ───────────────────────────────────────────────────────────────────

SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class FaqItem(BaseModel):
    q: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]
    a: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=2000)]


class GuideWrite(BaseModel):
    slug: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=160)]
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=160)]
    meta_title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=70)] | None = None
    meta_description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=160)] | None = None
    excerpt: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None = None
    body_html: str = Field(default="", max_length=200_000)
    faq: list[FaqItem] = Field(default_factory=list, max_length=30)
    target_category_slug: Annotated[str, StringConstraints(strip_whitespace=True, max_length=180)] | None = None
    featured_product_skus: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None
    is_published: bool = False

    @field_validator("slug")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not SLUG.match(v):
            raise ValueError("Adres yalnızca küçük harf, rakam ve tire içerebilir.")
        return v

    @field_validator("meta_title", "meta_description", "excerpt", "target_category_slug", "featured_product_skus")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        return v or None


class GuideListItem(BaseModel):
    slug: str
    title: str
    excerpt: str | None
    target_category_slug: str | None
    published_at: datetime | None
    updated_at: datetime


class GuideRead(GuideListItem):
    meta_title: str | None
    meta_description: str | None
    body_html: str
    faq: list[FaqItem]
    # The live cards' products, in the guide's order (unpublished or unknown codes left out).
    featured_product_ids: list[uuid.UUID]


class AdminGuideRead(GuideRead):
    id: int
    featured_product_skus: str | None
    is_published: bool
    created_at: datetime
