"""Экран результата турецкого бота (задача 28.12.2026 «понятный результат
проверки»): три категории — штрафы, Евразийский тоннель, платные дороги и
мосты — итог к оплате, «📋 Подробнее», история и уведомления.

Сценарии задачи: нет долгов; только тоннель; только дороги; только штрафы;
все категории; KGM не ответил; GİB не ответил; в ответе KGM нет раздела
тоннеля; частичный ответ KGM; сохранённые результаты; без двойного учёта;
без повторных уведомлений. Плюс кнопки, права на «📋 Подробнее» и разбор
записей HGS."""

import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest  # noqa: E402

from reader.turkey_bot import texts  # noqa: E402
from reader.turkey_bot.conversation import ConversationController  # noqa: E402
from reader.turkey_bot.conversation_state_repository import TurkeyConversationStateRepository  # noqa: E402
from reader.turkey_bot.handlers import register  # noqa: E402
from reader.turkey_bot.keyboards import (  # noqa: E402
    decode_result_action_callback,
    encode_car_action_callback,
    encode_result_action_callback,
    result_screen_keyboard,
)
from reader.turkey_bot.known_users_repository import TurkeyBotKnownUsersRepository  # noqa: E402
from reader.turkey_bot.monitoring.change_detector import ChangeType, ProviderChange, detect_changes  # noqa: E402
from reader.turkey_bot.monitoring.notification_texts import format_change_notification  # noqa: E402
from reader.turkey_bot.monitoring.subscription_repository import TurkeyMonitoringSubscriptionRepository  # noqa: E402
from reader.turkey_bot.statistics_service import TurkeyStatisticsService  # noqa: E402
from reader.turkey_bot.unified.categories import (  # noqa: E402
    CategoryState,
    build_result_view,
    kgm_item_operator,
    split_kgm,
)
from reader.turkey_bot.unified.models import (  # noqa: E402
    DebtItem,
    OverallStatus,
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    derive_overall_status,
    partial_error_type,
    total_amount_for,
)
from reader.turkey_bot.unified.run_repository import ProviderResultAt, TurkeyCheckRunRepository  # noqa: E402
from reader.turkey_bot.user_cars_repository import TurkeyUserCarsRepository  # noqa: E402
from tests.test_turkey_bot_handlers_check_callback import _FakeCallbackEvent, _FakeTelethonClient  # noqa: E402

_PLATE = "ZZ7777TST"
_OWNER = 5001
_STRANGER = 5002
_NOW = datetime(2026, 12, 28, 18, 14, tzinfo=timezone.utc)        # 21:14 по Стамбулу
_SAVED = datetime(2026, 12, 28, 18, 10, tzinfo=timezone.utc)      # 21:10
_YESTERDAY = datetime(2026, 12, 27, 18, 12, tzinfo=timezone.utc)  # 27.12 21:12
_OLD = datetime(2026, 12, 20, 18, 5, tzinfo=timezone.utc)

_FINES = texts.RESULT_CATEGORY_LABELS["fines"]
_TUNNEL = texts.RESULT_CATEGORY_LABELS["tunnel"]
_ROADS = texts.RESULT_CATEGORY_LABELS["roads"]

_FINE = DebtItem(reference="P1", amount=Decimal(450), description="14.12.2026\nİstanbul\nПревышение скорости\nСумма: 450 ₺")
_TUNNEL_ROW = DebtItem(reference=None, amount=Decimal(1125), operator="avrasya", description=(
    "20.12.2026 14:05\nASYA\nСтоимость: 225 ₺\nШтраф: 900 ₺\nК оплате: 1 125 ₺\nБез штрафа до: 05.01.2027"))
# Строка тоннеля, сохранённая до 28.12.2026: оператора нет, только направление.
_OLD_TUNNEL_ROW = DebtItem(reference=None, amount=Decimal(1125), description=(
    "20.12.2026 14:05\nAVRUPA\nСтоимость: 225 ₺\nК оплате: 1 125 ₺"))
_ROAD_ROW = DebtItem(reference=None, amount=Decimal(530), operator="kgm", description=(
    "18.12.2026 09:41\nGEBZE → İZMİT\nСтоимость: 106 ₺\nШтраф: 424 ₺\nК оплате: 530 ₺"))
_BRIDGE_ROW = DebtItem(reference=None, amount=Decimal(175), operator="yss", description=(
    "22.12.2026 11:02\nYAVUZ SULTAN SELİM KÖPRÜSÜ\nСтоимость: 175 ₺\nК оплате: 175 ₺"))


def _ok(provider, items=(), *, at=_NOW):
    total = sum((item.amount for item in items), Decimal(0))
    status = ProviderStatus.HAS_DEBT if items else ProviderStatus.NO_DEBT
    return ProviderCheckResult(provider, status, len(items), total, Decimal(0), total, tuple(items), None, at)


def _err(provider, error_type, items=(), *, at=_NOW):
    total = sum((item.amount for item in items), Decimal(0))
    return ProviderCheckResult(provider, ProviderStatus.ERROR, len(items), total, None, total, tuple(items),
                               error_type, at)


_AVRASYA_OFF = _err("avrasya", "disabled")


def _run(*providers, at=_NOW, plate=_PLATE):
    return UnifiedCheckResult(plate, at, at, derive_overall_status(providers), total_amount_for(providers),
                              tuple(providers))


def _saved(result):
    return ProviderResultAt(result=result, finished_at=result.checked_at)


def _lines(result, **kwargs):
    return texts.format_unified_check_result(result, gib_not_requested=True, **kwargs).split("\n")


def _categories(lines):
    return lines[4:7]


# ---- 1–5: долги по категориям ----

def test_no_debts_matches_the_agreed_screen():
    text = texts.format_unified_check_result(
        _run(_AVRASYA_OFF, _ok("kgm")), gib_not_requested=True, saved_gib=_saved(_ok("gib", at=_SAVED)),
    )
    assert text == "\n".join([
        f"🚗 {texts.format_plate_for_telegram(_PLATE)}",
        "",
        "✅ Задолженностей не обнаружено",
        "",
        f"{_FINES} — 0 ₺ · данные на 21:10",
        f"{_TUNNEL} — 0 ₺",
        f"{_ROADS} — 0 ₺",
        "",
        "💰 Итого к оплате — 0 ₺",
        "",
        "🕐 Проверено 28.12.2026 в 21:14",
    ])


@pytest.mark.parametrize("kgm_items, gib_items, expected, total", [
    pytest.param((_TUNNEL_ROW,), (), ("0 ₺", "1 125 ₺", "0 ₺"), "1 125 ₺", id="tunnel_only"),
    pytest.param((_ROAD_ROW, _BRIDGE_ROW), (), ("0 ₺", "0 ₺", "705 ₺"), "705 ₺", id="roads_only"),
    pytest.param((), (_FINE,), ("450 ₺", "0 ₺", "0 ₺"), "450 ₺", id="fines_only"),
    pytest.param((_TUNNEL_ROW, _ROAD_ROW, _BRIDGE_ROW), (_FINE,), ("450 ₺", "1 125 ₺", "705 ₺"), "2 280 ₺",
                 id="all_categories"),
])
def test_each_category_has_its_own_line_and_the_total_is_their_sum(kgm_items, gib_items, expected, total):
    lines = _lines(_run(_AVRASYA_OFF, _ok("kgm", kgm_items)), saved_gib=_saved(_ok("gib", gib_items, at=_SAVED)))

    assert lines[2] == texts.RESULT_STATUS_HAS_DEBT
    values = [line.split(" — ", 1)[1].split(" · ")[0] for line in _categories(lines)]
    assert tuple(values) == expected
    assert f"💰 Итого к оплате — {total}" in lines
    assert not any(line.startswith("⚠️") for line in lines)


def test_debt_screen_buttons_put_details_first_and_no_debt_screen_puts_recheck_first():
    def labels(rows):
        return [[button.text for button in row] for row in rows]

    debt = labels(result_screen_keyboard(car_id=7, run_id=9, has_debt=True, details=False,
                                         cta_buttons=(("💳 Оплатить в рублях", "https://t.me/x"),)))
    clean = labels(result_screen_keyboard(car_id=7, run_id=9, has_debt=False, details=False))
    details = labels(result_screen_keyboard(car_id=7, run_id=9, has_debt=False, details=True))

    assert debt == [["💳 Оплатить в рублях"], ["📋 Подробнее"], ["🔄 Проверить повторно"], ["⬅️ Назад"]]
    assert clean == [["🔄 Проверить повторно"], ["📋 Подробнее"], ["⬅️ Назад"]]
    assert details == [["🔄 Проверить повторно"], ["⬅️ Назад"]]


# ---- 6–9: источник не ответил или ответил частично ----

def test_kgm_unavailable_marks_both_tunnel_and_roads_unavailable_never_zero():
    lines = _lines(_run(_AVRASYA_OFF, _err("kgm", "transport_error")), saved_gib=_saved(_ok("gib", at=_SAVED)))

    # Сейчас не ответил никто (штрафы — сохранённые): не «проверено».
    assert lines[2] == texts.RESULT_STATUS_FAILED
    assert lines[-1].startswith("🕐 Попытка проверки ")
    assert _categories(lines)[1:] == [
        f"{_TUNNEL} — {texts.CATEGORY_UNAVAILABLE_TEXT}", f"{_ROADS} — {texts.CATEGORY_UNAVAILABLE_TEXT}",
    ]
    assert "💰 Итого к оплате — не определено" in lines
    assert texts.RESULT_INCOMPLETE_WARNING in lines


def test_kgm_unavailable_shows_the_last_known_amounts_with_their_date_but_not_in_the_total():
    last = {"kgm": _saved(_ok("kgm", (_TUNNEL_ROW,), at=_OLD))}
    result = _run(_AVRASYA_OFF, _err("kgm", "transport_error"))
    lines = _lines(result, saved_gib=_saved(_ok("gib", (_FINE,), at=_SAVED)), last_known=last)

    assert _categories(lines)[1] == f"{_TUNNEL} — {texts.CATEGORY_UNAVAILABLE_TEXT} (на 20.12 — 1 125 ₺)"
    assert "💰 Итого к оплате — не менее 450 ₺" in lines  # 1 125 ₺ прошлой проверки в итог не входят
    details = texts.format_unified_check_details(result, gib_not_requested=True, last_known=last)
    assert "Причина: сайт не отвечает." in details
    assert "Прошлая успешная проверка — 20.12.2026 21:05: 1 125 ₺." in details
    assert texts.LAST_KNOWN_NOTE_LINE in details and texts.UNCHECKED_IS_NOT_NO_DEBT_LINE in details


def test_gib_unavailable_is_named_with_its_reason_only_in_details():
    result = _run(_err("gib", "rate_limited"), _AVRASYA_OFF, _ok("kgm"))
    lines = texts.format_unified_check_result(result).split("\n")

    assert _categories(lines)[0] == f"{_FINES} — {texts.CATEGORY_UNAVAILABLE_TEXT}"
    assert "Причина" not in "\n".join(lines)
    assert "Причина: сайт временно ограничил число проверок." in texts.format_unified_check_details(result)


def test_tunnel_section_missing_from_kgm_makes_only_the_tunnel_unknown():
    result = _run(_AVRASYA_OFF, _err("kgm", partial_error_type(("avrasya",)), (_BRIDGE_ROW,)))
    lines = _lines(result, saved_gib=_saved(_ok("gib", at=_SAVED)))

    assert _categories(lines)[1:] == [f"{_TUNNEL} — {texts.CATEGORY_UNAVAILABLE_TEXT}", f"{_ROADS} — 175 ₺"]
    assert "💰 Итого к оплате — не менее 175 ₺" in lines
    assert "Причина: раздел тоннеля не ответил." in texts.format_unified_check_details(result)


def test_partial_kgm_answer_shows_what_was_found_and_names_the_silent_roads():
    result = _run(_AVRASYA_OFF, _err("kgm", partial_error_type(("ika_otoyolu",)), (_ROAD_ROW,)))
    lines = _lines(result, saved_gib=_saved(_ok("gib", at=_SAVED)))

    assert _categories(lines)[1:] == [f"{_TUNNEL} — 0 ₺", f"{_ROADS} — ⚠️ проверены не все дороги · найдено 530 ₺"]
    assert "💰 Итого к оплате — не менее 530 ₺" in lines
    details = texts.format_unified_check_details(result, gib_not_requested=True)
    assert "Не ответили: Kuzey Ege Otoyolu." in details
    assert "Государственные дороги и мосты (KGM):\n📅 18.12.2026 09:41" in details


# ---- 10: сохранённые результаты ----

def test_saved_fines_carry_their_moment_and_the_screen_never_claims_a_live_check():
    result = _run(_AVRASYA_OFF, _ok("kgm"))
    saved = _saved(_ok("gib", (_FINE,), at=_YESTERDAY))

    lines = _lines(result, saved_gib=saved, gib_state="on")
    assert _categories(lines)[0] == f"{_FINES} — 450 ₺ · данные на 27.12 21:12"
    details = texts.format_unified_check_details(result, gib_not_requested=True, saved_gib=saved, gib_state="on")
    assert "показан результат последней проверки штрафов — 27.12.2026 21:12" in details


@pytest.mark.parametrize("gib_state, value", [
    ("on", texts.CATEGORY_WAITING_TEXT),
    ("off", texts.CATEGORY_NO_DATA_MONITORING_OFF_TEXT),
    ("anchor_off", texts.CATEGORY_NO_DATA_TEXT),
    (None, texts.CATEGORY_NO_DATA_TEXT),
])
def test_no_saved_fines_is_never_shown_as_zero(gib_state, value):
    lines = _lines(_run(_AVRASYA_OFF, _ok("kgm")), saved_gib=None, gib_state=gib_state)

    assert _categories(lines)[0] == f"{_FINES} — {value}"
    assert "💰 Итого к оплате — не определено" in lines
    assert texts.RESULT_FINES_NO_DATA_WARNING in lines


# ---- 11: без двойного учёта ----

def test_kgm_categories_always_sum_to_the_kgm_total():
    kgm = _ok("kgm", (_TUNNEL_ROW, _ROAD_ROW, _BRIDGE_ROW))
    tunnel, roads = split_kgm(kgm)
    assert tunnel.amount + roads.amount == kgm.total_amount
    assert (tunnel.amount, roads.amount) == (Decimal(1125), Decimal(705))


def test_old_snapshots_without_an_operator_still_find_the_tunnel_by_its_direction():
    assert kgm_item_operator(_OLD_TUNNEL_ROW) == "avrasya"
    assert kgm_item_operator(DebtItem(reference=None, amount=Decimal(1), description="x\nA → B")) is None
    tunnel, roads = split_kgm(_ok("kgm", (_OLD_TUNNEL_ROW, _ROAD_ROW)))
    assert (tunnel.amount, roads.amount) == (Decimal(1125), Decimal(530))


def test_a_direct_avrasya_answer_never_adds_the_tunnel_twice():
    same = _run(_ok("avrasya", (DebtItem(reference=None, amount=Decimal(1125), description="COLLECTION_FILE"),)),
                _ok("kgm", (_TUNNEL_ROW,)))
    differs = _run(_ok("avrasya", (DebtItem(reference=None, amount=Decimal(2000), description="COLLECTION_FILE"),)),
                   _ok("kgm", (_TUNNEL_ROW,)))

    assert build_result_view(same).total == Decimal(1125)
    view = build_result_view(differs)
    assert view.total == Decimal(1125) and view.direct_tunnel_amount == Decimal(2000)
    assert texts.TUNNEL_SOURCES_DIFFER_NOTE.format(amount="2 000 ₺") in texts.format_unified_check_details(differs)


def test_the_direct_avrasya_fills_in_only_a_tunnel_kgm_did_not_check():
    result = _run(_ok("avrasya", (DebtItem(reference=None, amount=Decimal(300), description="COLLECTION_FILE"),)),
                  _err("kgm", partial_error_type(("avrasya",)), (_ROAD_ROW,)))
    view = build_result_view(result)

    assert view.category("tunnel").from_direct_source and view.category("tunnel").amount == Decimal(300)
    assert view.total == Decimal(830)
    assert "Данные — с сайта Евразийского тоннеля." in texts.format_unified_check_details(result)
    assert "Неоплаченный проезд" in texts.format_unified_check_details(result)


def test_a_switched_off_source_does_not_make_the_check_partial():
    assert derive_overall_status((_AVRASYA_OFF, _ok("kgm"))) == OverallStatus.NO_DEBT
    assert derive_overall_status((_AVRASYA_OFF, _ok("kgm", (_ROAD_ROW,)))) == OverallStatus.HAS_DEBT
    assert derive_overall_status((_AVRASYA_OFF,)) == OverallStatus.ERROR
    assert derive_overall_status((_AVRASYA_OFF, _err("kgm", "transport_error"))) == OverallStatus.ERROR


# ---- 12: без повторных уведомлений ----

def test_the_new_operator_key_never_looks_like_a_change_to_monitoring():
    # Прошлый результат сохранён до 28.12.2026 (без оператора), текущий — с ним.
    previous = _ok("kgm", (_OLD_TUNNEL_ROW,), at=_OLD)
    current = _run(_AVRASYA_OFF, _ok("kgm", (_TUNNEL_ROW,)))
    assert detect_changes({"kgm": previous, "avrasya": None}, current) == []


def test_kgm_notification_breaks_the_amount_down_and_the_parts_sum_to_it():
    current = _ok("kgm", (_TUNNEL_ROW, _ROAD_ROW))
    text = format_change_notification(_PLATE, ProviderChange("kgm", ChangeType.NEW_DEBT, Decimal(0), Decimal(1655)),
                                      current=current)

    assert text.split("\n")[-3:] == ["Из них:", f"{_TUNNEL} — 1 125 ₺", f"{_ROADS} — 530 ₺"]
    assert "🛣 Платные дороги, мосты и Евразийский тоннель" in text
    resolved = format_change_notification(
        _PLATE, ProviderChange("kgm", ChangeType.DEBT_RESOLVED, Decimal(1655), Decimal(0)), current=_ok("kgm"),
    )
    assert "Из них" not in resolved


# ---- 📜 История ----

def test_history_uses_the_same_categories_and_says_what_was_not_checked():
    runs = [
        _run(_AVRASYA_OFF, _ok("kgm", (_TUNNEL_ROW,))),
        _run(_ok("gib"), _AVRASYA_OFF, _err("kgm", partial_error_type(("ika_otoyolu",)))),
        _run(_ok("gib", (_FINE,)), _AVRASYA_OFF, _err("kgm", partial_error_type(("ika_otoyolu",)))),
        _run(_AVRASYA_OFF, _err("kgm", "transport_error")),
        _run(_ok("gib")),
    ]
    [message] = texts.format_history_messages(_PLATE, runs)

    assert message.split("\n")[2:] == [
        "28.12 21:14 — 🔴 1 125 ₺ · штрафы не проверялись",
        "28.12 21:14 — ⚠️ проверено не всё",
        "28.12 21:14 — 🔴 не менее 450 ₺, проверено не всё",
        "28.12 21:14 — ❌ не удалось проверить · штрафы не проверялись",
        "28.12 21:14 — ✅ задолженностей нет · проверялись только штрафы",
    ]


# ---- штрафы HGS ----

def test_hgs_toll_fines_are_shown_as_unpaid_passages():
    hgs = DebtItem(reference="P2", amount=Decimal(265), description=(
        "HGS-01.01.2025 17:10:23-MAHMUTBEY-EDİRNE OTOYOLU ISPARTAKULE Cikis Istasyonu-AVCILAR Giris Istasyonu-\n"
        "Сумма: 265 ₺"))
    bridge = DebtItem(reference="P3", amount=Decimal(50), description=(
        "HGS-01.02.2023 22:38:12-İSTANBUL-FSM KÖPRÜSÜ FSM KÖPRÜSÜ Cikis- Giris-\nСумма: 50 ₺"))
    result = _run(_ok("gib", (hgs, bridge)), _AVRASYA_OFF, _ok("kgm"))

    details = texts.format_unified_check_details(result)

    assert (
        "Неоплаченный проезд по платной дороге (HGS)\n📅 01.01.2025 17:10\nВъезд: AVCILAR\n"
        "Выезд: MAHMUTBEY-EDİRNE OTOYOLU ISPARTAKULE\nСумма: 265 ₺"
    ) in details
    assert "📅 01.02.2023 22:38\nУчасток: İSTANBUL-FSM KÖPRÜSÜ FSM KÖPRÜSÜ\nСумма: 50 ₺" in details
    assert "HGS-" not in details and "Cikis" not in details


# ---- «📋 Подробнее» в боте: та же проверка, права перепроверяются ----

class _Repos:
    def __init__(self, tmp_path):
        db = tmp_path / "users.db"
        self.states = TurkeyConversationStateRepository(db)
        self.garage = TurkeyUserCarsRepository(db)
        self.runs = TurkeyCheckRunRepository(db)
        self.subscriptions = TurkeyMonitoringSubscriptionRepository(db)
        self.statistics = TurkeyStatisticsService(TurkeyBotKnownUsersRepository(db), self.runs, self.subscriptions)


class _FixedCheck:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def check(self, plate, **kwargs):
        self.calls += 1
        return self.result


def _controller(repos, check):
    return ConversationController(
        repos.states, repos.garage, repos.runs, repos.subscriptions, repos.statistics, check,
        gib_scheduled_only=True,
    )


async def test_details_and_back_show_the_same_saved_check_without_a_new_request(tmp_path):
    repos = _Repos(tmp_path)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    check = _FixedCheck(_run(_AVRASYA_OFF, _ok("kgm", (_TUNNEL_ROW, _ROAD_ROW))))
    controller = _controller(repos, check)

    shown = await controller.handle_car_action("check", car.id, chat_id=_OWNER, telegram_user_id=_OWNER)
    screen = shown.result_screen
    assert (screen.car_id, screen.has_debt, screen.details) == (car.id, True, False)

    details = await controller.handle_result_action(
        "details", car.id, screen.run_id, chat_id=_OWNER, telegram_user_id=_OWNER,
    )
    back = await controller.handle_result_action("result", car.id, screen.run_id, chat_id=_OWNER, telegram_user_id=_OWNER)

    assert check.calls == 1
    assert details.text.startswith(texts.DETAILS_HEADER) and "Направление: в Азию" in details.text
    assert details.result_screen.details and details.offer_monitoring_car_id is None
    assert back.text == shown.text and not back.result_screen.details


async def test_a_forged_details_button_never_opens_someone_elses_check(tmp_path):
    repos = _Repos(tmp_path)
    owner_car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    stranger_car = repos.garage.add_car(telegram_user_id=_STRANGER, car_number=_PLATE)
    controller = _controller(repos, _FixedCheck(_run(_AVRASYA_OFF, _ok("kgm", (_ROAD_ROW,)))))
    shown = await controller.handle_car_action("check", owner_car.id, chat_id=_OWNER, telegram_user_id=_OWNER)
    run_id = shown.result_screen.run_id

    # Чужая машина, своя машина с чужой проверкой, несуществующая проверка.
    assert await controller.handle_result_action(
        "details", owner_car.id, run_id, chat_id=_STRANGER, telegram_user_id=_STRANGER) is None
    assert await controller.handle_result_action(
        "details", stranger_car.id, run_id, chat_id=_STRANGER, telegram_user_id=_STRANGER) is None
    assert await controller.handle_result_action(
        "details", owner_car.id, run_id + 100, chat_id=_OWNER, telegram_user_id=_OWNER) is None


def test_result_callbacks_round_trip_and_reject_anything_else():
    data = encode_result_action_callback("details", 12, 345)
    assert decode_result_action_callback(data) == ("details", 12, 345)
    assert decode_result_action_callback(encode_result_action_callback("result", 1, 2)) == ("result", 1, 2)
    for bad in (b"turkeyres:delete:1:2", b"turkeyres:details:1", b"turkeyres:details:x:2", b"turkeyres:",
                encode_car_action_callback("check", 1), None):
        assert decode_result_action_callback(bad) is None
    assert len(encode_result_action_callback("details", 10**9, 10**12)) <= 64  # предел Telegram


async def test_the_details_button_edits_the_result_message_in_place(tmp_path):
    repos = _Repos(tmp_path)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    controller = _controller(repos, _FixedCheck(_run(_AVRASYA_OFF, _ok("kgm"))))
    shown = await controller.handle_car_action("check", car.id, chat_id=_OWNER, telegram_user_id=_OWNER)
    client = _FakeTelethonClient()
    register(client, controller, known_users_repository=None)

    event = _FakeCallbackEvent(data=encode_result_action_callback("details", car.id, shown.result_screen.run_id),
                               sender_id=_OWNER, chat_id=_OWNER)
    await client.callback_handler(event)

    edits = [call for call in event.calls if call[0] == "edit"]
    assert len(edits) == 1 and edits[0][1].startswith(texts.DETAILS_HEADER)
    labels = [button.text for row in edits[0][2] for button in row]
    assert labels == ["🔄 Проверить повторно", "⬅️ Назад"]

    forged = _FakeCallbackEvent(data=encode_result_action_callback("details", car.id, shown.result_screen.run_id),
                                sender_id=_STRANGER, chat_id=_STRANGER)
    await client.callback_handler(forged)
    assert [call[0] for call in forged.calls] == ["answer"]
    assert forged.calls[0][2].get("alert") is True


# ---- исправления по независимому ревью ----

async def test_details_later_never_pick_up_fines_found_after_the_check(tmp_path):
    """«📋 Подробнее» / «⬅️ Назад» на старом сообщении — данные на момент той
    проверки: штраф, найденный позже, туда не попадает."""
    repos = _Repos(tmp_path)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    repos.runs.save(_run(_ok("gib", at=_SAVED), at=_SAVED), telegram_user_id=_OWNER, telegram_chat_id=_OWNER,
                    initiator="monitoring_21:00")
    controller = _controller(repos, _FixedCheck(_run(_AVRASYA_OFF, _ok("kgm"))))
    shown = await controller.handle_car_action("check", car.id, chat_id=_OWNER, telegram_user_id=_OWNER)
    later = _NOW + timedelta(days=1)
    repos.runs.save(_run(_ok("gib", (_FINE,), at=later), at=later), telegram_user_id=_OWNER,
                    telegram_chat_id=_OWNER, initiator="monitoring_21:00")

    run_id = shown.result_screen.run_id
    details = await controller.handle_result_action("details", car.id, run_id, chat_id=_OWNER, telegram_user_id=_OWNER)
    back = await controller.handle_result_action("result", car.id, run_id, chat_id=_OWNER, telegram_user_id=_OWNER)

    saved_line = f"{_FINES} — 0 ₺ · данные на 21:10"
    assert saved_line in shown.text.split("\n")
    assert back.text == shown.text and not back.result_screen.has_debt
    assert saved_line in details.text.split("\n") and "450" not in details.text


def test_saved_data_from_another_year_shows_the_year():
    last_year = datetime(2025, 12, 20, 18, 5, tzinfo=timezone.utc)
    lines = _lines(_run(_AVRASYA_OFF, _ok("kgm")), saved_gib=_saved(_ok("gib", at=last_year)))
    assert f"{_FINES} — 0 ₺ · данные на 20.12.2025 21:05" in lines


def test_history_never_says_no_debt_about_what_was_not_checked():
    text = "\n".join(texts.format_history_messages(_PLATE, [
        _run(_ok("avrasya"), at=_NOW),
        _run(_ok("gib"), _ok("avrasya"), at=_YESTERDAY),
    ]))
    assert "28.12 21:14 — ✅ задолженностей нет · проверялся только тоннель" in text
    assert "27.12 21:12 — ✅ задолженностей нет · не проверялись: дороги и мосты" in text


async def test_long_details_arrive_as_new_messages_and_keep_the_result_screen(tmp_path):
    rows = tuple(
        DebtItem(reference=None, amount=Decimal(100), operator="kgm", description=(
            f"18.12.2026 {9 + i // 60:02d}:{i % 60:02d}\nGEBZE → İZMİT\nСтоимость: 20 ₺\nШтраф: 80 ₺\n"
            "К оплате: 100 ₺"))
        for i in range(70)
    )
    repos = _Repos(tmp_path)
    car = repos.garage.add_car(telegram_user_id=_OWNER, car_number=_PLATE)
    controller = _controller(repos, _FixedCheck(_run(_AVRASYA_OFF, _ok("kgm", rows))))
    shown = await controller.handle_car_action("check", car.id, chat_id=_OWNER, telegram_user_id=_OWNER)
    client = _FakeTelethonClient()
    register(client, controller, known_users_repository=None)

    event = _FakeCallbackEvent(data=encode_result_action_callback("details", car.id, shown.result_screen.run_id),
                               sender_id=_OWNER, chat_id=_OWNER)
    await client.callback_handler(event)

    sent = [call[0] for call in event.calls if call[0] != "answer"]
    assert "edit" not in sent and sent.count("respond") >= 2
