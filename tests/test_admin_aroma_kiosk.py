"""Aroma Kiosk tab: the admin-only proxy to the kiosk service's branch × size stock API."""

import json

import httpx
import pytest
from httpx import AsyncClient

from app.api.v1 import admin_aroma_kiosk
from app.core.config import settings
from app.models.user import User
from tests.conftest import auth_header

URL = "/api/v1/admin/aroma-kiosk"
TOKEN = "kiosk-service-token-" + "x" * 30
SSO_VECTOR = "f4ba2c051286c5e14cde50d824e1c6dfe964c85b5e4afbbfe3eff00a3d0fdd88"

CATALOG = {
    "branches": [{"slug": "bahcelievler", "name": "Bahçelievler", "code": "BHS"},
                 {"slug": "esenyurt", "name": "Esenyurt", "code": "ESN"}],
    "sizes": [25, 50, 250],
    "brands": [{"id": 1, "slug": "adalya", "name": "Adalya"}],
    "flavors": [{"id": 7, "brand_id": 1, "code": "ADL 01", "name_tr": "Love 66",
                 "stock": {"bahcelievler": {"25": True, "50": True, "250": False},
                           "esenyurt": {"25": True, "50": True, "250": True}}}],
}


@pytest.fixture
def kiosk(monkeypatch):
    """A stand-in kiosk service: records every request, answers like the real one."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"detail": "admin_login_required"})
        path = request.url.path
        if path == "/api/admin/catalog":
            return httpx.Response(200, json=CATALOG)
        if path.startswith("/api/admin/stock/") and request.method == "PUT":
            parts = path.split("/")[4:]
            if parts[0] == "404":
                return httpx.Response(404, json={"detail": "flavor_not_found"})
            body = json.loads(request.content)
            return httpx.Response(200, json={"flavor_id": int(parts[0]), "branch": parts[1],
                                             "size": int(parts[2]) if len(parts) > 2 else None, **body})
        if path.startswith("/api/admin/prices/") and request.method == "PUT":
            parts = path.split("/")[4:]
            return httpx.Response(200, json={"flavor_id": int(parts[0]), "size": int(parts[1]), **json.loads(request.content)})
        if path.startswith("/media/brands/"):
            if path.endswith("adalya.png"):
                return httpx.Response(200, content=b"\x89PNGfake", headers={"content-type": "image/png"})
            if path.endswith("page.svg"):
                return httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"})
            return httpx.Response(404)
        if path == "/api/admin/batch":
            body = json.loads(request.content)
            if any(x["flavor_id"] == 404 for x in body["stock"] + body["prices"]):
                return httpx.Response(422, json={"detail": {"error": "unknown_flavor", "flavor_ids": [404]}})
            return httpx.Response(200, json={"stock": len(body["stock"]), "prices": len(body["prices"]), "flavors": {}})
        if path == "/api/admin/prices/bulk":
            return httpx.Response(200, json={"updated": 63, **json.loads(request.content)})
        if path == "/api/admin/stock/bulk":
            return httpx.Response(200, json={"updated": 3, **json.loads(request.content)})
        if path.startswith("/api/admin/supply"):
            body = json.loads(request.content) if request.content else None
            if body and body.get("base") == 1:
                return httpx.Response(409, json={"detail": {"error": "draft_changed", "draft": None}})
            return httpx.Response(200, json={"echo": body})
        return httpx.Response(404, json={"detail": "Not Found"})

    monkeypatch.setattr(settings, "AROMA_KIOSK_URL", "http://127.0.0.1:8130")
    monkeypatch.setattr(settings, "AROMA_KIOSK_TOKEN", TOKEN)
    monkeypatch.setattr(admin_aroma_kiosk, "transport", httpx.MockTransport(handler))
    return calls


async def test_admin_only(client: AsyncClient, customer_user: User, kiosk):
    assert (await client.get(f"{URL}/catalog")).status_code in (401, 403)
    r = await client.get(f"{URL}/catalog", headers=auth_header(customer_user))
    assert r.status_code == 403
    assert kiosk == []                                   # the kiosk was never called


async def test_status_says_whether_configured(client: AsyncClient, admin_user: User, monkeypatch):
    monkeypatch.setattr(settings, "AROMA_KIOSK_URL", None)
    r = await client.get(f"{URL}/status", headers=auth_header(admin_user))
    assert r.json() == {"configured": False, "panel_url": "https://menu.sultannargile.com/yonetim"}
    r = await client.get(f"{URL}/catalog", headers=auth_header(admin_user))
    assert r.status_code == 503 and "kapalı" in r.json()["detail"]


async def test_catalog_is_proxied_with_the_service_token(client: AsyncClient, admin_user: User, kiosk):
    r = await client.get(f"{URL}/catalog", headers=auth_header(admin_user))
    assert r.status_code == 200 and r.json() == CATALOG
    assert str(kiosk[0].url) == "http://127.0.0.1:8130/api/admin/catalog"
    assert kiosk[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in r.text                           # never handed to the browser


async def test_one_switch_and_branch_and_bulk(client: AsyncClient, admin_user: User, kiosk):
    h = auth_header(admin_user)
    r = await client.put(f"{URL}/stock/7/esenyurt/250", json={"in_stock": False}, headers=h)
    assert r.status_code == 200 and r.json()["size"] == 250 and r.json()["in_stock"] is False
    assert kiosk[-1].url.path == "/api/admin/stock/7/esenyurt/250"

    r = await client.put(f"{URL}/stock/7/bahcelievler", json={"in_stock": True}, headers=h)
    assert r.status_code == 200 and kiosk[-1].url.path == "/api/admin/stock/7/bahcelievler"

    r = await client.post(f"{URL}/stock/bulk", json={"branch": "esenyurt", "in_stock": True, "flavor_ids": [7, 8]},
                          headers=h)
    assert r.status_code == 200
    sent = json.loads(kiosk[-1].content)
    assert sent == {"branch": "esenyurt", "in_stock": True, "flavor_ids": [7, 8]}    # no size → all three


async def test_validation_before_the_kiosk(client: AsyncClient, admin_user: User, kiosk):
    h = auth_header(admin_user)
    assert (await client.put(f"{URL}/stock/7/esenyurt/75", json={"in_stock": True}, headers=h)).status_code == 422
    assert (await client.put(f"{URL}/stock/7/kadikoy/25", json={"in_stock": True}, headers=h)).status_code == 422
    assert (await client.post(f"{URL}/stock/bulk", json={"branch": "esenyurt", "in_stock": True}, headers=h)).status_code == 422
    assert kiosk == []


async def test_kiosk_errors_are_mapped(client: AsyncClient, admin_user: User, kiosk, monkeypatch):
    h = auth_header(admin_user)
    r = await client.put(f"{URL}/stock/404/esenyurt/25", json={"in_stock": True}, headers=h)
    assert r.status_code == 404 and r.json()["detail"] == "flavor_not_found"

    # A wrong service token is a server problem, not the admin's session: 502, not 401
    monkeypatch.setattr(settings, "AROMA_KIOSK_TOKEN", "wrong")
    r = await client.get(f"{URL}/catalog", headers=h)
    assert r.status_code == 502

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(admin_aroma_kiosk, "transport", httpx.MockTransport(down))
    r = await client.get(f"{URL}/catalog", headers=h)
    assert r.status_code == 503 and "ulaşılamadı" in r.json()["detail"]


# ── SSO link into the kiosk's own panel ──────────────────────────────────────

async def test_sso_url_is_admin_only(client: AsyncClient, customer_user: User, kiosk):
    assert (await client.post(f"{URL}/sso-url")).status_code in (401, 403)
    assert (await client.post(f"{URL}/sso-url", headers=auth_header(customer_user))).status_code == 403


async def test_sso_url_needs_the_integration(client: AsyncClient, admin_user: User, monkeypatch):
    monkeypatch.setattr(settings, "AROMA_KIOSK_TOKEN", None)
    assert (await client.post(f"{URL}/sso-url", headers=auth_header(admin_user))).status_code == 503


async def test_sso_url_is_signed_short_lived_and_unique(client: AsyncClient, admin_user: User, kiosk):
    import time
    from urllib.parse import parse_qs, urlsplit

    r1 = await client.post(f"{URL}/sso-url", headers=auth_header(admin_user))
    r2 = await client.post(f"{URL}/sso-url", headers=auth_header(admin_user))
    assert r1.status_code == 200, r1.text
    body = r1.json()
    assert body["expires_in"] == 60
    parts = urlsplit(body["url"])
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == settings.AROMA_KIOSK_PANEL_URL.rstrip("/") + "/sso"
    q = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert q["u"] == admin_user.email.lower()
    assert abs(int(q["ts"]) - time.time()) < 5
    assert q["sig"] == admin_aroma_kiosk.sso_signature(TOKEN, q["u"], int(q["ts"]), q["n"])
    # The token itself is never in the link, and every link has its own nonce.
    assert TOKEN not in body["url"]
    q2 = parse_qs(urlsplit(r2.json()["url"]).query)
    assert q2["n"][0] != q["n"]
    # Tampering with any field breaks the signature.
    assert q["sig"] != admin_aroma_kiosk.sso_signature(TOKEN, "other@example.com", int(q["ts"]), q["n"])
    assert q["sig"] != admin_aroma_kiosk.sso_signature(TOKEN, q["u"], int(q["ts"]) + 1, q["n"])


def test_sso_signature_matches_the_kiosk_spec():
    """A fixed vector: the kiosk's tests pin the same value, so both sides agree."""
    assert admin_aroma_kiosk.sso_signature("k" * 40, "a@b.c", 1700000000, "nonce-1234567890ab") == SSO_VECTOR


# ── prices ───────────────────────────────────────────────────────────────────

async def test_prices_are_admin_only(client: AsyncClient, customer_user: User, kiosk):
    r = await client.put(f"{URL}/prices/7/25", json={"price": 120}, headers=auth_header(customer_user))
    assert r.status_code == 403
    r = await client.post(f"{URL}/prices/bulk", json={"brand_id": 1, "prices": {"25": 120}}, headers=auth_header(customer_user))
    assert r.status_code == 403
    assert kiosk == []


async def test_single_price_is_proxied(client: AsyncClient, admin_user: User, kiosk):
    r = await client.put(f"{URL}/prices/7/250", json={"price": 1250.5, "branch": "esenyurt"}, headers=auth_header(admin_user))
    assert r.status_code == 200, r.text
    sent = kiosk[-1]
    assert sent.method == "PUT" and sent.url.path == "/api/admin/prices/7/250"
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(sent.content) == {"price": 1250.5, "branch": "esenyurt"}
    r = await client.put(f"{URL}/prices/7/25", json={"price": None}, headers=auth_header(admin_user))
    assert json.loads(kiosk[-1].content) == {"price": None, "branch": None}       # both branches, clear


async def test_brand_pricing_is_proxied_with_nulls_kept(client: AsyncClient, admin_user: User, kiosk):
    r = await client.post(f"{URL}/prices/bulk", json={"brand_id": 1, "prices": {"25": 120, "250": None}},
                          headers=auth_header(admin_user))
    assert r.status_code == 200 and r.json()["updated"] == 63
    assert json.loads(kiosk[-1].content) == {"brand_id": 1, "branch": None, "prices": {"25": 120, "250": None}}


async def test_price_validation_before_the_kiosk(client: AsyncClient, admin_user: User, kiosk):
    h = auth_header(admin_user)
    assert (await client.put(f"{URL}/prices/7/30", json={"price": 1}, headers=h)).status_code == 422
    assert (await client.put(f"{URL}/prices/7/25", json={"price": -1}, headers=h)).status_code == 422
    assert (await client.post(f"{URL}/prices/bulk", json={"brand_id": 1, "prices": {}}, headers=h)).status_code == 422
    assert (await client.post(f"{URL}/prices/bulk", json={"prices": {"25": 1}}, headers=h)).status_code == 422
    assert (await client.post(f"{URL}/prices/bulk", json={"brand_id": 1, "prices": {"30": 1}}, headers=h)).status_code == 422
    assert (await client.post(f"{URL}/prices/bulk", json={"brand_id": 1, "prices": {"25": 2_000_000}}, headers=h)).status_code == 422
    assert kiosk == []


# ── draft save (batch) ───────────────────────────────────────────────────────

async def test_batch_is_admin_only(client: AsyncClient, customer_user: User, kiosk):
    body = {"stock": [{"flavor_id": 7, "branch": "esenyurt", "size": 25, "in_stock": False}]}
    assert (await client.post(f"{URL}/batch", json=body, headers=auth_header(customer_user))).status_code == 403
    assert kiosk == []


async def test_batch_is_proxied_in_one_call(client: AsyncClient, admin_user: User, kiosk):
    body = {"stock": [{"flavor_id": 7, "branch": "esenyurt", "size": 250, "in_stock": False}],
            "prices": [{"flavor_id": 7, "branch": "bahcelievler", "size": 25, "price": 122.5},
                       {"flavor_id": 8, "branch": "esenyurt", "size": 50, "price": None}]}
    r = await client.post(f"{URL}/batch", json=body, headers=auth_header(admin_user))
    assert r.status_code == 200, r.text
    assert r.json()["stock"] == 1 and r.json()["prices"] == 2
    assert len(kiosk) == 1 and kiosk[0].url.path == "/api/admin/batch"
    assert json.loads(kiosk[0].content) == {**body, "tiers": [], "rules": []}


async def test_batch_validation_and_kiosk_refusal(client: AsyncClient, admin_user: User, kiosk):
    h = auth_header(admin_user)
    assert (await client.post(f"{URL}/batch", json={}, headers=h)).status_code == 422
    bad_size = {"stock": [{"flavor_id": 7, "branch": "esenyurt", "size": 30, "in_stock": True}]}
    assert (await client.post(f"{URL}/batch", json=bad_size, headers=h)).status_code == 422
    neg = {"prices": [{"flavor_id": 7, "branch": "esenyurt", "size": 25, "price": -1}]}
    assert (await client.post(f"{URL}/batch", json=neg, headers=h)).status_code == 422
    assert kiosk == []
    unknown = {"prices": [{"flavor_id": 404, "branch": "esenyurt", "size": 25, "price": 5}]}
    r = await client.post(f"{URL}/batch", json=unknown, headers=h)
    assert r.status_code == 422


# ── brand logos ──────────────────────────────────────────────────────────────

async def test_brand_logo_is_admin_only_and_proxied(client: AsyncClient, admin_user: User, customer_user: User, kiosk):
    assert (await client.get(f"{URL}/brand-logo/adalya.png", headers=auth_header(customer_user))).status_code == 403
    assert kiosk == []
    r = await client.get(f"{URL}/brand-logo/adalya.png", headers=auth_header(admin_user))
    assert r.status_code == 200 and r.content == b"\x89PNGfake" and r.headers["content-type"] == "image/png"
    assert "sandbox" in r.headers["content-security-policy"]
    assert kiosk[-1].url.path == "/media/brands/adalya.png"
    assert kiosk[-1].headers["authorization"] == f"Bearer {TOKEN}"


async def test_brand_logo_refuses_odd_names_and_non_images(client: AsyncClient, admin_user: User, kiosk):
    h = auth_header(admin_user)
    for bad in ("..%2Fsecret.png", "x.exe", ".hidden.png", "a/b.png"):
        assert (await client.get(f"{URL}/brand-logo/{bad}", headers=h)).status_code == 404
    assert kiosk == []
    assert (await client.get(f"{URL}/brand-logo/missing.png", headers=h)).status_code == 404
    assert (await client.get(f"{URL}/brand-logo/page.svg", headers=h)).status_code == 404     # not an image type


# ── tiers + tobacco price rules ride the same batch ─────────────────────────

async def test_batch_carries_tiers_and_rules(client: AsyncClient, admin_user: User, kiosk):
    body = {"tiers": [{"flavor_id": 7, "tier": "CAFE", "size": 25, "price": 145.2}],
            "rules": [{"brand_id": 1, "size": 25, "rule": {"cost": "57.5", "vat_mode": "INCL", "vat_rate": 20,
                                                          "wholesale_pct": "12.5", "cafe_pct": "8", "retail_pct": "25"}},
                      {"brand_id": 2, "size": 50, "rule": None}]}
    r = await client.post(f"{URL}/batch", json=body, headers=auth_header(admin_user))
    assert r.status_code == 200, r.text
    sent = json.loads(kiosk[-1].content)
    assert sent["tiers"] == body["tiers"] and sent["stock"] == [] and sent["prices"] == []
    assert sent["rules"][0]["rule"] == {"cost": "57.5", "vat_mode": "INCL", "vat_rate": 20,
                                        "wholesale_pct": "12.5", "cafe_pct": "8", "retail_pct": "25",
                                        "wholesale_price": None, "cafe_price": None, "retail_price": None}
    assert sent["rules"][1] == {"brand_id": 2, "size": 50, "rule": None}


async def test_tiers_and_rules_validated_before_the_kiosk(client: AsyncClient, admin_user: User, kiosk):
    h = auth_header(admin_user)
    bad = [
        {"tiers": [{"flavor_id": 7, "tier": "RETAIL", "size": 25, "price": 1}]},
        {"tiers": [{"flavor_id": 7, "tier": "CAFE", "size": 25, "price": -1}]},
        {"rules": [{"brand_id": 1, "size": 25, "rule": {"cost": "0"}}]},
        {"rules": [{"brand_id": 1, "size": 25, "rule": {"cost": "10", "vat_rate": 18}}]},
        {"rules": [{"brand_id": 1, "size": 30, "rule": {"cost": "10"}}]},
        {"rules": [{"brand_id": 1, "size": 25, "rule": {"cost": "10", "cafe_pct": "-100"}}]},
    ]
    for b in bad:
        assert (await client.post(f"{URL}/batch", json=b, headers=h)).status_code == 422, b
    assert kiosk == []



async def test_rule_manual_final_prices_pass_through_and_are_validated(client: AsyncClient, admin_user: User, kiosk):
    h = auth_header(admin_user)
    rule = {"cost": "100", "wholesale_pct": "10", "cafe_pct": "10", "retail_pct": "20", "cafe_price": "125", "retail_price": "135"}
    r = await client.post(f"{URL}/batch", json={"rules": [{"brand_id": 1, "size": 25, "rule": rule}]}, headers=h)
    assert r.status_code == 200, r.text
    sent = json.loads(kiosk[-1].content)["rules"][0]["rule"]
    assert sent["cafe_price"] == "125" and sent["retail_price"] == "135" and sent["wholesale_price"] is None
    calls = len(kiosk)
    for bad in ({"cafe_price": "0"}, {"retail_price": "-1"}, {"wholesale_price": "1.234"}):
        r = await client.post(f"{URL}/batch", json={"rules": [{"brand_id": 1, "size": 25, "rule": {**rule, **bad}}]}, headers=h)
        assert r.status_code == 422, bad
    assert len(kiosk) == calls


# ── Tedarik Listesi: supply lists in boxes, never a price ────────────────────

SUPPLY_ROUTES = [
    ("GET", "/supply", None), ("GET", "/supply/orders", None), ("GET", "/supply/orders/3", None),
    ("PUT", "/supply/channels", {"channels": [{"id": 1, "name": "Adalya", "brand_ids": [1]}]}),
    ("PUT", "/supply/drafts/1", {"items": [{"aroma_id": 7, "boxes_25g": 1}]}),
    ("POST", "/supply/orders", {"channel_id": 1, "items": [{"aroma_id": 7, "boxes_25g": 1}]}),
]


@pytest.mark.parametrize("method, path, body", SUPPLY_ROUTES)
async def test_supply_is_admin_only(client: AsyncClient, customer_user: User, kiosk, method, path, body):
    assert (await client.request(method, URL + path, json=body)).status_code in (401, 403)
    r = await client.request(method, URL + path, json=body, headers=auth_header(customer_user))
    assert r.status_code == 403
    assert kiosk == []


async def test_supply_is_proxied(client: AsyncClient, admin_user: User, kiosk):
    h = auth_header(admin_user)
    items = [{"aroma_id": 7, "boxes_25g": 0, "boxes_50g": 3, "boxes_250g": 1, "row_note": "kapalı koli"}]
    r = await client.put(f"{URL}/supply/drafts/2", json={"note": "Perşembe", "items": items, "base": 1766900000}, headers=h)
    assert r.status_code == 200 and r.json()["echo"] == {"note": "Perşembe", "items": items, "base": 1766900000}
    assert (kiosk[-1].method, kiosk[-1].url.path) == ("PUT", "/api/admin/supply/drafts/2")

    r = await client.post(f"{URL}/supply/orders", json={"channel_id": 2, "items": [{"aroma_id": 7, "boxes_250g": 4}]}, headers=h)
    assert r.json()["echo"] == {"channel_id": 2, "note": "", "base": None,
                                "items": [{"aroma_id": 7, "boxes_25g": 0, "boxes_50g": 0, "boxes_250g": 4, "row_note": ""}]}
    assert (kiosk[-1].method, kiosk[-1].url.path) == ("POST", "/api/admin/supply/orders")

    channels = {"channels": [{"id": 1, "name": "Adalya", "brand_ids": [1]}, {"id": None, "name": "Yeni", "brand_ids": []}], "remove": [2]}
    r = await client.put(f"{URL}/supply/channels", json=channels, headers=h)
    assert r.json()["echo"] == channels and kiosk[-1].url.path == "/api/admin/supply/channels"

    for path, sent in (("/supply", "/api/admin/supply"), ("/supply/orders/3", "/api/admin/supply/orders/3"),
                       ("/supply/orders?offset=20&limit=50", "/api/admin/supply/orders?offset=20&limit=50")):
        assert (await client.get(URL + path, headers=h)).status_code == 200
        assert kiosk[-1].method == "GET" and kiosk[-1].url.raw_path.decode() == sent
    assert all(c.headers["authorization"] == f"Bearer {TOKEN}" for c in kiosk)


async def test_supply_conflict_reaches_the_panel(client: AsyncClient, admin_user: User, kiosk):
    r = await client.put(f"{URL}/supply/drafts/2", json={"items": [], "base": 1}, headers=auth_header(admin_user))
    assert r.status_code == 409 and r.json()["detail"] == {"error": "draft_changed", "draft": None}


@pytest.mark.parametrize("item", [
    {"boxes_25g": -1}, {"boxes_50g": 2.5}, {"boxes_50g": 2.0}, {"boxes_250g": "2"}, {"boxes_25g": True}, {"boxes_25g": 1000},
    {"aroma_id": "7"}, {"price": 100}, {"boxes_25g": 1, "unit_price": 5}, {"row_note": "x" * 81}])
async def test_supply_takes_whole_boxes_and_no_price_field(client: AsyncClient, admin_user: User, kiosk, item):
    h = auth_header(admin_user)
    body = {"items": [{"aroma_id": 7, **item}]}
    assert (await client.put(f"{URL}/supply/drafts/1", json=body, headers=h)).status_code == 422
    assert (await client.post(f"{URL}/supply/orders", json={"channel_id": 1, **body}, headers=h)).status_code == 422
    assert (await client.post(f"{URL}/supply/orders", json={"channel_id": 1, "items": [], "total": 5}, headers=h)).status_code == 422
    assert kiosk == []
