"""Admin views of a registered account: the grid, one customer in full, and the
one thing an admin changes about them — which price list they buy from.

Sign-up collects an identity and an invoice; nothing in it grants a price tier.
This is where a tier is granted, so the shapes here are the read side of
registration plus :class:`SegmentAssign`.
"""

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.tr_identity import normalize_tax_id
from app.models.user import AccountType, AddressKind, BillingEntity, InternationalKind, SegmentType
from app.schemas.b2b import B2BApplicationRead


class CustomerSort(str, enum.Enum):
    """Sortable columns of the admin customers table."""

    NAME = "name"  # Müşteri / unvan
    CREATED = "created"  # Kayıt tarihi
    ORDERS = "orders"


class AdminCustomerRead(BaseModel):
    """One row of the customers grid."""

    id: uuid.UUID
    email: str
    full_name: str | None
    # Ünvan, when the account is a firm's or is invoiced as one; the grid shows
    # it beside the name because it is what the shop knows them by.
    company_title: str | None = None
    account_type: AccountType
    phone: str | None = None
    segment: SegmentType | None
    order_count: int
    created_at: datetime
    # A guest checkout's buyer ("Misafir"), not an account.
    is_guest: bool = False
    # The Sistem Yöneticisi's account — said to a Sistem Yöneticisi only.
    is_superadmin: bool = False
    # "Şube / Test": out of the stock and the reports; the grid shows a badge.
    exclude_from_stock_and_reports: bool = False
    # Where they are, from their invoice address: a Turkish row carries its
    # şehir and ilçe, a foreign one its country. Structured rather than
    # pre-formatted, so the grid decides how to say it.
    city: str | None = None
    district: str | None = None
    country: str | None = None


class CustomerAddressRead(BaseModel):
    """Either shape of stored address; the Turkish fields or the international
    ones are filled, never both — see ``CustomerAddress``."""

    model_config = ConfigDict(from_attributes=True)

    kind: AddressKind
    # A saved delivery address's own name ("Ev"); None on an invoice address.
    label: str | None = None
    country: str
    city: str
    neighbourhood: str | None = None
    street: str | None = None
    building_no: str | None = None
    building_name: str | None = None
    door_no: str | None = None
    district: str | None = None
    postal_code: str | None = None
    address_line1: str | None = None
    address_line2: str | None = None


class CustomerProfileRead(BaseModel):
    """Everything sign-up asked beyond the login."""

    model_config = ConfigDict(from_attributes=True)

    national_id: str | None = None
    billing_entity_type: BillingEntity | None = None
    company_title: str | None = None
    tax_plate_name: str | None = None
    tax_office: str | None = None
    tax_number: str | None = None
    international_kind: InternationalKind | None = None
    contact_name: str | None = None


class CampaignGift(BaseModel):
    """A points campaign as it stands to one customer."""

    code: str
    name: str
    points: int
    min_cart: Decimal
    # When an admin may give it: from `starts_at` up to, and not including, `ends_at`.
    starts_at: datetime
    ends_at: datetime
    open: bool
    # When this account was given it; None = not yet.
    granted_at: datetime | None = None
    # The admin who gave it; None = it came with the sign-up.
    granted_by: str | None = None


class AdminCustomerDetail(BaseModel):
    """One customer in full: who they are, who to invoice, where, what they have
    bought, and which price list they are on."""

    id: uuid.UUID
    email: str
    username: str | None
    full_name: str | None
    phone: str | None
    landline_phone: str | None
    account_type: AccountType
    is_active: bool
    is_verified: bool
    # The Sistem Yöneticisi's account — said to a Sistem Yöneticisi only.
    is_superadmin: bool = False
    # Whether the viewer may change its price list and points (guard_protected);
    # the panel simply leaves those controls out when not.
    can_manage: bool = True
    created_at: datetime
    segment: SegmentType | None
    order_count: int
    loyalty_balance: int
    # "Stok ve Raporlardan Hariç Tut (Şube / Test Hesabı)".
    exclude_from_stock_and_reports: bool = False
    # Sultan Puan / Sultan Kumbara: an account on the Perakende price list has
    # them, Bireysel or Kurumsal; Kafe, Toptan and Bayi do not.
    # Without them the panel shows a notice instead of the points controls,
    # and their history (when there is one from before) read-only.
    loyalty_eligible: bool = True
    loyalty_history: bool = False
    # "Yılbaşı 2027 (+200 SP Tanımla)": the button's state.
    new_year_gift: CampaignGift | None = None
    profile: CustomerProfileRead | None
    addresses: list[CustomerAddressRead]
    # Their standing Kafe/Toptan/Bayi request, if they made one from their
    # account page. Decided from the applications queue or from the customer's
    # own page, through the same approve / reject endpoints.
    application_status: str | None = None
    requested_segment: SegmentType | None = None
    # The latest application in full (id for approve / reject, the firm it names).
    application: B2BApplicationRead | None = None


class SavedAddress(BaseModel):
    """A stored invoice address, offered at checkout as somewhere to ship to.

    Every field but the kind and the country is optional: it prefills the
    delivery form, which validates what is actually sent. An address on file is
    worth offering even when the account predates the field that would complete
    it.
    """

    #: The row's id; checkout does not need it, "Adreslerim" edits by it.
    id: int | None = None
    kind: AddressKind
    label: str
    full_name: str | None = None
    phone: str | None = None
    country: str
    city: str
    district: str | None = None
    postal_code: str | None = None
    line: str


class AddressBookEntry(SavedAddress):
    """One address in "Adreslerim", and what the customer may do with it.

    A saved delivery address is theirs to edit and delete. Their own invoice
    address can be corrected but not removed (an individual's; a firm's is the
    one it registered). The firm an individual is invoiced to is edited with
    the rest of its invoice details, at checkout.
    """

    editable: bool
    deletable: bool


class AccountTypeEdit(BaseModel):
    """"Hesap Türü" in the admin panel: Bireysel, or Kurumsal with the firm's
    invoice details. The price list (segment) is not touched.

    Kurumsal: the account becomes a business account (`business_type`, its line
    of business: Kafe & Restoran or Nargile & Tobacco Shop) invoiced to the
    firm — a şirket for a 10-digit VKN, a şahıs firması for an 11-digit TCKN.
    Bireysel: an individual account, invoiced to the person; the firm's details
    stay on file but are no longer used.
    """

    kind: Literal["INDIVIDUAL", "CORPORATE"]
    business_type: Literal[AccountType.CAFE, AccountType.TOBACCO_SHOP] | None = None
    company_title: str | None = Field(default=None, max_length=255)
    tax_office: str | None = Field(default=None, max_length=100)
    tax_number: str | None = Field(default=None, max_length=20)

    @field_validator("company_title", "tax_office", mode="before")
    @classmethod
    def _squash(cls, v: str | None) -> str | None:
        return " ".join((v or "").split()) or None

    @field_validator("tax_number", mode="before")
    @classmethod
    def _tax_id(cls, v: str | None) -> str | None:
        if not (v or "").strip():
            return None
        try:
            return normalize_tax_id(v)
        except ValueError:
            raise ValueError("Vergi numarası 10 haneli VKN ya da geçerli 11 haneli TCKN olmalı")

    @model_validator(mode="after")
    def _corporate_needs_the_firm(self) -> "AccountTypeEdit":
        if self.kind == "CORPORATE":
            missing = [
                label for label, value in (
                    ("İş kolu", self.business_type), ("Şirket ünvanı", self.company_title),
                    ("Vergi dairesi", self.tax_office), ("Vergi numarası / TCKN", self.tax_number),
                ) if not value
            ]
            if missing:
                raise ValueError("Kurumsal hesap için gerekli: " + ", ".join(missing))
        return self


class CustomerDeleted(BaseModel):
    """What "Kalıcı Olarak Sil" did. `deleted`: the account and everything
    that was only its own are gone. `anonymized`: it had orders, which the
    shop keeps (invoices, reports) — so the account was emptied instead: its
    personal details erased, its login closed, its e-mail free again."""

    mode: Literal["deleted", "anonymized"]
    orders_kept: int = 0


class StockExclusion(BaseModel):
    """"Stok ve Raporlardan Hariç Tut (Şube / Test Hesabı)": on or off, from now on."""

    enabled: bool


class SegmentAssign(BaseModel):
    """Which price list this customer buys from, from now on."""

    segment: SegmentType


class CustomerOrderLine(BaseModel):
    product_name: str
    # The colour, else the stock code: what tells two lines of one product apart.
    variant: str | None
    sku: str
    quantity: int


class CustomerOrder(BaseModel):
    id: uuid.UUID
    order_number: str
    created_at: datetime
    total_amount: Decimal
    currency: str = "TRY"
    payment_method: str
    status: str
    is_quote: bool = False
    lines: list[CustomerOrderLine]


class CustomerOrderHistory(BaseModel):
    """"Sipariş / Alışveriş Geçmişi": a customer's orders, newest first, and
    their totals over the same range."""

    orders: list[CustomerOrder]
    order_count: int
    # Orders paid for (approved, shipped, delivered), not quotes: what they spent.
    paid_count: int
    total_spent: Decimal
    currency: str = "TRY"
