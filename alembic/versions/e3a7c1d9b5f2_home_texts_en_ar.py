"""The homepage's texts that were still Turkish on /en and /ar, and two misspelt banners

The storefront reads the homepage's texts in English and Arabic from its
translation memory ("Çeviriler" in Ana Sayfa Düzenleme), each Turkish text
mapped to its translation; one that is not there shows in Turkish. Menu
labels, brand names, showcase banners, two footer links, the closing passage's
second part and the New Year's banner had been rewritten or added since the
last round, and had none (2026-12-29: 49 texts on /en, 48 on /ar).

And three texts of the showcase banners, corrected where they are still
written so: "Elektirikli" → "Elektrikli" (a title and a photo's description),
"profosyonel" → "profesyonel".

Only what is missing is written: a translation the admin has typed stays.
Downgrade takes back exactly what is still as written here.

Revision ID: e3a7c1d9b5f2
Revises: c9d4e1f7a2b5
Create Date: 2026-12-29
"""

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e3a7c1d9b5f2"
down_revision: Union[str, None] = "c9d4e1f7a2b5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The banners' misspelt texts, whole, and as they should read.
SPELLING = {
    "Elektirikli nargile kömürü yakıcı": "Elektrikli nargile kömürü yakıcı",
    "Elektirikli Ocaklar": "Elektrikli Ocaklar",
    "Kafeler için profosyonel çözümler": "Kafeler için profesyonel çözümler",
}

# Names and model codes: the same in every language.
NAMES = (
    "MR.WOOD", "STEAMULATION", "QUASAR ARGUILE", "MEDUSE EXPERIENCE",
    "Sultan", "Naimi", "Oduman", "NFX", "Metsan", "Steamulation", "MR.Wood", "Blade", "WD Hookah", "Alpha",
    "Legend Hookah", "Quasar Arguile", "Deluxe", "Tradi", "LH031 V1 GM", "KZT 05 PRO", "rzg 21 sy",
)

# The storefront's closing passage, second part (DEFAULT_SEO_INTRO.content in
# saas_frontend/src/lib/homepage.ts), word for word: the memory's key.
PASSAGE = (
    '<p>Aradığınız ürüne türüyle ulaşın: <a href="/nargile-takimlari">nargile takımı modelleri ve fiyatları</a>, '
    '<a href="/klasik-takimlar">kahveci nargile takımları</a>, <a href="/luleler">nargile lülesi çeşitleri</a>, '
    '<a href="/komurler">nargile kömürü</a>, <a href="/marpuclar">nargile marpucu</a> ve '
    '<a href="/sipsiler">sipsi çeşitleri</a>.</p>'
    "<p>Evde nargile kullananlar için de, her gün onlarca takımın çalıştığı kafeler için de doğru ürünü bulmak kolay "
    'olmalı. Tüm modelleri tek sayfada karşılaştırmak için <a href="/nargile-takimlari">nargile takımı</a> sayfamıza '
    "göz atabilirsiniz. Bu yüzden ürünlerimizi türlerine ve markalarına göre ayırıyor, her kategoride seçim yaparken "
    "işinize yarayacak bilgileri paylaşıyoruz. Kafe, toptancı ve bayilere özel fiyatlar, hızlı kargo ve orijinal ürün "
    "güvencesiyle ihtiyacınız olan her şey kapınızda.</p>"
)

# Turkish → English, Arabic. Categories by the names they have on /en and /ar.
WORDS: dict[str, tuple[str, str]] = {
    # Menus
    "FIRSAT ÜRÜNLER": ("DEALS", "العروض"),
    "NARGİLE TAKIMLARI": ("HOOKAH SETS", "أطقم الشيشة"),
    # Footer: the article by its own title, the terms as the footer names them elsewhere
    "Nargile Lülesi Nedir? Çeşitleri ve Seçim Rehberi": (
        "What is a hookah bowl, and what types are there?",
        "راس الأركيلة (رأس الشيشة): ما هو وما أنواعه؟",
    ),
    "İptal, İade ve Değişim Koşulları": (
        "Cancellation, Return and Exchange Policy",
        "شروط الإلغاء والإرجاع والاستبدال",
    ),
    # The bowls row
    "Phunnel & Killer": ("Phunnel & Killer", "Phunnel وKiller"),
    # Görsel Vitrin. A text is centred on the point the admin gave it, so one much longer than the Turkish
    # runs off its photo: the English is kept as short ("Games & Entertainment" was cut on /en).
    "Oyun & Eğlence": ("Games & Fun", "ألعاب وتسلية"),
    "Şansınız Bol Olsun": ("Good Luck", "حظًا سعيدًا"),
    "4733 Sayılı Kanuna Göre Bitki Yapraklarından Üretilmiştir.": (
        "Made from plant leaves in accordance with Law No. 4733.",
        "مصنوع من أوراق نباتية وفقًا للقانون رقم 4733.",
    ),
    "Naimi nargile marpuçları": ("Naimi hookah hoses", "ليّ شيشة Naimi"),
    "Naimi Nargile Marpuçları": ("Naimi Hookah Hoses", "ليّ شيشة Naimi"),
    # Görsel Vitrin 2
    "Çantalı Nargile Takımları": ("Travel Hookah Sets", "شيشة مع حقيبة حمل"),
    "Gurmelerin tercihi, nargilenin ta kendisi!": (
        "The true connoisseur's hookah!",
        "اختيار الذوّاقة: الشيشة الحقيقية!",
    ),
    "Masaüstü Nargile Takımları": ("Tabletop Hookah Sets", "أطقم شيشة طاولة صغيرة"),
    # Görsel Vitrin 3
    "Elektrikli nargile kömürü yakıcı": ("Electric hookah charcoal burner", "موقد كهربائي لفحم الشيشة"),
    "Tüm modeller Peşin fiyatına 3 taksit": (
        "3 interest-free instalments",
        "3 أقساط بسعر الدفع النقدي لكل الموديلات",
    ),
    "Elektrikli Ocaklar": ("Electric Burners", "مواقد كهربائية"),
    "Köz Tavaları": ("Coal Pans", "صحون الفحم"),
    "Kafeler için profesyonel çözümler": ("Professional solutions for cafés", "حلول احترافية للمقاهي"),
    "Nargile ruzgarligi": ("Hookah wind cover", "غطاء رياح للشيشة"),
    "Rüzgarlıklar": ("Wind Covers", "أغطية الرياح"),
    # Görsel Vitrin 4
    "özel sipsiler": ("premium mouthpieces", "مباسم فاخرة"),
    "ASKILI SİPSİLER": ("LANYARD TIPS", "مباسم بحبل تعليق"),
    "Sipsiniz Hem Güzel, Hem de özel Olsun": (
        "A mouthpiece as beautiful as it is special",
        "مبسم جميل ومميّز في آنٍ واحد",
    ),
    "Bucoco Nargile Kömürü": ("Bucoco Hookah Charcoal", "فحم شيشة Bucoco"),
    "%100 Doğal Hindistan Cevizi Kömürü": ("100% Natural Coconut Charcoal", "فحم جوز هند طبيعي 100%"),
    "Göz Alıcı Tasarım": ("Eye-Catching Design", "تصميم يخطف الأنظار"),
    # Slides, the box beside them, the strip at the top
    "Keşfet": ("Explore", "اكتشف"),
    "Alışverişlerinizde Ayrıcalıklardan Yararlanın": (
        "Enjoy Perks Every Time You Shop",
        "استمتع بالمزايا في كل مشترياتك",
    ),
    "Mutlu Yıllar! Yeni yılda bereket ve bolluk dileriz.": (
        "Happy New Year! We wish you a year of plenty.",
        "سنة جديدة سعيدة! نتمنى لكم عامًا مليئًا بالخير والبركة.",
    ),
    # The closing passage
    PASSAGE: (
        '<p>Find what you need by type: <a href="/nargile-takimlari">hookah sets and prices</a>, '
        '<a href="/klasik-takimlar">classic café hookah sets</a>, <a href="/luleler">hookah bowls</a>, '
        '<a href="/komurler">hookah charcoal</a>, <a href="/marpuclar">hookah hoses</a> and '
        '<a href="/sipsiler">sipsi pipes</a>.</p>'
        "<p>Finding the right product should be easy, whether you use a hookah at home or run a lounge with dozens of "
        'sets working every day. To compare every model on one page, see our <a href="/nargile-takimlari">hookah '
        "sets</a>. That is why we sort our products by type and brand and share, in every category, what helps you "
        "choose. Prices for cafés, wholesalers and dealers, fast shipping and a genuine-product guarantee bring "
        "everything you need to your door.</p>",
        '<p>اعثر على ما تبحث عنه حسب النوع: <a href="/nargile-takimlari">أطقم الشيشة وأسعارها</a>، '
        '<a href="/klasik-takimlar">أطقم شيشة المقاهي الكلاسيكية</a>، <a href="/luleler">رؤوس الشيشة</a>، '
        '<a href="/komurler">فحم الشيشة</a>، <a href="/marpuclar">ليّ الشيشة</a> و'
        '<a href="/sipsiler">السبسي</a>.</p>'
        "<p>يجب أن يكون العثور على المنتج المناسب سهلًا، سواء كنت تستخدم الشيشة في المنزل أو تدير مقهى تعمل فيه عشرات "
        'الأطقم يوميًا. لمقارنة جميع الموديلات في صفحة واحدة، تفضّل بزيارة صفحة <a href="/nargile-takimlari">أطقم '
        "الشيشة</a>. لذلك نصنّف منتجاتنا حسب النوع والماركة، ونشارك في كل فئة ما يساعدك على الاختيار. أسعار خاصة "
        "للمقاهي وتجار الجملة والموزعين، وشحن سريع وضمان المنتج الأصلي، ليصلك كل ما تحتاجه إلى باب منزلك.</p>",
    ),
}

MEMORY = {
    "en": {**{name: name for name in NAMES}, **{tr: en for tr, (en, _) in WORDS.items()}},
    "ar": {**{name: name for name in NAMES}, **{tr: ar for tr, (_, ar) in WORDS.items()}},
}


def _respell(value, words: dict[str, str]):
    """The same document with every text that is one of `words`, whole, in its other spelling."""
    if isinstance(value, str):
        return words.get(value.strip(), value)
    if isinstance(value, list):
        return [_respell(item, words) for item in value]
    if isinstance(value, dict):
        return {key: _respell(item, words) for key, item in value.items()}
    return value


def _read(conn, key: str) -> dict | None:
    raw = conn.execute(sa.text("SELECT data FROM site_content WHERE key = :k"), {"k": key}).scalar()
    return json.loads(raw) if isinstance(raw, str) else raw


def _write(conn, key: str, data: dict) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO site_content (key, data, updated_at) VALUES (:k, CAST(:d AS JSONB), now()) "
            "ON CONFLICT (key) DO UPDATE SET data = EXCLUDED.data, updated_at = now()"
        ),
        {"k": key, "d": json.dumps(data, ensure_ascii=False)},
    )


def _respell_banners(conn, words: dict[str, str]) -> None:
    doc = _read(conn, "homepage")
    if doc:
        fixed = _respell(doc, words)
        if fixed != doc:
            _write(conn, "homepage", fixed)


def upgrade() -> None:
    conn = op.get_bind()
    _respell_banners(conn, SPELLING)

    memory = _read(conn, "homepage_i18n") or {}
    added = False
    for lang, texts in MEMORY.items():
        entries = memory.setdefault(lang, {})
        for source, text in texts.items():
            if not entries.get(source):
                entries[source] = text
                added = True
    if added:
        _write(conn, "homepage_i18n", memory)


def downgrade() -> None:
    conn = op.get_bind()
    _respell_banners(conn, {right: wrong for wrong, right in SPELLING.items()})

    memory = _read(conn, "homepage_i18n")
    if memory:
        for lang, texts in MEMORY.items():
            entries = memory.get(lang) or {}
            for source, text in texts.items():
                if entries.get(source) == text:
                    entries.pop(source)
        _write(conn, "homepage_i18n", memory)
