"""«ФармМост | Тбилиси»: короткий анонимный опрос + отдельная добровольная
заявка на связь с оператором. Канал-независимый конечный автомат (inline-
кнопки Telegram, консоль): ответы — текст и ряды кнопок (label, data).

Порядок:
  язык (RU / KA / EN) → intro → город (Тбилиси / другой) → препарат из
  списка → вопрос (наличие / стоимость / доставка) → ответ записан
  АНОНИМНО (без контактов) → [💬 Связаться с оператором] — отдельное явное
  действие: условия и согласие → контакт (@username или телефон; можно
  кнопкой «Использовать @мой_username») → подтверждение → обращение.
  В сообщении о заявке — «↩️ Отозвать заявку»: контакт стирается сразу.

Защита:
- повторное нажатие — у каждой кнопки «номер шага» и nonce сеанса: кнопка
  с прошлого шага или из старого сообщения игнорируется, ответ и заявка
  записываются не больше одного раза за сеанс;
- «✖️ Отмена» на любом шаге; до записи ответа ничего не сохраняется;
- отзыв заявки — по одноразовому коду в кнопке (в БД только его sha256),
  без chat id: работает и после перезапуска бота;
- свободный текст принимается только на шаге контакта и только как
  @username / телефон; фото, файлы и голосовые не принимаются;
- дневные лимиты на чат (ответы, заявки) — счётчики только в памяти;
- никаких диагнозов, рецептов, платежей, обещаний продажи, наличия,
  доставки или медицинской консультации;
- сеансы, язык и @username из профиля — только в памяти процесса; chat id
  в БД не пишется.

Текст согласия — ЧЕРНОВИК, требует юридической проверки перед запуском.
"""

import hashlib
import re
import secrets
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from reader.pharmbridge import i18n
from reader.pharmbridge.i18n import t
from reader.pharmbridge.storage import PharmBridgeStore

PREFIX = "fm"
CONSENT_VERSION = "fm-draft-2026-12-28"
RETENTION_DAYS = 30
MAX_SURVEYS_PER_CHAT_PER_DAY = 5
MAX_CONTACTS_PER_CHAT_PER_DAY = 2

DEFAULT_DRUGS: tuple[str, ...] = ("mounjaro", "ozempic", "saxenda", "wegovy", "keppra", "tirzetta", "sedzharo")
DRUG_OTHER = "other"
QUESTION_KEYS: tuple[str, ...] = ("availability", "price", "delivery")
CITY_TBILISI = "tbilisi"
CITY_OTHER = "other"

# Обратная совместимость (админка, выгрузки): русские подписи.
DRUGS: tuple[tuple[str, str], ...] = tuple((slug, i18n.drug_label(slug, "ru")) for slug in DEFAULT_DRUGS)
DRUG_LABELS = {slug: i18n.drug_label(slug, "ru") for slug in DEFAULT_DRUGS + (DRUG_OTHER,)}
QUESTIONS: tuple[tuple[str, str], ...] = tuple((k, i18n.question_label(k, "ru")) for k in QUESTION_KEYS)
QUESTION_LABELS = dict(QUESTIONS)

S_LANG, S_INTRO, S_CITY, S_DRUG, S_QUESTION, S_SAVED, S_TERMS, S_CONTACT, S_CONFIRM, S_DONE = range(10)

_USERNAME_RE = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{4,31}$")
_PHONE_RE = re.compile(r"^\+?[0-9][0-9 ()\-]{7,18}$")
_WITHDRAW_RE = re.compile(r"^w(ru|ka|en)$")
_CANCEL_WORDS = {"отмена", "cancel", "/cancel", "გაუქმება"}


def valid_contact(text: str) -> str | None:
    value = (text or "").strip()
    if _USERNAME_RE.match(value):
        return value
    if _PHONE_RE.match(value) and 9 <= sum(ch.isdigit() for ch in value) <= 15:
        return value
    return None


def cancel_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


@dataclass
class Reply:
    text: str
    rows: list[list[tuple[str, str]]] = field(default_factory=list)
    ignored: bool = False          # повторное/устаревшее нажатие: ничего не изменилось
    finished: bool = False
    survey_id: int | None = None
    contact_id: int | None = None


# Коды каналов для ссылок вида t.me/<бот>?start=threads — общий код канала
# (НЕ код публикации или человека: связать заявку с конкретной публикацией
# Threads нельзя). Неизвестный код игнорируется.
START_SOURCES = {
    "threads": "Threads",
    "instagram": "Instagram",
    "telegram": "Telegram",
    "offline": "Офлайн / QR",
}


def parse_start_source(payload: str | None) -> str | None:
    value = (payload or "").strip().casefold()
    return value if value in START_SOURCES else None


@dataclass
class Session:
    nonce: str
    step: int = S_LANG
    lang: str = i18n.DEFAULT_LANG
    username: str | None = None    # из профиля Telegram, только в памяти
    city: str | None = None
    drug: str | None = None
    question: str | None = None
    survey_id: int | None = None
    contact: str | None = None
    contact_id: int | None = None
    source: str | None = None      # код канала из /start (START_SOURCES)


class PharmBridgeSurvey:
    def __init__(self, store: PharmBridgeStore, *, retention_days: int = RETENTION_DAYS,
                 clock=lambda: datetime.now(timezone.utc), is_test: bool = True,
                 drugs: tuple[str, ...] = DEFAULT_DRUGS, consent_version: str = CONSENT_VERSION,
                 max_surveys_per_day: int = MAX_SURVEYS_PER_CHAT_PER_DAY,
                 max_contacts_per_day: int = MAX_CONTACTS_PER_CHAT_PER_DAY):
        self._store = store
        self._retention = retention_days
        self._clock = clock
        self._is_test = is_test
        self._drugs = tuple(d for d in drugs if d != DRUG_OTHER)
        self._consent_version = consent_version
        self._max_surveys = max_surveys_per_day
        self._max_contacts = max_contacts_per_day
        self._sessions: dict[int, Session] = {}            # только в памяти
        self._daily: dict[tuple[int, str, date], int] = {}  # (chat, вид, день) → счётчик, только в памяти

    # ---- лимиты (память процесса) ----

    def _today(self) -> date:
        return self._clock().astimezone(self._store.tz).date()

    def _used(self, chat_id: int, kind: str) -> int:
        today = self._today()
        if any(day != today for (_, _, day) in self._daily):
            self._daily = {k: v for k, v in self._daily.items() if k[2] == today}
        return self._daily.get((chat_id, kind, today), 0)

    def _bump(self, chat_id: int, kind: str) -> None:
        key = (chat_id, kind, self._today())
        self._daily[key] = self._daily.get(key, 0) + 1

    # ---- кнопки ----

    def _btn(self, s: Session, label: str, value: str) -> tuple[str, str]:
        data = f"{PREFIX}:{s.nonce}:{s.step}:{value}"
        assert len(data.encode("utf-8")) <= 64
        return label, data

    def _cancel_row(self, s: Session, back: bool = False) -> list[tuple[str, str]]:
        row = [self._btn(s, t("btn_back", s.lang), "back")] if back else []
        return row + [self._btn(s, t("btn_cancel", s.lang), "cancel")]

    # ---- экраны ----

    def _screen(self, s: Session) -> Reply:
        lang = s.lang
        if s.step == S_LANG:
            return Reply(i18n.LANG_PROMPT, [[self._btn(s, label, code) for code, label in i18n.LANG_BUTTONS]])
        if s.step == S_INTRO:
            text = t("intro", lang) + ("\n\n" + t("test_mode", lang) if self._is_test else "")
            return Reply(text, [
                [self._btn(s, t("btn_start", lang), "go")],
                [self._btn(s, t("btn_lang", lang), "lang"), self._btn(s, t("btn_cancel", lang), "cancel")],
            ])
        if s.step == S_CITY:
            return Reply(t("step_city", lang), [
                [self._btn(s, t("btn_tbilisi", lang), CITY_TBILISI), self._btn(s, t("btn_other_city", lang), CITY_OTHER)],
                self._cancel_row(s),
            ])
        if s.step == S_DRUG:
            buttons = [self._btn(s, i18n.drug_label(slug, lang), slug) for slug in self._drugs]
            rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
            rows.append([self._btn(s, t("btn_other_drug", lang), DRUG_OTHER)])
            rows.append(self._cancel_row(s, back=True))
            return Reply(t("step_drug", lang), rows)
        if s.step == S_QUESTION:
            return Reply(t("step_question", lang, drug=i18n.drug_label(s.drug, lang)), [
                [self._btn(s, i18n.question_label(k, lang), k) for k in QUESTION_KEYS],
                self._cancel_row(s, back=True),
            ])
        if s.step == S_SAVED:
            return Reply(
                t("saved", lang, drug=i18n.drug_label(s.drug, lang), question=i18n.question_label(s.question, lang).lower()),
                [[self._btn(s, t("btn_operator", lang), "op")], [self._btn(s, t("btn_finish", lang), "fin")]],
                survey_id=s.survey_id,
            )
        if s.step == S_TERMS:
            return Reply(t("terms", lang, drug=i18n.drug_label(s.drug, lang), days=self._retention), [
                [self._btn(s, t("btn_agree", lang), "agree")], [self._btn(s, t("btn_decline", lang), "decline")],
            ])
        if s.step == S_CONTACT:
            text = t("ask_contact", lang)
            rows = []
            if s.username:
                text += "\n" + t("ask_contact_me", lang)
                rows.append([self._btn(s, t("btn_use_me", lang, username=s.username), "me")])
            return Reply(text, rows + [self._cancel_row(s)])
        if s.step == S_CONFIRM:
            return Reply(
                t("confirm", lang, contact=s.contact, drug=i18n.drug_label(s.drug, lang),
                  question=i18n.question_label(s.question, lang).lower()),
                [[self._btn(s, t("btn_send", lang), "send"), self._btn(s, t("btn_cancel", lang), "cancel")]],
            )
        return Reply(t("finished", lang), finished=True)

    # ---- вход ----

    def start(self, chat_id: int, *, username: str | None = None, lang: str | None = None,
              source: str | None = None) -> Reply:
        """Новый сеанс. username — @username из профиля Telegram (только для
        кнопки «Использовать …» на шаге контакта; в БД не пишется).
        source — код канала из /start (только из START_SOURCES)."""
        s = Session(nonce=secrets.token_hex(3), source=parse_start_source(source))
        if username:
            candidate = username if username.startswith("@") else "@" + username
            s.username = candidate if _USERNAME_RE.match(candidate) else None
        if lang in i18n.LANGS:
            s.lang = lang
            s.step = S_INTRO
        if self._used(chat_id, "survey") >= self._max_surveys:
            self._sessions.pop(chat_id, None)
            return Reply(t("limit_surveys", s.lang), finished=True)
        self._sessions[chat_id] = s
        return self._screen(s)

    def session_lang(self, chat_id: int) -> str:
        s = self._sessions.get(chat_id)
        return s.lang if s else i18n.DEFAULT_LANG

    def press(self, chat_id: int, data: str) -> Reply | None:
        parts = (data or "").split(":")
        if len(parts) != 4 or parts[0] != PREFIX:
            return None                                       # чужая кнопка
        _, nonce, step, value = parts
        match = _WITHDRAW_RE.match(nonce)
        if match:
            return self._withdraw(match.group(1), step, value)
        s = self._sessions.get(chat_id)
        if s is None or s.nonce != nonce or str(s.step) != step or s.step == S_DONE:
            lang = s.lang if s else i18n.DEFAULT_LANG
            return Reply(t("stale", lang), ignored=True)      # повторное нажатие / старое сообщение
        if value == "cancel":
            return self._cancel(chat_id, s)
        if value == "back" and s.step in (S_DRUG, S_QUESTION):
            s.step -= 1
            return self._screen(s)
        now = self._clock()
        if s.step == S_LANG and value in i18n.LANGS:
            s.lang = value
            s.step = S_INTRO
        elif s.step == S_INTRO and value == "lang":
            s.step = S_LANG
        elif s.step == S_INTRO and value == "go":
            s.step = S_CITY
        elif s.step == S_CITY and value in (CITY_TBILISI, CITY_OTHER):
            s.city = value
            if value == CITY_OTHER:
                s.survey_id = self._store.add_survey(city=CITY_OTHER, drug=None, question=None, at=now,
                                                     is_test=self._is_test, lang=s.lang, source=s.source)
                self._bump(chat_id, "survey")
                s.step = S_DONE
                self._sessions.pop(chat_id, None)
                return Reply(t("out_of_area", s.lang) + "\n\n" + t("again", s.lang), finished=True,
                             survey_id=s.survey_id)
            s.step = S_DRUG
        elif s.step == S_DRUG and (value in self._drugs or value == DRUG_OTHER):
            s.drug = value
            s.step = S_QUESTION
        elif s.step == S_QUESTION and value in QUESTION_KEYS:
            s.question = value
            s.survey_id = self._store.add_survey(city=CITY_TBILISI, drug=s.drug, question=value, at=now,
                                                 is_test=self._is_test, lang=s.lang, source=s.source)
            self._bump(chat_id, "survey")
            s.step = S_SAVED
        elif s.step == S_SAVED and value == "op":
            if self._used(chat_id, "contact") >= self._max_contacts:
                return self._finish(chat_id, t("limit_contacts", s.lang))
            s.step = S_TERMS
        elif s.step == S_SAVED and value == "fin":
            return self._finish(chat_id, t("finished", s.lang) + "\n\n" + t("again", s.lang))
        elif s.step == S_TERMS and value == "agree":
            s.step = S_CONTACT
        elif s.step == S_TERMS and value == "decline":
            return self._finish(chat_id, t("declined", s.lang) + "\n\n" + t("again", s.lang))
        elif s.step == S_CONTACT and value == "me" and s.username:
            s.contact = s.username
            s.step = S_CONFIRM
        elif s.step == S_CONFIRM and value == "send":
            return self._submit(chat_id, s, now)
        else:
            return Reply(t("stale", s.lang), ignored=True)
        return self._screen(s)

    def _submit(self, chat_id: int, s: Session, now: datetime) -> Reply:
        token = secrets.token_hex(8)
        s.contact_id = self._store.add_contact(
            drug=s.drug, question=s.question, contact=s.contact, consent_version=self._consent_version,
            at=now, retention_days=self._retention, is_test=self._is_test, lang=s.lang,
            cancel_hash=cancel_hash(token), source=s.source,
        )
        self._bump(chat_id, "contact")
        s.step = S_DONE
        self._sessions.pop(chat_id, None)
        text = t("done", s.lang, days=self._retention)
        if self._is_test:
            text += "\n" + t("test_data", s.lang)
        withdraw = (t("btn_withdraw", s.lang), f"{PREFIX}:w{s.lang}:{s.contact_id}:{token}")
        assert len(withdraw[1].encode("ascii")) <= 64
        return Reply(text, [[withdraw]], finished=True, contact_id=s.contact_id)

    def _withdraw(self, lang: str, contact_id: str, token: str) -> Reply:
        if not contact_id.isdigit() or not re.fullmatch(r"[0-9a-f]{16}", token or ""):
            return Reply(t("stale", lang), ignored=True)
        result = self._store.withdraw(int(contact_id), cancel_hash(token), at=self._clock())
        if result is None:
            return Reply(t("stale", lang), ignored=True)
        if result is False:
            return Reply(t("withdraw_gone", lang), finished=True)
        return Reply(t("withdrawn", lang), finished=True, contact_id=int(contact_id))

    def text(self, chat_id: int, text: str, *, username: str | None = None) -> Reply:
        s = self._sessions.get(chat_id)
        if s is None:
            return self.start(chat_id, username=username)
        if (text or "").strip().casefold() in _CANCEL_WORDS | {t("btn_cancel", s.lang).casefold()}:
            return self._cancel(chat_id, s)
        if s.step != S_CONTACT:
            reply = self._screen(s)
            return Reply(t("use_buttons", s.lang) + "\n\n" + reply.text, reply.rows)
        contact = valid_contact(text)
        if contact is None:
            return Reply(t("bad_contact", s.lang), self._screen(s).rows)   # введённый текст не сохраняется
        s.contact = contact
        s.step = S_CONFIRM
        return self._screen(s)

    def media(self, chat_id: int) -> Reply:
        s = self._sessions.get(chat_id)
        lang = s.lang if s else i18n.DEFAULT_LANG
        rows = self._screen(s).rows if s else []
        return Reply(t("no_media", lang), rows)

    def cancel(self, chat_id: int) -> Reply:
        s = self._sessions.get(chat_id)
        if s is None:
            return Reply(t("cancelled_nothing", i18n.DEFAULT_LANG), finished=True)
        return self._cancel(chat_id, s)

    def help(self, chat_id: int) -> Reply:
        return Reply(t("help", self.session_lang(chat_id)))

    def _cancel(self, chat_id: int, s: Session) -> Reply:
        self._sessions.pop(chat_id, None)
        s.step = S_DONE
        key = "cancelled_saved" if s.survey_id is not None else "cancelled_nothing"
        return Reply(t(key, s.lang) + "\n\n" + t("again", s.lang), finished=True)

    def _finish(self, chat_id: int, text: str) -> Reply:
        s = self._sessions.pop(chat_id, None)
        if s is not None:
            s.step = S_DONE
        return Reply(text, finished=True)


# ---------------- агрегаты (используются и в демо, и в админке) ----------------

@dataclass(frozen=True)
class Aggregates:
    start: date
    end: date
    tbilisi: int
    out_of_area: int
    by_drug: Counter
    by_question: Counter
    matrix: dict
    contact_requests: int
    by_lang: Counter = field(default_factory=Counter)


def aggregates(store: PharmBridgeStore, start: date, end: date) -> Aggregates:
    rows = store.survey_detail(start, end)
    tbs = [(d, q, lang) for _, _, city, d, q, lang in rows if city == CITY_TBILISI]
    matrix: dict[str, Counter] = {}
    for d, q, _ in tbs:
        matrix.setdefault(d, Counter())[q] += 1
    return Aggregates(
        start=start, end=end, tbilisi=len(tbs), out_of_area=sum(1 for r in rows if r[2] != CITY_TBILISI),
        by_drug=Counter(d for d, _, _ in tbs), by_question=Counter(q for _, q, _ in tbs), matrix=matrix,
        contact_requests=store.contact_count(start, end),
        by_lang=Counter(lang or "—" for _, _, lang in tbs),
    )


def format_aggregates(a: Aggregates) -> str:
    lines = [
        "💊 ФармМост — итоги опроса (тестовые данные)",
        f"Период: {a.start:%d.%m.%Y}–{a.end:%d.%m.%Y}",
        "",
        f"Ответов по Тбилиси — {a.tbilisi}",
        f"Ответов «другой город» — {a.out_of_area} (без подробностей)",
        "",
        "Что спрашивают:",
    ]
    for key, label in QUESTIONS:
        lines.append(f"  {label} — {a.by_question.get(key, 0)}")
    lines += ["", "Препараты (наличие / стоимость / доставка):"]
    for slug, count in a.by_drug.most_common():
        q = a.matrix.get(slug, Counter())
        lines.append(f"  {DRUG_LABELS.get(slug, slug)} — {count} ({q['availability']} / {q['price']} / {q['delivery']})")
    if not a.by_drug:
        lines.append("  ответов пока нет")
    lines += [
        "",
        f"Заявок на связь с оператором — {a.contact_requests} (контакты в итогах не показываются)",
        "",
        "ℹ️ Добровольный опрос, не связан с публикациями Threads и их авторами. "
        "Это ответы участников опроса, а не оценка рынка.",
    ]
    return "\n".join(lines)


def mask_contact(contact: str) -> str:
    """Для тех, кому контакт не положен: видно только, что он есть, и его
    тип. От username — одна буква, от телефона — две последние цифры
    (короткий контакт по маске не восстановить)."""
    if not contact:
        return "стёрт"
    if contact.startswith("@"):
        return contact[:2] + "•••"
    digits = [ch for ch in contact if ch.isdigit()]
    return "тел. ••" + "".join(digits[-2:])
