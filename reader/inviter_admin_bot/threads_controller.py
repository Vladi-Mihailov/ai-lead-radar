"""ThreadsController — раздел направления в inviter_admin_bot (например
«💊 Медицина | Тбилиси»): рабочее место операторов и отчёты.

Тот же принцип, что и у DmCampaignController: ничего не знает про Telethon,
возвращает BotReply с inline_rows; доступ проверяется заново на КАЖДОМ входе
(кнопка меню, callback, шаг диалога); направление, id заявки и ссылка на
термин из callback_data перепроверяются через ThreadsPanelService.

Доступ и роли:
- роль — из config/threads_directions.yaml (operator_queue.operators:
  admin | operator); доверенные администраторы бота (trusted_admin_user_ids)
  вне этого списка — admin;
- участник раздела, не входящий в доверенные администраторы бота, видит
  только кнопку раздела (handle_member_text), остальной бот ему недоступен;
- оператор: очередь (новые / в работе / обработанные), история, сводная
  статистика и отчёты без Excel, словарь (просмотр), свои уведомления;
- только администратор: Excel, входящие заявки, решения по новым
  названиям, сбор вкл/выкл, 👥 Операторы и работа операторов.

Действия с карточками (взять, ответ, вернуть, …) — namespace thq_,
OperatorQueueDispatcher; отсюда только кнопки открытия карточек.

Что показать — решает reader/threads_monitor/panel.py (только агрегаты и
номера карточек: ни текстов публикаций, ни авторов, ни ссылок)."""

import logging
from collections.abc import Callable

from reader.inviter_admin_bot import threads_callbacks as cb
from reader.inviter_admin_bot.conversation import BotReply
from reader.inviter_admin_bot.conversation_state_repository import (
    AdminBotConversationStateRepository,
    AdminConversationState,
)
from reader.inviter_admin_bot.texts import ACCESS_DENIED_TEXT, BACK_BUTTON_LABEL, CANCEL_BUTTON_LABEL
from reader.threads_monitor import operator_queue as oq
from reader.threads_monitor import queue_views as qv
from reader.threads_monitor.config import ROLE_ADMIN, DirectionConfig
from reader.threads_monitor.panel import ThreadsPanelService, custom_period_example, term_ref
from reader.threads_monitor.stats import parse_custom_period

logger = logging.getLogger(__name__)

STEP_AWAITING_THREADS_PERIOD = "awaiting_thr_period"
THREADS_STEPS = frozenset({STEP_AWAITING_THREADS_PERIOD})

InlineRows = list[list[tuple[str, bytes]]]

MENU_ITEMS = (
    (("🔥 Новые обсуждения", cb.VIEW_NEW_LIST), ("🙋 В работе", cb.VIEW_WORK_LIST)),
    (("✅ Обработанные", cb.VIEW_DONE_LIST), ("📋 История", cb.VIEW_HISTORY)),
    (("📊 Статистика", cb.VIEW_STATS_MAIN), ("💊 Словарь препаратов", cb.VIEW_DICTIONARY)),
    (("👥 Операторы", cb.VIEW_MEMBERS), ("⚙️ Настройки", cb.VIEW_SETTINGS)),
)
# Отчёты внутри «📊 Статистика» (прежние экраны раздела — без изменений).
STATS_REPORTS = (
    (("📊 Спрос сегодня", cb.VIEW_TODAY), ("📈 Динамика спроса", cb.VIEW_TREND)),
    (("💊 Спрос по препаратам", cb.VIEW_PRODUCTS), ("🚚 Спрос на доставку", cb.VIEW_DELIVERY)),
    (("📋 Подробная статистика", cb.VIEW_STATS), ("📡 Источник данных", cb.VIEW_SOURCE)),
    (("🙋 Работа операторов", cb.VIEW_OPERATORS), ("📥 Входящие заявки", cb.VIEW_INTAKE)),
    (("📤 Выгрузить Excel", cb.VIEW_EXCEL),),
)
ADMIN_VIEWS = frozenset({cb.VIEW_EXCEL, cb.VIEW_INTAKE, cb.VIEW_NEW_TERMS, cb.VIEW_OPERATORS, cb.VIEW_MEMBERS})
# Куда ведёт «⬅️ Назад» из вложенных экранов.
PARENT = {
    **{code: cb.VIEW_STATS_MAIN for row in STATS_REPORTS for _label, code in row},
    cb.VIEW_NEW_TERMS: cb.VIEW_DICTIONARY,
}
LIST_KINDS = {cb.VIEW_NEW_LIST: qv.LIST_NEW, cb.VIEW_WORK_LIST: qv.LIST_WORK, cb.VIEW_DONE_LIST: qv.LIST_DONE}
PERIOD_BUTTONS = (("today", "Сегодня"), ("yesterday", "Вчера"), ("7d", "7 дн"), ("30d", "30 дн"), ("90d", "90 дн"))
CUSTOM_LABEL = "📅 Свой период"
STALE_TEXT = "Кнопка устарела или раздел недоступен."
ERROR_TEXT = "⚠️ Не удалось получить данные. Попробуйте позже."
ADMIN_ONLY_TEXT = "🔒 Доступно администраторам раздела."
MEMBER_WELCOME = ("Рабочее место операторов. Новые обсуждения приходят карточками в этот чат; "
                  "раздел — кнопкой ниже.")
INTAKE_BUTTONS = (("w", "🔄"), ("d", "✅"), ("x", "✖"), ("del", "🗑"))
INTAKE_DONE = {"w": "в работе", "d": "обработана", "x": "отклонена", "del": "удалена"}


SOURCE_BUTTONS = ((cb.SOURCE_ALL, "Все источники"), (cb.SOURCE_THREADS, "⚫ Threads"), (cb.SOURCE_TELEGRAM, "🔵 Telegram"))


class ThreadsController:
    def __init__(
        self,
        panel: ThreadsPanelService,
        state_repository: AdminBotConversationStateRepository,
        *,
        is_trusted: Callable[[int], bool],
        trusted_ids: tuple[int, ...] = (),
        demo_available: bool = False,
    ):
        self._panel = panel
        self._states = state_repository
        self._is_trusted = is_trusted
        self._trusted_ids = tuple(trusted_ids)
        self._demo_available = demo_available

    @property
    def panel(self) -> ThreadsPanelService:
        return self._panel

    # ---- доступ ----

    def role(self, user_id: int, direction_id: str | None = None) -> str | None:
        """admin | operator | None. Роль из конфигурации раздела важнее
        статуса доверенного администратора бота; она действует только в
        направлении очереди операторов."""
        role = self._panel.role(user_id, direction_id)
        if role is not None:
            return role
        return ROLE_ADMIN if self._is_trusted(user_id) else None

    def is_member(self, user_id: int) -> bool:
        """Участник раздела из конфигурации (может не быть доверенным
        администратором бота — тогда ему доступен только этот раздел)."""
        return bool(self._member_directions(user_id))

    def _member_directions(self, user_id: int) -> list[DirectionConfig]:
        return [d for d in self._panel.directions() if self._panel.role(user_id, d.id) is not None]

    # ---- меню ----

    def menu_labels(self, user_id: int | None = None) -> list[str]:
        """Кнопки главного меню бота: по одной на направление (участнику,
        не входящему в доверенные, — только направления с его ролью)."""
        if user_id is not None and not self._is_trusted(user_id):
            return [d.title for d in self._member_directions(user_id)]
        return [d.title for d in self._panel.directions()]

    def handle_text(self, text: str, *, chat_id: int, telegram_user_id: int) -> BotReply | None:
        """None — это не кнопка раздела (AdminBotController продолжит свою
        цепочку)."""
        direction = self._panel.direction_by_title(text.strip())
        if direction is None:
            return None
        if self.role(telegram_user_id, direction.id) is None:
            return _denied()
        self._states.clear(chat_id)
        return self._home(direction, telegram_user_id)

    def handle_member_text(self, text: str, *, chat_id: int, telegram_user_id: int) -> BotReply:
        """Текст от участника раздела, не входящего в доверенные
        администраторы бота: только кнопка раздела, «свой период» и /start."""
        if not self.is_member(telegram_user_id):
            return _denied()
        stripped = text.strip()
        direction = self._panel.direction_by_title(stripped)
        if direction is not None:
            if self.role(telegram_user_id, direction.id) is None:
                return self._member_menu(MEMBER_WELCOME, telegram_user_id)
            self._states.clear(chat_id)
            return self._home(direction, telegram_user_id)
        if stripped in ("/start", CANCEL_BUTTON_LABEL):
            self._states.clear(chat_id)
            return self._member_menu(MEMBER_WELCOME, telegram_user_id)
        state = self._states.get(chat_id)
        if state is not None and state.telegram_user_id == telegram_user_id and state.step in THREADS_STEPS:
            return self.handle_state_input(state, text, chat_id=chat_id, telegram_user_id=telegram_user_id)
        return self._member_menu(MEMBER_WELCOME, telegram_user_id)

    def _member_menu(self, text: str, user_id: int | None = None) -> BotReply:
        return BotReply(text=text, member_menu=tuple(self.menu_labels(user_id)))

    def _menu_reply(self, user_id: int, text: str) -> BotReply:
        if self._is_trusted(user_id):
            return BotReply(text=text, show_main_menu=True)
        return self._member_menu(text, user_id)

    # ---- callbacks ----

    def handle_callback(self, data: bytes | None, *, chat_id: int, telegram_user_id: int) -> BotReply | None:
        if not cb.is_threads_callback(data):
            return None
        if self.role(telegram_user_id) is None and not self.is_member(telegram_user_id):
            return _denied()
        parsed = cb.decode(data)
        direction = self._panel.direction(parsed.direction) if parsed is not None else None
        if parsed is None or direction is None:
            return self._menu_reply(telegram_user_id, STALE_TEXT)
        role = self.role(telegram_user_id, direction.id)
        if role is None:
            return _denied()
        admin_only = parsed.kind in ("toggle", "term", "intake", "demo") or (
            parsed.kind == "view" and parsed.view in ADMIN_VIEWS
        )
        if admin_only and role != ROLE_ADMIN:
            return BotReply(text=ADMIN_ONLY_TEXT, inline_rows=[[(BACK_BUTTON_LABEL, cb.home(direction.id))]])
        try:
            return self._dispatch(parsed, direction, role, chat_id=chat_id, telegram_user_id=telegram_user_id)
        except Exception as exc:  # БД монитора недоступна/заблокирована — бот не падает
            logger.warning("threads panel: ошибка обработки кнопки (%s)", type(exc).__name__)
            return BotReply(text=ERROR_TEXT, inline_rows=[[(BACK_BUTTON_LABEL, cb.home(direction.id))]])

    def _dispatch(self, parsed: cb.ThreadsCallback, d: DirectionConfig, role: str, *, chat_id: int,
                  telegram_user_id: int) -> BotReply:
        uid = telegram_user_id
        if parsed.kind == "source":
            return self._view(d, cb.VIEW_STATS_MAIN, parsed.period or "today", uid, role, source=parsed.ref or "all")
        if parsed.kind == "demo":   # обрабатывает ThreadsDemoUI (асинхронно); сюда — только если демо нет
            return BotReply(text="🧪 Демо-режим недоступен.", inline_rows=[[(BACK_BUTTON_LABEL, cb.home(d.id))]])
        if parsed.kind == "home":
            self._states.clear(chat_id)
            return self._home(d, uid)
        if parsed.kind == "toggle":
            self._panel.set_enabled(d, bool(parsed.enabled), by=uid)
            logger.info("threads panel: направление %s %s оператором", d.id, "включено" if parsed.enabled else "выключено")
            return self._view(d, cb.VIEW_SETTINGS, cb.NO_PERIOD, uid, role)
        if parsed.kind == "notify":
            ok = self._panel.set_notify(uid, bool(parsed.enabled))
            prefix = (("🔔 Уведомления о новых обсуждениях включены." if parsed.enabled
                       else "🔕 Уведомления выключены: карточки можно открыть в «🔥 Новые обсуждения».")
                      if ok else "Вы не в списке операторов — карточки вам не приходят.")
            return self._view(d, cb.VIEW_SETTINGS, cb.NO_PERIOD, uid, role, prefix=prefix)
        if parsed.kind == "term":
            term = self._panel.decide_term(d, parsed.ref or "", bool(parsed.approve))
            prefix = (
                ("✅ Отмечено для добавления в справочник: " if parsed.approve else "❌ Отклонено: ") + term
                if term else STALE_TEXT
            )
            return self._view(d, cb.VIEW_NEW_TERMS, cb.NO_PERIOD, uid, role, prefix=prefix)
        if parsed.kind == "intake":
            action = parsed.intake_action or ""
            if action == "del":
                ok = self._panel.delete_intake(d, int(parsed.intake_id or 0))
            else:
                ok = self._panel.set_intake_status(d, int(parsed.intake_id or 0), cb.INTAKE_ACTIONS[action])
            prefix = f"Заявка #{parsed.intake_id} — {INTAKE_DONE[action]}." if ok else STALE_TEXT
            return self._view(d, cb.VIEW_INTAKE, cb.NO_PERIOD, uid, role, prefix=prefix)
        if parsed.kind == "page":
            return self._list(d, parsed.view or cb.VIEW_NEW_LIST, int(parsed.page or 0), uid)
        # view
        if parsed.period == cb.PERIOD_CUSTOM and parsed.view in cb.PERIOD_VIEWS:
            self._states.set(
                chat_id, telegram_user_id=uid, step=STEP_AWAITING_THREADS_PERIOD,
                payload={"direction": d.id, "view": parsed.view},
            )
            return BotReply(
                text=(
                    "Введите период: две даты через дефис, например "
                    f"{custom_period_example(self._panel.today())}, или одну дату."
                ),
                show_cancel_button=True,
            )
        return self._view(d, parsed.view or cb.VIEW_STATS_MAIN, parsed.period or cb.NO_PERIOD, uid, role)

    # ---- шаг «свой период» ----

    def handle_state_input(
        self, state: AdminConversationState, text: str, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply:
        payload = state.payload or {}
        direction = self._panel.direction(str(payload.get("direction", "")))
        role = self.role(telegram_user_id, direction.id if direction is not None else None)
        if role is None:
            return _denied()
        view_code = payload.get("view")
        if direction is None or view_code not in cb.PERIOD_VIEWS:
            self._states.clear(chat_id)
            return self._menu_reply(telegram_user_id, STALE_TEXT)
        if view_code in ADMIN_VIEWS and role != ROLE_ADMIN:
            self._states.clear(chat_id)
            return self._menu_reply(telegram_user_id, ADMIN_ONLY_TEXT)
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
            return self._view(direction, view_code, "custom", telegram_user_id, role, custom=custom)
        except Exception as exc:
            logger.warning("threads panel: ошибка отчёта за свой период (%s)", type(exc).__name__)
            return self._menu_reply(telegram_user_id, ERROR_TEXT)

    # ---- экраны ----

    def _home(self, d: DirectionConfig, user_id: int) -> BotReply:
        role = self.role(user_id, d.id) or ROLE_ADMIN
        try:
            state = "🟢 сбор включён" if self._panel.is_enabled(d) else "⚪ сбор выключен"
            status = qv.home_status(self._panel.queue_counts(d, user_id), role, self._panel.notify_enabled(user_id))
        except Exception as exc:
            logger.warning("threads panel: состояние направления недоступно (%s)", type(exc).__name__)
            state, status = "состояние недоступно", []
        rows: InlineRows = []
        for row in MENU_ITEMS:
            buttons = [(label, cb.view(d.id, code)) for label, code in row
                       if role == ROLE_ADMIN or code not in ADMIN_VIEWS]
            if buttons:
                rows.append(buttons)
        body = "\n".join([d.title, state, *status])
        return BotReply(text=f"{body}\n\nВыберите раздел:", inline_rows=rows)

    def _back(self, d: DirectionConfig, view_code: str) -> InlineRows:
        parent = PARENT.get(view_code)
        return [[(BACK_BUTTON_LABEL, cb.view(d.id, parent) if parent else cb.home(d.id))]]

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
                self._back(d, view_code)[0][0],
            ],
        ]

    def _list(self, d: DirectionConfig, view_code: str, page: int, user_id: int) -> BotReply:
        panel = self._panel
        if view_code == cb.VIEW_HISTORY:
            text, page, pages = panel.history(d, page)
            rows: InlineRows = []
        else:
            text, items, page, pages = panel.queue_list(d, LIST_KINDS[view_code], page, user_id)
            cfg = panel.queue_config()
            rows = [[(qv.item_button_label(item, cfg, user_id), oq.callback(oq.ACTION_VIEW, item.id))]
                    for item in items]
        nav = []
        if page > 0:
            nav.append(("◀️", cb.page(d.id, view_code, page - 1)))
        nav.append(("🔄 Обновить", cb.page(d.id, view_code, page)))
        if page + 1 < pages:
            nav.append(("▶️", cb.page(d.id, view_code, page + 1)))
        return BotReply(text=text, inline_rows=rows + [nav] + self._back(d, view_code))

    def _view(self, d: DirectionConfig, view_code: str, period_key: str, user_id: int, role: str, *, custom=None,
              prefix: str | None = None, source: str = "all") -> BotReply:
        back = self._back(d, view_code)
        panel = self._panel
        admin = role == ROLE_ADMIN

        if view_code in cb.LIST_VIEWS:
            return self._list(d, view_code, 0, user_id)

        if view_code in cb.PERIOD_VIEWS:
            if period_key not in cb.PERIOD_KEYS and period_key != "custom":
                period_key = cb.PERIOD_VIEWS[view_code]
            period = panel.period(period_key, custom)
            rows = self._period_rows(d, view_code, period_key)
            if view_code == cb.VIEW_EXCEL:
                file = panel.excel(d, period)
                return BotReply(text=file.caption, inline_rows=rows, document=(file.filename, file.content))
            if view_code == cb.VIEW_STATS_MAIN:
                reports = [
                    [(label, cb.view(d.id, code)) for label, code in row if admin or code not in ADMIN_VIEWS]
                    for row in STATS_REPORTS
                ]
                source = source if source in cb.SOURCES else cb.SOURCE_ALL
                src_period = period_key if period_key in cb.PERIOD_KEYS else cb.PERIOD_VIEWS[view_code]
                sources = [[(("• " if key == source else "") + label, cb.stats_source(d.id, key, src_period))
                            for key, label in SOURCE_BUTTONS]]
                rows = sources + rows[:2] + [r for r in reports if r] + rows[2:]
                return BotReply(text=_with_prefix(prefix, panel.stats_main_text(d, period, source)),
                                inline_rows=rows)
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
        if view_code == cb.VIEW_DICTIONARY:
            rows = [[("🆕 Новые названия на проверке", cb.view(d.id, cb.VIEW_NEW_TERMS))]] if admin else []
            return BotReply(text=_with_prefix(prefix, panel.dictionary_text(d)), inline_rows=rows + back)
        if view_code == cb.VIEW_MEMBERS:
            rows = [[("🙋 Работа операторов", cb.view(d.id, cb.VIEW_OPERATORS))]]
            return BotReply(text=_with_prefix(prefix, panel.members_text(d, self._trusted_ids)),
                            inline_rows=rows + back)
        if view_code == cb.VIEW_SETTINGS:
            rows = []
            notify = panel.notify_enabled(user_id)
            if notify is not None:
                rows.append([("🔕 Выключить мои уведомления" if notify else "🔔 Включить мои уведомления",
                              cb.notify(d.id, not notify))])
            if admin:
                enabled = panel.is_enabled(d)
                rows.append([("⚪ Выключить сбор" if enabled else "🟢 Включить сбор", cb.toggle(d.id, not enabled))])
                if self._demo_available:
                    rows.append([("🧪 Демо-режим (ТЕСТ)", cb.demo(d.id, "menu"))])
                text = panel.settings_text(d)
            else:
                text = f"{d.title}\n⚙️ Настройки"
            if notify is not None:
                text += "\n\nМои уведомления о новых обсуждениях — " + ("🔔 включены" if notify else "🔕 выключены")
            return BotReply(text=_with_prefix(prefix, text), inline_rows=rows + back)
        return self._home(d, user_id)


def _denied() -> BotReply:
    return BotReply(text=ACCESS_DENIED_TEXT)


def _with_prefix(prefix: str | None, text: str) -> str:
    return f"{prefix}\n\n{text}" if prefix else text


def _short(value: str, limit: int = 24) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"
