"""📊 Статистика Turkey-бота с листанием страниц (reader/turkey_bot/
debt_report.py, ConversationController.handle_statistics/
handle_debt_report_page, handlers.py): одно сообщение со страницей списка
машин, кнопки [◀️ Назад][N / M][Вперёд ▶️] и [🔄 Проверить авто с
задолженностью], листание редактированием того же сообщения, отчёт до
проверки и отчёт после неё — независимо. Номера и id синтетические, сети
нет: провайдеры заменены подделкой."""

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from telethon.errors.rpcerrorlist import MessageNotModifiedError

from reader.plate_display import format_plate_for_telegram
from reader.turkey_bot import texts
from reader.turkey_bot.conversation import DEBT_REPORT_EXPIRED, ConversationController
from reader.turkey_bot.conversation_state_repository import TurkeyConversationStateRepository
from reader.turkey_bot.debt_refresh_service import TurkeyDebtRefreshService
from reader.turkey_bot.debt_report import (
    MESSAGE_CHAR_LIMIT,
    DebtReport,
    DebtReportStore,
    page_char_budget,
    paginate_debt_blocks,
)
from reader.turkey_bot.handlers import (
    _send_reply,
    _TELEGRAM_SAFE_TEXT_LIMIT,
    _first_message_buttons,
    _split_telegram_text,
    register,
)
from reader.turkey_bot.keyboards import (
    debt_refresh_button_keyboard,
    decode_debt_report_page_callback,
    encode_debt_report_page_callback,
)
from reader.turkey_bot.known_users_repository import TurkeyBotKnownUsersRepository
from reader.turkey_bot.monitoring.subscription_repository import TurkeyMonitoringSubscriptionRepository
from reader.turkey_bot.statistics_service import TurkeyStatisticsService
from reader.turkey_bot.unified.models import (
    ProviderCheckResult,
    ProviderStatus,
    UnifiedCheckResult,
    derive_overall_status,
    partial_error_type,
    total_amount_for,
)
from reader.turkey_bot.unified.run_repository import TurkeyCheckRunRepository
from reader.turkey_bot.user_cars_repository import TurkeyUserCarsRepository

_MANAGER = 900000001
_CLIENT = 900000101
_TZ = ZoneInfo("Europe/Istanbul")


def _result(provider: str, status: ProviderStatus, amount: Decimal = Decimal(0), *, count: int = 1,
            error_type: str | None = None) -> ProviderCheckResult:
    has_debt = status == ProviderStatus.HAS_DEBT
    return ProviderCheckResult(
        provider=provider, status=status, debt_count=count if has_debt else 0,
        principal_amount=amount if has_debt else Decimal(0), penalty_amount=Decimal(0),
        total_amount=amount if has_debt else Decimal(0), items=(),
        error_type=error_type or ("transport_error" if status == ProviderStatus.ERROR else None),
        checked_at=datetime.now(timezone.utc),
    )


def _run(gib: Decimal, kgm: Decimal = Decimal(0)) -> tuple[ProviderCheckResult, ...]:
    """Полная успешная проверка: GİB и KGM ответили (Avrasya без долга)."""
    return (
        _result("gib", ProviderStatus.HAS_DEBT if gib > 0 else ProviderStatus.NO_DEBT, gib),
        _result("avrasya", ProviderStatus.NO_DEBT),
        _result("kgm", ProviderStatus.HAS_DEBT if kgm > 0 else ProviderStatus.NO_DEBT, kgm),
    )


class _FakeCheckService:
    """Подделка UnifiedTurkeyCheckService для "🔄 Проверить авто с
    задолженностью": ответ по номеру из self.answers, считает вызовы;
    gate — проверка ждёт его (двойное нажатие во время проверки)."""

    def __init__(self):
        self.answers: dict[str, tuple[ProviderCheckResult, ...]] = {}
        self.calls: list[str] = []
        self.gate: asyncio.Event | None = None

    async def check(self, plate, *, providers=None, **_kwargs):
        self.calls.append(plate)
        if self.gate is not None:
            await self.gate.wait()
        requested = providers
        providers = tuple(
            result for result in self.answers.get(plate, _run(Decimal(0)))
            if requested is None or result.provider in requested
        )
        now = datetime.now(timezone.utc)
        return UnifiedCheckResult(
            plate=plate, started_at=now, finished_at=now, overall_status=derive_overall_status(providers),
            total_amount=total_amount_for(providers), providers=providers,
        )


async def _no_sleep(_seconds):
    pass


class _Fixture:
    def __init__(self):
        self.garage = TurkeyUserCarsRepository(":memory:")
        self.runs = TurkeyCheckRunRepository(":memory:")
        self.subscriptions = TurkeyMonitoringSubscriptionRepository(":memory:")
        self.known_users = TurkeyBotKnownUsersRepository(":memory:")
        self.statistics = TurkeyStatisticsService(self.known_users, self.runs, self.subscriptions)
        self.check_service = _FakeCheckService()
        self.debt_refresh = TurkeyDebtRefreshService(
            self.garage, self.runs, self.check_service, self.statistics, sleep=_no_sleep, gib_scheduled_only=True,
        )
        self.controller = ConversationController(
            TurkeyConversationStateRepository(":memory:"), self.garage, self.runs, self.subscriptions,
            self.statistics, check_service=None, trusted_operator_user_ids=frozenset({_MANAGER}), tz=_TZ,
            debt_refresh_service=self.debt_refresh,
        )

    def car(self, plate: str, *runs: tuple[ProviderCheckResult, ...], owner: int = _CLIENT,
            name: str | None = None, username: str | None = None) -> None:
        """Машина клиента и её проверки (старые раньше, последняя — сейчас)."""
        self.garage.add_car(telegram_user_id=owner, car_number=plate)
        if name or username:
            self.known_users.record_seen(
                telegram_user_id=owner, telegram_chat_id=owner, telegram_username=username,
                first_name=name, last_name=None,
            )
        for days_ago, providers in zip(range(len(runs) - 1, -1, -1), runs):
            self.save(plate, providers, owner=owner, days_ago=days_ago)

    def save(self, plate: str, providers, *, owner: int = _CLIENT, days_ago: int = 0) -> None:
        now = datetime.now(timezone.utc)
        result = UnifiedCheckResult(
            plate=plate, started_at=now, finished_at=now, overall_status=derive_overall_status(providers),
            total_amount=total_amount_for(providers), providers=providers,
        )
        run_id = self.runs.save(result, telegram_user_id=owner, telegram_chat_id=owner, initiator="manual")
        finished_at = (now - timedelta(days=days_ago)).isoformat()
        self.runs._conn.execute("UPDATE turkey_check_runs SET finished_at = ? WHERE id = ?", (finished_at, run_id))
        self.runs._conn.commit()

    async def statistics_reply(self, user: int = _MANAGER):
        return await self.controller.handle_text(texts.STATISTICS_LABEL, chat_id=user, telegram_user_id=user)

    def pages(self, reply) -> list[str]:
        if reply.debt_list_total_pages is None:
            return [reply.text]
        return [
            self.controller.handle_debt_report_page(reply.debt_report_id, page, telegram_user_id=_MANAGER).text
            for page in range(reply.debt_list_total_pages)
        ]


def _plate(index: int) -> str:
    return f"34T{index:03d}AA"


def _cars(fx: _Fixture, count: int) -> list[str]:
    """count машин с разной суммой GİB: по убыванию суммы — _plate(0) первая."""
    plates = [_plate(i) for i in range(count)]
    for i, plate in enumerate(plates):
        fx.car(plate, _run(Decimal(10000 - i * 10)), owner=_CLIENT + i)
    return plates


def _buttons(reply) -> list[list[tuple[str, bytes]]]:
    rows = _first_message_buttons(reply, is_trusted=True, has_extra=bool(reply.extra_texts)) or []
    return [[(button.text, button.data) for button in row] for row in rows]


@pytest.fixture
def fx():
    return _Fixture()


# ---- debt_report: нарезка, хранилище, коды кнопок ----


def test_pages_keep_order_page_size_and_never_cut_a_car():
    blocks = [f"🚗 car {i}\nline" for i in range(12)]

    pages = paginate_debt_blocks(blocks, char_budget=10_000)

    assert [len(page) for page in pages] == [5, 5, 2]
    assert [block for page in pages for block in page] == blocks

    long_block = "X" * 500
    pages = paginate_debt_blocks(["a" * 100, long_block, "b" * 100], char_budget=300)
    assert pages == [["a" * 100], [long_block], ["b" * 100]]  # длинный блок — отдельно, целиком


def test_page_budget_keeps_the_whole_message_within_the_handler_limit():
    assert MESSAGE_CHAR_LIMIT == _TELEGRAM_SAFE_TEXT_LIMIT
    head = "H" * 1000
    assert len(head) + page_char_budget(head) + len("\n\n") + len("\n\nСтраница 99 из 99") <= MESSAGE_CHAR_LIMIT


def test_report_render_clamps_the_page():
    report = DebtReport(head="head", pages=("p1", "p2"))

    assert report.render(0) == ("head\n\np1", 0, 2)
    assert report.render(7) == ("head\n\np2", 1, 2)
    assert report.render(-3) == ("head\n\np1", 0, 2)
    assert DebtReport(head="head", pages=()).render(0) == ("head", None, None)


def test_store_forgets_the_oldest_report_beyond_its_limit():
    store = DebtReportStore(limit=2)
    first, second, third = (store.add(DebtReport(head=str(i), pages=())) for i in range(3))

    assert store.get(first) is None
    assert store.get(second).head == "1" and store.get(third).head == "2"
    assert len({first, second, third}) == 3


def test_page_callback_round_trip_and_forged_data():
    data = encode_debt_report_page_callback("0a1b2c3d", 4)

    assert data == b"turkeydebtpg:0a1b2c3d:4"
    assert len(data) <= 64
    assert decode_debt_report_page_callback(data) == ("0a1b2c3d", 4)
    for forged in (b"turkeydebtpg:XYZ:1", b"turkeydebtpg:0a1b2c3d:-1", b"turkeydebtpg:0a1b2c3d", b"debtpg:0a1b2c3d:1", None):
        assert decode_debt_report_page_callback(forged) is None


# ---- открытие статистики: одна и несколько страниц ----


async def test_one_page_has_no_page_line_or_page_buttons_but_keeps_the_check_button(fx):
    plates = _cars(fx, 3)

    reply = await fx.statistics_reply()

    assert not reply.extra_texts
    assert reply.debt_list_total_pages == 1
    assert "Страница" not in reply.text
    assert all(format_plate_for_telegram(plate) in reply.text for plate in plates)
    assert _buttons(reply) == debt_refresh_button_keyboard_data()


def debt_refresh_button_keyboard_data():
    return [[(button.text, button.data) for button in row] for row in debt_refresh_button_keyboard()]


async def test_several_pages_open_on_the_first_page_with_page_buttons(fx):
    plates = _cars(fx, 12)

    reply = await fx.statistics_reply()

    assert not reply.extra_texts  # одно сообщение вместо длинного списка сообщений
    assert (reply.debt_list_page, reply.debt_list_total_pages) == (0, 3)
    assert reply.text.endswith("Страница 1 из 3")
    shown = [plate for plate in plates if format_plate_for_telegram(plate) in reply.text]
    assert shown == plates[:5]
    assert "🕒 Сформировано:" in reply.text
    assert "Автомобилей: 12" in reply.text
    report_id = reply.debt_report_id
    assert _buttons(reply) == [
        [
            ("◀️ Назад", encode_debt_report_page_callback(report_id, 0)),
            ("1 / 3", encode_debt_report_page_callback(report_id, 0)),
            ("Вперёд ▶️", encode_debt_report_page_callback(report_id, 1)),
        ],
        *debt_refresh_button_keyboard_data(),  # прежняя кнопка менеджера на месте
    ]


async def test_paging_forward_and_back_shows_every_car_once_in_order(fx):
    plates = _cars(fx, 12)
    reply = await fx.statistics_reply()
    report_id = reply.debt_report_id

    second = fx.controller.handle_debt_report_page(report_id, 1, telegram_user_id=_MANAGER)
    last = fx.controller.handle_debt_report_page(report_id, 2, telegram_user_id=_MANAGER)
    beyond = fx.controller.handle_debt_report_page(report_id, 9, telegram_user_id=_MANAGER)
    back = fx.controller.handle_debt_report_page(report_id, 0, telegram_user_id=_MANAGER)

    assert second.text.endswith("Страница 2 из 3") and last.text.endswith("Страница 3 из 3")
    assert beyond.text == last.text and beyond.debt_list_page == 2
    assert back.text == reply.text
    assert _buttons(last)[0][2] == ("Вперёд ▶️", encode_debt_report_page_callback(report_id, 2))
    assert _buttons(second)[0][0] == ("◀️ Назад", encode_debt_report_page_callback(report_id, 0))
    order = []
    for page in (reply, second, last):
        order += [plate for plate in plates if format_plate_for_telegram(plate) in page.text]
    assert order == plates  # каждая машина ровно один раз, порядок по сумме прежний


async def test_long_gib_kgm_cards_are_never_cut_and_each_page_is_one_message(fx):
    """Длинные карточки: KGM — последняя известная сумма, у машины несколько
    клиентов с длинными именами. Страница помещается в одно сообщение
    (handlers его не режет), карточка не разрывается между страницами."""
    plates = [_plate(i) for i in range(14)]
    for i, plate in enumerate(plates):
        for j in range(1 + i % 4):
            owner = 7000 + i * 10 + j
            fx.car(
                plate, _run(Decimal(900 - i), Decimal(5000 + i)),
                (_result("gib", ProviderStatus.NO_DEBT), _result("avrasya", ProviderStatus.NO_DEBT),
                 _result("kgm", ProviderStatus.ERROR)),
                owner=owner, name=f"Клиент {'Очень-Длинная-Фамилия ' * 3}{owner}", username=f"client_{owner}",
            )

    reply = await fx.statistics_reply()
    pages = fx.pages(reply)

    assert len(pages) > 2
    for page in pages:
        assert len(page) <= MESSAGE_CHAR_LIMIT
        assert _split_telegram_text(page) == [page]
    for plate in plates:
        holders = [page for page in pages if format_plate_for_telegram(plate) in page]
        assert len(holders) == 1
        card_start = holders[0].index(f"🚗 Госномер: {format_plate_for_telegram(plate)}")
        card = holders[0][card_start:].split("\n\n", 1)[0]
        assert "⚠️ KGM:" in card and "последняя известная" in card  # строки провайдеров при карточке
        assert card.count("👤 Пользователь:") == card.count("🔗 Telegram:") >= 1


async def test_partial_and_last_known_warnings_stay_on_every_page(fx):
    """Неполная проверка KGM и последняя известная сумма не теряются: в
    сводке над списком (на каждой странице) и в карточке машины."""
    _cars(fx, 9)
    fx.car(
        "34PAR001", _run(Decimal(100), Decimal(296)),
        (_result("gib", ProviderStatus.NO_DEBT), _result("avrasya", ProviderStatus.NO_DEBT),
         _result("kgm", ProviderStatus.ERROR, error_type=partial_error_type(["aydin_denizli"]))),
        owner=8001,
    )
    fx.car("34NOD001", (_result("gib", ProviderStatus.ERROR), _result("kgm", ProviderStatus.ERROR)), owner=8002)

    reply = await fx.statistics_reply()
    pages = fx.pages(reply)

    assert len(pages) == 2
    for page in pages:
        assert "⚠️ Последняя известная (провайдер не ответил): 296 ₺" in page
        assert "❔ Нет достоверных данных GİB/KGM: 1 авто" in page
    card_page = next(page for page in pages if format_plate_for_telegram("34PAR001") in page)
    assert "⚠️ KGM: 296 ₺ — последняя известная" in card_page
    assert "проверено частично" in card_page


# ---- отчёт не меняется задним числом, отчёты независимы ----


async def test_an_old_report_keeps_its_own_data_after_new_checks(fx):
    plates = _cars(fx, 7)
    before = await fx.statistics_reply()
    before_page_two = fx.controller.handle_debt_report_page(before.debt_report_id, 1, telegram_user_id=_MANAGER).text

    fx.save(plates[6], _run(Decimal(0)), owner=_CLIENT + 6)  # последняя машина оплатила
    after = await fx.statistics_reply()

    assert after.debt_report_id != before.debt_report_id
    assert "Автомобилей: 6" in after.text and after.debt_list_total_pages == 2
    again = fx.controller.handle_debt_report_page(before.debt_report_id, 1, telegram_user_id=_MANAGER).text
    assert again == before_page_two
    assert format_plate_for_telegram(plates[6]) in again  # старый отчёт показывает данные на момент формирования
    after_text = "\n".join(fx.pages(after))
    assert format_plate_for_telegram(plates[6]) not in after_text


async def test_a_forgotten_report_is_reported_as_expired_and_strangers_cannot_page(fx):
    _cars(fx, 7)
    reply = await fx.statistics_reply()

    assert fx.controller.handle_debt_report_page("deadbeef", 0, telegram_user_id=_MANAGER) is DEBT_REPORT_EXPIRED
    assert fx.controller.handle_debt_report_page(reply.debt_report_id, 1, telegram_user_id=_CLIENT) is None


# ---- обработчики Telegram ----


class _FakeClient:
    def __init__(self):
        self.callback_handler = None
        self.message_handler = None

    def on(self, event_filter):
        from telethon import events

        def decorator(func):
            if isinstance(event_filter, events.CallbackQuery):
                self.callback_handler = func
            elif isinstance(event_filter, events.NewMessage):
                self.message_handler = func
            return func

        return decorator


class _FakeCallback:
    def __init__(self, data: bytes, *, sender_id: int = _MANAGER, not_modified: bool = False):
        self.data = data
        self.sender_id = sender_id
        self.chat_id = sender_id
        self.is_private = True
        self.not_modified = not_modified
        self.calls: list[tuple] = []
        self.link_previews: list[bool] = []

    async def get_sender(self):
        return None

    async def answer(self, *args, **kwargs):
        self.calls.append(("answer", args, kwargs))

    async def edit(self, text, *, buttons=None, link_preview=True):
        if self.not_modified:
            raise MessageNotModifiedError(request=None)
        self.calls.append(("edit", text, buttons))
        self.link_previews.append(link_preview)

    async def respond(self, text, *, buttons=None, link_preview=True):
        self.calls.append(("respond", text, buttons))
        self.link_previews.append(link_preview)

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]


def _handler(fx: _Fixture):
    client = _FakeClient()
    register(client, fx.controller, known_users_repository=None)
    return client.callback_handler


async def test_page_button_edits_the_same_message(fx):
    _cars(fx, 12)
    reply = await fx.statistics_reply()
    event = _FakeCallback(encode_debt_report_page_callback(reply.debt_report_id, 1))

    await _handler(fx)(event)

    assert event.names() == ["answer", "edit"]
    assert event.link_previews == [False]  # листание — без превью ссылок
    _, text, buttons = event.calls[1]
    assert text.endswith("Страница 2 из 3")
    assert [button.text for button in buttons[0]] == ["◀️ Назад", "2 / 3", "Вперёд ▶️"]


async def test_statistics_message_is_sent_without_link_preview(fx):
    # Имя клиента в Telegram-профиле бывает ссылкой — Telegram показал бы её
    # карточку внутри отчёта. Отчёт уходит без превью, текст не меняется.
    _cars(fx, 12)
    reply = await fx.statistics_reply()
    event = _FakeCallback(b"")

    await _send_reply(event, reply, is_trusted=True)

    assert event.names() == ["respond"]
    assert event.calls[0][1] == reply.text
    assert event.link_previews == [False]


async def test_current_page_button_does_not_send_a_copy(fx):
    _cars(fx, 12)
    reply = await fx.statistics_reply()
    event = _FakeCallback(encode_debt_report_page_callback(reply.debt_report_id, 0), not_modified=True)

    await _handler(fx)(event)

    assert event.names() == ["answer"]  # ни нового сообщения, ни ошибки


async def test_expired_report_button_answers_an_alert_and_keeps_the_message(fx):
    event = _FakeCallback(encode_debt_report_page_callback("deadbeef", 1))

    await _handler(fx)(event)

    assert event.calls == [("answer", (texts.DEBT_REPORT_EXPIRED_TEXT,), {"alert": True})]


async def test_page_button_of_an_ordinary_user_is_refused(fx):
    _cars(fx, 12)
    reply = await fx.statistics_reply()
    event = _FakeCallback(encode_debt_report_page_callback(reply.debt_report_id, 1), sender_id=_CLIENT)

    await _handler(fx)(event)

    assert event.calls == [("answer", (texts.UNKNOWN_BUTTON_TEXT,), {"alert": True})]


async def test_check_button_keeps_the_statistics_and_the_result_is_a_new_report(fx):
    """«🔄 Проверить авто с задолженностью»: статистика не исчезает,
    подтверждение — отдельным сообщением, итог — новый отчёт, а старый
    отчёт листается дальше своими данными."""
    plates = _cars(fx, 7)
    before = await fx.statistics_reply()
    handler = _handler(fx)

    pick = _FakeCallback(b"turkeydebtrefreshpick")
    await handler(pick)
    assert "edit" not in pick.names() and pick.names()[-1] == "respond"
    assert pick.calls[-1][1] == texts.format_debt_refresh_prompt(7)

    fx.check_service.answers[plates[0]] = (
        _result("avrasya", ProviderStatus.NO_DEBT), _result("kgm", ProviderStatus.NO_DEBT),
    )
    confirm = _FakeCallback(b"turkeydebtrefreshyes")
    await handler(confirm)

    # Подтверждение теряет кнопки ДО проверки (повторное ✅ ничего не
    # запустит), итог — новым сообщением; сообщение статистики не трогается.
    assert confirm.names() == ["answer", "edit", "respond"]
    assert confirm.calls[1] == ("edit", texts.DEBT_REFRESH_STARTED_TEXT, None)
    result_text, result_buttons = confirm.calls[-1][1], confirm.calls[-1][2]
    assert result_text.startswith("🔄 Проверка завершена\n🕒 Сформировано:")
    assert "ℹ️ GİB не запрашивался" in result_text
    assert result_text.endswith("Страница 1 из 2")
    result_id = decode_debt_report_page_callback(result_buttons[0][2].data)[0]
    assert result_id != before.debt_report_id
    # Итог проверки — без превью; подтверждение и «проверка началась» — как раньше.
    assert pick.link_previews == [True]
    assert confirm.link_previews == [True, False]
    old_page = fx.controller.handle_debt_report_page(before.debt_report_id, 0, telegram_user_id=_MANAGER)
    assert old_page.text == before.text  # отчёт «до» не изменился
    assert sorted(set(fx.check_service.calls)) == sorted(plates)


async def test_double_confirm_starts_one_check(fx):
    plates = _cars(fx, 3)
    fx.check_service.gate = asyncio.Event()

    first = asyncio.create_task(fx.controller.handle_debt_refresh_confirm(telegram_user_id=_MANAGER))
    await asyncio.sleep(0)
    second = await fx.controller.handle_debt_refresh_confirm(telegram_user_id=_MANAGER)
    fx.check_service.gate.set()
    first_reply = await first

    assert second.text == texts.DEBT_REFRESH_IN_PROGRESS_TEXT
    assert first_reply.text.startswith("🔄 Проверка завершена")
    assert sorted(fx.check_service.calls) == sorted(plates)  # каждая машина — один раз


async def test_old_message_check_button_still_works(fx):
    """Сообщения статистики до этого изменения: под ними одна кнопка
    «🔄 Проверить авто с задолженностью» — её код не изменился."""
    _cars(fx, 2)
    old_button = debt_refresh_button_keyboard()[0][0]
    event = _FakeCallback(old_button.data)

    await _handler(fx)(event)

    assert event.calls[-1][0] == "respond"
    assert event.calls[-1][1] == texts.format_debt_refresh_prompt(2)


async def test_long_check_result_still_pages_in_one_message(fx):
    """Ревью: KGM не ответил ни по одной из 35 машин — список номеров в
    итоге проверки ограничен (как у Georgia-бота), и каждая страница нового
    отчёта остаётся одним сообщением Telegram."""
    plates = [_plate(i) for i in range(35)]
    for i, plate in enumerate(plates):
        fx.car(plate, _run(Decimal(500 + i), Decimal(300 + i)), owner=_CLIENT + i)
        fx.check_service.answers[plate] = (
            _result("avrasya", ProviderStatus.NO_DEBT), _result("kgm", ProviderStatus.ERROR),
        )

    reply = await fx.controller.handle_debt_refresh_confirm(telegram_user_id=_MANAGER)
    pages = fx.pages(reply)

    assert "⚠️ Проверено частично: 35" in reply.text
    assert "и ещё 15" in reply.text
    assert len(pages) > 1
    for page in pages:
        assert len(page) <= MESSAGE_CHAR_LIMIT
        assert _split_telegram_text(page) == [page]
    shown = " ".join(page.split("Общая сумма:", 1)[1] for page in pages)
    assert all(shown.count(format_plate_for_telegram(plate)) == 1 for plate in plates)


async def test_confirm_of_an_ordinary_user_does_not_touch_the_message(fx):
    _cars(fx, 2)
    event = _FakeCallback(b"turkeydebtrefreshyes", sender_id=_CLIENT)

    await _handler(fx)(event)

    assert "edit" not in event.names()
    assert fx.check_service.calls == []
