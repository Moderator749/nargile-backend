"""The shop's legal texts, as first written.

What checkout, the register form and /sozlesmeler show until an admin edits a
text in the panel (``/admin/settings/legal``): a document with no row of its own
in ``legal_documents`` reads as it stands here.

The shop's official details are not written in these texts but marked —
[Firma unvanı], [Vergi dairesi], [Vergi no], [Meslek odası], [KEP], [Adres],
[Telefon], [E-posta] — and the storefront fills them in from the one place they
are kept (saas_frontend/src/lib/company.ts). A text typed in the panel can use
the same marks.
"""

import re

from app.core.rich_text import text_to_html

SHOP_NAME = "Sultan Nargile"

# Who the seller is, line by line, as the law wants it named.
SELLER_LINES = """- Ticaret Ünvanı: [Firma unvanı]
- Vergi Dairesi / VKN: [Vergi dairesi] / [Vergi no]
- Meslek Odası: [Meslek odası]
- KEP Adresi: [KEP]
- Merkez / Tebligat Adresi: [Adres]
- Telefon: [Telefon]
- E-posta: [E-posta]"""

# The framed notice beside the payment step, which the blueprint fixes word for
# word.
PRIVACY_NOTICE_BODY = (
    "Bu siteye üye olurken verdiğiniz ad, soyad, telefon, adres ve e-mail adresiniz başka kişi "
    "yada kuruluşlarla paylaşılmaz. Bu bilgiler sadece Sultan Nargile tarafından sizinle iletişim "
    "için kullanılır. Alışveriş esnasında sepette kredi kartı bilgilerinizi kaydedebilirsiniz. "
    "Yapılan bu kayıt tarafımızdan görülmez, sistem kendi içine kayıt eder."
)

PRIVACY_BODY = f"""## Veri sorumlusu

Kişisel verileriniz, 6698 sayılı Kişisel Verilerin Korunması Kanunu (KVKK) kapsamında veri sorumlusu olan [Firma unvanı] tarafından aşağıdaki esaslara göre işlenir.

{SELLER_LINES}

## İşlenen veriler ve amaçları

Üyelik ve sipariş süreçlerinde ad soyad, telefon, e-posta, teslimat ve fatura adresi, kurumsal müşterilerde vergi dairesi ve vergi numarası bilgilerinizi işliyoruz. Bu veriler yalnızca siparişinizin oluşturulması, kargoya verilmesi, faturalandırılması, iade ve destek taleplerinizin karşılanması ve yasal saklama yükümlülüklerimizin yerine getirilmesi için kullanılır.

## Aktarım

Bilgileriniz başka kişi ya da kuruluşlarla pazarlama amacıyla paylaşılmaz. Teslimatın yapılabilmesi için ad, adres ve telefon bilgileriniz anlaşmalı kargo firmasına; faturalandırma için mali müşavirimize ve yasal olarak yetkili kamu kurumlarına talep hâlinde aktarılır.

## Çerezler ve ziyaret istatistikleri

Sitede kullanılan çerezler ile Google Analytics 4 ve Microsoft Clarity araçları Çerez Politikası'nda açıklanır.

## Kredi kartı bilgileri

Kredi kartı bilgileriniz tarafımızca görülmez ve saklanmaz. Ödeme, anlaşmalı ödeme kuruluşunun altyapısı üzerinden alınır; kart saklama tercihini işaretlemeniz hâlinde kart bilgileri yalnızca ödeme kuruluşunun sisteminde saklanır.

## Haklarınız

KVKK'nın 11. maddesi uyarınca verilerinizin işlenip işlenmediğini öğrenme, düzeltilmesini, silinmesini veya anonimleştirilmesini isteme haklarına sahipsiniz. Taleplerinizi [E-posta] adresine iletebilirsiniz; başvurularınız en geç 30 gün içinde yanıtlanır."""

# The shop's own agreement, word for word the page /bilgi/mesafeli-satis-sozlesmesi
# (saas_frontend/src/lib/content/contract.ts): what a buyer accepts at checkout
# and what the site publishes are one text. Change both together — a test on
# each side holds one digest of it (test_legal_and_consents.py, contract.test.mjs).
DISTANCE_SALES_BODY = """## 1. TARAFLAR

### 1.1. SATICI BİLGİLERİ:

Ticaret Ünvanı: [Firma unvanı]

Vergi Dairesi / VKN: [Vergi dairesi] / [Vergi no]

Meslek Odası: [Meslek odası]

KEP Adresi: [KEP]

Merkez / Tebligat Adresi: [Adres]

Telefon: [Telefon]

E-posta: [E-posta]

### 1.2. ALICI BİLGİLERİ:

Alışveriş sitesine üye olan veya sipariş veren, faturada ve sipariş formunda bilgileri yer alan kişidir. (Sözleşme onaylandığında sistem bu bilgileri otomatik olarak dolduracaktır.)

## 2. SÖZLEŞMENİN KONUSU

İşbu Sözleşme'nin konusu, Alıcı'nın Satıcı'ya ait internet sitesi üzerinden elektronik ortamda siparişini verdiği, nitelikleri ve satış fiyatı belirtilen ürünün satışı ve teslimi ile ilgili olarak 6502 sayılı Tüketicinin Korunması Hakkında Kanun ve Mesafeli Sözleşmeler Yönetmeliği hükümleri uyarınca tarafların hak ve yükümlülüklerinin saptanmasıdır.

## 3. SÖZLEŞME KONUSU ÜRÜN VE ÖDEME BİLGİLERİ

İnternet sitesi üzerinden elektronik ortamda satın alınan ürün/ürünlerin türü, miktarı, marka/modeli, satış bedeli, ödeme şekli ve sipariş sonlandığı itibarındaki bilgileri, Alıcı'nın beyan ettiği fatura ve teslimat adresindeki gibidir. Sistem, bu bilgileri sipariş anında sözleşmeye otomatik olarak yansıtır.

## 4. TESLİMAT, KARGO VE STOK KOŞULLARI

4.1. Siparişler, Alıcı'nın sipariş formunda belirttiği teslimat adresine, en geç 2 iş günü içerisinde kargoya verilmek üzere teslim edilir. Hafta sonuna veya resmi tatillere denk gelen siparişler, takip eden ilk iş günü işleme alınarak kargolanır.

4.2. Mağazamızda ücretsiz kargo alt limiti uygulanmaktadır; güncel limit sepet ve ödeme ekranında gösterilir. Kargonun ücretsiz olmadığı siparişlerde kargo ücreti Alıcı'ya aittir: ürün desisi ve teslimat mesafesine göre Yurtiçi Kargo tarafından alıcı ödemeli olarak teslimatta tahsil edilir ve sipariş tutarına dahil değildir (nakliye ambarı seçilen siparişlerde ambar ücreti, ürün teslim alınırken ambara ödenir). Hangi durumun geçerli olduğu, sipariş verilmeden önce ödeme ekranında ve ön bilgilendirme formunda gösterilir. Alıcı, alışverişi tamamlayarak bu kargo koşullarını kabul etmiş sayılır.

4.3. Sipariş kargoya teslim edildiğinde, Alıcı'nın sistemde kayıtlı olan e-posta veya SMS kanalları üzerinden bilgilendirme yapılır.

4.4. Alıcı'nın adres bilgilerini hatalı/eksik girmesi veya adreste bulunmaması nedeniyle kargonun Satıcı'ya geri dönmesi durumunda; sipariş iptal edilerek ücret iadesi kesintisiz yapılabilir ya da Alıcı'nın talebi doğrultusunda ikinci gönderim alıcı ödemeli kargo ile gerçekleştirilir.

4.5. Sipariş Konusu Ürünün Tedarik İmkânsızlığı (Stok Hatası): Satıcı, sistemsel hatalar, eş zamanlı siparişler veya tedarikçi kaynaklı gecikmeler nedeniyle sipariş konusu ürünün stokta bulunmadığını/tedarik edilemeyeceğini fark ederse; bu durumu öğrendiği tarihten itibaren en geç 3 (üç) gün içinde Alıcı'ya yazılı olarak (e-posta/SMS) bildirmekle yükümlüdür. Bu durumda sipariş iptal edilir ve Alıcı'nın ödemiş olduğu toplam tutar en geç 3 (üç) gün içinde kesintisiz olarak Alıcı'nın banka hesabına/kredi kartına iade edilir. Alıcı, stok hatasından kaynaklanan bu iptal işlemi nedeniyle Satıcı'dan herhangi bir ek tazminat veya cezai şart talep edemeyeceğini kabul eder.

## 5. TARAFLARIN HAK VE YÜKÜMLÜLÜKLERİ

5.1. Satıcının Sorumluluğu: Satıcı, sözleşme konusu ürünleri hasar görmeyecek veya kırılmayacak şekilde itina ve özenle paketleyerek Alıcı'ya sağlam bir şekilde ulaştırmayı garanti eder.

5.2. Alıcının Sorumluluğu (Hasar Tespiti): Alıcı, kargo teslimatı sırasında ürünü kontrol etmekle yükümlüdür. Üründe açıkça görülebilen bir hasar, kırık veya ezilme bulunması halinde, Alıcı kargo görevlisine mutlaka "Hasar Tespit Tutanağı" tutturmak zorundadır. Tutanak tutulmayan durumlarda sorumluluk Alıcı'ya geçer.

5.3. Gizli Hasar Durumu: Teslimat sırasında fark edilemeyen ancak paket açıldığında görülen gizli hasar/kırık durumlarında; Alıcı hasarın fotoğraf ve video gibi görsel kanıtlarını teslim tarihinden itibaren en geç 3 gün içinde Satıcı'ya yazılı olarak (e-posta veya destek talebi) bildirmekle yükümlüdür. Bu sürenin aşılması halinde, hasarın teslimattan sonra oluştuğu kabul edilir.

5.4. İade ve Değişimlerde Paketleme Özeni: Alıcı, yasal hakları kapsamında yapacağı iade veya değişim gönderilerinde; ürünü orijinal kutusuyla, hasar görmeyecek ve kırılmayacak şekilde özenle paketleyerek Satıcı'ya sağlam bir şekilde ulaştırmakle yükümlüdür. Alıcı'nın özensiz paketlemesi nedeniyle yolda hasar gören, kırılan ve yeniden satılabilirlik özelliğini yitiren ürünlerin sorumluluğu Alıcı'ya ait olup, bu tür ürünlerin iadesi kabul edilmez.

### 5.5. Değişim Taleplerinde Kargo Ücreti ve Koşulları:

- 5.5.1. Değişim Koşulları: Alıcı'nın teslim aldığı ürünü renk, model veya çeşit bazında değiştirmek istemesi durumunda; ürünün teslim tarihinden itibaren en geç 30 (otuz) gün içinde kullanılmamış, hasar görmemiş, hijyenik koruma ambalajı/jelatini açılmamış ve yeniden satılabilirlik özelliğini yitirmemiş olması şartıyla değişim süreci başlatılabilir. Değişim taleplerinin değerlendirilmesi, onaylanması ve işleme alınması hususunda nihai karar ve inisiyatif tamamen Mağazaya (Satıcı'ya) aittir.
- 5.5.2. Değişimlerde Kargo ve Paketleme Sorumluluğu: Mağaza tarafından onaylanan değişim işlemlerine ait gidiş-dönüş kargo bedeli tamamen Alıcı'ya aittir. Değişimi talep edilen ürünün orijinal kutusu, faturası ve tüm aksesuarları ile birlikte, taşıma esnasında hasar görmeyecek şekilde eksiksiz ve sağlam olarak Satıcı'ya ulaştırılması sorumluluğu tamamen Alıcı'ya aittir. Özensiz paketleme nedeniyle hasarlı, eksik veya Mağaza onayı olmaksızın gönderilen ürünlerin değişim talebi kabul edilmeyecektir.

## 6. CAYMA HAKKI

6.1. Alıcı; ürünün kendisine veya gösterdiği adresteki kişi/kuruluşa teslim tarihinden itibaren 14 (ondört) gün içinde, hiçbir gerekçe göstermeksizin ve cezai şart ödemeksizin sözleşmeden cayma hakkına sahiptir.

6.2. Cayma hakkının kullanılması için bu 14 günlük süre içinde Satıcı'ya faks, e-posta veya internet sitesindeki destek/iade talebi üzerinden yazılı bildirimde bulunulması ve ürünün "7. Cayma Hakkı Kullanılamayacak Ürünler" hükümleri çerçevesinde kullanılmamış olması şarttır.

6.3. Cayma hakkı kapsamında iade edilecek ürünlerin kargo ücreti Satıcı'ya aittir. Alıcı, ürünü ancak Satıcı'nın ön bilgilendirme formunda belirttiği anlaşmalı kargo firması ile geri göndermekle yükümlüdür. Farklı bir kargo firması ile gönderilen iadelerin kargo ücreti Alıcı tarafından karşılanır.

6.4.Bireysel Siparişlerde Fatura İbrazı: Alıcı, cayma hakkı kapsamında iade edeceği ürünü, teslim aldığı orijinal faturası (veya e-arşiv faturası) ile birlikte geri göndermekle yükümlüdür. Vergi Usul Kanunu uyarınca, muhasebesel süreçlerin tamamlanabilmesi için varsa fatura üzerindeki açıklama bölümü Alıcı tarafından doldurulmalı ve imzalanmalıdır.

6.5. Kurumsal Siparişlerde İade Faturası Zorunluluğu: İade edilmek istenen ürünün faturası bir kurum/şirket adına (Kurumsal Fatura) düzenlenmiş ise, Alıcı ürünü iade ederken ilgili kurum tarafından düzenlenen "İADE FATURASI" ile birlikte göndermek zorundadır. Faturası kurumlar adına düzenlenen sipariş iadeleri, yasal "İade Faturası" kesilmediği takdirde tamamlanamaz ve ücret iadesi gerçekleştirilemez

## 7. CAYMA HAKKI KULLANILAMAYACAK ÜRÜNLER (HİJYEN VE KULLANIM İSTİSNASI)

7.1. Mesafeli Sözleşmeler Yönetmeliği’nin 15/1-ç maddesi uyarınca; tesliminden sonra ambalaj, bant, mühür, paket gibi koruyucu unsurları açılmış olan ve iadesi sağlık ve hijyen açısından uygun olmayan ürünlerde cayma hakkı kullanılamaz.

7.2. Nargile Takımlarına Özel Hüküm: Satışı yapılan nargile takımları, lüleler, marpuçlar ve sipsiler kişisel kullanım içeren ürünler kapsamındadır. Bu ürünlerin cayma hakkı dahilinde iade alınabilmesi için:

- Ürünlerin hiçbir şekilde kullanılmamış (içine su doldurulmamış, tütün konulmamış, duman/kömür teması olmamış) olması,
- Varsa marpuç, ağızlık (sipsi) veya diğer aparatların koruyucu ambalaj, jelatin, bant veya mühürlerinin açılmamış/bozulmamış olması zorunludur.

7.3. Deneme amacıyla dahi olsa tütün veya su ile temas etmiş, kullanıldığı tespit edilen ya da hijyenik koruyucu ambalajı açılmış olan nargile takımı ve aparatlarının iadesi sağlık ve hijyen kuralları gereği kesinlikle kabul edilmeyecektir.

## 8. UYUŞMAZLIKLARIN ÇÖZÜMÜ VE YETKİLİ MAHKEME

İşbu Sözleşme'nin uygulanmasında, Ticaret Bakanlığı tarafından her yıl ilan edilen değere kadar Alıcı'nın mal veya hizmeti satın aldığı veya ikametgahının bulunduğu yerdeki Tüketici Hakem Heyetleri ile Tüketici Mahkemeleri yetkilidir.

## 9. YÜRÜRLÜK

Alıcı, internet sitesi üzerinden siparişini tamamladığında ve ödeme aşamasına geçtiğinde işbu Sözleşme'nin tüm şartlarını okuduğunu ve kabul ettiğini beyan etmiş sayılır. Satıcı, siparişin onaylanmasıyla birlikte bu sözleşmeyi Alıcı'nın kalıcı veri saklayıcısına (e-posta adresine) iletmekle yükümlüdür."""

TERMS_BODY = f"""## Siteyi kullanma koşulları

Bu siteyi kullanarak, aşağıdaki kuralları kabul etmiş olursunuz. Sitede yer alan metin, görsel ve ürün fotoğraflarının tamamı SATICI'ya ([Firma unvanı]) aittir; izinsiz kopyalanamaz ve başka bir mecrada yayımlanamaz.

## Üyelik

Üyelik bilgilerinizin doğru ve güncel olmasından siz sorumlusunuz. Hesabınızın ve şifrenizin güvenliği sizin sorumluluğunuzdadır; hesabınızla verilen siparişler size ait kabul edilir. Gerçeğe aykırı bilgiyle açılan hesaplar kapatılabilir.

## Yaş sınırı ve kullanım

Sitede satılan nargile ve tütün ürünleriyle ilgili malzemeler 18 yaşından küçüklere satılmaz. Siparişinizi vererek 18 yaşından büyük olduğunuzu beyan etmiş olursunuz. Ürünler kullanım amacına uygun kullanılmalıdır; hatalı kullanımdan doğan zararlardan SATICI sorumlu tutulamaz.

## Fiyatlar ve stok

Fiyatlara KDV dâhildir. Fiyatlar ve kampanyalar önceden haber verilmeksizin değiştirilebilir; sipariş anında sepette gösterilen fiyat geçerlidir. Stokta bulunmayan bir ürünün siparişi iptal edilir ve ödeme iade edilir.

## Kurumsal (B2B) hesaplar

Kafe, restoran ve tütün mamulü satış noktaları için açılan hesaplarda fiyatlar, onaylanan fiyat listesine göre hesaplanır. Bu hesaplarda bireysel müşterilere tanımlı Sultan Puan, ciro ve havale indirimleri uygulanmaz ve ücretsiz kargo koşulları geçerli değildir.

## Satıcı bilgileri ve iletişim

{SELLER_LINES}"""

# What the site keeps in the visitor's browser and which tools measure its use, as
# the storefront's code has it: lib/consent and components/analytics (GA4, Clarity),
# lib/cartHint and lib/auth (the two cookies), lib/viewBeacon (the shop's own
# counter), lib/gaEvents. Change the text when one of those changes.
COOKIES_BODY = f"""## Kısaca

Bu site, çalışması için gereken çerezleri ve tarayıcı kayıtlarını kullanır. Sitenin nasıl kullanıldığını ölçmek için ayrıca Google Analytics 4 (GA4) ve Microsoft Clarity araçlarından yararlanırız.

Bu iki aracın çerezleri yalnızca çerez bildiriminde "Tümünü Kabul Et" seçeneğini seçerseniz kullanılır. Henüz seçim yapmadıysanız veya "Yalnızca Gerekli Çerezler" seçeneğini seçtiyseniz kullanılmaz.

## Gerekli çerezler ve tarayıcı kayıtları

Aşağıdakiler sitenin çalışması için gerekir:

- nm_cart çerezi: sepetinizde ürün olup olmadığını belirtir. Hangi ürünler olduğunu içermez, 30 gün saklanır.
- nm_auth çerezi: giriş yapmış olduğunuzu belirtir. Kimlik bilgisi içermez, 30 gün saklanır.
- Tarayıcınızın yerel deposu: sepetinizdeki ürünler, oturum bilginiz, görünüm tercihleriniz (açık/koyu tema, para birimi, kategori sütunu, ürün listesinin görünümü), kapattığınız duyurular, çerez tercihiniz ve bir siparişin istatistiklerde iki kez sayılmasını önleyen işaret.
- Tarayıcınızın oturum deposu: siteye bir kampanya bağlantısıyla geldiyseniz o bağlantının etiketi ve verdiğiniz siparişin ürün listesi. Sekmeyi kapattığınızda silinir.

## Google Analytics 4 (GA4)

GA4, Google'ın ziyaret istatistiği aracıdır. Görüntülenen sayfaları, sepete eklenen ürünleri ve tamamlanan siparişleri (sipariş numarası, ürünler, tutar); cihaz ve tarayıcı türü ile yaklaşık konum bilgisiyle birlikte ölçer. Adınızı, e-posta adresinizi, telefonunuzu veya adresinizi GA4'e göndermeyiz.

- "Tümünü Kabul Et" seçeneğini seçerseniz: _ga ve adı _ga_ ile başlayan çerezler yerleştirilir. Aynı tarayıcıyı sonraki ziyaretlerde tanımaya yararlar ve en fazla 2 yıl saklanırlar.
- Seçim yapmadıysanız veya "Yalnızca Gerekli Çerezler" seçeneğini seçtiyseniz: GA4 çerez yerleştirmez ve okumaz. Google'a yalnızca çerezsiz ölçüm sinyalleri gider: görüntülenen sayfa, ziyaret zamanı, tarayıcı bilgisi, geldiğiniz sayfa ve onay durumunuz gibi.

Google'ın açıklamasına göre GA4, IP adreslerini kaydetmez ve saklamaz.

## Microsoft Clarity

Clarity, Microsoft'un kullanım analizi aracıdır. Hangi bölümlere tıklandığını ve sayfanın ne kadar kaydırıldığını gösteren ısı haritaları ile oturum kayıtları oluşturur. Formlara yazdıklarınız bu kayıtlarda gizlenir.

- Clarity yalnızca "Tümünü Kabul Et" seçeneğini seçerseniz yüklenir; öncesinde hiç çalışmaz.
- Kullandığı çerezler: _clck ve _clsk (bu siteye ait); CLID, ANONCHK, MR, MUID ve SM (Microsoft'a ait).
- Microsoft'un açıklamasına göre oturum kayıtları 30 gün, ısı haritaları en fazla 9 ay saklanır.

## "Tümünü Kabul Et" neyi kapsar?

Bu seçenek, ölçüm çerezleriyle birlikte Google'a ve Microsoft'a reklam amaçlı depolama ve kullanım izinlerini de verir. "Yalnızca Gerekli Çerezler" seçeneğinde bu izinlerin tümü kapalı kalır.

## Kendi sayfa sayacımız

Hangi sayfaların ilgi gördüğünü anlamak için kendi sunucumuzda çalışan basit bir sayaç kullanırız. Sayaç çerez kullanmaz, cihazınızda bir şey saklamaz ve kim olduğunuzu kaydetmez; yalnızca sayfaların günlük görüntülenme sayısını tutar. "Yalnızca Gerekli Çerezler" seçeneğini seçtiğinizde sayaç da çalışmaz.

## Üçüncü taraf içerikler

- Ürün videoları, YouTube'un gelişmiş gizlilik modu (youtube-nocookie.com) ile ve yalnızca oynat düğmesine bastığınızda yüklenir.
- Mağaza sayfalarındaki harita, yalnızca "Haritayı Göster" düğmesine bastığınızda Google Haritalar'dan yüklenir.
- Kartla ödemede ödeme sayfası PayTR tarafından açılır; o sayfada PayTR'nin kendi çerez kuralları geçerlidir.

## Yurt dışına aktarım

Google ve Microsoft, bu araçlarla toplanan verileri yurt dışındaki sunucularında işleyebilir.

## Tercihinizi değiştirme

Seçiminizi, sayfanın altındaki "Çerez Tercihleri" bağlantısından istediğiniz zaman değiştirebilirsiniz. Onayınızı geri aldığınızda GA4 çerezleri silinir ve Clarity kaydı durur.

Tarayıcınızın ayarlarından bu siteye ait tüm verileri de silebilirsiniz. Bu durumda sepetiniz ve tercihleriniz sıfırlanır, oturumunuz kapanır.

## Veri sorumlusu ve iletişim

{SELLER_LINES}"""


def _html(text: str) -> str:
    """The texts above as the panel's editor would store them: "## " and "### "
    headings, runs of "- " lines as lists, the rest paragraphs."""
    out = []
    for block in re.split(r"\n\s*\n", text):
        lines = block.strip().split("\n")
        # The escaping, and "## ", are text_to_html's own.
        if all(line.startswith("- ") for line in lines):
            items = (text_to_html(line[2:]) for line in lines)
            out.append(f"<ul>{''.join(item.replace('<p>', '<li>').replace('</p>', '</li>') for item in items)}</ul>")
        elif block.startswith("### "):
            out.append(text_to_html(block[1:]).replace("h2>", "h3>"))
        else:
            out.append(text_to_html(block))
    return "".join(out)


# key -> (title, body). The order is the order the panel lists them in.
# Written above in a plain format (see _html) because that is easier to read here;
# served as the editor's HTML, like an edited text.
DEFAULT_LEGAL: dict[str, tuple[str, str]] = {
    key: (title, _html(body))
    for key, (title, body) in {
        "PRIVACY_NOTICE": ("Sepet Gizlilik Bilgilendirmesi", PRIVACY_NOTICE_BODY),
        "PRIVACY": ("KVKK Aydınlatma Metni", PRIVACY_BODY),
        "DISTANCE_SALES": ("Mesafeli Satış Sözleşmesi", DISTANCE_SALES_BODY),
        "TERMS": ("Şartlar ve Kurallar Sözleşmesi", TERMS_BODY),
        "COOKIES": ("Çerez Politikası", COOKIES_BODY),
    }.items()
}
