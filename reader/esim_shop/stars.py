"""Оплата Telegram Stars в разделе eSIM — сторона бота (включается `<BOT>_ESIM_STARS=1`).

Контракт: esim-reseller docs/esim-live-api.md (v2, раздел 5). Бот ничего не решает о цене и заказе:
сервис заказов присылает счёт в экране (`invoice`), проверяет pre_checkout, принимает подтверждение
оплаты и сам решает о возврате. Бот делает только то, что умеет лишь держатель токена:
- счёт: messages.sendMedia(InputMediaInvoice) — валюта XTR, одна цена, provider не передаётся
  (в Bot API это sendInvoice с пустым provider_token);
- pre_checkout_query: POST /v1/payments/stars/pre-checkout и ответ за 10 с; любая ошибка — ok=False
  с коротким текстом;
- successful_payment: сначала записать платёж в локальную очередь (SQLite рядом с БД бота), затем
  POST /v1/payments/stars/confirm; таймаут, сеть и любой ответ кроме 200/404 — повтор с паузами
  (в обработчике и потом в фоне, в том числе после перезапуска и при выключенном разделе — см.
  shop.build_stars_recovery). Повторы не прекращаются (пауза растёт до 1 ч); через 72 ч — одна ошибка
  в журнал. Ключ идемпотентности — telegram_payment_charge_id: повтор того же обновления Telegram
  второй раз ничего не делает, повтор запроса сервис принимает как `duplicate`. Клиенту бот сам ничего
  не пишет: уведомление и выдача приходят через outbox;
- оплата, пришедшая, пока бот был остановлен (Telethon без catch_up её не получит): при запуске и раз в
  10 мин бот читает свои входящие транзакции Stars (payments.getStarsTransactions) и ставит в очередь
  оплаты раздела (payload `esim:…`), которых в очереди нет, — дальше обычный путь подтверждения;
- возврат по просьбе сервиса (доставка `stars_refund`): payments.refundStarsCharge, повторный
  возврат (CHARGE_ALREADY_REFUNDED) — не ошибка;
- возврат, сделанный мимо сервиса (служебное сообщение о возврате в чате), — POST
  /v1/payments/stars/refunded с теми же повторами.
В лог не пишутся payload и ключи. id платежа (telegram_payment_charge_id) — только в одном предупреждении о
платеже, который сервис записал, но не принял как оплату заказа (orphan, review, late, unknown_order) или уже
знал (duplicate): по нему администратор находит платёж для возврата (логгер `reader.esim_shop.stars.charges`
без маскировки длинных строк). В остальных строках — только id пользователя и итог.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from telethon.tl import functions, types

logger = logging.getLogger(__name__)
charges_logger = logging.getLogger(__name__ + ".charges")   # строки с id платежа (см. docstring)

CURRENCY = "XTR"
PRECHECKOUT_DEADLINE_SECONDS = 7.0     # Telegram ждёт ответ 10 с; запас на сам ответ
PRECHECKOUT_UNAVAILABLE = "Сервис временно недоступен, деньги не списаны. Попробуйте позже."
PRECHECKOUT_REJECTED = "Счёт устарел — оформите заказ заново. Деньги не списаны."
PRECHECKOUT_FORBIDDEN = "Оплата этого счёта недоступна. Деньги не списаны."
PAYSUPPORT_TEXT = (
    "💬 <b>Поддержка по оплате</b>\n\n"
    "Если оплата звёздами прошла, а eSIM не пришла, списание повторилось или нужен возврат — откройте раздел "
    "«📶 Интернет» в главном меню, нажмите «👨‍💼 Помощь оператора» и укажите номер заказа. "
    "Оператор ответит в этом чате.\n\n"
    "Поддержка Telegram не рассматривает вопросы о покупках в этом боте."
)
TERMS_TEXT = (
    "📄 <b>Условия покупки eSIM</b>\n\n"
    "Цена, объём интернета, срок действия и требования к телефону указаны в карточке тарифа до оплаты. "
    "Перед оплатой проверьте совместимость телефона («📋 Совместимость»). eSIM выдаётся в этом чате "
    "QR-кодом после оплаты. Вопросы и возвраты — «👨‍💼 Помощь оператора» в разделе eSIM или /paysupport."
)

_RETRY_IN_HANDLER = (0.0, 1.0, 3.0)
_ALERT_AFTER_SECONDS = 72 * 3600        # одна ошибка в журнал; повторы продолжаются
_MAX_BACKOFF_SECONDS = 3600.0
_KEEP_DONE_SECONDS = 30 * 24 * 3600
_IN_HANDLER_RESERVE_SECONDS = 60.0      # запись только что из обработчика: фон её пока не берёт
ESIM_PAYLOAD_PREFIX = "esim:"           # контракт v2, 5.1: payload счёта раздела
BACKFILL_INTERVAL_SECONDS = 600.0
_BACKFILL_LOOKBACK_SECONDS = 7 * 24 * 3600
_BACKFILL_PAGES = 5
_ALREADY_REFUNDED = "CHARGE_ALREADY_REFUNDED"
# Контракт v2 (5.3): orphan — платёж без заказа этого бота сохранён сервисом для возврата администратором;
# duplicate — этот charge id уже принят. Всё это «записано»: больше не отправлять.
DONE_STATUSES = frozenset({"accepted", "duplicate", "review", "late", "orphan", "unknown_order", "recorded"})
_WARN_STATUSES = frozenset({"review", "late", "orphan", "unknown_order"})
_WARN_PAYMENT_STATUSES = _WARN_STATUSES | {"duplicate"}


# --- данные -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class StarsInvoice:
    title: str
    description: str
    payload: str
    amount: int
    label: str
    photo_url: str | None = None
    start_param: str | None = None

    def __repr__(self) -> str:      # payload — не для логов
        return f"StarsInvoice(amount={self.amount} {CURRENCY})"

    @classmethod
    def parse(cls, data: Any) -> "StarsInvoice | None":
        """Поле `invoice` экрана (контракт v2, 5.1): {"type": "stars", "payload", "currency": "XTR",
        "amount", "title", "description", "label", ...}. None — счёт неполный или не в XTR."""
        if not isinstance(data, dict) or data.get("type", "stars") != "stars":
            return None
        currency = data.get("currency", CURRENCY)
        amount = data.get("amount", data.get("total_amount"))
        payload = data.get("payload")
        title = data.get("title")
        description = data.get("description")
        if currency != CURRENCY or isinstance(amount, bool) or not isinstance(amount, int) or not 1 <= amount <= 1_000_000:
            return None
        if not isinstance(payload, str) or not payload or len(payload.encode()) > 128:
            return None
        if not isinstance(title, str) or not title.strip() or not isinstance(description, str) or not description.strip():
            return None
        label = data.get("label") if isinstance(data.get("label"), str) and data.get("label").strip() else title
        photo_url = data.get("photo_url") if isinstance(data.get("photo_url"), str) else None
        if photo_url is not None and not photo_url.startswith("https://"):
            photo_url = None
        start_param = data.get("start_param") if isinstance(data.get("start_param"), str) else None
        return cls(title=title.strip()[:32], description=description.strip()[:255], payload=payload,
                   amount=amount, label=label.strip()[:32], photo_url=photo_url,
                   start_param=(start_param or None) and start_param[:64])


@dataclass(frozen=True)
class PrecheckoutQuery:
    query_id: int
    user_id: int
    payload: str
    currency: str
    total_amount: int

    def __repr__(self) -> str:
        return f"PrecheckoutQuery(user_id={self.user_id}, amount={self.total_amount} {self.currency})"


@dataclass(frozen=True)
class PrecheckoutDecision:
    ok: bool
    error: str | None = None


@dataclass(frozen=True)
class StarsPayment:
    user_id: int
    chat_id: int
    payload: str
    currency: str
    total_amount: int
    telegram_charge_id: str
    provider_charge_id: str = ""

    def __repr__(self) -> str:      # payload и id платежа — не для логов
        return f"StarsPayment(user_id={self.user_id}, amount={self.total_amount} {self.currency})"


@dataclass(frozen=True)
class StarsRefundNotice:
    user_id: int
    telegram_charge_id: str

    def __repr__(self) -> str:
        return f"StarsRefundNotice(user_id={self.user_id})"


@dataclass(frozen=True)
class ConfirmOutcome:
    """status: accepted | duplicate | review | late | orphan | unknown_order | recorded — сервис записал,
    больше не отправлять; retry — повторить позже."""
    status: str
    ref: str | None = None

    @property
    def done(self) -> bool:
        return self.status in DONE_STATUSES


class StarsBackend(Protocol):
    """Контракт с сервисом заказов. Методы не должны бросать исключения по сетевым причинам —
    возвращают отказ/повтор (бот всё равно страхуется try/except)."""

    async def precheckout(self, query: PrecheckoutQuery) -> PrecheckoutDecision: ...

    async def confirm_payment(self, payment: StarsPayment) -> ConfirmOutcome: ...

    async def report_refund(self, refund: StarsRefundNotice) -> ConfirmOutcome: ...

    async def support_text(self, kind: str, *, user_id: int, chat_id: int) -> str | None: ...


class HttpStarsBackend:
    """Контракт v2 (docs/esim-live-api.md, раздел 5)."""

    PRECHECKOUT_PATH = "/v1/payments/stars/pre-checkout"
    CONFIRM_PATH = "/v1/payments/stars/confirm"
    REFUNDED_PATH = "/v1/payments/stars/refunded"

    def __init__(self, orders_client) -> None:
        self._orders = orders_client

    async def precheckout(self, query: PrecheckoutQuery) -> PrecheckoutDecision:
        status, data = await self._orders.request(self.PRECHECKOUT_PATH, {
            "user_id": query.user_id, "payload": query.payload, "currency": query.currency,
            "total_amount": query.total_amount,
        }, timeout=PRECHECKOUT_DEADLINE_SECONDS - 1.0)
        if status != 200 or not isinstance(data, dict):
            return PrecheckoutDecision(False, PRECHECKOUT_UNAVAILABLE)
        if data.get("ok") is True:
            return PrecheckoutDecision(True)
        error = data.get("error_message") or data.get("error")
        error = error.strip() if isinstance(error, str) and error.strip() else PRECHECKOUT_REJECTED
        return PrecheckoutDecision(False, error[:200])

    async def confirm_payment(self, payment: StarsPayment) -> ConfirmOutcome:
        status, data = await self._orders.request(self.CONFIRM_PATH, {
            "user_id": payment.user_id, "chat_id": payment.chat_id, "payload": payment.payload,
            "currency": payment.currency, "total_amount": payment.total_amount,
            "telegram_payment_charge_id": payment.telegram_charge_id,
            "provider_payment_charge_id": payment.provider_charge_id,
        }, headers={"Idempotency-Key": f"stars:{payment.telegram_charge_id}"})
        return _outcome(status, data, default="accepted")

    async def report_refund(self, refund: StarsRefundNotice) -> ConfirmOutcome:
        status, data = await self._orders.request(self.REFUNDED_PATH, {
            "user_id": refund.user_id, "telegram_payment_charge_id": refund.telegram_charge_id,
        })
        return _outcome(status, data, default="recorded")

    async def support_text(self, kind: str, *, user_id: int, chat_id: int) -> str | None:
        """В контракте v2 текстов /paysupport и /terms нет — бот показывает свои (PAYSUPPORT_TEXT/TERMS_TEXT)."""
        return None


def _outcome(status: int, data: Any, *, default: str) -> ConfirmOutcome:
    """200 — записано (статус из ответа: accepted/duplicate/review/late/orphan…); 404 с
    {"error": "unknown_order"} — сервис первой версии контракта v2 не знает заказ (теперь это 200 orphan).
    Всё остальное (сеть, 5xx, 400/422, 404 без этого тела — например, нет маршрута) — повтор."""
    ref = data.get("ref") if isinstance(data, dict) and isinstance(data.get("ref"), str) else None
    if status == 200:
        reported = data.get("status") if isinstance(data, dict) else None
        return ConfirmOutcome(reported if reported in DONE_STATUSES else default, ref)
    if status == 404 and isinstance(data, dict) and data.get("error") == "unknown_order":
        return ConfirmOutcome("unknown_order", ref)
    return ConfirmOutcome("retry")


# --- локальная очередь подтверждений ---------------------------------------------------------------------

_PAYMENT, _REFUND = "payment", "refund"


class StarsSpool:
    """Оплаты (и возвраты мимо сервиса), которые Telegram уже провёл, до записи их сервисом.
    Ключ — (вид, telegram charge id): повтор обновления не создаёт вторую запись. Записанные
    хранятся 30 дней (защита от повтора), неподтверждённые — пока сервис не ответит."""

    def __init__(self, path: str | Path, *, create: bool = True) -> None:
        """create=False — только существующий файл (восстановление при выключенном разделе: файл не
        создаётся, если его нет; sqlite3.OperationalError)."""
        if create or str(path) == ":memory:":
            self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        else:
            self._db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True,
                                       isolation_level=None, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS esim_stars_queue ("
            " kind TEXT NOT NULL, charge_id TEXT NOT NULL, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,"
            " payload TEXT NOT NULL DEFAULT '', currency TEXT NOT NULL DEFAULT 'XTR',"
            " total_amount INTEGER NOT NULL DEFAULT 0, provider_charge_id TEXT NOT NULL DEFAULT '',"
            " state TEXT NOT NULL DEFAULT 'pending', result TEXT, attempts INTEGER NOT NULL DEFAULT 0,"
            " next_attempt_at REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL,"
            " alerted_at REAL, PRIMARY KEY (kind, charge_id))")
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(esim_stars_queue)")}
        if "alerted_at" not in columns:            # очередь первой версии
            self._db.execute("ALTER TABLE esim_stars_queue ADD COLUMN alerted_at REAL")
        # Первая версия бросала повторы через 72 ч (state='stuck'): такие записи снова в работе.
        self._db.execute("UPDATE esim_stars_queue SET state = 'pending' WHERE state = 'stuck'")

    def add(self, item: StarsPayment | StarsRefundNotice, now: float) -> bool:
        if isinstance(item, StarsPayment):
            values = (_PAYMENT, item.telegram_charge_id, item.user_id, item.chat_id, item.payload, item.currency,
                      item.total_amount, item.provider_charge_id)
        else:
            values = (_REFUND, item.telegram_charge_id, item.user_id, item.user_id, "", CURRENCY, 0, "")
        cursor = self._db.execute(
            "INSERT OR IGNORE INTO esim_stars_queue (kind, charge_id, user_id, chat_id, payload, currency,"
            " total_amount, provider_charge_id, next_attempt_at, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*values, now + _IN_HANDLER_RESERVE_SECONDS, now, now))
        return cursor.rowcount == 1

    def state(self, charge_id: str, kind: str = _PAYMENT) -> str | None:
        row = self._db.execute("SELECT state FROM esim_stars_queue WHERE kind = ? AND charge_id = ?",
                               (kind, charge_id)).fetchone()
        return row[0] if row else None

    def has_payload(self, payload: str) -> bool:
        """Есть ли оплата с этим payload (счёт раздела однозначен) — в любом состоянии."""
        return self._db.execute("SELECT 1 FROM esim_stars_queue WHERE kind = ? AND payload = ? LIMIT 1",
                                (_PAYMENT, payload)).fetchone() is not None

    def due(self, now: float, limit: int = 20) -> list[tuple[StarsPayment | StarsRefundNotice, int, float, bool]]:
        """(запись, попыток, создана, уже было предупреждение 72 ч) — незаписанные, у которых подошёл срок."""
        rows = self._db.execute(
            "SELECT kind, charge_id, user_id, chat_id, payload, currency, total_amount, provider_charge_id, attempts,"
            " created_at, alerted_at FROM esim_stars_queue WHERE state = 'pending' AND next_attempt_at <= ?"
            " ORDER BY next_attempt_at, created_at LIMIT ?", (now, limit)).fetchall()
        out: list[tuple[StarsPayment | StarsRefundNotice, int, float, bool]] = []
        for kind, charge_id, user_id, chat_id, payload, currency, amount, provider, attempts, created, alerted in rows:
            item = (StarsPayment(user_id=user_id, chat_id=chat_id, payload=payload, currency=currency,
                                 total_amount=amount, telegram_charge_id=charge_id, provider_charge_id=provider)
                    if kind == _PAYMENT else StarsRefundNotice(user_id=user_id, telegram_charge_id=charge_id))
            out.append((item, attempts, created, alerted is not None))
        return out

    def mark(self, item: StarsPayment | StarsRefundNotice, state: str, now: float, *, result: str | None = None,
             attempts: int | None = None, next_attempt_at: float = 0.0) -> bool:
        """Только из 'pending': записанную ('done') ничто не вернёт в очередь. False — записи нет или она
        уже не в очереди."""
        cursor = self._db.execute(
            "UPDATE esim_stars_queue SET state = ?, result = COALESCE(?, result), attempts = COALESCE(?, attempts),"
            " next_attempt_at = ?, updated_at = ? WHERE kind = ? AND charge_id = ? AND state = 'pending'",
            (state, result, attempts, next_attempt_at, now, _kind(item), item.telegram_charge_id))
        return cursor.rowcount == 1

    def mark_alerted(self, item: StarsPayment | StarsRefundNotice, now: float) -> None:
        self._db.execute("UPDATE esim_stars_queue SET alerted_at = ? WHERE kind = ? AND charge_id = ?",
                         (now, _kind(item), item.telegram_charge_id))

    def prune(self, now: float) -> None:
        self._db.execute("DELETE FROM esim_stars_queue WHERE state = 'done' AND updated_at < ?",
                         (now - _KEEP_DONE_SECONDS,))

    def pending_count(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM esim_stars_queue WHERE state = 'pending'").fetchone()[0]

    def close(self) -> None:
        self._db.close()


def _kind(item: StarsPayment | StarsRefundNotice) -> str:
    return _PAYMENT if isinstance(item, StarsPayment) else _REFUND


# --- обработка ----------------------------------------------------------------------------------------------


def _backoff(attempts: int) -> float:
    """15 с, 30 с, 1 мин … до 1 ч — и дальше раз в час, пока сервис не запишет."""
    return float(min(_MAX_BACKOFF_SECONDS, 15 * 2 ** min(max(0, attempts - 1), 12)))


class StarsPayments:
    """pre_checkout / successful_payment / счета / возвраты для одного бота."""

    def __init__(self, backend: StarsBackend, spool: StarsSpool, *, allows: Callable[[int], bool],
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.backend = backend
        self.spool = spool
        self._allows = allows
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._inflight: set[tuple[str, str]] = set()   # обработчик сам повторяет — фон не трогает
        self._backfill_error: str | None = None

    # счёт
    @staticmethod
    def invoice_media(invoice: StarsInvoice) -> types.InputMediaInvoice:
        photo = (types.InputWebDocument(url=invoice.photo_url, size=0, mime_type="image/jpeg", attributes=[])
                 if invoice.photo_url else None)
        return types.InputMediaInvoice(
            title=invoice.title, description=invoice.description,
            invoice=types.Invoice(currency=CURRENCY, prices=[types.LabeledPrice(label=invoice.label,
                                                                                amount=invoice.amount)]),
            payload=invoice.payload.encode(), provider_data=types.DataJSON(data="{}"),
            photo=photo, provider=None, start_param=invoice.start_param,
        )

    async def send_invoice(self, telegram, chat_id: int, invoice: StarsInvoice) -> None:
        await telegram(functions.messages.SendMediaRequest(peer=chat_id, media=self.invoice_media(invoice), message=""))
        logger.info("eSIM Stars: счёт отправлен пользователю %s", chat_id)

    # pre_checkout_query
    async def answer_precheckout(self, telegram, update: types.UpdateBotPrecheckoutQuery) -> None:
        query = PrecheckoutQuery(query_id=update.query_id, user_id=update.user_id,
                                 payload=bytes(update.payload or b"").decode("utf-8", "replace"),
                                 currency=update.currency, total_amount=update.total_amount)
        if query.currency != CURRENCY or not self._allows(query.user_id):
            # Не XTR или пересланный счёт у недопущенного пользователя: оплату не пропускаем.
            decision = PrecheckoutDecision(False, PRECHECKOUT_FORBIDDEN)
        else:
            try:
                decision = await asyncio.wait_for(self.backend.precheckout(query), PRECHECKOUT_DEADLINE_SECONDS)
            except Exception as exc:  # noqa: BLE001 - таймаут, сеть, ошибка адаптера: оплату не пропускаем
                logger.warning("eSIM Stars: pre_checkout не проверен (%s) — отказ", type(exc).__name__)
                decision = PrecheckoutDecision(False, PRECHECKOUT_UNAVAILABLE)
            if not isinstance(decision, PrecheckoutDecision):
                decision = PrecheckoutDecision(False, PRECHECKOUT_UNAVAILABLE)
        if decision.ok:
            request = functions.messages.SetBotPrecheckoutResultsRequest(query_id=query.query_id, success=True)
        else:
            request = functions.messages.SetBotPrecheckoutResultsRequest(
                query_id=query.query_id, error=(decision.error or PRECHECKOUT_REJECTED)[:200])
        try:
            await telegram(request)
        except Exception as exc:  # noqa: BLE001 - запрос устарел и т.п.: Telegram сам отменит оплату
            logger.warning("eSIM Stars: ответ на pre_checkout не отправлен (%s)", type(exc).__name__)
        logger.info("eSIM Stars: pre_checkout пользователя %s — %s", query.user_id, "ok" if decision.ok else "отказ")

    # служебные сообщения: оплата и возврат
    @staticmethod
    def _service_action(update: Any, action_type) -> tuple[Any, Any] | None:
        message = getattr(update, "message", None)
        action = getattr(message, "action", None)
        if not isinstance(message, types.MessageService) or not isinstance(action, action_type):
            return None
        return message, action

    @staticmethod
    def payment_from_update(update: Any) -> StarsPayment | None:
        found = StarsPayments._service_action(update, types.MessageActionPaymentSentMe)
        if found is None:
            return None
        message, action = found
        peer = message.from_id if isinstance(message.from_id, types.PeerUser) else message.peer_id
        if not isinstance(peer, types.PeerUser) or action.currency != CURRENCY:
            return None
        chat = message.peer_id.user_id if isinstance(message.peer_id, types.PeerUser) else peer.user_id
        return StarsPayment(user_id=peer.user_id, chat_id=chat,
                            payload=bytes(action.payload or b"").decode("utf-8", "replace"),
                            currency=action.currency, total_amount=action.total_amount,
                            telegram_charge_id=action.charge.id,
                            provider_charge_id=action.charge.provider_charge_id or "")

    @staticmethod
    def refund_from_update(update: Any) -> StarsRefundNotice | None:
        found = StarsPayments._service_action(update, types.MessageActionPaymentRefunded)
        if found is None:
            return None
        message, action = found
        peer = action.peer if isinstance(action.peer, types.PeerUser) else message.peer_id
        if not isinstance(peer, types.PeerUser) or action.currency != CURRENCY:
            return None
        return StarsRefundNotice(user_id=peer.user_id, telegram_charge_id=action.charge.id)

    async def on_payment(self, payment: StarsPayment | StarsRefundNotice) -> str:
        """Записать в очередь, отправить сервису (с повторами). Возвращает итог для тестов и лога."""
        now = self._clock()
        what = "оплата" if isinstance(payment, StarsPayment) else "возврат"
        if not self.spool.add(payment, now):
            # Telegram прислал то же обновление ещё раз: уже записано — второй раз ничего не делаем.
            logger.info("eSIM Stars: повтор уведомления (%s) пользователя %s — пропущен", what, payment.user_id)
            return "duplicate_update"
        logger.info("eSIM Stars: %s пользователя %s получена, отправляем сервису", what, payment.user_id)
        key = (_kind(payment), payment.telegram_charge_id)
        self._inflight.add(key)
        try:
            outcome = ConfirmOutcome("retry")
            attempts = 0
            for delay in _RETRY_IN_HANDLER:
                if delay:
                    await self._sleep(delay)
                attempts += 1
                outcome = await self._send(payment)
                if outcome.done:
                    break
            self._settle(payment, outcome, attempts)
        finally:
            self._inflight.discard(key)
        return outcome.status

    async def _send(self, item: StarsPayment | StarsRefundNotice) -> ConfirmOutcome:
        try:
            if isinstance(item, StarsPayment):
                outcome = await self.backend.confirm_payment(item)
            else:
                outcome = await self.backend.report_refund(item)
        except Exception as exc:  # noqa: BLE001 - адаптер обязан не бросать, но платёж важнее
            logger.warning("eSIM Stars: запрос к сервису не удался (%s)", type(exc).__name__)
            return ConfirmOutcome("retry")
        if not isinstance(outcome, ConfirmOutcome):
            logger.warning("eSIM Stars: непонятный ответ адаптера — повтор")
            return ConfirmOutcome("retry")
        return outcome

    def _settle(self, item: StarsPayment | StarsRefundNotice, outcome: ConfirmOutcome, attempts: int) -> None:
        now = self._clock()
        what = "оплата" if isinstance(item, StarsPayment) else "возврат"
        if outcome.done:
            if not self.spool.mark(item, "done", now, result=outcome.status, attempts=attempts):
                return                                 # уже записана другим путём
            if isinstance(item, StarsPayment) and outcome.status in _WARN_PAYMENT_STATUSES:
                # Одно предупреждение с id платежа: по нему администратор найдёт платёж (возврат — раздел 5.4).
                charges_logger.warning(
                    "eSIM Stars: платёж %s пользователя %s записан сервисом со статусом %s — %s",
                    item.telegram_charge_id, item.user_id, outcome.status,
                    "уже был принят, повтор безопасен" if outcome.status == "duplicate"
                    else "eSIM не покупается, нужен разбор (возможен возврат)")
            elif outcome.status in _WARN_STATUSES:
                logger.warning("eSIM Stars: %s пользователя %s записана сервисом со статусом %s — нужен разбор",
                               what, item.user_id, outcome.status)
            else:
                logger.info("eSIM Stars: %s пользователя %s записана сервисом (%s)", what, item.user_id, outcome.status)
            return
        if not self.spool.mark(item, "pending", now, attempts=attempts, next_attempt_at=now + _backoff(attempts)):
            return
        logger.warning("eSIM Stars: сервис не записал %s пользователя %s (попытка %s) — повтор через %s с",
                       what, item.user_id, attempts, int(_backoff(attempts)))

    async def retry_due(self) -> int:
        """Фоновый повтор незаписанных оплат/возвратов (в том числе после перезапуска бота). Повторы не
        прекращаются; запись старше 72 ч — одна ошибка в журнал (и только после попытки)."""
        if self._lock.locked():
            return 0
        async with self._lock:
            now = self._clock()
            done = 0
            for item, attempts, created_at, alerted in self.spool.due(now):
                if (_kind(item), item.telegram_charge_id) in self._inflight:
                    continue
                outcome = await self._send(item)
                self._settle(item, outcome, attempts + 1)
                done += outcome.done
                if not outcome.done and not alerted and now - created_at >= _ALERT_AFTER_SECONDS:
                    self.spool.mark_alerted(item, now)
                    logger.error("eSIM Stars: сервис 72 ч не записывает %s пользователя %s (попыток: %s) — "
                                 "нужен разбор; повторы продолжаются раз в час",
                                 "оплату" if isinstance(item, StarsPayment) else "возврат", item.user_id,
                                 attempts + 1)
            self.spool.prune(now)
            return done

    # оплаты, пришедшие, пока бот был остановлен
    @staticmethod
    def payment_from_transaction(tx: Any) -> StarsPayment | None:
        """Входящая транзакция Stars -> оплата раздела (payload `esim:…`); иначе None.
        id транзакции — тот же telegram_payment_charge_id, что в successful_payment."""
        if not isinstance(tx, types.StarsTransaction) or tx.refund or tx.pending or tx.failed:
            return None
        peer = tx.peer.peer if isinstance(tx.peer, types.StarsTransactionPeer) else None
        amount = tx.amount
        if not isinstance(peer, types.PeerUser) or not isinstance(amount, types.StarsAmount) or amount.nanos:
            return None
        payload = bytes(tx.bot_payload or b"").decode("utf-8", "replace")
        if not payload.startswith(ESIM_PAYLOAD_PREFIX) or not isinstance(tx.id, str) or not tx.id \
                or not 1 <= amount.amount <= 1_000_000:
            return None
        return StarsPayment(user_id=peer.user_id, chat_id=peer.user_id, payload=payload, currency=CURRENCY,
                            total_amount=amount.amount, telegram_charge_id=tx.id)

    async def backfill(self, telegram) -> int:
        """Входящие транзакции Stars бота за 7 дней: оплаты раздела, которых нет в очереди (ни по id
        платежа, ни по payload), — в очередь и сервису обычным путём. Возвращает, сколько найдено."""
        now = self._clock()
        found = 0
        offset = ""
        try:
            for _page in range(_BACKFILL_PAGES):
                status = await telegram(functions.payments.GetStarsTransactionsRequest(
                    peer=types.InputPeerSelf(), offset=offset, limit=100, inbound=True))
                history = getattr(status, "history", None) or []
                older = False
                for tx in history:
                    date = getattr(tx, "date", None)
                    if date is not None and date.timestamp() < now - _BACKFILL_LOOKBACK_SECONDS:
                        older = True
                        continue
                    payment = self.payment_from_transaction(tx)
                    if payment is None or self.spool.state(payment.telegram_charge_id) is not None \
                            or self.spool.has_payload(payment.payload):
                        continue
                    found += 1
                    logger.warning("eSIM Stars: оплата пользователя %s пришла, пока бот был остановлен — "
                                   "отправляем сервису", payment.user_id)
                    await self.on_payment(payment)
                offset = getattr(status, "next_offset", None)
                if older or not offset or not isinstance(offset, str):
                    break
        except Exception as exc:  # noqa: BLE001 - не мешает приёму новых оплат; повтор через 10 мин
            error = f"{type(exc).__name__}:{getattr(exc, 'message', '')}"
            if error != self._backfill_error:
                logger.warning("eSIM Stars: транзакции Stars не прочитаны (%s) — повтор через 10 мин", error)
            self._backfill_error = error
            return found
        if self._backfill_error is not None:
            logger.info("eSIM Stars: транзакции Stars снова читаются")
            self._backfill_error = None
        return found

    # возврат по просьбе сервиса
    async def refund(self, telegram, user_id: int, charge_id: str) -> str:
        """'refunded' | 'already_refunded'; иначе исключение (RPC/сеть) — решает вызывающий."""
        try:
            await telegram(functions.payments.RefundStarsChargeRequest(user_id=user_id, charge_id=charge_id))
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "message", None) == _ALREADY_REFUNDED:
                return "already_refunded"
            raise
        return "refunded"

    @staticmethod
    def refund_error_is_permanent(exc: BaseException) -> bool:
        """Контракт v2, 5.4: permanent для ошибок Telegram 400 (неверный платёж/пользователь и т.п.)."""
        return getattr(exc, "code", None) == 400

    def close(self) -> None:
        self.spool.close()
