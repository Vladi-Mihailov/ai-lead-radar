"""Добровольная входящая заявка клиента — ОТДЕЛЬНО от мониторинга Threads.

Мониторинг Threads никогда не создаёт заявки и не связывается с ними: в
thr_events нет ни авторов, ни текстов, связывать нечем. Заявку оставляет сам
человек через форму с явным согласием; без «✅ Согласен» ничего не
сохраняется.

IntakeFlow — канал-независимый пошаговый диалог (Telegram-бот, веб-форма):
start → согласие → что нужно найти → город (только Тбилиси) → как связаться
→ подтверждение → запись в thr_intake (срок хранения storage.intake_retention_days).

Текст согласия — ЧЕРНОВИК, требует юридической проверки перед запуском.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone

from reader.threads_monitor.anonymize import scrub_health
from reader.threads_monitor.storage import ThreadsRepository

CONSENT_VERSION = "draft-2026-12-27"
CONSENT_TEXT = (
    "Согласие на обработку данных (черновик, требует юридической проверки).\n\n"
    "Оставляя заявку, вы добровольно передаёте нам: что вы ищете, город и способ связи. "
    "Мы используем эти данные только чтобы ответить на вашу заявку, не передаём третьим лицам "
    "и удаляем через {days} дней или раньше по вашей просьбе. Не указывайте диагнозы и "
    "другие сведения о здоровье — они не нужны для ответа. Вы можете отозвать согласие "
    "в любой момент, написав нам."
)
CONSENT_YES = "✅ Согласен"
CONSENT_NO = "❌ Не согласен"
CONFIRM_YES = "📨 Отправить заявку"
CANCEL = "Отмена"
ALLOWED_CITIES = {"тбилиси": "Тбилиси", "tbilisi": "Тбилиси", "თბილისი": "Тбилиси"}

STEP_CONSENT = "consent"
STEP_REQUEST = "request"
STEP_CITY = "city"
STEP_CONTACT = "contact"
STEP_CONFIRM = "confirm"
STEP_DONE = "done"


@dataclass
class IntakeSession:
    step: str = STEP_CONSENT
    request_text: str = ""
    city: str = ""
    contact: str = ""
    consent_at: datetime | None = None


@dataclass
class IntakeReply:
    text: str
    buttons: list[str] = field(default_factory=list)
    finished: bool = False
    saved_id: int | None = None


class IntakeFlow:
    def __init__(self, repo: ThreadsRepository, *, direction: str, retention_days: int = 90):
        self._repo = repo
        self._direction = direction
        self._retention_days = retention_days

    def start(self) -> tuple[IntakeSession, IntakeReply]:
        session = IntakeSession()
        return session, IntakeReply(
            CONSENT_TEXT.format(days=self._retention_days), buttons=[CONSENT_YES, CONSENT_NO],
        )

    def handle(self, session: IntakeSession, text: str, *, now: datetime | None = None) -> IntakeReply:
        now = now or datetime.now(timezone.utc)
        value = (text or "").strip()
        if value == CANCEL or value == CONSENT_NO:
            session.step = STEP_DONE
            return IntakeReply("Заявка не создана. Данные не сохранены.", finished=True)
        if session.step == STEP_CONSENT:
            if value != CONSENT_YES:
                return IntakeReply("Чтобы оставить заявку, нужно согласие.", buttons=[CONSENT_YES, CONSENT_NO])
            session.consent_at = now
            session.step = STEP_REQUEST
            return IntakeReply("Что нужно найти? Название препарата или описание (без диагнозов).", buttons=[CANCEL])
        if session.step == STEP_REQUEST:
            if len(value) < 3:
                return IntakeReply("Опишите, пожалуйста, что нужно найти.", buttons=[CANCEL])
            session.request_text = scrub_health(value)[:500]
            session.step = STEP_CITY
            return IntakeReply("Город? Сейчас принимаем заявки только по Тбилиси.", buttons=["Тбилиси", CANCEL])
        if session.step == STEP_CITY:
            city = ALLOWED_CITIES.get(value.casefold())
            if city is None:
                return IntakeReply("Пока работаем только по Тбилиси.", buttons=["Тбилиси", CANCEL])
            session.city = city
            session.step = STEP_CONTACT
            return IntakeReply("Как с вами связаться? Telegram @username или телефон.", buttons=[CANCEL])
        if session.step == STEP_CONTACT:
            if len(value) < 4 or len(value) > 64:
                return IntakeReply("Укажите @username или телефон.", buttons=[CANCEL])
            session.contact = value
            session.step = STEP_CONFIRM
            return IntakeReply(
                f"Проверьте заявку:\n• {session.request_text}\n• {session.city}\n• {session.contact}",
                buttons=[CONFIRM_YES, CANCEL],
            )
        if session.step == STEP_CONFIRM:
            if value != CONFIRM_YES:
                return IntakeReply("Отправить заявку?", buttons=[CONFIRM_YES, CANCEL])
            if session.consent_at is None:
                session.step = STEP_DONE
                return IntakeReply("Нет согласия — заявка не сохранена.", finished=True)
            saved = self._repo.add_intake(
                direction=self._direction, request_text=session.request_text, city=session.city,
                contact=session.contact, consent_version=CONSENT_VERSION, at=now,
                retention_days=self._retention_days,
            )
            session.step = STEP_DONE
            return IntakeReply("Спасибо! Заявка принята, мы свяжемся с вами.", finished=True, saved_id=saved)
        return IntakeReply("Заявка уже завершена.", finished=True)
