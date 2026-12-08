"""Toptan Satış başvurusu: the public form (checks, honeypot, rate limit),
the team's notice, and the admin's list / status / note."""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import wholesale as wholesale_api
from app.core.config import settings
from app.models.admin_chat import AdminMessage
from app.models.notification import NotificationLog
from app.models.user import User
from app.models.wholesale import WholesaleApplication
from app.schemas.wholesale import phone_digits
from app.services import wholesale
from tests.conftest import auth_header

URL = "/api/v1/wholesale-applications"
ADMIN_URL = "/api/v1/admin/wholesale-applications"


@pytest.fixture(autouse=True)
def fresh_limit(monkeypatch):
    monkeypatch.setattr(settings, "EMAIL_DRIVER", "mock")
    wholesale_api._recent.clear()
    yield
    wholesale_api._recent.clear()


@pytest.fixture
def tag() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
async def cleanup(db_session: AsyncSession, tag: str):
    yield
    await db_session.rollback()
    await db_session.execute(delete(WholesaleApplication).where(WholesaleApplication.company_name.like(f"%{tag}%")))
    await db_session.execute(delete(AdminMessage).where(AdminMessage.body.like(f"%{tag}%")))
    await db_session.execute(delete(NotificationLog).where(NotificationLog.subject.like(f"%{tag}%")))
    await db_session.commit()


def _form(tag: str, **over) -> dict:
    return {
        "company_name": f"Lounge {tag} Ltd.",
        "contact_name": "Ayşe Yılmaz",
        "phone": "0532 123 45 67",
        "email": "Ayse@Example.com",
        "city": "İstanbul",
        "district": "Kadıköy",
        "business_type": "CAFE",
        "product_groups": ["komurler", "nargile-takimlari", "komurler"],
        "monthly_volume": "10k-50k",
        "tax_number": "123 456 7890",
        "tax_office": "Kadıköy",
        "note": "Haftalık kömür ihtiyacımız var.",
        "consent": True,
        "utm_source": "sultannargile.com",
        "utm_medium": "referral",
        "utm_campaign": "brand_site",
        "referrer": "https://sultannargile.com/toptan/",
        **over,
    }


async def _rows(db: AsyncSession, tag: str) -> list[WholesaleApplication]:
    db.expire_all()
    return list((await db.scalars(select(WholesaleApplication).where(WholesaleApplication.company_name.like(f"%{tag}%")))).all())


async def test_an_application_is_stored_with_its_source_and_the_team_is_told(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, tag: str, cleanup, monkeypatch
):
    monkeypatch.setattr(settings, "WHOLESALE_NOTIFY_EMAILS", f"satis-{tag}@example.com, ikinci-{tag}@example.com")
    answer = await client.post(URL, json=_form(tag))
    assert answer.status_code == 201, answer.text
    assert answer.json() == {"ok": True}  # nothing of the row is echoed back

    [row] = await _rows(db_session, tag)
    assert (row.phone, row.email, row.tax_number) == ("905321234567", "ayse@example.com", "1234567890")
    assert row.product_groups == ["nargile-takimlari", "komurler"]  # each once, in the page's order
    assert (row.utm_source, row.utm_medium, row.utm_campaign) == ("sultannargile.com", "referral", "brand_site")
    assert row.status == "NEW" and row.consent_at is not None

    chat = (await db_session.scalars(select(AdminMessage).where(AdminMessage.body.like(f"%{tag}%")))).all()
    assert len(chat) == 1 and "Kadıköy, İstanbul" in chat[0].body
    mails = (await db_session.scalars(select(NotificationLog).where(NotificationLog.subject.like(f"%{tag}%")))).all()
    assert sorted(m.recipient for m in mails) == sorted([f"satis-{tag}@example.com", f"ikinci-{tag}@example.com"])
    assert all(m.purpose == "wholesale_application" for m in mails)


async def test_recipients_default_to_the_active_admins(db_session: AsyncSession, admin_user: User, monkeypatch):
    monkeypatch.setattr(settings, "WHOLESALE_NOTIFY_EMAILS", "")
    assert admin_user.email.lower() in await wholesale.recipients(db_session)


@pytest.mark.parametrize(
    "over",
    [
        {"consent": False},
        {"phone": "12345"},
        {"email": "not-an-address"},
        {"business_type": "CASINO"},
        {"product_groups": ["uzay-gemisi"]},
        {"monthly_volume": "a-lot"},
        {"tax_number": "123"},
        {"company_name": "x"},
        {"city": ""},
        {"contact_name": ""},
        {"business_type": None},
    ],
)
async def test_bad_forms_are_refused(client: AsyncClient, db_session: AsyncSession, tag: str, cleanup, over: dict):
    assert (await client.post(URL, json=_form(tag, **over))).status_code == 422
    assert await _rows(db_session, tag) == []


async def test_six_fields_and_consent_are_enough(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, tag: str, cleanup
):
    """The page asks six fields (2026-12-08): no product groups, the rest optional."""
    admin = auth_header(admin_user)
    six = {k: _form(tag)[k] for k in ("company_name", "contact_name", "phone", "email", "city", "business_type", "consent")}
    answer = await client.post(URL, json=six)
    assert answer.status_code == 201, answer.text
    [row] = await _rows(db_session, tag)
    assert row.product_groups == [] and row.monthly_volume is None
    assert (row.district, row.tax_number, row.tax_office, row.note) == (None, None, None, None)
    subject, text = wholesale.mail_text(row)
    assert "Tahmini aylık hacim" not in text and "Ürün grupları" not in text
    row_id = row.id

    # An empty choice from the optional panel is the same as none.
    blank = {**six, "company_name": f"Bos {tag}", "monthly_volume": "", "product_groups": None, "tax_number": ""}
    assert (await client.post(URL, json=blank)).status_code == 201
    one = (await client.get(f"{ADMIN_URL}/{row_id}", headers=admin)).json()
    assert (one["monthly_volume"], one["product_groups"], one["district"]) == (None, [], None)


async def test_the_honeypot_answers_like_a_success_and_keeps_nothing(
    client: AsyncClient, db_session: AsyncSession, tag: str, cleanup
):
    answer = await client.post(URL, json=_form(tag, website="http://spam.example"))
    assert answer.status_code == 201 and answer.json() == {"ok": True}
    assert await _rows(db_session, tag) == []


async def test_one_address_is_limited(client: AsyncClient, db_session: AsyncSession, tag: str, cleanup):
    codes = [(await client.post(URL, json=_form(tag, company_name=f"Firma {i} {tag}"))).status_code for i in range(wholesale_api.RATE_LIMIT + 1)]
    assert codes[:-1] == [201] * wholesale_api.RATE_LIMIT and codes[-1] == 429
    assert len(await _rows(db_session, tag)) == wholesale_api.RATE_LIMIT


async def test_the_admin_lists_opens_and_updates_an_application(
    client: AsyncClient, db_session: AsyncSession, admin_user: User, customer_user: User, tag: str, cleanup
):
    h, customer = auth_header(admin_user), auth_header(customer_user)
    await client.post(URL, json=_form(tag))
    [row] = await _rows(db_session, tag)

    assert (await client.get(ADMIN_URL, headers=customer)).status_code == 403
    assert (await client.get(ADMIN_URL)).status_code == 401

    page = (await client.get(ADMIN_URL, headers=h, params={"status": "NEW"})).json()
    assert any(i["id"] == str(row.id) for i in page["items"]) and page["new_count"] >= 1
    one = (await client.get(f"{ADMIN_URL}/{row.id}", headers=h)).json()
    assert one["company_name"] == row.company_name and one["utm_source"] == "sultannargile.com"

    updated = await client.patch(f"{ADMIN_URL}/{row.id}", headers=h, json={"status": "REVIEWING", "admin_note": " Vergi levhası istendi. "})
    assert updated.status_code == 200, updated.text
    assert (updated.json()["status"], updated.json()["admin_note"]) == ("REVIEWING", "Vergi levhası istendi.")
    assert updated.json()["updated_by_name"]
    note_only = (await client.patch(f"{ADMIN_URL}/{row.id}", headers=h, json={"admin_note": "Arandı."})).json()
    assert note_only["status"] == "REVIEWING"
    assert (await client.patch(f"{ADMIN_URL}/{row.id}", headers=h, json={"status": "DONE"})).status_code == 422
    assert (await client.get(ADMIN_URL, headers=h, params={"status": "LOST"})).status_code == 422
    assert (await client.get(f"{ADMIN_URL}/{uuid.uuid4()}", headers=h)).status_code == 404


@pytest.mark.parametrize(
    "raw, digits",
    [
        ("0532 123 45 67", "905321234567"),
        ("+90 (212) 555 44 33", "902125554433"),
        ("2125554433", "902125554433"),
        ("+49 151 23456789", "4915123456789"),
        ("12345", None),
        ("0900 123 45 67", None),
    ],
)
def test_phone_digits(raw, digits):
    assert phone_digits(raw) == digits
