"""One havale rule for checkout and the "Fiyat Grubu Marjları" report
(app.services.havale), on PRO-V1-01-KR's figures (2026-12-08):

    cost 4,000.00 before VAT; list prices after VAT (20%):
    Perakende 7,499  ·  Kafe 6,900  ·  Toptan 5,850  ·  Bayi 5,150
    havale switches: Perakende (cart-wide) on, Kafe on, Toptan on, Bayi off

- Perakende: 5% below ₺30,000, 7% from it.
- Kafe / Toptan: a fixed 5%, even on a ₺35,100 cart — never 7%.
- Bayi (switch off): nothing, and the report shows no havale price.

The parity test prices a 1-unit cart and a ≥ ₺30,000 cart for each group with
the checkout engine and checks that the report's havale price per unit for
that band is the cart's, to the kuruş. The volume discount is a retail
cart's, not a price's, so it is switched off here to isolate havale.
"""

import time as clock
import uuid
from datetime import date
from dataclasses import replace
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brand import Brand
from app.models.catalog import Inventory, Product, ProductVariant, VariantPrice
from app.models.order import PaymentMethod
from app.models.user import AccountType, SegmentType, User, UserRole
from app.services import checkout_engine, exchange_rates, havale, reports
from app.services.exchange_rates import Rates
from app.services.checkout_engine import CENTRAL_STOCK, CheckoutEngine
from app.services.store_parameters import DEFAULT_PARAMETERS
from tests.conftest import auth_header

D = Decimal
COST = D("4000.00")
PRICES = {
    SegmentType.RETAIL: D("7499.00"),
    SegmentType.CAFE: D("6900.00"),
    SegmentType.WHOLESALE: D("5850.00"),
    SegmentType.DEALER: D("5150.00"),
}
# A quantity that takes each group's cart to ₺30,000 or more.
BIG = {SegmentType.RETAIL: 6, SegmentType.CAFE: 6, SegmentType.WHOLESALE: 6, SegmentType.DEALER: 6}
PARAMS = replace(DEFAULT_PARAMETERS, volume_tiers=())


@pytest.fixture(autouse=True)
def fixed_parameters(monkeypatch):
    # Today's rates without TCMB (the product is priced in TRY; the report asks anyway).
    monkeypatch.setattr(
        exchange_rates, "_cache",
        (clock.monotonic(), Rates(bulletin_date=date.today(), try_per_unit={"USD": D("40"), "EUR": D("45")})),
    )

    async def _params(_db):
        return PARAMS

    monkeypatch.setattr(checkout_engine, "load_parameters", _params)
    monkeypatch.setattr(reports, "load_parameters", _params)


@pytest.fixture
async def probubble(db_session: AsyncSession, segments):
    tag = uuid.uuid4().hex[:6]
    brand = Brand(name=f"Parite {tag}", slug=f"parite-{tag}", search_term=f"parite {tag}", is_active=True, sort_order=0)
    db_session.add(brand)
    await db_session.flush()
    product = Product(
        base_code=f"PRO-V1-01-KR-{tag}", name=f"Probubble Nargile Takımı - Kırmızı {tag}", tags=[],
        brand_id=brand.id, is_published=True,
        has_havale_discount=True, has_cafe_havale_discount=True, has_toptan_havale_discount=True,
        has_dealer_havale_discount=False,
    )
    db_session.add(product)
    await db_session.flush()
    variant = ProductVariant(product_id=product.id, sku=f"PRO-{tag}", cost_price=COST, cost_currency="TRY")
    db_session.add(variant)
    await db_session.flush()
    for segment, incl in PRICES.items():
        db_session.add(VariantPrice(
            variant_id=variant.id, segment_id=segments[segment].id, currency="TRY",
            price_excl_tax=(incl / D("1.2")).quantize(D("0.01")), price_incl_tax=incl, vat_rate=D("20.00"),
        ))
    db_session.add(Inventory(variant_id=variant.id, warehouse_type=CENTRAL_STOCK, quantity=100))
    ids = (brand.id, product.id, variant.id)
    await db_session.commit()
    # Set after the save: the product's own brand sync clears an id it did not pick.
    await db_session.execute(update(Product).where(Product.id == ids[1]).values(brand_id=ids[0]))
    await db_session.commit()
    # Left in place, as the other catalogue tests leave theirs: its own brand keeps the report to it.
    return ids


async def _buyer(db: AsyncSession, segments, segment: SegmentType) -> User:
    user = User(
        email=f"parite-{uuid.uuid4().hex[:8]}@test.com", hashed_password="x", role=UserRole.CUSTOMER,
        segment_id=segments[segment].id, is_active=True, is_verified=True,
        account_type=AccountType.INDIVIDUAL if segment == SegmentType.RETAIL else AccountType.TOBACCO_SHOP,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user, ["segment"])
    return user


async def test_checkout_and_the_report_charge_the_same_havale_price(
    client: AsyncClient, db_session: AsyncSession, segments, admin_user, probubble
):
    brand_id, _product_id, variant_id = probubble
    headers = auth_header(admin_user)  # before any commit expires the user
    cells = await _report_cells_with(client, headers, brand_id)
    for segment in PRICES:
        buyer = await _buyer(db_session, segments, segment)
        cell = cells[segment.value]
        for qty in (1, BIG[segment]):
            cart = await CheckoutEngine(db_session).resolve_cart(buyer, {variant_id: qty}, PaymentMethod.BANK_TRANSFER)
            big = cart.subtotal >= D("30000")
            assert cart.volume_discount_amount == 0
            if segment == SegmentType.DEALER:
                # Its switch is off: no discount at checkout, no havale price on the report.
                assert cart.discount_amount == 0 and cell["havale"] == [] and cell["havale_margin_percent"] is None
                continue
            expected_rate = D("0.07") if segment == SegmentType.RETAIL and big else D("0.05")
            assert cart.discount_rate == expected_rate, (segment, qty, cart.discount_rate)
            # The report's scenario for this band: Perakende's second step from ₺30,000, else the first.
            scenario = cell["havale"][1 if segment == SegmentType.RETAIL and big else 0]
            assert D(scenario["rate_percent"]) == expected_rate * 100
            per_unit_incl = (cart.subtotal - cart.discount_amount) / qty
            assert per_unit_incl == D(scenario["price_incl_vat"]), (segment, qty)
            assert havale.excl_vat(per_unit_incl, D("20")) == D(scenario["price_excl_vat"]), (segment, qty)
        # B2B never has a 7% scenario to show.
        if segment != SegmentType.RETAIL:
            assert [D(s["rate_percent"]) for s in cell["havale"]] in ([D("5.0")], [])


async def _report_cells_with(client: AsyncClient, headers: dict, brand_id: int) -> dict:
    resp = await client.get("/api/v1/admin/reports/tier-margins", headers=headers, params={"brand_id": brand_id})
    assert resp.status_code == 200, resp.text
    [row] = resp.json()
    return {t["segment"]: t for t in row["tiers"]}


async def test_the_report_states_the_reference_figures(client: AsyncClient, admin_user, probubble):
    brand_id, _product_id, _variant_id = probubble
    cells = await _report_cells_with(client, auth_header(admin_user), brand_id)

    def money(cell, key="profit"):
        return D(cell[key])

    retail, cafe, toptan, bayi = (cells[s.value] for s in PRICES)
    # Perakende 6,249.17 net: 36.0% (+2,249.17) · havale 5%: 32.6% (+1,936.71) · 7%: 31.2% (+1,811.73)
    assert (D(retail["price_excl_vat"]), D(retail["margin_percent"]), money(retail)) == (D("6249.17"), D("36.0"), D("2249.17"))
    r5, r7 = retail["havale"]
    assert (D(r5["rate_percent"]), D(r5["margin_percent"]), D(r5["profit"])) == (D("5.0"), D("32.6"), D("1936.71"))
    assert (D(r7["rate_percent"]), D(r7["margin_percent"]), D(r7["profit"])) == (D("7.0"), D("31.2"), D("1811.73"))
    assert D(r7["from_subtotal"]) == D("30000.00") and D(r5["below_subtotal"]) == D("30000.00")
    # Kafe 5,750.00: 30.4% (+1,750.00) · havale 5%: 26.8% (+1,462.50)
    assert (D(cafe["margin_percent"]), money(cafe)) == (D("30.4"), D("1750.00"))
    [c5] = cafe["havale"]
    assert (D(c5["margin_percent"]), D(c5["profit"])) == (D("26.8"), D("1462.50"))
    # Toptan 4,875.00: 17.9% (+875.00), +21.9% on cost · havale 5%: 13.6% (+631.25), +15.8% on cost, −243.75
    assert (D(toptan["margin_percent"]), money(toptan), D(toptan["markup_percent"])) == (D("17.9"), D("875.00"), D("21.9"))
    [t5] = toptan["havale"]
    assert (D(t5["margin_percent"]), D(t5["profit"]), D(t5["markup_percent"])) == (D("13.6"), D("631.25"), D("15.8"))
    assert D(t5["discount_excl_vat"]) == D("243.75") and D(t5["discount_incl_vat"]) == D("292.50")
    # Bayi 4,291.67: 6.8% (+291.67), switch off: no havale figures at all.
    assert (D(bayi["price_excl_vat"]), D(bayi["margin_percent"]), money(bayi)) == (D("4291.67"), D("6.8"), D("291.67"))
    assert bayi["havale"] == [] and bayi["havale_rate_percent"] is None
    # Against the default minimums (20 / 15 / 10 / 5): every group clears its own.
    assert [cells[s.value]["status"] for s in PRICES] == ["ok", "ok", "ok", "ok"]


async def test_each_group_is_judged_against_its_own_minimum(client: AsyncClient, admin_user, probubble):
    brand_id, _product_id, _variant_id = probubble
    resp = await client.get(
        "/api/v1/admin/reports/tier-margins", headers=auth_header(admin_user),
        params={"brand_id": brand_id, "min_wholesale": "15", "min_dealer": "7"},
    )
    [row] = resp.json()
    cells = {t["segment"]: t for t in row["tiers"]}
    # Toptan's 5% havale margin 13.6 < 15: low; Bayi 6.8 < 7: low; the others still clear theirs.
    assert (cells["WHOLESALE"]["status"], cells["DEALER"]["status"]) == ("low", "low")
    assert (cells["RETAIL"]["status"], cells["CAFE"]["status"]) == ("ok", "ok")
    assert row["status"] == "low" and row["alert"] is True


def test_the_rule_itself():
    assert havale.transfer_rate(SegmentType.RETAIL, D("29999.99"), DEFAULT_PARAMETERS) == D("0.05")
    assert havale.transfer_rate(SegmentType.RETAIL, D("30000"), DEFAULT_PARAMETERS) == D("0.07")
    for segment in (SegmentType.CAFE, SegmentType.WHOLESALE, SegmentType.DEALER):
        assert havale.transfer_rate(segment, D("35100"), DEFAULT_PARAMETERS) == D("0.05")
        assert havale.transfer_rate(segment, D("100"), DEFAULT_PARAMETERS) == D("0.05")
    assert [o.rate for o in havale.options(SegmentType.RETAIL, DEFAULT_PARAMETERS)] == [D("0.05"), D("0.07")]
    assert [o.rate for o in havale.options(SegmentType.WHOLESALE, DEFAULT_PARAMETERS)] == [D("0.05")]
