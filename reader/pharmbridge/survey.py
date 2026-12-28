"""«ФармМост»: короткий анонимный опрос + отдельная добровольная заявка на
связь с оператором. Канал-независимый конечный автомат (inline-кнопки
Telegram, веб-форма, консоль): ответы — текст и ряды кнопок (label, data).

Порядок:
  intro → город (Тбилиси / другой) → препарат из списка → вопрос
  (наличие / цена / доставка) → ответ записан АНОНИМНО (без контактов) →
  [💬 Связаться с оператором] — отдельное явное действие: условия и
  согласие → контакт (@username или телефон) → подтверждение → заявка.

Защита:
- повторное нажатие — у каждой кнопки «номер шага» и nonce сеанса: кнопка
  с прошлого шага или из старого сообщения игнорируется, ответ и заявка
  записываются не больше одного раза за сеанс;
- «✖️ Отмена» на любом шаге; до записи ответа ничего не сохраняется;
- свободный текст принимается только на шаге контакта и только как
  @username / телефон; фото, файлы и голосовые не принимаются;
- никаких диагнозов, рецептов, платежей, обещаний продажи, наличия,
  доставки или медицинской консультации;
- сеансы — только в памяти процесса; chat id в БД не пишется.

Текст согласия — ЧЕРНОВИК, требует юридической проверки перед запуском.
"""

import re
import secrets
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from reader.pharmbridge.storage import PharmBridgeStore

PREFIX = "fm"
CONSENT_VERSION = "fm-draft-2026-12-28"
RETENTION_DAYS = 30

# Тестовый список (торговые названия из словаря проекта). Система не
# сопоставляет названия с веществами и не предлагает замен.
DRUGS: tuple[tuple[str, str], ...] = (
    ("ozempic", "Оземпик"), ("mounjaro", "Мунджаро"), ("saxenda", "Саксенда"), ("wegovy", "Вегови"),
    ("keppra", "Кеппра"), ("tirzetta", "Тирзетта"), ("sedzharo", "Седжаро"),
)
DRUG_OTHER = "other"
DRUG_LABELS = dict(DRUGS) | {DRUG_OTHER: "другой (нет в списке)"}
QUESTIONS: tuple[tuple[str, str], ...] = (("availability", "Наличие"), ("price", "Цена"), ("delivery", "Доставка"))
QUESTION_LABELS = dict(QUESTIONS)
CITY_TBILISI = "tbilisi"
CITY_OTHER = "other"

S_INTRO, S_CITY, S_DRUG, S_QUESTION, S_SAVED, S_TERMS, S_CONTACT, S_CONFIRM, S_DONE = range(9)

BTN_START = "▶️ Начать опрос"
BTN_CANCEL = "✖️ Отмена"
BTN_BACK = "⬅️ Назад"
BTN_OPERATOR = "💬 Связаться с оператором"
BTN_FINISH = "Готово"
BTN_AGREE = "✅ Согласен, оставить контакт"
BTN_DECLINE = "Нет, спасибо"
BTN_SEND = "📨 Отправить"

INTRO = (
    "💊 ФармМост — короткий анонимный опрос (3 шага)\n\n"
    "Мы узнаём, какие препараты ищут в Тбилиси, чтобы понять спрос.\n"
    "• Мы ничего не продаём, не консультируем по лечению и не обещаем наличие, цену или доставку.\n"
    "• Опрос без контактов: имя, телефон и Telegram не сохраняются.\n"
    "• Диагнозы, рецепты и фото не нужны — просто выберите варианты.\n\n"
    "🧪 Демо на тестовых данных."
)
STEP_CITY = "Шаг 1 из 3. Где вам нужен препарат?"
STEP_DRUG = "Шаг 2 из 3. Какой препарат?"
STEP_QUESTION = "Шаг 3 из 3. Что вас интересует — {drug}?"
OUT_OF_AREA = "Спасибо! Сейчас опрос только по Тбилиси. Учтён только факт ответа «другой город», без подробностей."
SAVED = (
    "✅ Спасибо! Ответ записан анонимно: Тбилиси · {drug} · {question}.\n\n"
    "Мы не продаём препараты и не обещаем наличие, цену или доставку.\n"
    "Если хотите, чтобы оператор связался с вами, — это отдельный шаг, сначала покажем условия."
)
TERMS = (
    "💬 Связь с оператором — по желанию\n\n"
    "Условия (черновик, требует юридической проверки):\n"
    "• Оператор — человек из команды. Он может рассказать, что известно о наличии, цене или доставке "
    "«{drug}» в Тбилиси. Это не продажа, не бронь, не медицинская консультация и не гарантия. Платежей нет.\n"
    "• Для связи нужен ваш Telegram @username или телефон. Храним его {days} дней только для ответа "
    "и удаляем раньше по вашей просьбе.\n"
    "• Анонимный ответ опроса с контактом не связывается; оператору передаются только препарат и вопрос.\n"
    "• Не присылайте диагнозы, рецепты и фото."
)
ASK_CONTACT = "Напишите @username или телефон (например, +995 5XX XXX XXX)."
BAD_CONTACT = "Не похоже на @username или телефон. Напишите только контакт — без другого текста."
CONFIRM = "Проверьте: оператор свяжется по {contact} насчёт «{drug}» · {question} (Тбилиси)."
DONE = (
    "📨 Заявка передана оператору (тестовые данные).\n"
    "Это не заказ и не бронь: оператор только ответит на ваш вопрос. "
    "Контакт хранится {days} дней; удалить раньше — попросите оператора."
)
DECLINED = "Хорошо, контакт не сохранён. Анонимный ответ опроса учтён. Спасибо!"
FINISHED = "Спасибо! Анонимный ответ учтён."
USE_BUTTONS = "Пожалуйста, выберите вариант кнопкой — текст на этом шаге не сохраняется."
NO_MEDIA = "Фото, файлы и голосовые не принимаем — они не нужны. Пожалуйста, используйте кнопки."
STALE = "Эта кнопка уже неактуальна."

_USERNAME_RE = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{4,31}$")
_PHONE_RE = re.compile(r"^\+?[0-9][0-9 ()\-]{7,18}$")


def valid_contact(text: str) -> str | None:
    value = (text or "").strip()
    if _USERNAME_RE.match(value):
        return value
    if _PHONE_RE.match(value) and 9 <= sum(ch.isdigit() for ch in value) <= 15:
        return value
    return None


@dataclass
class Reply:
    text: str
    rows: list[list[tuple[str, str]]] = field(default_factory=list)
    ignored: bool = False          # повторное/устаревшее нажатие: ничего не изменилось
    finished: bool = False
    survey_id: int | None = None
    contact_id: int | None = None


@dataclass
class Session:
    nonce: str
    step: int = S_INTRO
    city: str | None = None
    drug: str | None = None
    question: str | None = None
    survey_id: int | None = None
    contact: str | None = None
    contact_id: int | None = None


class PharmBridgeSurvey:
    def __init__(self, store: PharmBridgeStore, *, retention_days: int = RETENTION_DAYS,
                 clock=lambda: datetime.now(timezone.utc), is_test: bool = True):
        self._store = store
        self._retention = retention_days
        self._clock = clock
        self._is_test = is_test
        self._sessions: dict[int, Session] = {}     # только в памяти

    # ---- кнопки ----

    def _btn(self, s: Session, label: str, value: str) -> tuple[str, str]:
        data = f"{PREFIX}:{s.nonce}:{s.step}:{value}"
        assert len(data.encode("utf-8")) <= 64
        return label, data

    def _cancel_row(self, s: Session, back: bool = False) -> list[tuple[str, str]]:
        row = [self._btn(s, BTN_BACK, "back")] if back else []
        return row + [self._btn(s, BTN_CANCEL, "cancel")]

    # ---- экраны ----

    def _screen(self, s: Session) -> Reply:
        if s.step == S_INTRO:
            return Reply(INTRO, [[self._btn(s, BTN_START, "go"), self._btn(s, BTN_CANCEL, "cancel")]])
        if s.step == S_CITY:
            return Reply(STEP_CITY, [[self._btn(s, "Тбилиси", CITY_TBILISI), self._btn(s, "Другой город", CITY_OTHER)],
                                     self._cancel_row(s)])
        if s.step == S_DRUG:
            buttons = [self._btn(s, label, slug) for slug, label in DRUGS]
            rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
            rows.append([self._btn(s, "Другого нет в списке", DRUG_OTHER)])
            rows.append(self._cancel_row(s, back=True))
            return Reply(STEP_DRUG, rows)
        if s.step == S_QUESTION:
            return Reply(STEP_QUESTION.format(drug=DRUG_LABELS[s.drug]),
                         [[self._btn(s, label, key) for key, label in QUESTIONS], self._cancel_row(s, back=True)])
        if s.step == S_SAVED:
            return Reply(SAVED.format(drug=DRUG_LABELS[s.drug], question=QUESTION_LABELS[s.question].lower()),
                         [[self._btn(s, BTN_OPERATOR, "op")], [self._btn(s, BTN_FINISH, "fin")]], survey_id=s.survey_id)
        if s.step == S_TERMS:
            return Reply(TERMS.format(drug=DRUG_LABELS[s.drug], days=self._retention),
                         [[self._btn(s, BTN_AGREE, "agree")], [self._btn(s, BTN_DECLINE, "decline")]])
        if s.step == S_CONTACT:
            return Reply(ASK_CONTACT, [self._cancel_row(s)])
        if s.step == S_CONFIRM:
            return Reply(CONFIRM.format(contact=s.contact, drug=DRUG_LABELS[s.drug],
                                        question=QUESTION_LABELS[s.question].lower()),
                         [[self._btn(s, BTN_SEND, "send"), self._btn(s, BTN_CANCEL, "cancel")]])
        return Reply(FINISHED, finished=True)

    # ---- вход ----

    def start(self, chat_id: int) -> Reply:
        s = Session(nonce=secrets.token_hex(3))
        self._sessions[chat_id] = s
        return self._screen(s)

    def press(self, chat_id: int, data: str) -> Reply | None:
        parts = (data or "").split(":")
        if len(parts) != 4 or parts[0] != PREFIX:
            return None                                       # чужая кнопка
        _, nonce, step, value = parts
        s = self._sessions.get(chat_id)
        if s is None or s.nonce != nonce or str(s.step) != step or s.step == S_DONE:
            return Reply(STALE, ignored=True)                 # повторное нажатие / старое сообщение
        if value == "cancel":
            return self._cancel(chat_id, s)
        if value == "back" and s.step in (S_DRUG, S_QUESTION):
            s.step -= 1
            return self._screen(s)
        now = self._clock()
        if s.step == S_INTRO and value == "go":
            s.step = S_CITY
        elif s.step == S_CITY and value in (CITY_TBILISI, CITY_OTHER):
            s.city = value
            if value == CITY_OTHER:
                s.survey_id = self._store.add_survey(city=CITY_OTHER, drug=None, question=None, at=now, is_test=self._is_test)
                s.step = S_DONE
                self._sessions.pop(chat_id, None)
                return Reply(OUT_OF_AREA, finished=True, survey_id=s.survey_id)
            s.step = S_DRUG
        elif s.step == S_DRUG and value in DRUG_LABELS:
            s.drug = value
            s.step = S_QUESTION
        elif s.step == S_QUESTION and value in QUESTION_LABELS:
            s.question = value
            s.survey_id = self._store.add_survey(city=CITY_TBILISI, drug=s.drug, question=value, at=now,
                                                 is_test=self._is_test)
            s.step = S_SAVED
        elif s.step == S_SAVED and value == "op":
            s.step = S_TERMS
        elif s.step == S_SAVED and value == "fin":
            return self._finish(chat_id, FINISHED)
        elif s.step == S_TERMS and value == "agree":
            s.step = S_CONTACT
        elif s.step == S_TERMS and value == "decline":
            return self._finish(chat_id, DECLINED)
        elif s.step == S_CONFIRM and value == "send":
            s.contact_id = self._store.add_contact(
                drug=s.drug, question=s.question, contact=s.contact, consent_version=CONSENT_VERSION,
                at=now, retention_days=self._retention, is_test=self._is_test,
            )
            s.step = S_DONE
            self._sessions.pop(chat_id, None)
            return Reply(DONE.format(days=self._retention), finished=True, contact_id=s.contact_id)
        else:
            return Reply(STALE, ignored=True)
        return self._screen(s)

    def text(self, chat_id: int, text: str) -> Reply:
        s = self._sessions.get(chat_id)
        if s is None:
            return self.start(chat_id)
        if (text or "").strip().casefold() in ("отмена", "cancel", BTN_CANCEL.casefold()):
            return self._cancel(chat_id, s)
        if s.step != S_CONTACT:
            reply = self._screen(s)
            return Reply(USE_BUTTONS + "\n\n" + reply.text, reply.rows)
        contact = valid_contact(text)
        if contact is None:
            return Reply(BAD_CONTACT, [self._cancel_row(s)])    # введённый текст не сохраняется
        s.contact = contact
        s.step = S_CONFIRM
        return self._screen(s)

    def media(self, chat_id: int) -> Reply:
        s = self._sessions.get(chat_id)
        rows = self._screen(s).rows if s else []
        return Reply(NO_MEDIA, rows)

    def _cancel(self, chat_id: int, s: Session) -> Reply:
        self._sessions.pop(chat_id, None)
        s.step = S_DONE
        if s.survey_id is not None:
            return Reply("Отменено. Анонимный ответ опроса учтён, контакт не сохранён.", finished=True)
        return Reply("Отменено. Ничего не сохранено.", finished=True)

    def _finish(self, chat_id: int, text: str) -> Reply:
        s = self._sessions.pop(chat_id, None)
        if s is not None:
            s.step = S_DONE
        return Reply(text, finished=True)


# ---------------- агрегаты ----------------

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


def aggregates(store: PharmBridgeStore, start: date, end: date) -> Aggregates:
    rows = store.survey_rows(start, end)
    tbs = [(d, q) for city, d, q in rows if city == CITY_TBILISI]
    matrix: dict[str, Counter] = {}
    for d, q in tbs:
        matrix.setdefault(d, Counter())[q] += 1
    return Aggregates(
        start=start, end=end, tbilisi=len(tbs), out_of_area=sum(1 for city, _, _ in rows if city != CITY_TBILISI),
        by_drug=Counter(d for d, _ in tbs), by_question=Counter(q for _, q in tbs), matrix=matrix,
        contact_requests=store.contact_count(start, end),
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
    lines += ["", "Препараты (наличие / цена / доставка):"]
    for slug, count in a.by_drug.most_common():
        q = a.matrix.get(slug, Counter())
        lines.append(f"  {DRUG_LABELS[slug]} — {count} ({q['availability']} / {q['price']} / {q['delivery']})")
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
    if contact.startswith("@"):
        return contact[:3] + "•" * max(1, len(contact) - 5) + contact[-2:]
    digits = [ch for ch in contact if ch.isdigit()]
    return "+" + "".join(digits[:3]) + " •• ••• •" + "".join(digits[-2:])


def format_operator_queue(store: PharmBridgeStore, *, masked: bool = True) -> str:
    items = store.contacts()
    lines = ["💬 ФармМост — заявки на связь (тестовые данные)", ""]
    if not items:
        return "\n".join(lines + ["Заявок нет."])
    for c in items:
        contact = mask_contact(c.contact) if masked else c.contact
        lines.append(f"#{c.id} · {c.at[:16].replace('T', ' ')} UTC · {DRUG_LABELS.get(c.drug, c.drug)} · "
                     f"{QUESTION_LABELS.get(c.question, c.question).lower()} · {contact} · хранить до {c.expires_at[:10]}")
    lines += ["", "Ответ оператора — только о наличии, цене или доставке; без консультаций, продажи и платежей."]
    return "\n".join(lines)
