"""Curated multilingual labels for form fields, entities and web-task words.

Why: a site's "Von", "出発地" or "कहाँ से" must map to the same canonical name
as "From", two devices must mint the same name, and the no-model fallback must
still cross languages. For grounding UI elements, off-the-shelf sentence
encoders add little over lexical matching of visible labels (arXiv 2608.21794),
so these exact labels carry the cross-language matches that a similarity score
cannot be trusted with. A label with two meanings ("from": origin or sender)
maps to none on its own.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

from ..schema import CANONICAL_NAMES, canonical_entity, canonical_name, normalize_label
from .text import fold

_FIELDS: dict[str, str] = {
    "origin": "from|departure city|departure airport|departure station|from station|departing station|departing from|leaving from|flying from|origin|starting point|"
              "von|abflughafen|abflugort|abfahrtsort|de|ville de départ|départ de|lieu de départ|desde|origen|"
              "ciudad de origen|ciudad de salida|aeropuerto de salida|da|partenza da|città di partenza|origem|de onde|"
              "van|vertrekpunt|कहाँ से|प्रस्थान शहर|से|出発地|出発空港|出发地|出发城市|始发地|출발지",
    "destination": "to|destination|going to|flying to|arrival city|arrival airport|arrival station|to station|nach|zielort|zielflughafen|à|vers|"
                   "ville d'arrivée|destino|a dónde|ciudad de destino|para onde|destinazione|bestemming|naar|कहाँ तक|"
                   "गंतव्य|तक|目的地|到着地|到达城市|目的城市|도착지",
    "depart_on": "departure date|depart date|outbound|outbound date|departing|departure|depart|leave on|abreisedatum|"
                 "hinflug|hinflugdatum|abflugdatum|date de départ|aller|fecha de ida|fecha de salida|ida|data de ida|"
                 "data di partenza|andata|vertrekdatum|जाने की तारीख|प्रस्थान तिथि|出発日|往路|出发日期|去程日期|가는 날",
    "return_on": "return date|return|returning|inbound date|rückflug|rückflugdatum|rückreise|date de retour|retour|"
                 "fecha de regreso|fecha de vuelta|vuelta|data de volta|volta|data di ritorno|ritorno|terugreis|"
                 "वापसी|वापसी की तारीख|帰国日|復路|返程日期|返程|오는 날",
    "date": "date|datum|fecha|data|तारीख|दिनांक|日付|利用日|日期|날짜",
    "check_in": "check-in|checkin|check in|check-in date|anreise|anreisedatum|date d'arrivée|fecha de entrada|"
                "data de entrada|data di arrivo|चेक इन|चेक-इन|チェックイン|入住日期|入住|체크인",
    "check_out": "check-out|checkout date|check out date|abreise|date de départ de l'hôtel|fecha de salida del hotel|"
                 "data de saída|data di partenza hotel|चेक आउट|चेक-आउट|チェックアウト|退房日期|离店日期|체크아웃",
    "time": "time|uhrzeit|heure|hora|orario|ora|समय|時間|时间|시간",
    "adults": "adults|number of adults|erwachsene|adultes|adultos|adulti|volwassenen|वयस्क|大人|大人の人数|成人|성인",
    "children": "children|kids|number of children|kinder|enfants|niños|bambini|crianças|kinderen|बच्चे|子供|子ども|儿童|어린이",
    "infants": "infants|babies|säuglinge|bébés|bebés|neonati",
    "rooms": "rooms|number of rooms|zimmer|anzahl zimmer|chambres|habitaciones|camere|quartos|kamers|कमरे|部屋数|房间数|객실 수",
    "nights": "nights|number of nights|nächte|nuits|noches|notti|noites|रातें|泊数|晚数",
    "covers": "guests|number of guests|party size|people|personen|anzahl personen|personnes|nombre de personnes|"
              "personas|número de personas|persone|pessoas|लोग|अतिथि|人数|ご利用人数|就餐人数|인원",
    "email": "email|e-mail|email address|e-mail address|e-mail-adresse|adresse e-mail|courriel|correo|"
             "correo electrónico|indirizzo email|endereço de e-mail|e-mailadres|ईमेल|ई-मेल|ईमेल पता|メール|"
             "メールアドレス|邮箱|电子邮件|电子邮箱|이메일",
    "phone": "phone|phone number|telephone|mobile|mobile number|contact number|telefon|telefonnummer|handynummer|"
             "téléphone|numéro de téléphone|portable|teléfono|número de teléfono|móvil|telefono|cellulare|"
             "telefone|celular|telefoonnummer|फ़ोन|फोन नंबर|मोबाइल नंबर|電話番号|携帯番号|电话|电话号码|手机号|전화번호",
    "first_name": "first name|given name|forename|vorname|prénom|nombre de pila|primeiro nome|voornaam|पहला नाम|名|名字|이름",
    "last_name": "last name|surname|family name|nachname|familienname|nom de famille|apellido|apellidos|cognome|"
                 "sobrenome|achternaam|उपनाम|अंतिम नाम|姓|성",
    "person_name": "name|full name|your name|vollständiger name|ihr name|nom complet|votre nom|nombre completo|"
                   "nome completo|nome e cognome|volledige naam|पूरा नाम|नाम|氏名|お名前|姓名|성명",
    "address": "address|street address|delivery address|shipping address|adresse|anschrift|straße|straße und hausnummer|"
               "adresse de livraison|dirección|dirección de envío|indirizzo|endereço|adres|पता|住所|地址|详细地址|주소",
    "postal_code": "zip|zip code|postcode|postal code|plz|postleitzahl|code postal|código postal|cap|cep|पिन कोड|"
                   "पिनकोड|郵便番号|邮政编码|邮编|우편번호",
    "city": "city|town|ort|stadt|wohnort|ville|ciudad|città|cidade|plaats|woonplaats|शहर|市区町村|城市|도시",
    "country": "country|land|pays|país|paese|देश|国|国家|나라",
    "quantity": "quantity|qty|menge|anzahl|stückzahl|quantité|cantidad|quantità|quantidade|aantal|मात्रा|数量|수량",
    "price": "price|preis|prix|precio|prezzo|preço|prijs|कीमत|मूल्य|価格|値段|价格|가격",
    "total": "total|total price|gesamt|gesamtbetrag|summe|montant total|importe total|totale|totaal|कुल|合計|总计|합계",
    "currency": "currency|währung|devise|moneda|valuta|moeda|मुद्रा|通貨|币种|통화",
    "message": "message|your message|nachricht|ihre nachricht|votre message|mensaje|messaggio|mensagem|bericht|"
               "संदेश|メッセージ|お問い合わせ内容|留言|消息|메시지",
    "subject": "subject|betreff|objet|asunto|oggetto|assunto|onderwerp|विषय|件名|主题|제목",
    "query": "search|search term|keyword|suche|suchen|rechercher|recherche|buscar|búsqueda|cerca|pesquisar|zoeken|"
             "खोज|खोजें|検索|キーワード|搜索|关键词|검색",
    "username": "username|user name|benutzername|nom d'utilisateur|usuario|nombre de usuario|nome utente|"
                "nome de usuário|उपयोगकर्ता नाम|ユーザー名|用户名|사용자 이름",
    "password": "password|passwort|kennwort|mot de passe|contraseña|senha|wachtwoord|पासवर्ड|パスワード|密码|비밀번호",
    "sort": "sort|sort by|order by|sortieren|sortieren nach|trier|trier par|ordenar|ordenar por|ordina per|"
            "क्रमबद्ध करें|並び替え|排序|정렬",
    "sender": "from|sender|absender|expéditeur|remitente|mittente|remetente|भेजने वाला|差出人|发件人|보낸 사람",
    "recipient": "to|recipient|empfänger|destinataire|destinatario|para|destinatário|प्राप्तकर्ता|宛先|收件人|받는 사람",
}
_ENTITIES: dict[str, str] = {
    "Flight": "flug|vol|vuelo|volo|voo|vlucht|उड़ान|फ्लाइट|フライト|航空券|航班|机票|항공편",
    "Invoice": "rechnung|facture|factura|fattura|fatura|factuur|बिल|चालान|請求書|账单|发票|청구서",
    "Order": "bestellung|commande|pedido|ordine|encomenda|bestelling|ऑर्डर|आदेश|注文|订单|주문",
    "Product": "produkt|produit|producto|prodotto|produto|उत्पाद|商品|产品|상품",
    "Reservation": "reservierung|buchung|réservation|reserva|prenotazione|बुकिंग|आरक्षण|予約|预订|예약",
    "Event": "veranstaltung|événement|evento|कार्यक्रम|イベント|活动|행사",
    "EmailMessage": "e-mail|courriel|correo|ईमेल|メール|邮件|이메일",
    "Message": "nachricht|message|mensaje|messaggio|संदेश|メッセージ|消息|메시지",
}
_CONCEPT_WORDS: dict[str, str] = {
    "flight": "flights flug flüge vol vols vuelo vuelos volo voli voo voos vlucht उड़ान फ्लाइट फ़्लाइट フライト 航空券 航班 机票 항공",
    "hotel": "hotels hôtel hôtels hoteles albergo होटल ホテル 宿 酒店 旅馆 호텔",
    "train": "zug züge tren trenes treno treni trem trein ट्रेन रेल 電車 列車 火车 高铁 기차",
    "book": "buchen buche reservieren reserviere réserver réserve reservar reserva prenotare prenota बुक 予約 预订 订 예약",
    "search": "suchen suche chercher cherche buscar busca cercare cerca pesquisar zoeken खोजो खोज ढूंढ 検索 探 搜索 查找 검색",
    "cancel": "stornieren storniere annuler annule cancelar cancela annullare cancele annuleren रद्द キャンセル 取消 취소",
    "order": "bestellung bestellungen commande commandes pedido pedidos ordine ordini ऑर्डर 注文 订单 주문",
    "invoice": "rechnung rechnungen facture factures factura facturas fattura bill bills बिल 請求書 账单 发票 청구",
    "pay": "bezahlen zahlen payer pagar pagare betalen भुगतान 支払 付款 支付 결제",
    "buy": "kaufen kauf acheter comprar comprare kopen खरीद 購入 买 购买 구매",
    "cart": "warenkorb panier carrito carrello carrinho winkelwagen कार्ट カート 购物车 장바구니",
    "price": "preis prix precio prezzo preço prijs कीमत दाम 価格 値段 价格 价钱 가격",
    "weather": "wetter météo meteo clima tiempo weer मौसम 天気 天气 날씨",
    "news": "nachrichten actualités noticias notizie notícias nieuws समाचार खबर ニュース 新闻 뉴스",
    "message": "nachricht mensaje messaggio mensagem bericht संदेश メッセージ 消息 留言 메시지",
    "note": "notiz notizen note nota notas notities नोट ノート メモ 笔记 备忘 메모",
    "balance": "kontostand saldo solde शेष बैलेंस 残高 余额 잔액",
    "status": "stand estado statut stato स्थिति 状況 状态 상태",
    "track": "verfolgen suivre rastrear tracciare ट्रैक 追跡 追踪 查询物流 추적",
    "table": "tisch table mesa tavolo tafel टेबल テーブル 桌 테이블",
    "restaurant": "restaurant restaurante ristorante रेस्तरां レストラン 餐厅 饭店 식당",
    "car": "auto voiture coche carro macchina गाड़ी कार レンタカー 车 租车 렌터카",
    "rent": "mieten louer alquilar noleggiare alugar huren किराया 借り 租 렌트",
    "ticket": "karten tickets billets entradas biglietti ingressos kaartjes टिकट チケット 票 门票 티켓 билеты билет",
    "job": "stelle stellen emploi empleo lavoro emprego vacature नौकरी 求人 仕事 职位 招聘 채용",
    "library": "bibliothek bibliothèque biblioteca पुस्तकालय 図書館 图书馆 도서관",
    "loan": "ausleihe emprunt préstamo prestito empréstimo lening उधार 貸出 借阅 대출",
    "recipe": "rezept recette receta ricetta receita रेसिपी レシピ 食谱 菜谱 레시피",
    "delivery": "lieferung livraison entrega consegna bezorging डिलीवरी 配達 配送 送货 배송",
    "refund": "rückerstattung remboursement reembolso rimborso रिफंड 返金 退款 환불",
    "appointment": "termin rendez-vous cita appuntamento consulta अपॉइंटमेंट 予定 预约 진료",
    "account": "konto compte cuenta conta खाता アカウント 账户 账号 계정",
    "review": "bewertung bewertungen avis reseña recensione avaliação समीक्षा レビュー 评价 评论 리뷰",
    "product": "produkt produit producto prodotto produto उत्पाद 商品 产品 상품",
    "document": "dokument document documento दस्तावेज़ 書類 文档 文件 문서",
    "exchange": "wechselkurs taux cambio câmbio विनिमय 為替 汇率 환율",
    "cheapest": "günstigste billigste moins cher más barato economico barato сhеap дешевые дешёвые सस्ता 最安 便宜 최저가",
    "concert": "konzert konzerte concert concierto concerto कॉन्सर्ट コンサート 演唱会 音乐会 콘서트 концерт",
    "class": "kurs kurse cours clase clases corso lezione aula कक्षा クラス 课程 课 수업",
    "books": "bücher livres libros libri livros boeken किताब पुस्तक 図書 书 책 книга книги",
    "email": "correo courriel mail e-mail ईमेल メール 邮件 이메일 письмо",
    "send": "senden sende enviar envoyer envoie inviare invia भेजो भेजें 送って 发送 보내 отправить",
}
_STRIP = re.compile(r"\s*(?:\*|:|\(.*?\)|\[.*?\]|required|optional)\s*$", re.IGNORECASE)


def _key(label: str) -> str:
    text = unicodedata.normalize("NFKC", label).strip()
    for _ in range(3):
        text = _STRIP.sub("", text).strip()
    return fold(text).replace("’", "'")


def _table(entries: dict[str, str]) -> dict[str, frozenset[str]]:
    out: dict[str, set[str]] = {}
    for name, labels in entries.items():
        for label in labels.split("|"):
            out.setdefault(_key(label), set()).add(name)
    return {k: frozenset(v) for k, v in out.items()}


_FIELD_INDEX = _table(_FIELDS)
_ENTITY_INDEX = _table(_ENTITIES)
_CONCEPT_INDEX: dict[str, str] = {}
for _concept, _words in _CONCEPT_WORDS.items():
    for _word in _words.split():
        _CONCEPT_INDEX.setdefault(fold(_word), _concept)
# Latin, Greek and Cyrillic words match whole; scripts without spaces or with attached particles match inside.
_SPACED = {w for w in _CONCEPT_INDEX if ord(w[0]) < 0x0500}
_SPACED_WORDS = re.compile(rf"(?<!\w)(?:{'|'.join(sorted(map(re.escape, _SPACED), key=len, reverse=True))})(?!\w)")


@lru_cache(maxsize=8_192)
def concepts(label: str) -> frozenset[str]:
    """Every canonical field a label may mean (empty for unknown labels)."""

    key = _key(label)
    if key in _FIELD_INDEX:
        return _FIELD_INDEX[key]
    canonical = canonical_name(normalize_label(label))
    return frozenset({canonical}) if canonical else frozenset()


def field_name(label: str) -> str | None:
    """The one canonical name for a label, or None when unknown or two-fold."""

    canonical = canonical_name(normalize_label(label))
    if canonical:
        return canonical
    found = _FIELD_INDEX.get(_key(label), frozenset()) & CANONICAL_NAMES  # "password" is never a name
    return next(iter(found)) if len(found) == 1 else None


def entity_type(label: str) -> str | None:
    """The canonical entity for a label in any covered language."""

    known = canonical_entity(label)
    if known:
        return known
    found = _ENTITY_INDEX.get(_key(label), frozenset())
    return next(iter(found)) if len(found) == 1 else None


def english_terms(text: str) -> list[str]:
    """English words for the web-task words of other languages found in ``text``."""

    folded = fold(text)
    found = {_CONCEPT_INDEX[m.group()] for m in _SPACED_WORDS.finditer(folded)}
    found |= {concept for word, concept in _CONCEPT_INDEX.items() if word not in _SPACED and word in folded}
    return sorted(found)
