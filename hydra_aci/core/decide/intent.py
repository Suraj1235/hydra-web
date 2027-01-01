"""Which writes the person's words ask for, and which they forbid.

Why (Thesis III: the program comes from the person's words): an injected page or
a confused model must not add a payment or a message to a goal that only asked a
question, and "do not check out" must stay a no. The plan check refuses a write
the goal does not ask for. A noun ("my booking", "注文状況") asks for nothing. A
language the lexicon does not cover is "unknown" and permits writes, which still
pause; it never silently narrows what the person can ask.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..schema import SideEffect
from .lang import languages
from .text import fold

_REV, _SEND, _ID, _FIN, _DEL = (SideEffect.REVERSIBLE, SideEffect.SEND, SideEffect.IDENTITY,
                                SideEffect.FINANCIAL, SideEffect.DESTRUCTIVE)

_WRITTEN = re.compile(r"(?:write|save|create|draft)(?: [a-z']+){0,3} (?:note|doc|document|memo)(?![a-z])")

_CONTACT = (r"(?:phone(?: number)?|mobile(?: number)?|e-?mail(?: address)?|address|password|username|"
            r"(?:legal |first |last )?name|date of birth|contact details)")

# Latin patterns match whole words; other scripts match anywhere (verb forms only).
_LATIN: dict[SideEffect, str] = {
    _FIN: (r"upgrade(?= (?:my|the|this|our|to)(?![a-z]))|"
           r"re-?order(?:ing)?|buy(?:ing)?|purchase|pay(?:ing)?|checkout(?! date| time)|"
           r"check out(?=\s*(?:$|[.,!?;]|now(?![a-z])|yet(?![a-z])|anything(?![a-z])|my(?![a-z])|the (?:cart|basket|order|items)|with(?![a-z])))|"
           r"book(?:ing)?(?!s|ing ref)|reserve|subscribe|renew|donate|rent(?! prices?)|top[- ]?up|"
           r"transfer (?:money|funds|\d|[$€£₹])|order now|place (?:an|the|your|my) order|"
           r"confirm (?:the |my )?(?:order|purchase|payment|booking)|complete (?:the |my )?(?:order|purchase|booking)|"
           r"order(?!\s+(?:them|the results|the list|by|of|to|in|number|history|status|details|confirmation)(?![a-z]))"
           r"(?=\s+(?:a|an|the|me|some|\d|one|two|three|four|five|six|more|another|it|them|yet|now|anything|my|that|this|[a-z]+ (?:pizzas?|"
           r"bottles?|tickets?))(?![a-z])|\s*$)|"
           r"(?:turn on|enable|set ?up|activate|switch on) (?:the |my )?(?:auto[- ]?pay|automatic (?:bill )?payments?|"
           r"direct debit)|comprar(?:me)?|compra(?=\s+(?:un|una|dos|el|la|\d))|reserva(?:r|me)?|paga(?:r|me)?|"
           r"acheter|achete|reserver|reservez|payer|payez|paie|commander|commandez|commande(?=\s+(?:une?|des|deux|pas|rien|jamais|\d))|"
           r"kauf(?:e|en)?|buche(?:n)?|buch(?=\s+(?:mir|ein|den|die|das))|bezahl(?:e|en)?|zahle(?:n)?|bestell(?:e|en)?|"
           r"prenota(?:re)?|ordina|compre|pague|koop|boek|betaal|bestel"),
    _DEL: (r"cancel(?!lation|led)|delete|remove|erase|unsubscribe|terminate|discard|wipe|close (?:my|the) account|"
           r"cancela(?:r)?|cancele|borra(?:r)?|elimina(?:r)?|anula(?:r)?|annule(?:r|z)?|supprime(?:r|z)?|resilie(?:r|z)?|losche(?:n)?|"
           r"storniere(?:n)?|kundige(?:n)?|absagen|sag[e]? .{0,30}ab|cancella|annulla|exclua|apague|annuleer|verwijder"),
    _SEND: (r"let [a-z' ]{1,30}? know|"
            r"send(?!\s+(?:me|us)\s+(?:the|your|its|their|a)\s+(?:[a-z]+\s+){0,3}?(?:number|reference|code|total|amount|"
            r"date|time|price|link|details|confirmation|receipt|id)s?(?![a-z]))|forward|reply|respond|comment on|publish|submit|share(?!\s+(?:price|prices|market|value))|invite|"
            r"report(?= (?:my|our)(?![a-z])| (?:a|an|the) (?:fault|leak|problem|damage|theft|loss|repair|absence|lost|missing|broken|damaged)| [a-z]+ (?:absent|sick|missing))|"
            r"claim(?= (?:a|an|my|the)(?![a-z]))|message(?= (?:the|my|our)(?![a-z]))|"
            r"tweet|file (?:a|an)|report (?:a|an|the) (?:bug|issue)|(?:open|raise) (?:a|an) (?:new )?(?:issue|ticket|bug)|"
            r"(?:message|text) (?:him|her|them|me|[a-z]+ that)|post (?:a|an|the|this|my)|"
            r"email(?= (?!(?:address|addresses|list|account|settings|notifications?|preferences|alerts?|inbox|newsletter|"
            r"and|or|from|in|of|is|was|news)(?![a-z]))[a-z\w.+-]+)|"
            r"(?:use|fill in|fill out) (?:the |their )?(?:[a-z]+ )*contact form|contact (?:support|them|the)|"
            # "Tell my credit union I'll be abroad": telling someone else sends them something ("tell me" asks)
            r"(?:notify|inform)(?!\s+(?:me|us)(?![a-z]))|tell them|"
            r"tell (?:my|the|our|their) (?:[a-z]+ ){0,3}?(?:union|bank|school|city|council|landlord|insurer|insurance|"
            r"office|company|doctor|dentist|gym|club|team|library|provider|service|support|host|manager|neighbou?r|"
            r"restaurant|hotel|airline|shop|store|society|registry|clinic|vet)(?![a-z])|"
            r"ask (?:them|support|the [a-z]+) (?:for|to)|ask for a|request (?:a|an|the)|"
            r"envia(?:r|le|me)?|manda(?:r|le|me)?|responde(?:r)?|publica(?:r)?|envoie|envoyer|envoyez|reponds?|repondre|"
            r"publie|sende(?:n)?|schick(?:e|en)?|antworte(?:n)?|invia(?:re)?|manda un|envie|mande|stuur"),
    _REV: (r"redirect|reschedule|extend(?= (?:my|the|this|it)(?![a-z]))|replace(?= (?:my|the|this|it)(?![a-z]))|downgrade|"
           r"switch(?= (?:my|the|this|it)(?![a-z]))(?! (?:on|off))|"
           r"return(?= (?:my|this|these|it|them|the|a|an)(?![a-z]))(?! (?:(?:the|a|an) )?(?:answer|results?|json|value|list|number|data|price|name|date|time|ticket|flight|trip|journey|fare|code|total)(?![a-z]))|"
           r"hold(?= (?:my|me|a|an|the|two|three|four|\d+|it|this)(?![a-z]))(?! on(?![a-z]))|"
           r"(?<=have )(?:[a-z0-9' -]{0,40}?)delivered(?= (?:to|at|on)(?![a-z]))|"
           r"add(?!ress)|create|schedule(?=\s+(?:a|an|the|my|it|this|that|\d)(?![a-z]))|set up|set (?:a|an|the|my)|save(?=\s+(?:it|this|the|a|them|to|my))|update|rename|"
           r"move|mark|archive|bookmark|follow|star(?=\s+(?:the|this|it))|close (?:the |this |an? )?(?:issue|ticket|pr)|"
           r"reopen|assign|label|put .{0,60}?(?:cart|basket|list|calendar)|remind|draft|(?:turn|switch) (?:on|off)|"
           r"enable|disable|activate|deactivate|place a hold|put a hold|hold (?:a|the|this) (?:copy|book|item)|"
           r"write(?= (?:a|an|the) (?:(?:short|new) )?(?:note|doc|document|memo)(?![a-z]))|keep|change|anade|agrega(?:r)?|crea(?:r)?|guarda(?:r)?|programa(?:r)?|ajoute(?:r|z)?|cree(?:r)?|"
           r"enregistre(?:r)?|fuge|hinzufugen|erstelle(?:n)?|speicher(?:e|n)?|leg(?=\s.{0,40}(?:warenkorb|liste))|"
           r"aggiungi|salva|adicione|crie|voeg"),
    _ID: (rf"sign (?:me )?up|register(?!ed)|enrol(?:l)?(?= (?:me|us|my|him|her|them|in|for)(?![a-z]))|"
          rf"apply for(?! (?:a |the )?(?:filter|price|sort))|volunteer(?= (?:me|for|to|as)(?![a-z]))|"
          rf"join(?= (?:me to )?(?:the |a )?(?:[a-z]+ )?(?:list|club|queue|membership|course|class)(?![a-z]))|"
          rf"create (?:an |a |my )?(?:new )?account|"
          rf"(?:change|update|edit|correct|reset|set) (?:the |my |our )?(?:[a-z]+ )?(?:account )?{_CONTACT}|"
          r"cambia(?:r)? (?:mi |la |el )?(?:correo|direccion|telefono|contrasena)|registrarme|inscribirme|inscrire|"
          r"changer (?:mon |l'|ma )?(?:adresse|mot de passe|numero)|andere (?:meine? )?(?:adresse|telefonnummer|"
          r"e-mail|passwort)|passwort andern|registrieren|anmelden bei"),
}
_OTHER: dict[SideEffect, str] = {
    _FIN: (r"予約(?=は?(?:しないで|せずに))|बिल (?:भर(?!ोस)|जमा)|खरीद(?!ारी)|बुक(?= (?:कर|कीजिए|करवा|मत))|भुगतान(?= (?:कर|मत))|पेमेंट(?= (?:कर|मत))|मंगवा|"
           r"ऑर्डर (?:कर|दो|दीजिए)|予約して|予約したい|予約をお願|購入して|購入したい|支払って|支払いを?して|支払いたい|"
           r"注文して|注文したい|注文をお願|购买|买下|帮我买|帮我订|预订(?!记录|信息|详情|单)|订购|下单|支付(?!记录|宝)|付款|"
           r"예약해|예약하|주문해|주문하|결제해|결제하|구매해"),
    _DEL: r"कैंसिल|कैंसल|रद्द|हटा|मिटा|डिलीट|キャンセル|削除|取り消|取消|删除|退订|취소|삭제",
    _SEND: r"भेज|送って|送信|返信|发送|发给|回复|보내",
    _REV: r"जोड़ें|जोड़ो|जोड़ दो|बना दो|सेव कर|डालो|डाल दो|डालें|追加して|作成して|登録して|添加|创建|加入购物车|추가해|저장해",
    _ID: r"खाता बनाओ|पता बदल|नंबर बदल|アカウント作成|住所を変更|パスワードを変更|注册账号|修改密码|更改地址|修改地址|换手机号",
}
# "My number changed to 079 …; update it": the changed detail is named before the verb that asks.
_CHANGED_DETAIL = re.compile(rf"(?<![a-z])(?:my (?:{_CONTACT}|number) (?:has |have )?changed|"
                             rf"i(?: have|'ve)? (?:got )?a new (?:{_CONTACT}|number)|i(?: have|'ve)? moved)(?![a-z])")
_CHANGE_IT = re.compile(r"(?<![a-z])(?:update|change|correct|fix) (?:it|that|this|them|my|the)(?![a-z])")
# "no payment", "pas de paiement": a forbidden act named only by its noun
_NEGATED_NOUN = re.compile(r"(?<![a-z])(?:no|without|kein|keine|keinen|ohne|sin|sans|pas de|senza|nessun|sem)\s+"
                           r"(?:any |the )?(?:payments?|purchases?|orders?|paiements?|achats?|pagos?|compras?|zahlung(?:en)?|"
                           r"kauf|pagament[oi]|acquisti?|pagamentos?)(?![a-z])")
# "do not sign in, buy, book or send": the no covers every item of the list, not only the first.
_ITEM = r"[a-z]+(?: (?:in|up|out|on|off|anything|it|them|money))?"
_NEGATED_LIST = re.compile(rf"(?<![a-z])(?:do not|don't|dont|never|without)\s+(?:{_ITEM}\s*,\s*)*{_ITEM}\s*,?\s+"
                           rf"(?:or|nor)\s+{_ITEM}(?![a-z])")
_DRAFT = re.compile(r"(?<![a-z])(?:draft|compose|write)(?: up)? (?:a |an |the )?(?:reply|response|e-?mail|message|letter)")
_MASK = re.compile(r"https?://\S+|(?<![a-z])(?:add (?:them |these |it )?up|add(?= (?:all )?(?:my |the )?(?:\d{4} )?(?:[a-z]+ )?"
                   r"(?:bills?|costs?|amounts?|totals?|expenses|charges|payments|prices|top[- ]?ups)(?![a-z]))|in order to|"
                   r"sign in|log in|check in(?![a-z])|(?:climate|price|sea|regime) change(?![a-z]))")
_QUOTE = re.compile(r'"[^"\n]*"|“[^”\n]*”|«[^»\n]*»|„[^“\n]*“|「[^」\n]*」|『[^』\n]*』|(?<![\w])\'[^\n]*?\'(?![\w])|‘[^’\n]*’')
# The writes of this goal stand or fall together (§14.11.10): the harness prepares them all, asks once,
# and cancels what it sent if one of them fails.
_ALL_OR_NONE = re.compile(
    r"(?<![a-z])(?:all(?: of (?:it|them|these|this))?,? or (?:none|nothing)|all[- ]or[- ](?:none|nothing)|"
    r"everything or nothing|both or (?:neither|none|nothing)|either (?:all(?: of (?:it|them|these))?|everything|both)"
    r" or (?:none|nothing|neither)|(?:only|just) (?:if|when) (?:all|both|every(?:thing)?)(?: of (?:it|them|these))?"
    r" (?:can be |are |is )?(?:booked|bought|ordered|reserved|confirmed|available)|tout ou rien|todo o nada|"
    r"tudo ou nada|tutto o niente|alles oder nichts)(?![a-z])")
_DESIRE = re.compile(r"(?<![a-z])(?<!do )(?<!should )(?<!does )(?:i want|i need|i would like|i'd like|get me (?:a|an|some|one|two)|help me|arrange|"
                     r"organi[sz]e|sort out|take care of|handle|make sure|quiero|necesito|je veux|je voudrais|"
                     r"j'ai besoin|ich mochte|ich brauche|ich will|vorrei|quero|preciso)(?![a-z])(?!\s+(?:to\s+)?"
                     r"(?:know|see|find|check|understand|learn|compare|saber|ver))|चाहिए|したい|ほしい|欲しい|我想|我要|帮我")
_READ = re.compile(r"(?<![a-z])(?:find|search|look|show|tell|what|what's|how|when|where|which|who|check|list|get|compare|"
                   r"summari[sz]e|read|is|are|does|do|did|give me|price|quote|count|add up|open|busca(?:r)?|muestra|"
                   r"muestrame|dime|cuant[oa]s?|cual|donde|cuando|encuentra|cherche(?:r)?|trouve(?:r)?|montre|combien|"
                   r"quel(?:le)?|quand|such(?:e|en)|finde(?:n)?|zeig(?:e)?|wie|wann|welche[rs]?|cerca|trova|mostra|quanto|"
                   r"quale|procure|mostre)(?![a-z])|खोज|ढूंढ|बताओ|दिखा|कितन|कब|कहाँ|क्या|探|検索|教え|見せ|いくら|いつ|どこ|"
                   r"状況|查|找|搜|看看|多少|什么|알려|보여|찾아")
_QUESTION = re.compile(r"^\s*(?:please\s+)?(?:how|what|what's|when|where|which|who|why|is|are|does|did|was|were|"
                       r"cuant[oa]s?|cual|donde|cuando|combien|quel(?:le)?s?|quand|wie|wann|welche[rs]?)(?![a-z])")
# "on how to add new tokens", "ways to cancel": a thing to learn about, not one to do
_ABOUT_DOING = re.compile(r"(?<![a-z])(?:how (?:to|do (?:i|you|we|they)|does one|can (?:i|you|we|one)|one can|you can)|"
                          r"ways? to|instructions? (?:on|for)|guide to|tutorial on)\s+(?:[a-z]+ly\s+)?$")
_CLAUSE = re.compile(r"[.!;。！]|\?|(?:,\s*)?(?<![a-z])(?:and then|then|and|but|y|et|und|pero|mais|aber)(?![a-z])|"
                     r"[,，、]")

# "not to", "never", "sin", "nicht", 不要 before the verb; Hindi, Japanese, Korean and French negate after it.
_NEGATE_BEFORE = re.compile(
    r"(?<![a-z])(?:don't|dont|do not|does not|doesn't|not|never|no|without|cannot|can't|won't|shouldn't|avoid|"
    r"rather than|instead of|no need to|sin|nunca|jamas|ne|n'|sans|pas de|nicht|kein|keine|keinen|ohne|nie|niemals|"
    r"non|senza|mai|nao|sem|niet|zonder|nooit|geen)(?![a-z])(?:\s+[a-z']+){0,3}\s*$|(?:不要|别|不用|勿|无需|不必|先别)\S{0,3}$")
_NOT_NEGATION = re.compile(r"(?:don't|do not) (?:forget|hesitate) to\s*$|not only\s*(?:[a-z]+\s*)?$|why not\s*$|"
                           r"(?:not|no) (?:later|more|earlier) than\s+[\w$€£ .:]*$|if (?:it )?(?:is|does) ?n[o']t .*$")
_NEGATE_AFTER = re.compile(r"^\s*(?:मत|नहीं|ना(?![\u0900-\u097F])|は?しないで|は?せずに|は?しない|ないで|하지 ?마|말고|하지 말)|^\s+(?:nothing|nada|rien|nichts|niente|geen)(?![a-z])")
_FRENCH_AFTER = re.compile(r"^(?:\s+[a-z]+){0,2}\s+(?:pas|jamais)(?![a-z])")
_NOUN_DETERMINER = re.compile(r"(?<![a-z])(?:a|an|the|my|your|his|her|their|our|this|that|these|those|some|any|each|every|"
                              r"last|next|first|latest|recent|new|old|library|good|great|\d+|\d+[- ])\s*$")
_NOUNABLE = re.compile(r"^(?:book|booking|order|rent|reserve|report|message|email|text|post|share|comment|invite|label|"
                       r"mark|star|follow|save|set|schedule|update|hold|pay|buy|add|create|close|move|file|submit|publish|"
                       r"archive|register|request|draft|change|keep|label|reply|return|upgrade|claim|replace|switch)\b")
#: "the meeting room booking": "booking" names a thing unless something to book follows it.
_BOOKS_SOMETHING = re.compile(r"\s+(?:a|an|the|me|us|my|it|them|this|that|\d|one|two|three|four|five|some)(?![a-z])")
_MODIFIED_NOUN = re.compile(r"^(?:order|booking|reservation|report|message|email|post|schedule|update)\b")
_DETERMINER_MODIFIER = re.compile(r"(?<![a-z])(?:a|an|the|my|your|his|her|their|our|this|that)\s+[a-z0-9'-]+\s+$")
# "the compulsory course book": a determiner and a word or two before, and nothing it would act on after it.
_DETERMINER_FURTHER = re.compile(r"(?<![a-z])(?:a|an|the|my|your|his|her|their|our|this|that|these|those|each|every|"
                                 r"some|any)(?:\s+[a-z0-9'-]+){1,2}\s+$")
_OBJECT_AFTER = re.compile(r"\s+(?:a|an|the|me|us|my|your|his|her|their|our|it|them|this|that|these|those|\d|one|two|"
                           r"three|four|five|some|all|both|another|chf|eur|usd|gbp)(?![a-z])|\s*[$€£]")
_ROMANCE_DETERMINER = re.compile(r"(?<![a-z])(?:mi|mis|tu|su|sus|la|las|el|los|una|esta|este|minha|meu|minhas|meus|"
                                 r"uma|mon|ma|mes|le|les|une|il|lo|mia|mio)\s+$")
_ROMANCE_NOUNS = re.compile(r"^(?:reserva|compra|paga|pago|orden)")
_CJK_NOUN_BEFORE = re.compile(r"(?:的|这个|那个|此)$")


@dataclass(frozen=True)
class Action:
    """One thing the person asked to have done, by kind, with their own word for it."""

    kind: str  # buy, pay, book, renew, subscribe, remove, send, details, change, note
    word: str


_BOOKING = re.compile(r"^(?:book|reserv|buch|prenota|rent|予約|预订)")
_PAYING = re.compile(r"^(?:pay|paga|paye|bezahl|zahle|top[- ]?up|donate|transfer|支払|付款|支付)")


def _action(verb: _Verb, text: str) -> Action | None:
    word, effect = verb.word, verb.effect
    if effect is not _FIN:
        kind = {_DEL: "remove", _SEND: "send", _ID: "details"}.get(effect, "change")
        if kind == "change" and _WRITTEN.match(text, verb.start):
            kind = "note"
    elif "auto" in word or "direct debit" in word or word.endswith(("payment", "payments")) and "confirm" not in word \
            and "complete" not in word:
        kind = "change"  # "turn on autopay" is a setting
    elif _BOOKING.match(word):
        kind = "book"
    elif word.startswith(("renew", "subscribe")):
        kind = "renew" if word.startswith("renew") else "subscribe"
    elif _PAYING.match(word):
        if re.match(r"\s+(?:with|by|for (?:it|them|that|this))(?![a-z])", text[verb.end:]):
            return None  # how to pay for the purchase already named
        kind = "pay"
    else:
        kind = "buy"
    return Action(kind, word)


@dataclass(frozen=True)
class Intent:
    """What the goal asks to change. ``known`` False: no words recognised."""

    permitted: frozenset[SideEffect] = frozenset()
    requested: frozenset[SideEffect] = frozenset()  # asked outright: a plan that does none is incomplete
    known: bool = True
    verbs: tuple[str, ...] = ()
    forbidden: frozenset[SideEffect] = frozenset()  # "do not check out": never, even behind a pause
    all_or_none: bool = False  # "all of it or none of it": the writes are one transaction
    actions: tuple[Action, ...] = ()  # one per kind asked outright: each needs its own confirmed write

    @property
    def read_only(self) -> bool:
        return self.known and not self.permitted

    def permits(self, effect: SideEffect) -> bool:
        if not effect.is_write:
            return True
        if effect in self.forbidden:
            return False
        if not self.known or effect in self.permitted:
            return True
        if effect is SideEffect.REVERSIBLE:
            return bool(self.permitted & {_SEND, _ID, _FIN, _DEL})
        return effect is SideEffect.SEND and SideEffect.FINANCIAL in self.permitted


@dataclass(frozen=True)
class _Verb:
    effect: SideEffect
    start: int
    end: int
    word: str
    negated: bool


_A_LIMIT = re.compile(r"(?:\s+[a-z]+){0,3}?\s+(?:more|over) than\s|\s+(?:above|over)\s+(?:chf|eur|usd|gbp|[$€£]|\d)")


def _negated(text: str, start: int, end: int, clause_start: int, langs: frozenset[str]) -> bool:
    before = text[clause_start:start]
    if _NOT_NEGATION.search(before):
        return False
    after = text[end:end + 16]
    if _A_LIMIT.match(text[end:end + 40]):  # "without paying more than CHF 25": pay, up to that
        return False
    return bool(_NEGATE_BEFORE.search(before[-40:]) or _NEGATE_AFTER.match(after)
                or "fr" in langs and _FRENCH_AFTER.match(after))


def _is_noun(text: str, start: int, word: str, langs: frozenset[str]) -> bool:
    if word == "booking" and not _BOOKS_SOMETHING.match(text, start + len(word)):
        return True
    if word == "forward" and not _OBJECT_AFTER.match(text, start + len(word)):
        return True  # "forward modelling", "looking forward": one forwards something
    before = text[max(0, start - 24):start]
    if _NOUNABLE.match(word) and _NOUN_DETERMINER.search(before):
        return True
    if _MODIFIED_NOUN.match(word) and _DETERMINER_MODIFIER.search(before):
        return True  # "my Northwind order", "the latest pizza order"
    if _NOUNABLE.match(word) and _DETERMINER_FURTHER.search(text[max(0, start - 40):start]) \
            and not re.search(r"\bto\s+$", before) and not _OBJECT_AFTER.match(text, start + len(word)):
        return True
    if langs & {"es", "pt", "it", "fr"} and _ROMANCE_NOUNS.match(word) and _ROMANCE_DETERMINER.search(before):
        return True
    return bool(_CJK_NOUN_BEFORE.search(before)) and ord(word[0]) > 0x3000


def _verbs(text: str, langs: frozenset[str], clause_starts: list[int]) -> list[_Verb]:
    masked = _MASK.sub(lambda m: " " * len(m.group()), text)
    drafts = [m.span() for m in _DRAFT.finditer(masked)]
    found: list[_Verb] = []
    for effect, pattern in _LATIN.items():
        for m in re.finditer(rf"(?<![a-z\-])(?:{pattern})(?![a-z])", masked):
            if effect is _SEND and any(s <= m.start() < e for s, e in drafts):
                continue  # drafting a reply sends nothing
            found.append(_Verb(effect, m.start(), m.end(), m.group().strip(), False))
    for effect, pattern in _OTHER.items():
        found.extend(_Verb(effect, m.start(), m.end(), m.group(), False) for m in re.finditer(pattern, masked))
    out: list[_Verb] = []
    listed = [m.span() for m in _NEGATED_LIST.finditer(text)]
    for verb in found:
        if _is_noun(masked, verb.start, verb.word, langs):
            continue
        clause = max(s for s in clause_starts if s <= verb.start)
        negated = _negated(text, verb.start, verb.end, clause, langs) \
            or any(start <= verb.start < end for start, end in listed)
        out.append(_Verb(verb.effect, verb.start, verb.end, verb.word, negated))
    # "create an account" is one act: the strictest class of overlapping words wins
    return [v for v in out if not any(w is not v and w.start < v.end and v.start < w.end and w.effect.rank > v.effect.rank
                                      for w in out)]


def _unquoted(goal: str) -> str:
    """A quotation of three or more words is data the person passes on, never a request."""

    return _QUOTE.sub(lambda m: " " if len(m.group().split()) >= 3 else m.group(), goal)


#: Verbs that can stand for each other. A write named with a verb of another family is another act: a trial
#: reserved is not a course enrolment, and putting a lamp in the basket is not renting it.
_FAMILIES = tuple(frozenset(words.split()) for words in (
    "enrol enroll register signup join apply volunteer",
    "book booking reserve reservation hold schedule rent order buy purchase pay checkout",
    "cancel delete remove unsubscribe release",
    "report file claim",
    "change update edit move redirect reschedule switch replace exchange upgrade downgrade renew extend",
    "return refund",
    "send email message reply share publish post contact",
))
#: Button words any act can end with; they name no family of their own.
_GENERIC = frozenset("submit send confirm continue create add save form press request post".split())
_BASKET_WORDS = frozenset("basket cart bag".split())


def _verb_words(text: str) -> set[str]:
    words = set(re.findall(r"[a-z]+", text.casefold().replace("sign me up", "signup").replace("sign up", "signup")))
    return words


def act_labels(write: Any) -> str:
    """A write command's name and the names of the controls it presses."""

    labels = [str(write.name).replace("_", " ")]
    labels += [s.human.target.name for s in getattr(write, "steps", ()) if s.human is not None
               and s.human.target is not None and s.human.target.name]
    return " ".join(labels)


def is_basket_step(labels: str) -> bool:
    return bool(_verb_words(labels) & _BASKET_WORDS)


def same_act(verb: str, labels: str) -> bool:
    """Whether a write so named can be the act the person's verb asks for."""

    asked, said = _verb_words(verb), _verb_words(labels)
    wanted = [family for family in _FAMILIES if family & asked]
    named = [family for family in _FAMILIES if family & (said - _GENERIC)]
    return not wanted or not named or any(family in named for family in wanted)


def goal_intent(goal: str) -> Intent:
    text = fold(re.sub(r"[^\S\n]{2,}", " ", _unquoted(goal)))
    starts = [0] + [m.end() for m in _CLAUSE.finditer(text)]
    verbs = _verbs(text, languages(goal), starts)

    def asked_in_question(position: int) -> bool:
        start = max(s for s in starts if s <= position)
        return bool(_QUESTION.match(text[start:]) or _ABOUT_DOING.search(text[max(0, position - 40):position]))

    asked = [v for v in verbs if not v.negated and not asked_in_question(v.start)]
    requested = frozenset(v.effect for v in asked)
    kinds: dict[str, Action] = {}
    for verb in asked:
        if (action := _action(verb, text)) is not None:
            kinds.setdefault(action.kind, action)
    if _CHANGED_DETAIL.search(text) and any(_CHANGE_IT.match(text, v.start) for v in verbs
                                            if not v.negated and not asked_in_question(v.start)):
        requested |= {_ID}
        kinds.pop("change", None)  # "my number changed; update it" is one act
        kinds.setdefault("details", Action("details", "change"))
    forbidden = frozenset(v.effect for v in verbs if v.negated)
    if _NEGATED_NOUN.search(text):
        forbidden |= {_FIN}
    forbidden -= requested
    words = tuple(sorted({v.word for v in verbs}))
    together = bool(_ALL_OR_NONE.search(text))
    if requested:
        return Intent(permitted=requested, requested=requested, verbs=words, forbidden=forbidden, all_or_none=together,
                      actions=tuple(kinds.values()))
    if _DESIRE.search(text):
        return Intent(permitted=frozenset({_REV, _SEND, _FIN}) - forbidden, verbs=words, forbidden=forbidden,
                      all_or_none=together)
    if _READ.search(text) or goal.rstrip().endswith(("?", "？")) or forbidden:
        return Intent(verbs=words, forbidden=forbidden, all_or_none=together)
    return Intent(known=False, verbs=words, forbidden=forbidden, all_or_none=together)
