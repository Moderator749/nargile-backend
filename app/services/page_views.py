"""Counting storefront views ("En Çok İlgi Gören Sayfa ve Ürünler").

The storefront's beacon (frontend components/analytics/ViewBeacon) sends the
address a visitor opened, once per page, after the page is on screen — so
pages served from the cache (ISR) are counted too. Here the address is turned
into what it shows and that day's count goes up by one:

- what is counted is decided here, never by the caller: a root slug is looked
  up as a category, a brand or a product (the storefront's own order, see
  app/[locale]/(storefront)/[slug]/page.tsx), and only the shop's own content
  pages (PAGES, PAGE_PREFIXES) count besides; anything else is dropped, so a
  made-up address never becomes a row;
- the English and Arabic copies count with the Turkish page;
- a crawler (by its user agent) is not counted, nor a prefetch;
- the same visitor opening the same page again within DEDUPE_WINDOW (a reload,
  back and forth) counts once, and one address sending more than RATE_MAX
  views in RATE_WINDOW is not counted any further.

The last two are worked out in memory from a one-way hash of the address and
user agent, kept for at most an hour; nothing about the visitor is written to
the database (app.models.analytics). After a restart the memory is empty: at
worst a reload counts twice.
"""

import hashlib
import logging
import re
from ipaddress import ip_address, ip_network
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.slugs import STOREFRONT_PAGES
from app.models.analytics import PageViewCount
from app.models.brand import Brand
from app.models.catalog import Category, Product

log = logging.getLogger(__name__)
TR = ZoneInfo("Europe/Istanbul")

DEDUPE_WINDOW = 30 * 60  # seconds
RATE_WINDOW = 10 * 60
RATE_MAX = 120
LOOKUP_TTL = 10 * 60
# Memory bounds: past these the oldest half is forgotten (never a failure).
SEEN_MAX = 50_000
LOOKUP_MAX = 10_000
PATH_MAX = 200

LOCALE_PREFIXES = ("tr", "en", "ar")

# The shop's own pages, by their Turkish path, and what the report calls them.
PAGES: dict[str, str] = {
    "/": "Ana Sayfa",
    "/catalog": "Tüm Ürünler / Arama",
    "/firsat-urunleri": "Fırsat Ürünleri",
    "/blog": "Blog",
    "/bilgi": "Bilgi Merkezi",
    "/sss": "Sıkça Sorulan Sorular",
    "/magazalar": "Mağazalarımız",
    "/fiyat-katalogu": "Fiyat Kataloğu",
    "/kargo-takip": "Kargo Takip",
}
# Pages under these, one slug deep: an article, a store, a contract.
PAGE_PREFIXES: dict[str, str] = {
    "/blog/": "Blog",
    "/bilgi/": "Bilgi",
    "/magazalar/": "Mağaza",
    "/sozlesmeler/": "Sözleşme",
}

_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_BOT = re.compile(
    r"bot\b|bot/|crawl|spider|slurp|preview|facebookexternalhit|embedly|headless|phantom|lighthouse|"
    r"pagespeed|gtmetrix|pingdom|uptime|monitor|curl|wget|python|httpx|aiohttp|axios|node-fetch|undici|"
    r"go-http|java/|okhttp|libwww|scrapy|semrush|ahrefs|mj12|dotbot|petal|yandex|bytespider|"
    r"meta-externalagent|meta-externalfetcher|meta-webindexer|facebookcatalog",
    re.IGNORECASE,
)


def is_bot(user_agent: str | None) -> bool:
    """No user agent, or a crawler's / a script's."""
    return not user_agent or bool(_BOT.search(user_agent))


# Meta's (AS32934) networks. Its link-preview and indexing crawlers render the
# pages with a plain desktop-Chrome user agent, so the beacon fires from them
# and the user-agent test cannot tell: about a third of the counted views in
# 2026-12-03..07 came from 173.252.x, 69.171.x and 66.220.x. Real visitors never
# browse from these ranges (they are Meta's data centres, not its users).
META_NETWORKS = tuple(
    ip_network(cidr)
    for cidr in (
        "31.13.24.0/21", "31.13.64.0/18", "45.64.40.0/22", "57.141.0.0/16", "57.144.0.0/14",
        "66.220.144.0/20", "69.63.176.0/20", "69.171.0.0/16", "102.132.96.0/20", "103.4.96.0/22",
        "129.134.0.0/16", "157.240.0.0/16", "173.252.0.0/16", "179.60.192.0/22", "185.60.216.0/22",
        "185.89.216.0/22", "204.15.20.0/22", "2a03:2880::/32",
    )
)


def is_meta(client: str | None) -> bool:
    """`client` is an address in one of Meta's networks."""
    try:
        address = ip_address((client or "").strip())
    except ValueError:
        return False
    return any(address.version == net.version and address in net for net in META_NETWORKS)


def normalise(path: str | None) -> str | None:
    """The Turkish storefront path of `path`: no query or fragment, no locale
    prefix, no trailing slash, lower case. None when it is not a path."""
    if not path or not isinstance(path, str) or len(path) > PATH_MAX or not path.startswith("/"):
        return None
    path = path.split("#", 1)[0].split("?", 1)[0].lower()
    parts = [p for p in path.split("/") if p]
    if parts and parts[0] in LOCALE_PREFIXES:
        parts = parts[1:]
    return "/" + "/".join(parts)


def page_label(path: str) -> str:
    """How the report names one of the shop's own pages."""
    if path in PAGES:
        return PAGES[path]
    for prefix, label in PAGE_PREFIXES.items():
        if path.startswith(prefix):
            return f"{label}: {path[len(prefix):].replace('-', ' ').capitalize()}"
    return path


def content_page(path: str) -> bool:
    if path in PAGES:
        return True
    for prefix in PAGE_PREFIXES:
        if path.startswith(prefix) and _SLUG.match(path[len(prefix):]):
            return True
    return False


# ── Memory: lookups, reloads, floods ─────────────────────────────────────────

_lookups: dict[str, tuple[float, tuple[str, str] | None]] = {}
_seen: dict[str, float] = {}
_rate: dict[str, tuple[float, int]] = {}


def reset_memory() -> None:
    """Forget everything held in memory (tests; a deploy does it anyway)."""
    _lookups.clear()
    _seen.clear()
    _rate.clear()


def _trim(store: dict, cap: int) -> None:
    if len(store) > cap:
        for key in list(store)[: len(store) // 2]:
            store.pop(key, None)


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:32]


def admit(client: str, user_agent: str, kind: str, ref: str, now: float | None = None) -> bool:
    """Whether this view counts: not the same visitor's same page within the
    window, nor past the address's budget."""
    now = time.monotonic() if now is None else now
    who = _digest(client, user_agent)

    started, count = _rate.get(who, (now, 0))
    if now - started > RATE_WINDOW:
        started, count = now, 0
    if count >= RATE_MAX:
        return False
    _rate[who] = (started, count + 1)
    _trim(_rate, SEEN_MAX)

    key = _digest(who, kind, ref)
    last = _seen.get(key)
    if last is not None and now - last < DEDUPE_WINDOW:
        return False
    _seen[key] = now
    _trim(_seen, SEEN_MAX)
    return True


async def classify(db: AsyncSession, path: str) -> tuple[str, str] | None:
    """(kind, ref) for a normalised path, or None when it is not counted."""
    if content_page(path):
        return "page", path
    slug = path[1:]
    if "/" in slug or not _SLUG.match(slug) or slug in STOREFRONT_PAGES:
        return None
    now = time.monotonic()
    cached = _lookups.get(slug)
    if cached and now - cached[0] < LOOKUP_TTL:
        return cached[1]
    found: tuple[str, str] | None = None
    category = await db.scalar(select(Category.id).where(Category.slug == slug).limit(1))
    if category is not None:
        found = ("category", str(category))
    else:
        brand = await db.scalar(select(Brand.id).where(Brand.slug == slug, Brand.is_active.is_(True)).limit(1))
        if brand is not None:
            found = ("brand", str(brand))
        else:
            product = await db.scalar(
                select(Product.id).where(Product.slug == slug, Product.is_deleted.is_(False)).limit(1)
            )
            if product is not None:
                found = ("product", str(product))
    _lookups[slug] = (now, found)
    _trim(_lookups, LOOKUP_MAX)
    return found


def today() -> datetime:
    return datetime.now(TR)


async def record(db: AsyncSession, path: str | None, *, client: str, user_agent: str | None) -> str | None:
    """Count one view of `path`; the kind it was counted as, or None when it
    was not counted (a bot, a reload, an address the shop does not count)."""
    if is_bot(user_agent) or is_meta(client):
        return None
    normalised = normalise(path)
    if normalised is None:
        return None
    target = await classify(db, normalised)
    if target is None:
        return None
    kind, ref = target
    if not admit(client, user_agent or "", kind, ref):
        return None
    stmt = insert(PageViewCount).values(day=today().date(), kind=kind, ref=ref, views=1)
    stmt = stmt.on_conflict_do_update(
        index_elements=[PageViewCount.day, PageViewCount.kind, PageViewCount.ref],
        set_={"views": PageViewCount.views + 1},
    )
    await db.execute(stmt)
    await db.commit()
    return kind
