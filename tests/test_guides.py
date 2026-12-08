"""/rehber: the panel writes guides (cleaned HTML with tables, FAQ, live
product codes); the storefront reads published ones only, with the ids of
the products its cards show, in the guide's order."""

import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Product, ProductVariant
from app.services import storefront_cache
from tests.conftest import auth_header


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(storefront_cache, "request_refresh", lambda: None)


async def _products(db: AsyncSession, n: int, published: bool = True) -> list[tuple[Product, ProductVariant]]:
    out = []
    for _ in range(n):
        tag = uuid.uuid4().hex[:6]
        p = Product(base_code=f"GD-{tag}", name=f"Rehber Ürünü {tag}", slug=f"rehber-urunu-{tag}", tags=[], is_published=published)
        db.add(p)
        await db.flush()
        v = ProductVariant(product_id=p.id, sku=f"GD-{tag}-1")
        db.add(v)
        out.append((p, v))
    await db.commit()
    return out


def _guide(slug: str, skus: str, **over) -> dict:
    return {
        "slug": slug, "title": "Nargile Takımı Nasıl Seçilir?", "meta_title": "Nargile Takımı Seçimi",
        "meta_description": "Malzeme ve boy karşılaştırması.", "excerpt": "Kısa özet.",
        "body_html": "<h2>Malzeme</h2><p>Çelik ve pirinç.</p><table><tr><th>Tip</th><td>Rus</td></tr></table><script>x</script>"
                     '<p><a href="/celik-takimlar" onclick="x">Çelik</a></p>',
        "faq": [{"q": "Hangi boy uygun?", "a": "Kullanım alanına göre."}],
        "target_category_slug": "nargile-takimlari", "featured_product_skus": skus, "is_published": True, **over,
    }


async def test_a_guide_is_written_cleaned_and_read_with_its_products(client: AsyncClient, db_session: AsyncSession, admin_user):
    h = auth_header(admin_user)
    (p1, v1), (p2, v2), (hidden, hv) = await _products(db_session, 2) + await _products(db_session, 1, published=False)
    slug = f"rehber-{uuid.uuid4().hex[:6]}"
    # A variant SKU, a base code (lower case), an unpublished product's code, an unknown code, a duplicate.
    skus = f"{v2.sku}, {p1.base_code.lower()}; {hv.sku}, YOK-123, {v2.sku}"
    made = await client.post("/api/v1/admin/guides", headers=h, json=_guide(slug, skus))
    assert made.status_code == 201, made.text
    body = made.json()["body_html"]
    assert "<table>" in body and "<script>" not in body and "onclick" not in body and 'href="/celik-takimlar"' in body
    assert made.json()["published_at"]

    read = (await client.get(f"/api/v1/guides/{slug}")).json()
    assert read["featured_product_ids"] == [str(p2.id), str(p1.id)]
    assert read["faq"] == [{"q": "Hangi boy uygun?", "a": "Kullanım alanına göre."}]
    assert any(g["slug"] == slug for g in (await client.get("/api/v1/guides")).json())

    # Unpublished: gone from the storefront, still in the panel.
    gid = made.json()["id"]
    await client.put(f"/api/v1/admin/guides/{gid}", headers=h, json=_guide(slug, skus, is_published=False))
    assert (await client.get(f"/api/v1/guides/{slug}")).status_code == 404
    assert all(g["slug"] != slug for g in (await client.get("/api/v1/guides")).json())
    assert (await client.get(f"/api/v1/admin/guides/{gid}", headers=h)).json()["is_published"] is False
    assert (await client.delete(f"/api/v1/admin/guides/{gid}", headers=h)).status_code == 204


@pytest.mark.parametrize("over", [{"slug": "Büyük Harf"}, {"slug": "a"}, {"title": ""}, {"faq": [{"q": "", "a": "x"}]}])
async def test_bad_guides_are_refused(client: AsyncClient, admin_user, over):
    body = {**_guide("gecerli-adres", ""), **over}
    assert (await client.post("/api/v1/admin/guides", headers=auth_header(admin_user), json=body)).status_code == 422


async def test_slugs_are_unique_and_only_admins_write(client: AsyncClient, admin_user, customer_user):
    h = auth_header(admin_user)
    slug = f"rehber-{uuid.uuid4().hex[:6]}"
    assert (await client.post("/api/v1/admin/guides", headers=h, json=_guide(slug, ""))).status_code == 201
    assert (await client.post("/api/v1/admin/guides", headers=h, json=_guide(slug, ""))).status_code == 409
    assert (await client.post("/api/v1/admin/guides", headers=auth_header(customer_user), json=_guide("baska", ""))).status_code == 403
