"""Storefront views, counted by the shop itself ("En Çok İlgi Gören").

One row per Turkey day and storefront page: how many times it was opened.
Nothing about the visitor is kept — no address, no cookie, no account — only
the page and the count, so the table is a tally, not a log (app.services.page_views
drops reloads and bots before anything is written).

A page is named by what it shows, not by its address, so a renamed slug or
the English and Arabic copies of a page add up to one row:

- ``product``  — ``ref`` is the product's id
- ``category`` — the category's id
- ``brand``    — the brand's id
- ``page``     — one of the shop's own pages by its Turkish path ("/", "/blog/…")
"""

from datetime import date

from sqlalchemy import Date, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

VIEW_KINDS = ("product", "category", "brand", "page")


class PageViewCount(Base):
    __tablename__ = "page_view_counts"
    __table_args__ = (Index("ix_page_view_counts_kind_day", "kind", "day"),)

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), primary_key=True)
    ref: Mapped[str] = mapped_column(String(160), primary_key=True)
    views: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
