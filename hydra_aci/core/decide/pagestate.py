"""Page state from rules (§13.5, D10): walls, sign-in, overlays, errors, done.

Why rules before a model: these states decide whether to act at all, and a
wrong "loaded" leads to acting on a challenge page. Text signatures apply only
to short pages (and exact challenge titles), so an article that mentions a
captcha, or a page showing a price of 500, is not a wall or an error. The page
runtime's own finding wins for moving and blocked pages. Page text is read only
to classify; nothing in it is followed.
"""

from __future__ import annotations

import re

from ..ports import Snapshot
from ..schema import PageState, constants
from .text import fold

_WALL = re.compile(r"verify(?:ing)? (?:that )?you(?:'re| are) (?:a )?human|are you (?:a )?(?:human|robot)|"
                   r"i'?m not a robot|not a robot|robot check|enter the characters you see|checking (?:your browser|if the site connection)|just a moment|"
                   r"unusual traffic|security check|access denied|request blocked|you have been blocked|"
                   r"complete the captcha|too many requests|verifiez que vous etes|verifica que (?:eres|usted es) "
                   r"(?:un )?humano|sind sie ein mensch|bestatigen sie, dass|आप रोबोट|ロボットではありません|人机验证")
_WALL_TITLE = re.compile(r"^(?:just a moment\.*|attention required!.*|access denied|are you a robot\??)$")
_CHALLENGE = re.compile(r"recaptcha|hcaptcha|turnstile|cf-challenge|arkose|funcaptcha|px-captcha|datadome")
_PASSWORD = re.compile(r"password|passwort|contrasena|mot de passe|senha|पासवर्ड|パスワード|密码")
_SIGN_IN = re.compile(r"sign ?in|log ?in|sign ?on|anmelden|iniciar sesion|connexion|se connecter|accedi|entrar|"
                      r"लॉग ?इन|साइन ?इन|ログイン|登录")
_REGISTER = re.compile(r"register|sign ?up|create (?:an |your )?account|registrieren|inscription|registrarse|"
                       r"नया खाता|新規登録|注册")
_ERROR = re.compile(r"(?<![\w.$€£])(?:error|fehler|erreur)\s*:?\s*(?:4\d\d|5\d\d)(?![\w.])|"
                    r"(?<![\w.$€£])(?:404|500|502|503|504)\s*(?:-|:|–)?\s*(?:not found|error|internal server error|"
                    r"bad gateway|service unavailable|gateway time-?out)|page (?:not|cannot be) found|"
                    r"(?:page|site) you (?:are looking for|requested) (?:does not|doesn't) exist|something went wrong|"
                    r"internal server error|service (?:is )?(?:temporarily )?unavailable|pagina no encontrada|"
                    r"page introuvable|seite nicht gefunden|pagina non trovata|pagina nao encontrada|"
                    r"ページが見つかりません|页面不存在|出错了|पेज नहीं मिला")
_ERROR_TITLE = re.compile(r"^(?:error(?: \d{3})?|404|500|not found|\d{3} [a-z ]*(?:error|not found))$")
_DONE = re.compile(r"(?:order|booking|reservation|payment) (?:is |has been |was )?(?:confirmed|received|complete[d]?)|"
                   r"thank you for your (?:order|purchase|booking|payment)|successfully (?:sent|submitted|booked|"
                   r"placed|saved|cancel?led)|your (?:message|request) has been (?:sent|received)|pedido confirmado|"
                   r"reserva confirmada|commande confirmee|bestellung bestatigt|prenotazione confermata|"
                   r"予約が完了|ご注文ありがとう|订单已提交|预订成功|बुकिंग की पुष्टि|ऑर्डर की पुष्टि")
_COOKIE = re.compile(r"cookie|consent|privacy|datenschutz|confidentialite|privacidad|クッキー|隐私")
_DISMISS = re.compile(r"(?<![a-z])(?:accept|reject|agree|decline|got it|ok|close|dismiss|necessary|akzeptieren|"
                      r"ablehnen|zustimmen|accepter|refuser|aceptar|rechazar|accetta|rifiuta|aceitar)(?![a-z])|"
                      r"閉じる|同意|拒否|接受|拒绝|स्वीकार|अस्वीकार")
_RUNTIME_DECIDED = frozenset({PageState.LOADING, PageState.ANIMATING, PageState.CHANGING, PageState.WALL})


def classify_page(snapshot: Snapshot) -> PageState:
    """The first matching state in order of danger; else the runtime's own."""

    if snapshot.state in _RUNTIME_DECIDED:
        return snapshot.state
    title, text = fold(snapshot.title).strip(), fold(snapshot.text[:20_000])
    short = len(snapshot.text) < constants.WALL_VISIBLE_TEXT_FLOOR
    visible = [e for e in snapshot.elements if e.visible]
    names = [fold(e.descriptor.name or "") for e in visible]
    attrs = " ".join(fold(f"{k}={v}") for e in visible for k, v in e.descriptor.attrs.items())
    if _WALL_TITLE.match(title) or (short and (_WALL.search(title) or _WALL.search(text) or _CHALLENGE.search(attrs))):
        return PageState.WALL
    passwords = [e for e in visible if e.descriptor.attrs.get("type") == "password" or
                 (e.descriptor.role == "textbox" and _PASSWORD.search(fold(e.descriptor.name or "")))]
    new_password = any(e.descriptor.attrs.get("autocomplete") == "new-password" for e in passwords)
    registering = len(passwords) > 1 or new_password or bool(_REGISTER.search(title))
    if passwords and not registering and (_SIGN_IN.search(title) or _SIGN_IN.search(text[:3_000])
                                          or any(map(_SIGN_IN.search, names))):
        return PageState.LOGIN
    if snapshot.state is PageState.LOGIN:
        return PageState.LOGIN
    dialog = any(e.descriptor.role in ("dialog", "alertdialog") for e in visible)
    banner = bool(_COOKIE.search(text[:3_000])) and any(
        e.descriptor.role == "button" and _DISMISS.search(fold(e.descriptor.name or ""))
        and _COOKIE.search(fold(f"{e.descriptor.region or ''} {' '.join(e.descriptor.near)}")) for e in visible)
    if dialog or banner or snapshot.state is PageState.OVERLAY:
        return PageState.OVERLAY
    if snapshot.state is PageState.ERROR or _ERROR_TITLE.match(title) or \
            (short and (_ERROR.search(title) or _ERROR.search(text))):
        return PageState.ERROR
    if _DONE.search(title) or _DONE.search(text):
        return PageState.DONE
    return snapshot.state
