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
        if path == "/api/admin/stock/bulk":
            return httpx.Response(200, json={"updated": 3, **json.loads(request.content)})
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
