"""
«🔎 Проверить сейчас», когда сайты Avrasya/KGM не отвечают (жалоба по
Y984KK98, 14.12.2026).

- У ошибки провайдера — понятная причина вместо технического кода;
  «не удалось проверить» не выдаётся за «задолженности нет»; если не ответил
  ни один провайдер — в подвале «Попытка проверки».
- Последний успешный результат не ответившего Avrasya/KGM показывается с
  датой проверки — только из проверок, которые пользователь вправе видеть
  (свои, якоря подтверждённой привязки; менеджер — весь номер), никогда не
  входит в итог и отмечается виденным: первая плановая проверка не пришлёт
  тот же долг как новый.
- Блок GİB говорит, включён ли мониторинг автомобиля и когда ближайший
  плановый проход; «▶️ Включить мониторинг» — только там, где нажатие
  действительно его включает (одна подписка, ответ новым сообщением).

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
from reader.turkey_bot.keyboards import encode_car_action_callback, encode_car_open_callback  # noqa: E402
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

_GIB = "🚔 GİB (Штрафы)"
_AVRASYA = "🚇 Avrasya (Тунели)"
_KGM = "🛣 KGM (Платные дороги, включая тунели)"
_UNAVAILABLE = "⚠️ временно не удалось проверить"
_SITE_DOWN = "сайт не отвечает"

_NOTE_OFF_NONE = (
    "ℹ️ GİB в ручной проверке не запрашивается: он проверяется автоматически раз в день (21:00 по времени "
    "Турции) по очереди — только для автомобилей с включённым мониторингом. Мониторинг этого автомобиля "
    "выключен, поэтому сохранённых данных GİB нет. Включите мониторинг кнопкой ниже."
)
_NOTE_OFF_SAVED = (
    "ℹ️ GİB в этой проверке не запрашивался: показан последний сохранённый результат, последняя успешная "
    "проверка GİB — {stamp}. Данные GİB не обновлялись в реальном времени. Мониторинг этого автомобиля "
    "выключен, поэтому GİB больше не проверяется. Включите мониторинг кнопкой ниже."
)
_NOTE_ON_NONE = (
    "ℹ️ GİB в ручной проверке не запрашивается. Мониторинг включён: GİB проверяется автоматически раз в день "
    "(21:00 по времени Турции) по очереди, не больше 100 проверок в сутки. Ближайший плановый проход — "
    "{date} 21:00 (по времени Турции)."
)
_NOTE_ON_SAVED = (
    "ℹ️ GİB в этой проверке не запрашивался: показан последний сохранённый результат, последняя успешная "
    "проверка GİB — {stamp}. Данные GİB не обновлялись в реальном времени. Следующая проверка — по очереди "
    "планового мониторинга, ближайший проход — {date} 21:00 (по времени Турции)."
)
_NOTE_ANCHOR_OFF_NONE = (
    "ℹ️ GİB в ручной проверке не запрашивается: он проверяется автоматически раз в день (21:00 по времени "
    "Турции) — только при включённом мониторинге. Мониторинг этого автомобиля выключен у менеджера, поэтому "
    "сохранённых данных GİB нет. Обратитесь к менеджеру."
)
_NOTE_ANCHOR_OFF_SAVED = (
    "ℹ️ GİB в этой проверке не запрашивался: показан последний сохранённый результат, последняя успешная "
    "проверка GİB — {stamp}. Данные GİB не обновлялись в реальном времени. Мониторинг этого автомобиля "
    "выключен у менеджера — обратитесь к менеджеру."
)
# Прежнее пояснение (🔎 Поиск менеджера: состояние мониторинга не передаётся).
_OLD_NOTE_NONE = (
    "ℹ️ GİB в этой проверке не запрашивался, сохранённых данных GİB нет. "
    "GİB проверяется только плановым проходом по очереди — для автомобилей с включённым мониторингом."
)
_OLD_NOTE_SAVED = (
    "ℹ️ GİB в этой проверке не запрашивался: показан последний сохранённый результат, "
    "последняя успешная проверка GİB — {stamp}. Данные GİB не обновлялись в реальном времени."
)

_KGM_386 = "⚠️ KGM: последняя известная задолженность 386 ₺, проверка 07.12.2026"
_AVRASYA_CLEAN = "⚠️ Avrasya: при последней известной проверке 07.12.2026 задолженности не было"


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
    """KGM ответил частично: одна секция не проверена (ERROR с долгами проверенных)."""
    item = DebtItem(reference=None, amount=amount, description=f"Проезд без оплаты — {amount} TL")
    return ProviderCheckResult(
        provider="kgm", status=ProviderStatus.ERROR, debt_count=1, principal_amount=None, penalty_amount=None,
        total_amount=amount, items=(item,), error_type=partial_error_type(["aydin_denizli"]), checked_at=at,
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


# ---- Y984KK98: никто не включал мониторинг, GİB нет, Avrasya+KGM не отвечают ----

async def test_y984_sites_down_without_monitoring_explain_every_line_and_offer_monitoring(tmp_path):
    repos = _Repos(tmp_path)
    gib = _GibForbidden()
    avrasya, kgm = _SiteDown(AvrasyaTransportError), _SiteDown(KgmTransportError)
    check = _Recording(UnifiedTurkeyCheckService(
        gib.factory, lambda: (_Closeable(), avrasya), lambda: (_Closeable(), kgm), captcha_resolver=_FixedCaptcha(),
    ))
    car = repos.garage.add_car(telegram_user_id=_NEWCOMER, car_number=_PLATE)

    reply = await _check_now(_controller(repos, check), car, _NEWCOMER)

    # Ручная проверка — только Avrasya и KGM, GİB не запрашивается.
    assert gib.factory_calls == 0
    assert [call["providers"] for call in check.calls] == [("avrasya", "kgm")]
    assert avrasya.starts == 1 and kgm.starts == 1
    lines = reply.text.split("\n")
    assert lines[2:9] == [
        "Итоговая сумма не определена",
        f"{_GIB} — ❔ сохранённых данных нет",
        f"{_AVRASYA} — {_UNAVAILABLE}: {_SITE_DOWN}",
        f"{_KGM} — {_UNAVAILABLE}: {_SITE_DOWN}",
        texts.UNCHECKED_IS_NOT_NO_DEBT_LINE,
        _NOTE_OFF_NONE,
        "",
    ]
    assert lines[9].startswith("Попытка проверки: ") and len(lines) == 10
    assert "transport" not in reply.text
    assert "⚠️ KGM:" not in reply.text and texts.LAST_KNOWN_NOTE_LINE not in reply.text  # своей истории нет
    assert reply.cta_buttons is None
    assert _rows(reply) == [_offer_row(car), _back_row(car)]


@pytest.mark.parametrize("viewer", [_OWNER, _OWNER_2, _MANAGER_TA])
async def test_y984_both_owners_and_the_manager_see_the_last_known_kgm_debt_with_its_date(tmp_path, viewer):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER)
    _seed_history(repos, _OWNER_2)
    car = repos.garage.add_car(telegram_user_id=viewer, car_number=_PLATE)
    check = _ManualCheck(_failed("avrasya"), _failed("kgm"))

    reply = await _check_now(_controller(repos, check, trusted={_MANAGER_TA}), car, viewer)

    assert reply.text == "\n".join([
        f"🚗 {texts.format_plate_for_telegram(_PLATE)}",
        "",
        "Итоговая сумма не определена",
        f"{_GIB} — ❔ сохранённых данных нет",
        f"{_AVRASYA} — {_UNAVAILABLE}: {_SITE_DOWN}",
        _AVRASYA_CLEAN,
        f"{_KGM} — {_UNAVAILABLE}: {_SITE_DOWN}",
        _KGM_386,
        texts.UNCHECKED_IS_NOT_NO_DEBT_LINE,
        texts.LAST_KNOWN_NOTE_LINE,
        _NOTE_OFF_NONE,
        "",
        "Детализация:",
        "",
        f"{_KGM} — последняя известная проверка 07.12.2026, сейчас не подтверждено",
        "Проезд без оплаты — 386.00 TL",
        "",
        "Попытка проверки: 14.12.2026 13:00",
    ])
    # Показанные последние данные — виденные; долг по ним — кнопки оплаты.
    assert set(_seen(repos.runs, viewer)) == {"avrasya", "kgm"}
    assert _rows(reply) == [_cta_row(), _offer_row(car), _back_row(car)]


async def test_a_stranger_with_the_same_plate_gets_no_foreign_last_known_data(tmp_path):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER)
    _seed_history(repos, _OWNER_2)
    car = repos.garage.add_car(telegram_user_id=_STRANGER, car_number=_PLATE)

    reply = await _check_now(_controller(repos, _ManualCheck(_failed("avrasya"), _failed("kgm"))), car, _STRANGER)

    assert "386" not in reply.text and "07.12" not in reply.text
    assert "⚠️ KGM:" not in reply.text and "⚠️ Avrasya:" not in reply.text
    assert texts.LAST_KNOWN_NOTE_LINE not in reply.text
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
        assert "⚠️ Avrasya: при последней известной проверке 19.11.2026 задолженности не было" in lines
        assert "⚠️ KGM: при последней известной проверке 19.11.2026 задолженности не было" in lines
        assert _NOTE_ON_SAVED.format(stamp="19.11.2026 21:00", date="14.12.2026") in lines
        assert reply.offer_monitoring_car_id is None
        assert _rows(reply) == [_cta_row(), _back_row(client_car)]  # долг GİB 500 ₺ по сохранённым данным
    finally:
        fx.close()


# ---- Причина ошибки (A1) и подвал (A5) ----

@pytest.mark.parametrize("provider, error_type, line", [
    ("avrasya", "transport_error", f"{_AVRASYA} — {_UNAVAILABLE}: сайт не отвечает"),
    ("kgm", "transport_error", f"{_KGM} — {_UNAVAILABLE}: сайт не отвечает"),
    ("gib", "transport_error", f"{_GIB} — {_UNAVAILABLE}: сайт не отвечает"),
    ("kgm", "captcha_unavailable", f"{_KGM} — {_UNAVAILABLE}: сайт не принял автоматическую проверку (CAPTCHA)"),
    ("avrasya", "captcha_rejected", f"{_AVRASYA} — {_UNAVAILABLE}: сайт не принял автоматическую проверку (CAPTCHA)"),
    ("gib", "captcha_rejected", f"{_GIB} — {_UNAVAILABLE}: сайт не принял автоматическую проверку (CAPTCHA)"),
    ("kgm", "unexpected", f"{_KGM} — {_UNAVAILABLE}: сайт вернул ответ, который не удалось разобрать"),
    ("avrasya", "internal_error", f"{_AVRASYA} — {_UNAVAILABLE}: сбой при обработке ответа"),
    ("avrasya", "rate_limited", f"{_AVRASYA} — {_UNAVAILABLE}: сайт ограничил число проверок, повторите позже"),
    ("kgm", "rate_limited", f"{_KGM} — {_UNAVAILABLE}: сайт ограничил число проверок, повторите позже"),
    ("gib", "rate_limited", f"{_GIB} — {texts.GIB_RATE_LIMITED_LINE}"),
    ("gib", "daily_quota", f"{_GIB} — {_UNAVAILABLE}: исчерпан суточный лимит проверок GİB"),
    ("gib", "not_requested", f"{_GIB} — {_UNAVAILABLE}: не запрашивался"),
    ("kgm", "daily_quota", f"{_KGM} — {_UNAVAILABLE}"),  # суточный лимит — только у GİB
    ("kgm", "timeout", f"{_KGM} — {_UNAVAILABLE}"),  # неизвестный код — строка без причины, как раньше
])
def test_each_error_type_gets_a_plain_reason(provider, error_type, line):
    others = [_ok(name) for name in ("gib", "avrasya", "kgm") if name != provider]
    text = texts.format_unified_check_result(_unified(_failed(provider, error_type), *others))
    assert line in text.split("\n")


@pytest.mark.parametrize("error_type", [
    "transport_error", "captcha_unavailable", "captcha_rejected", "unexpected", "internal_error",
    "rate_limited", "daily_quota", "not_requested", "timeout",
])
def test_raw_error_codes_never_reach_the_text(error_type):
    result = _unified(_failed("gib", error_type), _failed("avrasya", error_type), _failed("kgm", error_type))
    text = texts.format_unified_check_result(result)
    assert error_type not in text and "__" not in text
    # Разметка Telethon — только жирный госномер.
    rest = text.replace(texts.format_plate_for_telegram(_PLATE), "")
    assert "_" not in rest and "**" not in rest


def test_the_unchecked_disclaimer_appears_once_and_only_for_a_real_error():
    lines = texts.format_unified_check_result(_unified(_ok("gib"), _failed("avrasya"), _failed("kgm"))).split("\n")
    assert lines.count(texts.UNCHECKED_IS_NOT_NO_DEBT_LINE) == 1
    assert lines.index(texts.UNCHECKED_IS_NOT_NO_DEBT_LINE) == lines.index(f"{_KGM} — {_UNAVAILABLE}: {_SITE_DOWN}") + 1

    # Частичный ответ KGM показывает свои проверенные дороги — его строка не меняется.
    partial = texts.format_unified_check_result(_unified(_ok("gib"), _ok("avrasya"), _partial_kgm(Decimal("50.00"))))
    assert texts.UNCHECKED_IS_NOT_NO_DEBT_LINE not in partial
    assert f"{_KGM} — ⚠️ проверено частично: по проверенным дорогам 50 ₺; не проверено:" in partial
    assert "partial" not in partial and "aydin_denizli" not in partial

    assert texts.UNCHECKED_IS_NOT_NO_DEBT_LINE not in texts.format_unified_check_result(
        _unified(_ok("gib"), _ok("avrasya"), _ok("kgm", Decimal("386.00"))),
    )


def test_the_footer_says_attempt_only_when_no_provider_answered():
    def footer(*providers):
        return texts.format_unified_check_result(_unified(*providers)).split("\n")[-1]

    assert footer(_failed("avrasya"), _failed("kgm")) == "Попытка проверки: 14.12.2026 13:00"
    assert footer(_failed("avrasya"), _partial_kgm(Decimal("50.00"))) == "Попытка проверки: 14.12.2026 13:00"
    assert footer(_ok("avrasya"), _failed("kgm")) == "Проверено: 14.12.2026 13:00"
    assert footer(_ok("avrasya"), _ok("kgm", Decimal("386.00"))) == "Проверено: 14.12.2026 13:00"


# ---- Блок GİB по состоянию мониторинга (A3) ----

_SAVED_GIB = ProviderResultAt(
    result=_ok("gib", Decimal("500.00"), at=datetime(2026, 12, 13, 18, 5, tzinfo=timezone.utc), with_items=False),
    finished_at=datetime(2026, 12, 13, 18, 5, tzinfo=timezone.utc),
)
_SAVED_LINE = f"{_GIB} — 500 ₺ (данные на 13.12.2026 21:05)"


@pytest.mark.parametrize("gib_state, saved, gib_line, note", [
    ("off", None, f"{_GIB} — ❔ сохранённых данных нет", _NOTE_OFF_NONE),
    ("off", _SAVED_GIB, _SAVED_LINE, _NOTE_OFF_SAVED.format(stamp="13.12.2026 21:05")),
    ("on", None, f"{_GIB} — ⏳ ждёт плановой проверки, успешных проверок пока нет",
     _NOTE_ON_NONE.format(date="14.12.2026")),
    ("on", _SAVED_GIB, _SAVED_LINE, _NOTE_ON_SAVED.format(stamp="13.12.2026 21:05", date="14.12.2026")),
    ("anchor_off", None, f"{_GIB} — ❔ сохранённых данных нет", _NOTE_ANCHOR_OFF_NONE),
    ("anchor_off", _SAVED_GIB, _SAVED_LINE, _NOTE_ANCHOR_OFF_SAVED.format(stamp="13.12.2026 21:05")),
])
def test_the_gib_block_follows_the_monitoring_state(gib_state, saved, gib_line, note):
    lines = texts.format_unified_check_result(
        _unified(_failed("avrasya"), _failed("kgm")), gib_not_requested=True, saved_gib=saved,
        gib_state=gib_state, next_pass=_NEXT_PASS,
    ).split("\n")
    assert lines[3] == gib_line
    assert lines[-3:] == [note, "", "Попытка проверки: 14.12.2026 13:00"]


def test_the_on_note_names_the_real_daily_gib_limit():
    text = texts.format_unified_check_result(
        _unified(_ok("avrasya"), _ok("kgm")), gib_not_requested=True, gib_state="on", next_pass=_NEXT_PASS,
    )
    assert DAILY_REQUEST_LIMIT == 100
    assert f"не больше {DAILY_REQUEST_LIMIT} проверок в сутки" in text


def test_without_the_new_arguments_the_gib_block_is_the_previous_one():
    """🔎 Поиск и подтверждение привязки вызывают форматтер без состояния
    мониторинга — для успешной проверки текст тот же, что и раньше."""
    saved = ProviderResultAt(
        result=_ok("gib", Decimal("3000.00"), at=datetime(2026, 11, 28, 18, 7, tzinfo=timezone.utc), with_items=False),
        finished_at=datetime(2026, 11, 28, 18, 7, tzinfo=timezone.utc),
    )
    result = _unified(_ok("avrasya"), _ok("kgm", Decimal("150.00"), with_items=False))
    head = [f"🚗 {texts.format_plate_for_telegram(_PLATE)}", ""]
    providers = [f"{_AVRASYA} — задолженностей нет", f"{_KGM} — 150 ₺"]

    assert texts.format_unified_check_result(result, gib_not_requested=True, saved_gib=saved).split("\n") == [
        *head, "Итого: 3 150 ₺", f"{_GIB} — 3 000 ₺ (данные на 28.11.2026 21:07)", *providers,
        _OLD_NOTE_SAVED.format(stamp="28.11.2026 21:07"), "", "Проверено: 14.12.2026 13:00",
    ]
    assert texts.format_unified_check_result(result, gib_not_requested=True).split("\n") == [
        *head, "Итоговая сумма может быть неполной", f"{_GIB} — ❔ сохранённых данных нет", *providers,
        _OLD_NOTE_NONE, "", "Проверено: 14.12.2026 13:00",
    ]
    assert texts.format_unified_check_result(result).split("\n") == [
        *head, "Итого: 150 ₺", *providers, "", "Проверено: 14.12.2026 13:00",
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

    reply = await _check_now(_controller(repos, _ManualCheck(_ok("avrasya"), _ok("kgm"))), car, _OWNER)

    lines = reply.text.split("\n")
    assert f"{_GIB} — ⏳ ждёт плановой проверки, успешных проверок пока нет" in lines
    assert _NOTE_ON_NONE.format(date=next_pass_date) in lines
    assert reply.offer_monitoring_car_id is None
    assert _rows(reply) == [_back_row(car)]


async def test_a_manager_sees_monitoring_on_when_any_owner_monitors_the_plate(tmp_path):
    repos = _Repos(tmp_path)
    repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    repos.subscriptions.enable(telegram_user_id=_OWNER, telegram_chat_id=_OWNER, plate=_PLATE)
    manager_car = repos.garage.add_car(telegram_user_id=_MANAGER_TA, car_number=_PLATE)
    newcomer_car = repos.garage.add_car(telegram_user_id=_NEWCOMER, car_number=_PLATE)
    controller = _controller(repos, _ManualCheck(_ok("avrasya"), _ok("kgm")), trusted={_MANAGER_TA})

    manager_reply = await _check_now(controller, manager_car, _MANAGER_TA)
    assert _NOTE_ON_NONE.format(date="14.12.2026") in manager_reply.text.split("\n")
    assert manager_reply.offer_monitoring_car_id is None

    # Обычный пользователь — только своё состояние: у него мониторинг выключен.
    newcomer_reply = await _check_now(controller, newcomer_car, _NEWCOMER)
    assert _NOTE_OFF_NONE in newcomer_reply.text.split("\n")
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

        reply = await _check_now(_controller(repos, _ManualCheck(_ok("avrasya"), _ok("kgm"))), car, _OWNER)

        assert _NOTE_OFF_NONE in reply.text.split("\n")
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
        assert _NOTE_ON_SAVED.format(stamp="19.11.2026 21:00", date="14.12.2026") in reply.text.split("\n")
        assert _rows(reply) == [_cta_row(), _offer_row(client_car), _back_row(client_car)]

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
        assert _NOTE_ANCHOR_OFF_SAVED.format(stamp="19.11.2026 21:00") in reply.text.split("\n")
        assert reply.offer_monitoring_car_id is None
        assert _rows(reply) == [_cta_row(), _back_row(client_car)]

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

@pytest.mark.parametrize("at, date", [
    (datetime(2026, 12, 7, 17, 37, tzinfo=timezone.utc), "07.12.2026"),  # 20:37 по Стамбулу (как в жалобе)
    (datetime(2026, 12, 7, 20, 59, tzinfo=timezone.utc), "07.12.2026"),  # 23:59 по Стамбулу
    (datetime(2026, 12, 7, 21, 0, tzinfo=timezone.utc), "08.12.2026"),   # 00:00 по Стамбулу — уже 08.12
])
async def test_the_last_known_date_is_the_istanbul_date(tmp_path, at, date):
    """Дата последней известной проверки — по Стамбулу, а не по UTC: и в
    строке под провайдером, и в заголовке «Детализация»."""
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER, at=at)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)

    reply = await _check_now(_controller(repos, _ManualCheck(_failed("avrasya"), _failed("kgm"))), car, _OWNER)

    lines = reply.text.split("\n")
    assert f"⚠️ KGM: последняя известная задолженность 386 ₺, проверка {date}" in lines
    assert f"⚠️ Avrasya: при последней известной проверке {date} задолженности не было" in lines
    assert f"{_KGM} — последняя известная проверка {date}, сейчас не подтверждено" in lines


async def test_partial_kgm_is_never_used_as_last_known(tmp_path):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER)  # 07.12: KGM 386 ₺
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)

    # Сейчас KGM ответил частично: показаны его проверенные дороги; последние
    # данные KGM не показываются, не становятся виденными и не дают кнопок оплаты.
    reply = await _check_now(
        _controller(repos, _ManualCheck(_failed("avrasya"), _partial_kgm(Decimal("50.00")))), car, _OWNER,
    )
    lines = reply.text.split("\n")
    assert f"{_KGM} — ⚠️ проверено частично: по проверенным дорогам 50 ₺; не проверено:" in reply.text
    assert "⚠️ KGM:" not in reply.text and "386" not in reply.text
    assert _AVRASYA_CLEAN in lines
    assert set(_seen(repos.runs, _OWNER)) == {"avrasya"}
    assert reply.cta_buttons is None

    # Сохранённый частичный ответ KGM (10.12) — тоже не «успешная проверка».
    partial_at = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
    repos.runs.save(
        _unified(_ok("avrasya", at=partial_at), _partial_kgm(Decimal("100.00"), at=partial_at), at=partial_at),
        telegram_user_id=_OWNER, telegram_chat_id=_OWNER, initiator="manual",
    )
    reply = await _check_now(_controller(repos, _ManualCheck(_failed("avrasya"), _failed("kgm"))), car, _OWNER)
    lines = reply.text.split("\n")
    assert _KGM_386 in lines
    assert "100 ₺" not in reply.text and "100.00" not in reply.text
    assert "⚠️ Avrasya: при последней известной проверке 10.12.2026 задолженности не было" in lines


async def test_last_known_amounts_never_enter_the_total(tmp_path):
    repos = _Repos(tmp_path)
    _seed_history(repos, _OWNER, kgm=Decimal("386.00"), avrasya=Decimal("120.00"))
    _seed_gib_run(repos.runs, _PLATE, _OWNER, status=ProviderStatus.HAS_DEBT, amount=Decimal("3000.00"),
                  at=_REFRESH_AT - timedelta(days=1))
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)

    # Avrasya ответила (долга нет), KGM — нет.
    reply = await _check_now(_controller(repos, _ManualCheck(_ok("avrasya"), _failed("kgm"))), car, _OWNER)

    lines = reply.text.split("\n")
    assert lines[2] == "Итоговая сумма может быть неполной"
    assert f"{_GIB} — 3 000 ₺ (данные на 06.12.2026 12:30)" in lines
    assert _KGM_386 in lines
    assert "⚠️ Avrasya:" not in reply.text and "120 ₺" not in reply.text  # Avrasya ответила сейчас
    assert not any(line.startswith("Итого:") for line in lines) and "3 386" not in reply.text


@pytest.mark.parametrize("provider, line", [
    ("kgm", _KGM_386),
    ("avrasya", "⚠️ Avrasya: последняя известная задолженность 386 ₺, проверка 07.12.2026"),
])
async def test_a_shown_last_known_debt_is_not_sent_as_new_by_the_first_monitoring_run(tmp_path, provider, line):
    amounts = {"kgm": Decimal(0), "avrasya": Decimal(0), provider: Decimal("386.00")}
    repos = _Repos(tmp_path)
    ids = _seed_history(repos, _OWNER, **amounts)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    controller = _controller(repos, _ManualCheck(_failed("avrasya"), _failed("kgm")))

    reply = await _check_now(controller, car, _OWNER)
    assert line in reply.text.split("\n")
    assert reply.cta_buttons
    assert _seen(repos.runs, _OWNER) == {"avrasya": ids["avrasya"], "kgm": ids["kgm"]}

    await _press_offer(controller, car, _OWNER)
    assert await _first_monitoring_run(repos, **amounts) == []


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

    assert _KGM_386 in reply.text.split("\n")
    assert sum("не удалось отметить показанный результат" in r.getMessage() for r in caplog.records) == 2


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

    lines = reply.text.split("\n")
    avrasya = lines.index(f"{_AVRASYA} — {_UNAVAILABLE}: {_SITE_DOWN}")
    assert lines[avrasya + 1] == _AVRASYA_CLEAN
    assert lines[avrasya + 2:avrasya + 7] == [
        f"{_KGM} — {_UNAVAILABLE}: {_SITE_DOWN}", _KGM_386, texts.UNCHECKED_IS_NOT_NO_DEBT_LINE,
        texts.LAST_KNOWN_NOTE_LINE, _OLD_NOTE_NONE,
    ]
    assert "Итоговая сумма не определена" in lines and "Попытка проверки: 14.12.2026 13:00" in lines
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
    gib = lines.index(f"{_GIB} — {_UNAVAILABLE}: исчерпан суточный лимит проверок GİB")
    assert lines[gib + 1] == "⚠️ GİB: последняя известная задолженность 2 000 ₺, проверка 07.12.2026"
    assert "Итоговая сумма может быть неполной" in lines and "Проверено: 13.12.2026 21:00" in lines
    assert all(_seen(repos.runs, user) == {} for user in (_MANAGER_TA, _OWNER, _OWNER_2))


# ---- Справка (A6) ----

def test_help_texts_describe_the_manual_and_the_scheduled_check_truthfully():
    assert "включить регулярный мониторинг (раз в день, 21:00 по времени Турции)." in texts.WELCOME_TEXT
    assert "дважды" not in texts.WELCOME_TEXT
    for text in (texts.WELCOME_TEXT, texts.HELP_TERMS_TEXT, texts.HELP_GIB_TEXT, texts.HELP_AVRASYA_TEXT):
        assert "Проверить сейчас" in text and "Avrasya Tüneli и KGM" in text
        assert "GİB" in text and "автоматически раз в день" in text and "мониторинг" in text
    assert "ОДНИМ действием" not in texts.WELCOME_TEXT
    assert "_" not in texts.WELCOME_TEXT and "*" not in texts.WELCOME_TEXT  # разметка Telethon
    assert "проверит штрафы GİB, Avrasya Tüneli и KGM" not in texts.HELP_GIB_TEXT
    assert "Бот проверяет GİB, Avrasya Tüneli и KGM ОДНИМ действием" not in texts.HELP_TERMS_TEXT
    assert "мгновенная проверка" not in texts.HELP_AVRASYA_TEXT
