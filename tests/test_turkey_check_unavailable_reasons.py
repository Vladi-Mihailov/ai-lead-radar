"""
«🔎 Проверить сейчас», когда сайты Avrasya/KGM не отвечают (жалоба по
Y984KK98, 14.12.2026), — в формате экрана результата 28.12.2026: три
категории (штрафы, Евразийский тоннель, платные дороги и мосты), итог к
оплате и «📋 Подробнее».

- Не ответивший источник — «⚠️ не удалось проверить», никогда не 0 ₺ и не
  «задолженностей нет»; понятная причина вместо технического кода — в
  «📋 Подробнее»; если не ответил никто — в подвале «Попытка проверки».
- Последний успешный результат не ответившего KGM показывается с датой —
  только из проверок, которые пользователь вправе видеть (свои, якоря
  подтверждённой привязки; менеджер — весь номер), никогда не входит в итог
  и отмечается виденным: первая плановая проверка не пришлёт тот же долг как
  новый. Прямая проверка Avrasya — нет: тоннель — раздел KGM, последние
  данные прямой Avrasya не показываются и виденными не отмечаются.
- Пояснение о штрафах («📋 Подробнее») говорит, включён ли мониторинг
  автомобиля и когда ближайший плановый проход; «▶️ Включить мониторинг» —
  только там, где нажатие действительно его включает (одна подписка, ответ
  новым сообщением).

Настоящие репозитории поверх SQLite (tmp_path), фейковые сайты, Telegram и
мониторинг — без сети; GİB не запрашивается ни разу.
"""

import logging
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest  # noqa: E402

from reader.turkey_bot import conversation as conversation_module  # noqa: E402
from reader.turkey_bot import texts  # noqa: E402
from reader.turkey_bot.avrasya.session import AvrasyaTransportError  # noqa: E402
from reader.turkey_bot.conversation import ConversationController  # noqa: E402
from reader.turkey_bot.gib.daily_queue import DAILY_REQUEST_LIMIT, GibCheckQueue  # noqa: E402
from reader.turkey_bot.handlers import _first_message_buttons, register  # noqa: E402
from reader.turkey_bot.keyboards import (  # noqa: E402
    encode_car_action_callback,
    encode_car_open_callback,
    encode_result_action_callback,
)
from reader.turkey_bot.kgm.session import KgmTransportError  # noqa: E402
from reader.turkey_bot.monitoring.monitoring_service import TurkeyMonitoringService  # noqa: E402
from reader.turkey_bot.statistics_service import TurkeyStatisticsService  # noqa: E402
from reader.turkey_bot.unified.check_service import UnifiedTurkeyCheckService  # noqa: E402
from reader.turkey_bot.unified.models import (  # noqa: E402
    DebtItem,
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    derive_overall_status,
    partial_error_type,
    total_amount_for,
)
from reader.turkey_bot.unified.run_repository import ProviderResultAt  # noqa: E402
from tests.test_turkey_bot_handlers_check_callback import _FakeCallbackEvent, _FakeTelethonClient  # noqa: E402
from tests.test_turkey_client_linking import _CLIENT, _MANAGER, _Notifier  # noqa: E402
from tests.test_turkey_client_linking import _PLATE as _LINK_PLATE  # noqa: E402
from tests.test_turkey_client_linking import _Fixture as _LinkFixture  # noqa: E402
from tests.test_turkey_gib_daily_queue import _Closeable, _FixedCaptcha, _Repos, _seed_gib_run  # noqa: E402

_PLATE = "Y984KK98"
_OWNER = 386001        # обычный пользователь, своя проверка 07.12 (manager_refresh): KGM 386 ₺
_OWNER_2 = 630001      # второй обычный владелец с такой же своей проверкой
_NEWCOMER = 600001     # обычный пользователь без истории и без привязки
_MANAGER_TA = 386900   # manager/trusted: сохранённые проверки номера видит целиком
_STRANGER = 777001     # добавил тот же номер, чужих проверок не видит

# 07.12.2026 09:30 UTC = 12:30 по Стамбулу — «🔄 Проверить авто с задолженностью».
_REFRESH_AT = datetime(2026, 12, 7, 9, 30, tzinfo=timezone.utc)
# 14.12.2026 10:00 UTC = 13:00 по Стамбулу — ручная проверка, сайты не отвечают.
_NOW = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
# Ближайший плановый проход после _NOW: 14.12.2026 21:00 по Стамбулу.
_NEXT_PASS = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)

# Категории главного экрана (texts.RESULT_CATEGORY_LABELS).
_FINES = "👮 Штрафы ГИБДД Турции"
_TUNNEL = "🚇 Евразийский тоннель"
_ROADS = "🛣 Платные дороги и мосты"
_UNAVAILABLE = "⚠️ не удалось проверить"
_SITE_DOWN = "Причина: сайт не отвечает."
_ATTEMPT_FOOTER = "🕐 Попытка проверки 14.12.2026 в 13:00"
_CHECKED_FOOTER = "🕐 Проверено 14.12.2026 в 13:00"
_TOTAL_UNKNOWN = "💰 Итого к оплате — не определено"

# Штрафы без сохранённых данных — по состоянию мониторинга того, кто смотрит.
_FINES_OFF_NONE = f"{_FINES} — нет данных · нужен мониторинг"
_FINES_ON_NONE = f"{_FINES} — ⏳ ждёт плановой проверки"
_FINES_NONE = f"{_FINES} — нет данных"  # мониторинг выключен у менеджера; 🔎 Поиск

# Пояснения к штрафам в «📋 Подробнее» (texts.py::_format_saved_gib_note).
_SCHEDULE = "Штрафы проверяются автоматически раз в день (около 21:00 по времени Турции)"
_SAVED_NOTE = (
    "ℹ️ В этой проверке штрафы не запрашивались: показан результат последней проверки штрафов — {stamp}."
)
_NOTE_OFF_NONE = (
    f"ℹ️ {_SCHEDULE} — только при включённом мониторинге. Мониторинг этого автомобиля выключен, поэтому "
    "данных о штрафах нет. Включите мониторинг автомобиля."
)
_NOTE_OFF_SAVED = _SAVED_NOTE + " Мониторинг выключен — штрафы больше не обновляются. Включите мониторинг автомобиля."
_NOTE_ON_NONE = (
    f"ℹ️ {_SCHEDULE}. Мониторинг включён, но успешной проверки штрафов ещё не было. "
    "Ближайшая — {date} 21:00 (по времени Турции)."
)
_NOTE_ON_SAVED = _SAVED_NOTE + " Следующая — {date} 21:00 (по времени Турции)."
_NOTE_ANCHOR_OFF_NONE = (
    f"ℹ️ {_SCHEDULE} — только при включённом мониторинге. Мониторинг этого автомобиля выключен у менеджера, "
    "поэтому данных о штрафах нет. Обратитесь к менеджеру."
)
_NOTE_ANCHOR_OFF_SAVED = (
    _SAVED_NOTE + " Мониторинг этого автомобиля выключен у менеджера — штрафы больше не обновляются."
)
# 🔎 Поиск менеджера и подтверждение привязки: состояние мониторинга не передаётся.
_SEARCH_NOTE_NONE = f"ℹ️ В этой проверке штрафы не запрашивались, сохранённых данных о штрафах нет. {_SCHEDULE}."
_SEARCH_NOTE_SAVED = _SAVED_NOTE

# Последние известные данные KGM 07.12 (386 ₺, строка без оператора — дороги).
_TUNNEL_LAST_0 = f"{_TUNNEL} — {_UNAVAILABLE} (07.12 долга не было)"
_ROADS_LAST_386 = f"{_ROADS} — {_UNAVAILABLE} (на 07.12 — 386 ₺)"


# ---- Результаты провайдеров ----

def _ok(name, amount=Decimal(0), *, at=_NOW, with_items=True):
    """Успешный ответ провайдера: долг amount (0 — задолженности нет)."""
    status = ProviderStatus.HAS_DEBT if amount else ProviderStatus.NO_DEBT
    items = (
        (DebtItem(reference=None, amount=amount, description=f"Проезд без оплаты — {amount} TL"),)
        if amount and with_items else ()
    )
    return ProviderCheckResult(
        provider=name, status=status, debt_count=1 if amount else 0, principal_amount=amount,
        penalty_amount=Decimal(0), total_amount=amount, items=items, error_type=None, checked_at=at,
    )


def _failed(name, error_type="transport_error", *, at=_NOW):
    return ProviderCheckResult(
        provider=name, status=ProviderStatus.ERROR, debt_count=0, principal_amount=Decimal(0),
        penalty_amount=Decimal(0), total_amount=Decimal(0), items=(), error_type=error_type, checked_at=at,
    )


def _partial_kgm(amount, *, at=_NOW):
    """KGM ответил частично: одна секция дорог не проверена (ERROR с долгами
    проверенных; amount 0 — в проверенных секциях долга нет)."""
    items = (DebtItem(reference=None, amount=amount, description=f"Проезд без оплаты — {amount} TL"),) if amount else ()
    return ProviderCheckResult(
        provider="kgm", status=ProviderStatus.ERROR, debt_count=len(items), principal_amount=None,
        penalty_amount=None, total_amount=amount, items=items, error_type=partial_error_type(["aydin_denizli"]),
        checked_at=at,
    )


def _unified(*providers, plate=_PLATE, at=_NOW):
    return UnifiedCheckResult(
        plate=plate, started_at=at, finished_at=at, overall_status=derive_overall_status(providers),
        total_amount=total_amount_for(providers), providers=providers,
    )


def _seed_history(repos, user_id, *, kgm=Decimal("386.00"), avrasya=Decimal(0), at=_REFRESH_AT,
                  initiator="manager_refresh"):
    """Своя проверка владельца без GİB (как обновление менеджера 07.12.2026):
    по умолчанию KGM 386 ₺, Avrasya без долга. -> {провайдер: id результата}."""
    run_id = repos.runs.save(
        _unified(_ok("avrasya", avrasya, at=at), _ok("kgm", kgm, at=at), at=at),
        telegram_user_id=user_id, telegram_chat_id=user_id, initiator=initiator,
    )
    return repos.runs.provider_result_ids_for_run(run_id)


def _seen(runs, user_id, plate=_PLATE):
    return dict(runs._conn.execute(
        "SELECT provider, provider_result_id FROM turkey_seen_provider_results WHERE telegram_user_id = ? AND plate = ?",
        (user_id, plate),
    ).fetchall())


# ---- Проверки, сайты и время ----

class _ManualCheck:
    """«🔎 Проверить сейчас» с заданными ответами Avrasya/KGM; запоминает
    аргументы. GİB ручная проверка не просит — иначе тест падает."""

    def __init__(self, *providers):
        self._providers = providers
        self.calls = []

    async def check(self, plate, **kwargs):
        self.calls.append(kwargs)
        wanted = kwargs["providers"]
        assert "gib" not in wanted
        return _unified(*(p for p in self._providers if p.provider in wanted), plate=plate)


class _SiteDown:
    """Сайт не отвечает (Avrasya и KGM 14.12.2026): ошибка связи ещё до CAPTCHA."""

    def __init__(self, error):
        self._error = error
        self.starts = 0

    async def start(self):
        self.starts += 1
        raise self._error("connect timeout")


class _GibForbidden:
    def __init__(self):
        self.factory_calls = 0

    def factory(self):
        self.factory_calls += 1
        raise AssertionError("ручная проверка обратилась к GİB")


class _Recording:
    """Настоящий UnifiedTurkeyCheckService + запись аргументов check()."""

    def __init__(self, inner):
        self._inner = inner
        self.calls = []

    async def check(self, plate, **kwargs):
        self.calls.append(kwargs)
        return await self._inner.check(plate, **kwargs)


class _MonitoringCheck:
    def __init__(self, result):
        self._result = result

    async def check(self, plate, **kwargs):
        return self._result


class _FrozenDatetime(datetime):
    """datetime.now() в conversation.py (ближайший плановый проход,
    next_check_at новой подписки)."""

    frozen = _NOW

    @classmethod
    def now(cls, tz=None):
        return cls.frozen if tz is None else cls.frozen.astimezone(tz)


@pytest.fixture(autouse=True)
def _frozen_now(monkeypatch):
    monkeypatch.setattr(conversation_module, "datetime", _FrozenDatetime)
    monkeypatch.setattr(_FrozenDatetime, "frozen", _NOW)


def _controller(repos, check, *, trusted=()):
    return ConversationController(
        repos.states, repos.garage, repos.runs, repos.subscriptions, repos.statistics, check,
        trusted_operator_user_ids=frozenset(trusted), gib_scheduled_only=True,
    )


def _linked_controller(fx, check):
    return ConversationController(
        fx.states, fx.garage, fx.runs, fx.subscriptions,
        TurkeyStatisticsService(fx.known, fx.runs, fx.subscriptions), check,
        trusted_operator_user_ids=frozenset({_MANAGER}), client_link_service=fx.service, gib_scheduled_only=True,
    )


async def _check_now(controller, car, user_id):
    return await controller.handle_car_action("check", car.id, chat_id=user_id, telegram_user_id=user_id)


async def _details(controller, car, reply, user_id):
    """«📋 Подробнее» под этим результатом — та же сохранённая проверка, без
    нового запроса к сайтам. -> строки текста."""
    details = await controller.handle_result_action(
        "details", car.id, reply.result_screen.run_id, chat_id=user_id, telegram_user_id=user_id,
    )
    assert details is not None
    return details.text.split("\n")


async def _press_offer(controller, car, user_id):
    return await controller.handle_car_action("offer_monitor_on", car.id, chat_id=user_id, telegram_user_id=user_id)


def _rows(reply):
    """Кнопки первого сообщения так, как их отправит handlers.py:
    [[(текст, callback_data | url), ...], ...]."""
    buttons = _first_message_buttons(reply, is_trusted=False, has_extra=bool(reply.extra_texts)) or []
    return [[(button.text, getattr(button, "data", None) or button.url) for button in row] for row in buttons]


def _cta_row():
    url = "https://t.me/tplgee"
    return [("💳 Оплатить в рублях", url), ("🚗 ОСАГО Турции", url)]


def _offer_row(car):
    return [("▶️ Включить мониторинг", encode_car_action_callback("offer_monitor_on", car.id))]


def _back_row(car):
    return [("⬅️ Назад", encode_car_open_callback(car.id))]


def _recheck_row(car):
    return [("🔄 Проверить повторно", encode_car_action_callback("check", car.id))]


def _details_row(car, reply):
    return [("📋 Подробнее", encode_result_action_callback("details", car.id, reply.result_screen.run_id))]


# ---- Y984KK98: никто не включал мониторинг, GİB нет, Avrasya+KGM не отвечают ----

async def test_y984_sites_down_without_monitoring_explain_every_line_and_offer_monitoring(tmp_path):
    repos = _Repos(tmp_path)
    gib = _GibForbidden()
    avrasya, kgm = _SiteDown(AvrasyaTransportError), _SiteDown(KgmTransportError)
    check = _Recording(UnifiedTurkeyCheckService(
        gib.factory, lambda: (_Closeable(), avrasya), lambda: (_Closeable(), kgm), captcha_resolver=_FixedCaptcha(),
    ))
    car = repos.garage.add_car(telegram_user_id=_NEWCOMER, car_number=_PLATE)
    controller = _controller(repos, check)

    reply = await _check_now(controller, car, _NEWCOMER)

    # Ручная проверка — только Avrasya и KGM, GİB не запрашивается.
    assert gib.factory_calls == 0
    assert [call["providers"] for call in check.calls] == [("avrasya", "kgm")]
    assert avrasya.starts == 1 and kgm.starts == 1
    lines = reply.text.split("\n")
    assert lines[:-1] == [
        f"🚗 {texts.format_plate_for_telegram(_PLATE)}",
        "",
        texts.RESULT_STATUS_FAILED,
        "",
        _FINES_OFF_NONE,
        f"{_TUNNEL} — {_UNAVAILABLE}",
        f"{_ROADS} — {_UNAVAILABLE}",
        "",
        _TOTAL_UNKNOWN,
        texts.RESULT_INCOMPLETE_WARNING,
        "",
    ]
    # Время проверки — настоящие часы сервиса проверок (не _NOW).
    assert lines[-1].startswith("🕐 Попытка проверки ")
    assert "transport" not in reply.text and "0 ₺" not in reply.text
    assert "(на " not in reply.text  # своей истории нет
    assert reply.cta_buttons is None
    assert _rows(reply) == [_recheck_row(car), _details_row(car, reply), _offer_row(car), _back_row(car)]

    # «📋 Подробнее»: причина у каждой не ответившей категории и пояснение о штрафах.
    details = await _details(controller, car, reply, _NEWCOMER)
    assert details[details.index(f"{_TUNNEL} — {_UNAVAILABLE}") + 1] == _SITE_DOWN
    assert details[details.index(f"{_ROADS} — {_UNAVAILABLE}") + 1] == _SITE_DOWN
    assert details[details.index(_FINES_OFF_NONE) + 1] == _NOTE_OFF_NONE
    assert details.count(texts.UNCHECKED_IS_NOT_NO_DEBT_LINE) == 1
    assert texts.LAST_KNOWN_NOTE_LINE not in details and "transport" not in "\n".join(details)
    # «Подробнее» сайты не запрашивает.
    assert len(check.calls) == 1 and avrasya.starts == 1 and kgm.starts == 1 and gib.factory_calls == 0


@pytest.mark.parametrize("viewer", [_OWNER, _OWNER_2, _MANAGER_TA])
async def test_y984_both_owners_and_the_manager_see_the_last_known_kgm_debt_with_its_date(tmp_path, viewer):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER)
    _seed_history(repos, _OWNER_2)
    car = repos.garage.add_car(telegram_user_id=viewer, car_number=_PLATE)
    controller = _controller(repos, _ManualCheck(_failed("avrasya"), _failed("kgm")), trusted={_MANAGER_TA})

    reply = await _check_now(controller, car, viewer)

    assert reply.text == "\n".join([
        f"🚗 {texts.format_plate_for_telegram(_PLATE)}",
        "",
        texts.RESULT_STATUS_FAILED,
        "",
        _FINES_OFF_NONE,
        _TUNNEL_LAST_0,
        _ROADS_LAST_386,
        "",
        _TOTAL_UNKNOWN,  # прошлые 386 ₺ в итог не входят
        texts.RESULT_INCOMPLETE_WARNING,
        "",
        _ATTEMPT_FOOTER,
    ])
    # Показанные последние данные KGM — виденные; долг по ним — кнопки оплаты.
    # Прямая Avrasya (задача 28.12.2026) не ищется, не показывается и не отмечается.
    assert set(_seen(repos.runs, viewer)) == {"kgm"}
    assert _rows(reply) == [
        _cta_row(), _details_row(car, reply), _recheck_row(car), _offer_row(car), _back_row(car),
    ]

    details = await _details(controller, car, reply, viewer)
    assert "\n".join(details) == "\n".join([
        texts.DETAILS_HEADER,
        "",
        f"🚗 {texts.format_plate_for_telegram(_PLATE)}",
        _ATTEMPT_FOOTER,
        "",
        _FINES_OFF_NONE,
        _NOTE_OFF_NONE,
        "",
        _TUNNEL_LAST_0,
        _SITE_DOWN,
        "Прошлая успешная проверка — 07.12.2026 12:30: 0 ₺.",
        "",
        _ROADS_LAST_386,
        _SITE_DOWN,
        "Прошлая успешная проверка — 07.12.2026 12:30: 386 ₺.",
        "Задолженности по прошлой проверке (07.12.2026):",
        "",
        "Другие проезды:",
        "📅 Проезд без оплаты — 386.00 TL",
        "",
        _TOTAL_UNKNOWN,
        texts.RESULT_INCOMPLETE_WARNING,
        "",
        texts.UNCHECKED_IS_NOT_NO_DEBT_LINE,
        texts.LAST_KNOWN_NOTE_LINE,
    ])
    assert set(_seen(repos.runs, viewer)) == {"kgm"}  # «Подробнее» отметок не добавляет


async def test_a_stranger_with_the_same_plate_gets_no_foreign_last_known_data(tmp_path):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER)
    _seed_history(repos, _OWNER_2)
    car = repos.garage.add_car(telegram_user_id=_STRANGER, car_number=_PLATE)
    controller = _controller(repos, _ManualCheck(_failed("avrasya"), _failed("kgm")))

    reply = await _check_now(controller, car, _STRANGER)

    lines = reply.text.split("\n")
    assert lines[5:7] == [f"{_TUNNEL} — {_UNAVAILABLE}", f"{_ROADS} — {_UNAVAILABLE}"]
    details = "\n".join(await _details(controller, car, reply, _STRANGER))
    for text in (reply.text, details):
        assert "386" not in text and "07.12" not in text
        assert "(на " not in text and "Прошлая успешная проверка" not in text
        assert texts.LAST_KNOWN_NOTE_LINE not in text
    assert _seen(repos.runs, _STRANGER) == {}
    assert reply.cta_buttons is None


async def test_a_linked_client_sees_the_manager_last_known_data_and_no_offer_while_receiving(tmp_path):
    fx = _LinkFixture(tmp_path)
    try:
        car, _ = await fx.manager_car()  # мониторинг менеджера: 19.11 21:00 GİB 500 ₺, Avrasya/KGM без долга
        await fx.link_client(car)
        client_car = fx.garage.get_owned_car_by_number(_CLIENT, _LINK_PLATE)
        controller = _linked_controller(fx, _ManualCheck(_failed("avrasya"), _failed("kgm")))

        reply = await _check_now(controller, client_car, _CLIENT)

        lines = reply.text.split("\n")
        assert lines[2] == texts.RESULT_STATUS_HAS_DEBT
        assert lines[4:7] == [
            f"{_FINES} — 500 ₺ · данные на 19.11 21:00",
            f"{_TUNNEL} — {_UNAVAILABLE} (19.11 долга не было)",
            f"{_ROADS} — {_UNAVAILABLE} (19.11 долга не было)",
        ]
        assert "💰 Итого к оплате — не менее 500 ₺" in lines
        details = await _details(controller, client_car, reply, _CLIENT)
        assert _NOTE_ON_SAVED.format(stamp="19.11.2026 21:00", date="14.12.2026") in details
        assert details.count("Прошлая успешная проверка — 19.11.2026 21:00: 0 ₺.") == 2
        assert reply.offer_monitoring_car_id is None
        # Долг GİB 500 ₺ по сохранённым данным — кнопки оплаты.
        assert _rows(reply) == [
            _cta_row(), _details_row(client_car, reply), _recheck_row(client_car), _back_row(client_car),
        ]
    finally:
        fx.close()


# ---- Причина ошибки (A1) и подвал (A5) ----

@pytest.mark.parametrize("provider, error_type, reason", [
    ("kgm", "transport_error", "сайт не отвечает"),
    ("gib", "transport_error", "сайт не отвечает"),
    ("kgm", "captcha_unavailable", "сайт не пропустил автоматическую проверку"),
    ("kgm", "captcha_rejected", "сайт не пропустил автоматическую проверку"),
    ("gib", "captcha_rejected", "сайт не пропустил автоматическую проверку"),
    ("kgm", "unexpected", "сайт вернул ответ, который не удалось разобрать"),
    ("kgm", "internal_error", "сбой при обработке ответа"),
    ("gib", "internal_error", "сбой при обработке ответа"),
    ("kgm", "rate_limited", "сайт временно ограничил число проверок"),
    ("gib", "rate_limited", "сайт временно ограничил число проверок"),
    ("gib", "daily_quota", "на сегодня исчерпан лимит проверок штрафов"),
    ("kgm", "daily_quota", None),  # суточный лимит — только у GİB
    ("kgm", "timeout", None),  # неизвестный код — строка без причины, как раньше
])
def test_each_error_type_gets_a_plain_reason(provider, error_type, reason):
    others = [_ok(name) for name in ("gib", "avrasya", "kgm") if name != provider]
    if provider == "kgm":
        others = [_ok("gib")]  # прямая Avrasya подменила бы тоннель — здесь только KGM
    result = _unified(_failed(provider, error_type), *others)
    labels = [_FINES] if provider == "gib" else [_TUNNEL, _ROADS]

    main = texts.format_unified_check_result(result).split("\n")
    details = texts.format_unified_check_details(result).split("\n")

    for label in labels:
        assert f"{label} — {_UNAVAILABLE}" in main  # не 0 ₺ и не «долга нет»
        after = details[details.index(f"{label} — {_UNAVAILABLE}") + 1]
        if reason is None:
            assert not after.startswith("Причина:")
        else:
            assert after == f"Причина: {reason}."
    assert texts.UNCHECKED_IS_NOT_NO_DEBT_LINE in details


def test_gib_not_requested_is_not_a_failure_and_never_zero():
    """«Не запрашивался» вне плановой очереди — не сбой сайта: «не
    проверялись», а не «не удалось проверить» и не 0 ₺."""
    text = texts.format_unified_check_result(_unified(_failed("gib", "not_requested"), _ok("avrasya"), _ok("kgm")))
    lines = text.split("\n")
    assert f"{_FINES} — {texts.CATEGORY_NOT_CHECKED_TEXT}" in lines
    assert f"{_FINES} — 0 ₺" not in lines and _UNAVAILABLE not in text
    assert "💰 Итого к оплате — 0 ₺" not in lines


@pytest.mark.parametrize("error_type", ["transport_error", "captcha_rejected", "internal_error", "rate_limited"])
def test_a_failed_direct_avrasya_check_is_never_shown(error_type):
    """Тоннель — раздел KGM: ошибка прямой проверки Avrasya не меняет ни
    главный экран, ни «📋 Подробнее»."""
    for render in (texts.format_unified_check_result, texts.format_unified_check_details):
        with_failure = render(_unified(_ok("gib"), _failed("avrasya", error_type), _ok("kgm")))
        assert with_failure == render(_unified(_ok("gib"), _ok("kgm")))
        assert "Avrasya" not in with_failure and _UNAVAILABLE not in with_failure


@pytest.mark.parametrize("error_type", [
    "transport_error", "captcha_unavailable", "captcha_rejected", "unexpected", "internal_error",
    "rate_limited", "daily_quota", "not_requested", "timeout",
])
def test_raw_error_codes_never_reach_the_text(error_type):
    result = _unified(_failed("gib", error_type), _failed("avrasya", error_type), _failed("kgm", error_type))
    for render in (texts.format_unified_check_result, texts.format_unified_check_details):
        text = render(result)
        assert error_type not in text and "__" not in text
        # Разметка Telethon — только жирный госномер.
        rest = text.replace(texts.format_plate_for_telegram(_PLATE), "")
        assert "_" not in rest and "**" not in rest


def test_the_unchecked_disclaimer_appears_once_and_only_when_something_was_not_checked():
    result = _unified(_ok("gib"), _failed("avrasya"), _failed("kgm"))
    details = texts.format_unified_check_details(result).split("\n")
    assert details.count(texts.UNCHECKED_IS_NOT_NO_DEBT_LINE) == 1
    # Пояснение — в «📋 Подробнее», после итога; на главном экране его нет.
    assert details.index(texts.UNCHECKED_IS_NOT_NO_DEBT_LINE) > details.index(_TOTAL_UNKNOWN)
    assert texts.UNCHECKED_IS_NOT_NO_DEBT_LINE not in texts.format_unified_check_result(result)

    # Частичный ответ KGM показывает свои проверенные дороги; не ответившие
    # дороги названы в «Подробнее» — и это тоже «не проверено» (экран 10a
    # задачи 28.12.2026: пояснение добавляется и для частичного ответа).
    partial = _unified(_ok("gib"), _ok("avrasya"), _partial_kgm(Decimal("50.00")))
    main = texts.format_unified_check_result(partial).split("\n")
    assert f"{_ROADS} — ⚠️ проверены не все дороги · найдено 50 ₺" in main
    assert f"{_TUNNEL} — 0 ₺" in main  # раздел тоннеля ответил
    assert "💰 Итого к оплате — не менее 50 ₺" in main
    partial_details = texts.format_unified_check_details(partial).split("\n")
    assert "Не ответили: Aydın-Denizli Otoyolu." in partial_details
    assert partial_details.count(texts.UNCHECKED_IS_NOT_NO_DEBT_LINE) == 1
    for text in ("\n".join(main), "\n".join(partial_details)):
        assert "partial" not in text and "aydin_denizli" not in text

    complete = _unified(_ok("gib"), _ok("avrasya"), _ok("kgm", Decimal("386.00")))
    for render in (texts.format_unified_check_result, texts.format_unified_check_details):
        assert texts.UNCHECKED_IS_NOT_NO_DEBT_LINE not in render(complete)


def test_the_footer_says_attempt_only_when_no_provider_answered():
    def footer(*providers):
        return texts.format_unified_check_result(_unified(*providers)).split("\n")[-1]

    assert footer(_failed("avrasya"), _failed("kgm")) == _ATTEMPT_FOOTER
    # Частичный ответ KGM — ответ: тоннель и проверенные дороги известны.
    assert footer(_failed("avrasya"), _partial_kgm(Decimal("50.00"))) == _CHECKED_FOOTER
    # KGM не ответил, прямая Avrasya ответила — тоннель по ней.
    assert footer(_ok("avrasya"), _failed("kgm")) == _CHECKED_FOOTER
    assert footer(_ok("avrasya"), _ok("kgm", Decimal("386.00"))) == _CHECKED_FOOTER


# ---- Штрафы по состоянию мониторинга (A3) ----

_SAVED_GIB = ProviderResultAt(
    result=_ok("gib", Decimal("500.00"), at=datetime(2026, 12, 13, 18, 5, tzinfo=timezone.utc), with_items=False),
    finished_at=datetime(2026, 12, 13, 18, 5, tzinfo=timezone.utc),
)
_SAVED_LINE = f"{_FINES} — 500 ₺ · данные на 13.12 21:05"


@pytest.mark.parametrize("gib_state, saved, gib_line, note", [
    ("off", None, _FINES_OFF_NONE, _NOTE_OFF_NONE),
    ("off", _SAVED_GIB, _SAVED_LINE, _NOTE_OFF_SAVED.format(stamp="13.12.2026 21:05")),
    ("on", None, _FINES_ON_NONE, _NOTE_ON_NONE.format(date="14.12.2026")),
    ("on", _SAVED_GIB, _SAVED_LINE, _NOTE_ON_SAVED.format(stamp="13.12.2026 21:05", date="14.12.2026")),
    ("anchor_off", None, _FINES_NONE, _NOTE_ANCHOR_OFF_NONE),
    ("anchor_off", _SAVED_GIB, _SAVED_LINE, _NOTE_ANCHOR_OFF_SAVED.format(stamp="13.12.2026 21:05")),
])
def test_the_gib_block_follows_the_monitoring_state(gib_state, saved, gib_line, note):
    kwargs = {"gib_not_requested": True, "saved_gib": saved, "gib_state": gib_state, "next_pass": _NEXT_PASS}
    result = _unified(_failed("avrasya"), _failed("kgm"))

    lines = texts.format_unified_check_result(result, **kwargs).split("\n")
    details = texts.format_unified_check_details(result, **kwargs).split("\n")

    assert lines[4] == gib_line
    # Сохранённые штрафы — не ответ ЭТОЙ проверки: сайты не ответили —
    # «Попытка проверки», а не «Проверено» (не создавать впечатление проверки
    # в реальном времени).
    assert lines[-1] == _ATTEMPT_FOOTER
    assert details[details.index(gib_line) + 1] == note


def test_the_on_note_names_the_real_schedule_and_no_wrong_daily_limit():
    """Пояснение о плановой проверке — правдивое: 21:00 по времени Турции
    (scheduler_job.py::next_monitoring_slot) и ближайший проход. Суточный
    лимит GİB в новом тексте не называется; назвать неверный — нельзя."""
    kwargs = {"gib_not_requested": True, "gib_state": "on", "next_pass": _NEXT_PASS}
    result = _unified(_ok("avrasya"), _ok("kgm"))
    details = texts.format_unified_check_details(result, **kwargs)
    assert DAILY_REQUEST_LIMIT == 100
    assert _NOTE_ON_NONE.format(date="14.12.2026") in details.split("\n")
    assert "проверок в сутки" not in details or f"не больше {DAILY_REQUEST_LIMIT} проверок в сутки" in details
    assert _FINES_ON_NONE in texts.format_unified_check_result(result, **kwargs).split("\n")


def test_without_the_monitoring_state_the_fines_block_gives_no_monitoring_advice():
    """🔎 Поиск и подтверждение привязки вызывают форматтеры без состояния
    мониторинга: штрафы — без «нужен мониторинг»/«ждёт плановой проверки»,
    пояснение — без совета включить мониторинг."""
    saved = ProviderResultAt(
        result=_ok("gib", Decimal("3000.00"), at=datetime(2026, 11, 28, 18, 7, tzinfo=timezone.utc), with_items=False),
        finished_at=datetime(2026, 11, 28, 18, 7, tzinfo=timezone.utc),
    )
    result = _unified(_ok("avrasya"), _ok("kgm", Decimal("150.00"), with_items=False))
    head = [f"🚗 {texts.format_plate_for_telegram(_PLATE)}", "", texts.RESULT_STATUS_HAS_DEBT, ""]
    tolls = [f"{_TUNNEL} — 0 ₺", f"{_ROADS} — 150 ₺", ""]

    assert texts.format_unified_check_result(result, gib_not_requested=True, saved_gib=saved).split("\n") == [
        *head, f"{_FINES} — 3 000 ₺ · данные на 28.11 21:07", *tolls,
        "💰 Итого к оплате — 3 150 ₺", "", _CHECKED_FOOTER,
    ]
    details = texts.format_unified_check_details(result, gib_not_requested=True, saved_gib=saved).split("\n")
    assert details[details.index(f"{_FINES} — 3 000 ₺ · данные на 28.11 21:07") + 1] == (
        _SEARCH_NOTE_SAVED.format(stamp="28.11.2026 21:07")
    )

    assert texts.format_unified_check_result(result, gib_not_requested=True).split("\n") == [
        *head, _FINES_NONE, *tolls,
        "💰 Итого к оплате — не менее 150 ₺", texts.RESULT_FINES_NO_DATA_WARNING, "", _CHECKED_FOOTER,
    ]
    details = texts.format_unified_check_details(result, gib_not_requested=True).split("\n")
    assert details[details.index(_FINES_NONE) + 1] == _SEARCH_NOTE_NONE

    # GİB не запрашивался и не показывается по сохранённым данным: «не проверялись».
    assert texts.format_unified_check_result(result).split("\n") == [
        *head, f"{_FINES} — {texts.CATEGORY_NOT_CHECKED_TEXT}", *tolls,
        "💰 Итого к оплате — не менее 150 ₺", texts.RESULT_NOT_ALL_CHECKED_WARNING, "", _CHECKED_FOOTER,
    ]


@pytest.mark.parametrize("now, next_pass_date", [
    (datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc), "14.12.2026"),   # 13:00 по Стамбулу — сегодня
    (datetime(2026, 12, 14, 19, 30, tzinfo=timezone.utc), "15.12.2026"),  # 22:30 по Стамбулу — завтра
])
async def test_own_monitoring_on_shows_the_next_scheduled_pass_and_no_offer(tmp_path, monkeypatch, now,
                                                                           next_pass_date):
    monkeypatch.setattr(_FrozenDatetime, "frozen", now)
    repos = _Repos(tmp_path)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    # next_check_at подписки не используется: проход — по расписанию 21:00.
    repos.subscriptions.enable(telegram_user_id=_OWNER, telegram_chat_id=_OWNER, plate=_PLATE,
                               next_check_at=datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc))
    controller = _controller(repos, _ManualCheck(_ok("avrasya"), _ok("kgm")))

    reply = await _check_now(controller, car, _OWNER)

    assert _FINES_ON_NONE in reply.text.split("\n")
    assert _NOTE_ON_NONE.format(date=next_pass_date) in await _details(controller, car, reply, _OWNER)
    assert reply.offer_monitoring_car_id is None
    assert _rows(reply) == [_recheck_row(car), _details_row(car, reply), _back_row(car)]


async def test_a_manager_sees_monitoring_on_when_any_owner_monitors_the_plate(tmp_path):
    repos = _Repos(tmp_path)
    repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    repos.subscriptions.enable(telegram_user_id=_OWNER, telegram_chat_id=_OWNER, plate=_PLATE)
    manager_car = repos.garage.add_car(telegram_user_id=_MANAGER_TA, car_number=_PLATE)
    newcomer_car = repos.garage.add_car(telegram_user_id=_NEWCOMER, car_number=_PLATE)
    controller = _controller(repos, _ManualCheck(_ok("avrasya"), _ok("kgm")), trusted={_MANAGER_TA})

    manager_reply = await _check_now(controller, manager_car, _MANAGER_TA)
    assert _FINES_ON_NONE in manager_reply.text.split("\n")
    assert _NOTE_ON_NONE.format(date="14.12.2026") in await _details(controller, manager_car, manager_reply,
                                                                     _MANAGER_TA)
    assert manager_reply.offer_monitoring_car_id is None

    # Обычный пользователь — только своё состояние: у него мониторинг выключен.
    newcomer_reply = await _check_now(controller, newcomer_car, _NEWCOMER)
    assert _FINES_OFF_NONE in newcomer_reply.text.split("\n")
    assert _NOTE_OFF_NONE in await _details(controller, newcomer_car, newcomer_reply, _NEWCOMER)
    assert newcomer_reply.offer_monitoring_car_id == newcomer_car.id


async def test_rows_of_the_gib_queue_are_not_monitoring(tmp_path, monkeypatch):
    def plan_forbidden(*_args, **_kwargs):
        raise AssertionError("ручная проверка спланировала очередь GİB")

    monkeypatch.setattr(GibCheckQueue, "plan", plan_forbidden)
    repos = _Repos(tmp_path)
    queue = GibCheckQueue(repos.db)
    try:
        queue.ensure([_PLATE], seed_last_success=lambda _plate: None)  # номер остался в очереди
        car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
        controller = _controller(repos, _ManualCheck(_ok("avrasya"), _ok("kgm")))

        reply = await _check_now(controller, car, _OWNER)

        assert _FINES_OFF_NONE in reply.text.split("\n")
        assert _NOTE_OFF_NONE in await _details(controller, car, reply, _OWNER)
        assert reply.offer_monitoring_car_id == car.id
    finally:
        queue.close()


# ---- «▶️ Включить мониторинг» (A4) ----

async def test_pressing_the_offer_enables_one_subscription_idempotently_with_a_new_message(tmp_path):
    repos = _Repos(tmp_path)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    client = _FakeTelethonClient()
    register(client, _controller(repos, _ManualCheck()), known_users_repository=None)
    card = f"🚗 {texts.format_plate_for_telegram(_PLATE)}\nМониторинг: 🟢 ON"

    for _ in range(2):  # повторное нажатие той же кнопки ничего не дублирует
        event = _FakeCallbackEvent(
            data=encode_car_action_callback("offer_monitor_on", car.id), sender_id=_OWNER, chat_id=_OWNER,
        )
        await client.callback_handler(event)

        # Новое сообщение: результат проверки над ним не редактируется.
        assert [call[0] for call in event.calls] == ["answer", "respond"]
        _, text, buttons = event.calls[1]
        assert text == f"{texts.MONITORING_OFFER_ENABLED_TEXT}\n\n{card}"
        assert [[button.text for button in row] for row in buttons] == [
            ["🔎 Проверить сейчас"], ["⏹ Отключить мониторинг"], ["📜 История"], ["🗑 Удалить автомобиль"],
            ["⬅️ Назад"],
        ]

    assert repos.subscriptions.count_active() == 1
    subscription = repos.subscriptions.get(telegram_user_id=_OWNER, plate=_PLATE)
    assert subscription.active and subscription.next_check_at == _NEXT_PASS


async def test_the_offer_rechecks_ownership(tmp_path):
    repos = _Repos(tmp_path)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    controller = _controller(repos, _ManualCheck())

    assert await _press_offer(controller, car, _STRANGER) is None
    assert repos.subscriptions.count_active() == 0


async def test_a_muted_linked_client_is_offered_monitoring_and_the_press_only_unmutes(tmp_path):
    fx = _LinkFixture(tmp_path)
    try:
        car, _ = await fx.manager_car()
        await fx.link_client(car)
        fx.service.set_client_muted(telegram_user_id=_CLIENT, plate=_LINK_PLATE, muted=True)
        client_car = fx.garage.get_owned_car_by_number(_CLIENT, _LINK_PLATE)
        controller = _linked_controller(fx, _ManualCheck(_failed("avrasya"), _failed("kgm")))

        reply = await _check_now(controller, client_car, _CLIENT)
        assert f"{_FINES} — 500 ₺ · данные на 19.11 21:00" in reply.text.split("\n")
        assert _NOTE_ON_SAVED.format(stamp="19.11.2026 21:00", date="14.12.2026") in await _details(
            controller, client_car, reply, _CLIENT,
        )
        assert _rows(reply) == [
            _cta_row(), _details_row(client_car, reply), _recheck_row(client_car), _offer_row(client_car),
            _back_row(client_car),
        ]

        enabled = await _press_offer(controller, client_car, _CLIENT)
        assert enabled.text.startswith(f"{texts.MONITORING_OFFER_ENABLED_TEXT}\n\n")
        assert enabled.car_card_monitoring_active
        # Своей подписки (второй проверки номера) нет — снята только заглушка привязки.
        assert fx.subscriptions.get(telegram_user_id=_CLIENT, plate=_LINK_PLATE) is None
        assert fx.service.client_view(telegram_user_id=_CLIENT, plate=_LINK_PLATE)[1] is True

        again = await _check_now(controller, client_car, _CLIENT)
        assert again.offer_monitoring_car_id is None
    finally:
        fx.close()


async def test_a_linked_client_whose_manager_turned_monitoring_off_gets_no_offer(tmp_path):
    fx = _LinkFixture(tmp_path)
    try:
        car, _ = await fx.manager_car()
        await fx.link_client(car)
        fx.subscriptions.disable(telegram_user_id=_MANAGER, plate=_LINK_PLATE)
        client_car = fx.garage.get_owned_car_by_number(_CLIENT, _LINK_PLATE)
        controller = _linked_controller(fx, _ManualCheck(_failed("avrasya"), _failed("kgm")))

        reply = await _check_now(controller, client_car, _CLIENT)
        assert _NOTE_ANCHOR_OFF_SAVED.format(stamp="19.11.2026 21:00") in await _details(
            controller, client_car, reply, _CLIENT,
        )
        assert reply.offer_monitoring_car_id is None
        assert _rows(reply) == [
            _cta_row(), _details_row(client_car, reply), _recheck_row(client_car), _back_row(client_car),
        ]

        # Кнопка из старого сообщения ничего не обещает и подписку не создаёт.
        stale = await _press_offer(controller, client_car, _CLIENT)
        assert texts.MONITORING_OFFER_ENABLED_TEXT not in stale.text
        assert stale.car_card_monitoring_active is False
        assert fx.subscriptions.get(telegram_user_id=_CLIENT, plate=_LINK_PLATE) is None
    finally:
        fx.close()


async def test_adding_a_car_offers_monitoring_until_it_is_on(tmp_path):
    repos = _Repos(tmp_path)
    controller = _controller(repos, _ManualCheck())

    added = await controller.handle_text(_PLATE, chat_id=_OWNER, telegram_user_id=_OWNER)
    car = repos.garage.get_owned_car_by_number(_OWNER, _PLATE)
    check_row = [("🔎 Проверить сейчас", encode_car_action_callback("check", car.id))]
    assert _rows(added) == [check_row, _offer_row(car)]

    await _press_offer(controller, car, _OWNER)
    again = await controller.handle_text(_PLATE, chat_id=_OWNER, telegram_user_id=_OWNER)
    assert again.offer_monitoring_car_id is None
    assert _rows(again) == [check_row]


async def test_a_manager_gets_check_monitoring_and_client_rows_after_adding_a_car(tmp_path):
    fx = _LinkFixture(tmp_path)
    try:
        added = await fx.controller.handle_text(_LINK_PLATE, chat_id=_MANAGER, telegram_user_id=_MANAGER)
        assert [[text for text, _ in row] for row in _rows(added)] == [
            ["🔎 Проверить сейчас"], ["▶️ Включить мониторинг"], ["👤 Привязать клиента"],
        ]
    finally:
        fx.close()


# ---- Последние известные данные (A2) ----

@pytest.mark.parametrize("at, date, time", [
    (datetime(2026, 12, 7, 17, 37, tzinfo=timezone.utc), "07.12.2026", "20:37"),  # как в жалобе
    (datetime(2026, 12, 7, 20, 59, tzinfo=timezone.utc), "07.12.2026", "23:59"),
    (datetime(2026, 12, 7, 21, 0, tzinfo=timezone.utc), "08.12.2026", "00:00"),   # по Стамбулу уже 08.12
])
async def test_the_last_known_date_is_the_istanbul_date(tmp_path, at, date, time):
    """Дата последней известной проверки — по Стамбулу, а не по UTC: и на
    главном экране, и в «📋 Подробнее» (строка и заголовок строк)."""
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER, at=at)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    controller = _controller(repos, _ManualCheck(_failed("avrasya"), _failed("kgm")))

    reply = await _check_now(controller, car, _OWNER)

    lines = reply.text.split("\n")
    assert f"{_ROADS} — {_UNAVAILABLE} (на {date[:5]} — 386 ₺)" in lines
    assert f"{_TUNNEL} — {_UNAVAILABLE} ({date[:5]} долга не было)" in lines
    details = await _details(controller, car, reply, _OWNER)
    assert f"Прошлая успешная проверка — {date} {time}: 386 ₺." in details
    assert f"Задолженности по прошлой проверке ({date}):" in details


async def test_partial_kgm_is_never_used_as_last_known(tmp_path):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER)  # 07.12: KGM 386 ₺
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)

    # Сейчас KGM ответил частично (в проверенных дорогах долга нет): последние
    # данные KGM не показываются, не становятся виденными и не дают кнопок
    # оплаты. Прямая Avrasya (задача 28.12.2026) последними данными не служит.
    controller = _controller(repos, _ManualCheck(_failed("avrasya"), _partial_kgm(Decimal(0))))
    reply = await _check_now(controller, car, _OWNER)
    lines = reply.text.split("\n")
    assert f"{_ROADS} — ⚠️ проверены не все дороги" in lines
    assert f"{_TUNNEL} — 0 ₺" in lines
    details = "\n".join(await _details(controller, car, reply, _OWNER))
    for text in (reply.text, details):
        assert "386" not in text and "07.12" not in text and "Прошлая успешная проверка" not in text
    assert _seen(repos.runs, _OWNER) == {}
    assert reply.cta_buttons is None

    # Сохранённый частичный ответ KGM (10.12) — тоже не «успешная проверка».
    partial_at = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
    repos.runs.save(
        _unified(_ok("avrasya", at=partial_at), _partial_kgm(Decimal("100.00"), at=partial_at), at=partial_at),
        telegram_user_id=_OWNER, telegram_chat_id=_OWNER, initiator="manual",
    )
    controller = _controller(repos, _ManualCheck(_failed("avrasya"), _failed("kgm")))
    reply = await _check_now(controller, car, _OWNER)
    lines = reply.text.split("\n")
    assert _ROADS_LAST_386 in lines and _TUNNEL_LAST_0 in lines
    details = "\n".join(await _details(controller, car, reply, _OWNER))
    assert "Прошлая успешная проверка — 07.12.2026 12:30: 386 ₺." in details.split("\n")
    for text in (reply.text, details):
        assert "100 ₺" not in text and "100.00" not in text
        assert "10.12" not in text  # и последние данные прямой Avrasya 10.12 не показываются


async def test_last_known_amounts_never_enter_the_total(tmp_path):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER, kgm=Decimal("386.00"), avrasya=Decimal("120.00"))
    _seed_gib_run(repos.runs, _PLATE, _OWNER, status=ProviderStatus.HAS_DEBT, amount=Decimal("3000.00"),
                  at=_REFRESH_AT - timedelta(days=1))
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    controller = _controller(repos, _ManualCheck(_ok("avrasya"), _failed("kgm")))

    # Avrasya ответила (долга нет) — тоннель по ней; KGM — нет.
    reply = await _check_now(controller, car, _OWNER)

    lines = reply.text.split("\n")
    assert lines[4:7] == [
        f"{_FINES} — 3 000 ₺ · данные на 06.12 12:30",
        f"{_TUNNEL} — 0 ₺",
        _ROADS_LAST_386,
    ]
    assert lines[8:10] == ["💰 Итого к оплате — не менее 3 000 ₺", texts.RESULT_INCOMPLETE_WARNING]
    assert "3 386" not in reply.text
    details = "\n".join(await _details(controller, car, reply, _OWNER))
    for text in (reply.text, details):
        assert "120 ₺" not in text  # прошлый долг прямой Avrasya не показывается


async def test_a_shown_last_known_kgm_debt_is_not_sent_as_new_by_the_first_monitoring_run(tmp_path):
    amounts = {"kgm": Decimal("386.00"), "avrasya": Decimal(0)}
    repos = _Repos(tmp_path)
    ids = _seed_history(repos, _OWNER, **amounts)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    controller = _controller(repos, _ManualCheck(_failed("avrasya"), _failed("kgm")))

    reply = await _check_now(controller, car, _OWNER)
    assert _ROADS_LAST_386 in reply.text.split("\n")
    assert reply.cta_buttons
    assert _seen(repos.runs, _OWNER) == {"kgm": ids["kgm"]}

    await _press_offer(controller, car, _OWNER)
    assert await _first_monitoring_run(repos, **amounts) == []


async def test_a_last_known_direct_avrasya_debt_is_neither_shown_nor_marked_seen(tmp_path):
    """Задача 28.12.2026: тоннель — раздел KGM, последние данные прямой
    Avrasya не ищутся и не показываются — поэтому и виденными не
    отмечаются: долг, которого пользователь не видел, первая плановая
    проверка присылает (один раз), как и без ручной проверки."""
    amounts = {"kgm": Decimal(0), "avrasya": Decimal("386.00")}
    repos = _Repos(tmp_path)
    ids = _seed_history(repos, _OWNER, **amounts)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    controller = _controller(repos, _ManualCheck(_failed("avrasya"), _failed("kgm")))

    reply = await _check_now(controller, car, _OWNER)
    details = "\n".join(await _details(controller, car, reply, _OWNER))
    for text in (reply.text, details):
        assert "386" not in text
    assert _TUNNEL_LAST_0 in reply.text.split("\n")  # тоннель — по прошлому ответу KGM
    assert reply.cta_buttons is None
    assert _seen(repos.runs, _OWNER) == {"kgm": ids["kgm"]}

    await _press_offer(controller, car, _OWNER)
    sent = await _first_monitoring_run(repos, **amounts)
    assert len(sent) == 1 and "386" in sent[0][1]


@pytest.mark.parametrize("provider", ["kgm", "avrasya"])
async def test_without_seeing_it_the_same_debt_still_comes_as_new(tmp_path, provider):
    """Контроль: проверка менеджера (manager_refresh) сама по себе не база
    сравнения владельца — без показа тот же долг приходит уведомлением."""
    amounts = {"kgm": Decimal(0), "avrasya": Decimal(0), provider: Decimal("386.00")}
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER, **amounts)
    repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    repos.subscriptions.enable(telegram_user_id=_OWNER, telegram_chat_id=_OWNER, plate=_PLATE)

    sent = await _first_monitoring_run(repos, **amounts)

    assert len(sent) == 1 and "386" in sent[0][1]


async def _first_monitoring_run(repos, *, kgm, avrasya):
    """Первая плановая проверка (14.12 21:00): сайты снова отвечают, суммы те же."""
    notifier = _Notifier()
    result = _unified(
        _ok("gib", at=_NEXT_PASS), _ok("avrasya", avrasya, at=_NEXT_PASS), _ok("kgm", kgm, at=_NEXT_PASS),
        at=_NEXT_PASS,
    )
    monitoring = TurkeyMonitoringService(
        _MonitoringCheck(result), repos.runs, repos.subscriptions, notifier, clock=lambda: _NEXT_PASS,
    )
    await monitoring.run_scheduled_batch("21:00")
    return notifier.sent


async def test_a_failed_seen_mark_does_not_lose_the_answer(tmp_path, monkeypatch, caplog):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)

    def broken(**_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(repos.runs, "mark_seen", broken)
    with caplog.at_level(logging.ERROR, logger="reader.turkey_bot.conversation"):
        reply = await _check_now(_controller(repos, _ManualCheck(_failed("avrasya"), _failed("kgm"))), car, _OWNER)

    assert _ROADS_LAST_386 in reply.text.split("\n")
    # Отмечается только KGM (последние данные прямой Avrasya не показываются).
    assert sum("не удалось отметить показанный результат" in r.getMessage() for r in caplog.records) == 1


# ---- 🔎 Поиск менеджера ----

async def _search(controller, query):
    await controller.handle_text(texts.SEARCH_LABEL, chat_id=_MANAGER_TA, telegram_user_id=_MANAGER_TA)
    return await controller.handle_text(query, chat_id=_MANAGER_TA, telegram_user_id=_MANAGER_TA)


# Чья проверка 07.12 — источник последних известных данных: владельца блока
# или другого владельца номера (у _OWNER_2 машины нет — своего блока в Поиске
# у него нет). Поиск менеджера берёт их по всему номеру (правило #89).
_HISTORY_OWNERS = pytest.mark.parametrize(
    "history_owner", [_OWNER, _OWNER_2], ids=["block_owner_history", "other_owner_history"],
)


@_HISTORY_OWNERS
async def test_search_shows_last_known_data_plate_wide_and_marks_nothing_seen(tmp_path, history_owner):
    repos = _Repos(tmp_path)
    _seed_history(repos, history_owner)
    repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    repos.runs.save(  # последняя проверка владельца (её показывает Поиск) — сайты не ответили
        _unified(_failed("avrasya"), _failed("kgm")), telegram_user_id=_OWNER, telegram_chat_id=_OWNER,
        initiator="manual",
    )

    reply = await _search(_controller(repos, _ManualCheck(), trusted={_MANAGER_TA}), _PLATE)

    # В Поиске нет кнопки «📋 Подробнее»: результат целиком, с пояснениями.
    lines = reply.text.split("\n")
    assert lines.index(_FINES_NONE) < lines.index(_TUNNEL_LAST_0) < lines.index(_ROADS_LAST_386)
    assert texts.RESULT_STATUS_FAILED in lines
    assert _TOTAL_UNKNOWN in lines and _ATTEMPT_FOOTER in lines
    assert all(_seen(repos.runs, user) == {} for user in (_MANAGER_TA, _OWNER, _OWNER_2))


@_HISTORY_OWNERS
async def test_search_shows_last_known_gib_when_gib_failed_in_the_shown_run(tmp_path, history_owner):
    repos = _Repos(tmp_path)
    _seed_gib_run(repos.runs, _PLATE, history_owner, status=ProviderStatus.HAS_DEBT, amount=Decimal("2000.00"),
                  at=_REFRESH_AT)
    repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    at = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)
    repos.runs.save(
        _unified(_failed("gib", "daily_quota", at=at), _ok("avrasya", at=at), _ok("kgm", at=at), at=at),
        telegram_user_id=_OWNER, telegram_chat_id=_OWNER, initiator="monitoring_21:00",
    )

    reply = await _search(_controller(repos, _ManualCheck(), trusted={_MANAGER_TA}), _PLATE)

    lines = reply.text.split("\n")
    fines = lines.index(f"{_FINES} — {_UNAVAILABLE} (на 07.12 — 2 000 ₺)")
    assert fines < lines.index(f"{_TUNNEL} — 0 ₺") < lines.index(f"{_ROADS} — 0 ₺")
    assert texts.RESULT_STATUS_INCOMPLETE in lines
    assert _TOTAL_UNKNOWN in lines and "🕐 Проверено 13.12.2026 в 21:00" in lines  # 2 000 ₺ в итог не входят
    assert "daily_quota" not in reply.text
    assert all(_seen(repos.runs, user) == {} for user in (_MANAGER_TA, _OWNER, _OWNER_2))


# ---- Справка (A6) ----

def test_help_texts_describe_the_manual_and_the_scheduled_check_truthfully():
    assert "включить мониторинг (раз в день, 21:00 по времени Турции)." in texts.WELCOME_TEXT
    assert "дважды" not in texts.WELCOME_TEXT
    # «🔎 Проверить сейчас» сразу проверяет тоннель, дороги и мосты; штрафы —
    # только плановой проверкой раз в день при включённом мониторинге.
    for text in (texts.WELCOME_TEXT, texts.HELP_GIB_TEXT, texts.HELP_AVRASYA_TEXT):
        assert "Проверить сейчас" in text and "тоннель, платные дороги и мосты" in text
        assert "раз в день" in text and "мониторинг" in text
        assert "Проверить сейчас» проверит штрафы" not in text
    assert "Штрафы проверяются автоматически раз в день" in texts.WELCOME_TEXT
    assert "21:00 по времени Турции" in texts.HELP_GIB_TEXT and "21:00 по времени Турции" in texts.HELP_AVRASYA_TEXT
    assert "21:00 по времени Турции" in texts.MONITORING_OFFER_ENABLED_TEXT
    # Термины: тоннель — раздел общей системы KGM, в итоге один раз; «не менее».
    assert "долг за тоннель входит в итог один раз" in texts.HELP_TERMS_TEXT
    assert "«Не менее» — часть источников не ответила" in texts.HELP_TERMS_TEXT
    assert "ОДНИМ действием" not in texts.WELCOME_TEXT
    assert "_" not in texts.WELCOME_TEXT and "*" not in texts.WELCOME_TEXT  # разметка Telethon
    assert "проверит штрафы GİB, Avrasya Tüneli и KGM" not in texts.HELP_GIB_TEXT
    assert "Бот проверяет GİB, Avrasya Tüneli и KGM ОДНИМ действием" not in texts.HELP_TERMS_TEXT
    assert "мгновенная проверка" not in texts.HELP_AVRASYA_TEXT
