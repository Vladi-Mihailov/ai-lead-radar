"""ThreadsController — раздел Threads-аналитики в inviter_admin_bot
(например «💊 Медицина | Тбилиси»).

Тот же принцип, что и у DmCampaignController: ничего не знает про Telethon,
возвращает BotReply с inline_rows; is_trusted() проверяется заново на
КАЖДОМ входе (кнопка меню, callback, шаг диалога); направление, id заявки и
ссылка на термин из callback_data перепроверяются через ThreadsPanelService.

Что показать — решает reader/threads_monitor/panel.py (только агрегаты:
ни текстов публикаций, ни авторов, ни ссылок)."""

import logging
from collections.abc import Callable

from reader.inviter_admin_bot import threads_callbacks as cb
from reader.inviter_admin_bot.conversation import BotReply
from reader.inviter_admin_bot.conversation_state_repository import (
    AdminBotConversationStateRepository,
    AdminConversationState,
)
from reader.inviter_admin_bot.texts import ACCESS_DENIED_TEXT, BACK_BUTTON_LABEL
from reader.threads_monitor.config import DirectionConfig
from reader.threads_monitor.panel import ThreadsPanelService, custom_period_example, term_ref
from reader.threads_monitor.stats import parse_custom_period

logger = logging.getLogger(__name__)

STEP_AWAITING_THREADS_PERIOD = "awaiting_thr_period"
THREADS_STEPS = frozenset({STEP_AWAITING_THREADS_PERIOD})

InlineRows = list[list[tuple[str, bytes]]]

MENU_ITEMS = (
    (("📊 Спрос сегодня", cb.VIEW_TODAY), ("📈 Динамика спроса", cb.VIEW_TREND)),
    (("💊 Популярные препараты", cb.VIEW_PRODUCTS), ("🆕 Новые препараты", cb.VIEW_NEW_TERMS)),
    (("🚚 Спрос на доставку", cb.VIEW_DELIVERY), ("📥 Входящие заявки", cb.VIEW_INTAKE)),
    (("📋 Статистика", cb.VIEW_STATS), ("📤 Выгрузить Excel", cb.VIEW_EXCEL)),
    (("📡 Источник данных", cb.VIEW_SOURCE), ("⚙️ Настройки", cb.VIEW_SETTINGS)),
)
PERIOD_BUTTONS = (("today", "Сегодня"), ("yesterday", "Вчера"), ("7d", "7 дн"), ("30d", "30 дн"), ("90d", "90 дн"))
CUSTOM_LABEL = "📅 Свой период"
STALE_TEXT = "Кнопка устарела или раздел недоступен."
ERROR_TEXT = "⚠️ Не удалось получить данные. Попробуйте позже."
INTAKE_BUTTONS = (("w", "🔄"), ("d", "✅"), ("x", "✖"), ("del", "🗑"))
INTAKE_DONE = {"w": "в работе", "d": "обработана", "x": "отклонена", "del": "удалена"}


class ThreadsController:
    def __init__(
        self,
        panel: ThreadsPanelService,
        state_repository: AdminBotConversationStateRepository,
        *,
        is_trusted: Callable[[int], bool],
    ):
        self._panel = panel
        self._states = state_repository
        self._is_trusted = is_trusted

    # ---- меню ----

    def menu_labels(self) -> list[str]:
        """Кнопки главного меню бота: по одной на направление."""
        return [d.title for d in self._panel.directions()]

    def handle_text(self, text: str, *, chat_id: int, telegram_user_id: int) -> BotReply | None:
        """None — это не кнопка раздела (AdminBotController продолжит свою
        цепочку)."""
        direction = self._panel.direction_by_title(text.strip())
        if direction is None:
            return None
        if not self._is_trusted(telegram_user_id):
            return _denied()
        self._states.clear(chat_id)
        return self._home(direction)

    # ---- callbacks ----

    def handle_callback(self, data: bytes | None, *, chat_id: int, telegram_user_id: int) -> BotReply | None:
        if not cb.is_threads_callback(data):
            return None
        if not self._is_trusted(telegram_user_id):
            return _denied()
        parsed = cb.decode(data)
        direction = self._panel.direction(parsed.direction) if parsed is not None else None
        if parsed is None or direction is None:
            return BotReply(text=STALE_TEXT, show_main_menu=True)
        try:
            return self._dispatch(parsed, direction, chat_id=chat_id, telegram_user_id=telegram_user_id)
        except Exception as exc:  # БД монитора недоступна/заблокирована — бот не падает
            logger.warning("threads panel: ошибка обработки кнопки (%s)", type(exc).__name__)
            return BotReply(text=ERROR_TEXT, inline_rows=[[(BACK_BUTTON_LABEL, cb.home(direction.id))]])

    def _dispatch(self, parsed: cb.ThreadsCallback, d: DirectionConfig, *, chat_id: int, telegram_user_id: int) -> BotReply:
        if parsed.kind == "home":
            self._states.clear(chat_id)
            return self._home(d)
        if parsed.kind == "toggle":
            self._panel.set_enabled(d, bool(parsed.enabled), by=telegram_user_id)
            logger.info("threads panel: направление %s %s оператором", d.id, "включено" if parsed.enabled else "выключено")
            return self._view(d, cb.VIEW_SETTINGS, cb.NO_PERIOD)
        if parsed.kind == "term":
            term = self._panel.decide_term(d, parsed.ref or "", bool(parsed.approve))
            prefix = (
                ("✅ Отмечено для добавления в справочник: " if parsed.approve else "❌ Отклонено: ") + term
                if term else STALE_TEXT
            )
            return self._view(d, cb.VIEW_NEW_TERMS, cb.NO_PERIOD, prefix=prefix)
        if parsed.kind == "intake":
            action = parsed.intake_action or ""
            if action == "del":
                ok = self._panel.delete_intake(d, int(parsed.intake_id or 0))
            else:
                ok = self._panel.set_intake_status(d, int(parsed.intake_id or 0), cb.INTAKE_ACTIONS[action])
            prefix = f"Заявка #{parsed.intake_id} — {INTAKE_DONE[action]}." if ok else STALE_TEXT
            return self._view(d, cb.VIEW_INTAKE, cb.NO_PERIOD, prefix=prefix)
        # view
        if parsed.period == cb.PERIOD_CUSTOM and parsed.view in cb.PERIOD_VIEWS:
            self._states.set(
                chat_id, telegram_user_id=telegram_user_id, step=STEP_AWAITING_THREADS_PERIOD,
                payload={"direction": d.id, "view": parsed.view},
            )
            return BotReply(
                text=(
                    "Введите период: две даты через дефис, например "
                    f"{custom_period_example(self._panel.today())}, или одну дату."
                ),
                show_cancel_button=True,
            )
        return self._view(d, parsed.view or cb.VIEW_TODAY, parsed.period or cb.NO_PERIOD)

    # ---- шаг «свой период» ----

    def handle_state_input(
        self, state: AdminConversationState, text: str, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply:
        if not self._is_trusted(telegram_user_id):
            return _denied()
        payload = state.payload or {}
        direction = self._panel.direction(str(payload.get("direction", "")))
        view_code = payload.get("view")
        if direction is None or view_code not in cb.PERIOD_VIEWS:
            self._states.clear(chat_id)
            return BotReply(text=STALE_TEXT, show_main_menu=True)
        custom = parse_custom_period(text)
        if custom is None:
            return BotReply(
                text=f"Не понял даты. Пример: {custom_period_example(self._panel.today())}",
                show_cancel_button=True,
            )
        problem = self._panel.check_custom(custom)
        if problem:
            return BotReply(text=f"{problem} Введите другой период.", show_cancel_button=True)
        self._states.clear(chat_id)
        try:
            return self._view(direction, view_code, "custom", custom=custom)
        except Exception as exc:
            logger.warning("threads panel: ошибка отчёта за свой период (%s)", type(exc).__name__)
            return BotReply(text=ERROR_TEXT, show_main_menu=True)

    # ---- экраны ----

    def _home(self, d: DirectionConfig) -> BotReply:
        try:
            state = "🟢 сбор включён" if self._panel.is_enabled(d) else "⚪ сбор выключен"
        except Exception as exc:
            logger.warning("threads panel: состояние направления недоступно (%s)", type(exc).__name__)
            state = "состояние недоступно"
        rows: InlineRows = [
            [(label, cb.view(d.id, code)) for label, code in row] for row in MENU_ITEMS
        ]
        if self._panel.operator_queue_enabled(d):
            rows.append([("🙋 Операторы", cb.view(d.id, cb.VIEW_OPERATORS))])
        return BotReply(text=f"{d.title}\n{state}\n\nВыберите отчёт:", inline_rows=rows)

    def _period_rows(self, d: DirectionConfig, view_code: str, current: str) -> InlineRows:
        buttons = [
            (("• " if key == current else "") + label, cb.view(d.id, view_code, key))
            for key, label in PERIOD_BUTTONS
        ]
        return [
            buttons[:3],
            buttons[3:],
            [
                (("• " if current == "custom" else "") + CUSTOM_LABEL, cb.view(d.id, view_code, cb.PERIOD_CUSTOM)),
                (BACK_BUTTON_LABEL, cb.home(d.id)),
            ],
        ]

    def _view(self, d: DirectionConfig, view_code: str, period_key: str, *, custom=None, prefix: str | None = None) -> BotReply:
        back = [[(BACK_BUTTON_LABEL, cb.home(d.id))]]
        panel = self._panel

        if view_code in cb.PERIOD_VIEWS:
            if period_key not in cb.PERIOD_KEYS and period_key != "custom":
                period_key = cb.PERIOD_VIEWS[view_code]
            period = panel.period(period_key, custom)
            rows = self._period_rows(d, view_code, period_key)
            if view_code == cb.VIEW_EXCEL:
                file = panel.excel(d, period)
                return BotReply(text=file.caption, inline_rows=rows, document=(file.filename, file.content))
            render = {
                cb.VIEW_TREND: panel.trend_text,
                cb.VIEW_PRODUCTS: panel.products_text,
                cb.VIEW_DELIVERY: panel.delivery_text,
                cb.VIEW_STATS: panel.stats_text,
                cb.VIEW_OPERATORS: panel.operators_text,
            }[view_code]
            return BotReply(text=_with_prefix(prefix, render(d, period)), inline_rows=rows)

        if view_code == cb.VIEW_TODAY:
            rows = [[("🔄 Обновить", cb.view(d.id, cb.VIEW_TODAY))]] + back
            return BotReply(text=_with_prefix(prefix, panel.today_text(d)), inline_rows=rows)
        if view_code == cb.VIEW_NEW_TERMS:
            text, terms = panel.new_terms_text(d)
            rows = [
                [(f"✅ {_short(t.term)}", cb.term(d.id, term_ref(t.term), True)),
                 ("❌", cb.term(d.id, term_ref(t.term), False))]
                for t in terms
            ]
            return BotReply(text=_with_prefix(prefix, text), inline_rows=rows + back)
        if view_code == cb.VIEW_INTAKE:
            text, requests = panel.intake(d)
            rows = [
                [(f"#{r.id}", cb.view(d.id, cb.VIEW_INTAKE))]
                + [(icon, cb.intake(d.id, r.id, action)) for action, icon in INTAKE_BUTTONS]
                for r in requests
            ]
            hint = "🔄 в работе · ✅ обработана · ✖ отклонена · 🗑 удалить" if requests else None
            body = text + (f"\n\n{hint}" if hint else "")
            return BotReply(text=_with_prefix(prefix, body), inline_rows=rows + back)
        if view_code == cb.VIEW_SOURCE:
            rows = [[("🔄 Обновить", cb.view(d.id, cb.VIEW_SOURCE))]] + back
            return BotReply(text=_with_prefix(prefix, panel.source_text(d)), inline_rows=rows)
        if view_code == cb.VIEW_SETTINGS:
            enabled = panel.is_enabled(d)
            toggle_label = "⚪ Выключить сбор" if enabled else "🟢 Включить сбор"
            rows = [[(toggle_label, cb.toggle(d.id, not enabled))]] + back
            return BotReply(text=_with_prefix(prefix, panel.settings_text(d)), inline_rows=rows)
        return self._home(d)


def _denied() -> BotReply:
    return BotReply(text=ACCESS_DENIED_TEXT)


def _with_prefix(prefix: str | None, text: str) -> str:
    return f"{prefix}\n\n{text}" if prefix else text


def _short(value: str, limit: int = 24) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"
