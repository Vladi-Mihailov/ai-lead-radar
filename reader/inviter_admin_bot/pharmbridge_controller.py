"""PharmBridgeController — раздел «🌉 ФармМост | Тбилиси» в inviter_admin_bot.

Тот же принцип, что и у ThreadsController: ничего не знает про Telethon,
возвращает BotReply с inline_rows; is_trusted() проверяется заново на КАЖДОМ
входе (кнопка меню, callback, шаг диалога); id обращения, статус, менеджер
и поля наблюдения из callback_data перепроверяются server-side.

Что показать и что записать — reader/pharmbridge/admin_panel.py."""

import logging
from collections.abc import Callable
from datetime import timedelta

from reader.inviter_admin_bot import pharmbridge_callbacks as cb
from reader.inviter_admin_bot.conversation import BotReply
from reader.inviter_admin_bot.conversation_state_repository import (
    AdminBotConversationStateRepository,
    AdminConversationState,
)
from reader.inviter_admin_bot.texts import ACCESS_DENIED_TEXT, BACK_BUTTON_LABEL
from reader.pharmbridge import admin_panel as ap
from reader.pharmbridge import storage as st
from reader.pharmbridge.admin_panel import PharmBridgePanel
from reader.pharmbridge.survey import DRUG_OTHER
from reader.threads_monitor.panel import custom_period_example
from reader.threads_monitor.stats import parse_custom_period

logger = logging.getLogger(__name__)

STEP_AWAITING_PBR_PERIOD = "awaiting_pbr_period"
STEP_AWAITING_PBR_COUNT = "awaiting_pbr_count"
PHARMBRIDGE_STEPS = frozenset({STEP_AWAITING_PBR_PERIOD, STEP_AWAITING_PBR_COUNT})

InlineRows = list[list[tuple[str, bytes]]]

MENU_ITEMS = (
    (("📊 Спрос по источникам", cb.view(cb.VIEW_SUMMARY)), ("🏆 Рейтинг препаратов", cb.view(cb.VIEW_RATING))),
    (("📈 Динамика", cb.view(cb.VIEW_DYNAMICS)), ("📥 Очередь обращений", cb.queue("n"))),
    (("✍️ Ручное наблюдение", cb.manual()), ("📤 Выгрузить Excel", cb.view(cb.VIEW_EXCEL))),
    (("📡 Источники данных", cb.view(cb.VIEW_SOURCES)), ("⚙️ Настройки", cb.view(cb.VIEW_SETTINGS))),
)
PERIOD_BUTTONS = (("d", "День"), ("w", "Неделя"), ("m", "Месяц"))
CUSTOM_LABEL = "📅 Свой период"
STALE_TEXT = "Кнопка устарела или действие уже недоступно."
ERROR_TEXT = "⚠️ Не удалось получить данные. Попробуйте позже."
HOME_LABEL = "🏠 Меню раздела"


class PharmBridgeController:
    def __init__(
        self,
        panel: PharmBridgePanel,
        state_repository: AdminBotConversationStateRepository,
        *,
        is_trusted: Callable[[int], bool],
    ):
        self._panel = panel
        self._states = state_repository
        self._is_trusted = is_trusted

    # ---- меню ----

    def menu_labels(self) -> list[str]:
        return [self._panel.title]

    def handle_text(self, text: str, *, chat_id: int, telegram_user_id: int) -> BotReply | None:
        """None — это не кнопка раздела."""
        if text.strip() != self._panel.title:
            return None
        if not self._is_trusted(telegram_user_id):
            return _denied()
        self._states.clear(chat_id)
        return self._safe(self._home)

    # ---- callbacks ----

    def handle_callback(self, data: bytes | None, *, chat_id: int, telegram_user_id: int) -> BotReply | None:
        if not cb.is_pharmbridge_callback(data):
            return None
        if not self._is_trusted(telegram_user_id):
            return _denied()
        parsed = cb.decode(data)
        if parsed is None:
            return BotReply(text=STALE_TEXT, inline_rows=[[(HOME_LABEL, cb.home())]])
        try:
            return self._dispatch(parsed, chat_id=chat_id, viewer=telegram_user_id)
        except Exception as exc:  # БД недоступна/заблокирована — бот не падает
            logger.warning("pharmbridge panel: ошибка обработки кнопки (%s)", type(exc).__name__)
            return BotReply(text=ERROR_TEXT, inline_rows=[[(HOME_LABEL, cb.home())]])

    def _safe(self, render) -> BotReply:
        try:
            return render()
        except Exception as exc:
            logger.warning("pharmbridge panel: ошибка экрана (%s)", type(exc).__name__)
            return BotReply(text=ERROR_TEXT, show_main_menu=True)

    def _dispatch(self, p: cb.PbrCallback, *, chat_id: int, viewer: int) -> BotReply:
        if p.kind == "home":
            self._states.clear(chat_id)
            return self._home()
        if p.kind == "view":
            return self._view(p.view, p.period, chat_id=chat_id, viewer=viewer)
        if p.kind == "queue":
            return self._queue(p.flt, p.page, viewer)
        if p.kind == "card":
            return self._card(p.contact_id, viewer)
        if p.kind == "take":
            ok = self._panel.take(p.contact_id, viewer)
            return self._card(p.contact_id, viewer, prefix="🙋 Обращение за вами." if ok else STALE_TEXT)
        if p.kind == "assign_menu":
            return self._assign_menu(p.contact_id, viewer)
        if p.kind == "assign":
            ok = self._panel.assign(p.contact_id, p.manager_id, viewer)
            prefix = f"👤 Ответственный — {self._panel.manager_name(p.manager_id)}." if ok else STALE_TEXT
            return self._card(p.contact_id, viewer, prefix=prefix)
        if p.kind == "status":
            ok = self._panel.set_status(p.contact_id, p.status, viewer)
            prefix = f"Статус: {ap.STATUS_LABELS[p.status]}." if ok else STALE_TEXT
            if ok and p.status in st.TERMINAL:
                prefix += " Контакт стёрт."
            return self._card(p.contact_id, viewer, prefix=prefix)
        if p.kind == "manual":
            return self._manual(p.picked or {})
        if p.kind == "manual_save":
            return self._manual_save(p.picked, p.nonce, viewer)
        if p.kind == "manual_count":
            if not self._valid_drug(p.picked["drug"]):
                return BotReply(text=STALE_TEXT, inline_rows=[[(HOME_LABEL, cb.home())]])
            self._states.set(chat_id, telegram_user_id=viewer, step=STEP_AWAITING_PBR_COUNT, payload=p.picked)
            return BotReply(text=f"Введите число от 1 до {st.MAX_OBSERVATION_COUNT} (сколько людей или публикаций).",
                            show_cancel_button=True)
        if p.kind == "manual_list":
            return self._my_observations(viewer)
        if p.kind == "manual_delete":
            ok = self._panel.delete_observation(p.obs_id, viewer)
            return self._my_observations(viewer, prefix=f"🗑 Запись #{p.obs_id} удалена." if ok else STALE_TEXT)
        return self._home()

    # ---- шаги ввода текстом ----

    def handle_state_input(
        self, state: AdminConversationState, text: str, *, chat_id: int, telegram_user_id: int,
    ) -> BotReply:
        if not self._is_trusted(telegram_user_id):
            return _denied()
        payload = state.payload or {}
        if state.step == STEP_AWAITING_PBR_COUNT:
            value = text.strip()
            if not value.isdigit() or not 1 <= int(value) <= st.MAX_OBSERVATION_COUNT:
                return BotReply(text=f"Нужно целое число от 1 до {st.MAX_OBSERVATION_COUNT}.", show_cancel_button=True)
            if not self._valid_drug(str(payload.get("drug"))) or payload.get("kind") not in st.DEMAND_TYPES:
                self._states.clear(chat_id)
                return BotReply(text=STALE_TEXT, show_main_menu=True)
            self._states.clear(chat_id)
            return self._manual({"drug": payload["drug"], "kind": payload["kind"], "count": int(value)})
        view_code = payload.get("view")
        if view_code not in (cb.VIEW_SUMMARY, cb.VIEW_RATING, cb.VIEW_EXCEL):
            self._states.clear(chat_id)
            return BotReply(text=STALE_TEXT, show_main_menu=True)
        custom = parse_custom_period(text)
        if custom is None:
            return BotReply(text=f"Не понял даты. Пример: {custom_period_example(self._panel.today())}",
                            show_cancel_button=True)
        problem = self._panel.check_custom(custom)
        if problem:
            return BotReply(text=f"{problem} Введите другой период.", show_cancel_button=True)
        self._states.clear(chat_id)
        try:
            return self._period_view(view_code, "custom", custom=custom)
        except Exception as exc:
            logger.warning("pharmbridge panel: ошибка отчёта за свой период (%s)", type(exc).__name__)
            return BotReply(text=ERROR_TEXT, show_main_menu=True)

    # ---- экраны ----

    def _home(self) -> BotReply:
        rows: InlineRows = [[(label, data) for label, data in row] for row in MENU_ITEMS]
        return BotReply(text=self._panel.home_text(), inline_rows=rows)

    def _period_rows(self, view_code: str, current: str, *, custom: bool = True) -> InlineRows:
        buttons = [(("• " if key == current else "") + label, cb.view(view_code, key)) for key, label in PERIOD_BUTTONS]
        last = [(BACK_BUTTON_LABEL, cb.home())]
        if custom:
            last.insert(0, (("• " if current == "custom" else "") + CUSTOM_LABEL, cb.view(view_code, cb.PERIOD_CUSTOM)))
        return [buttons, last]

    def _view(self, view_code: str, period: str, *, chat_id: int, viewer: int) -> BotReply:
        if view_code in (cb.VIEW_SUMMARY, cb.VIEW_RATING, cb.VIEW_EXCEL):
            if period == cb.PERIOD_CUSTOM:
                self._states.set(chat_id, telegram_user_id=viewer, step=STEP_AWAITING_PBR_PERIOD,
                                 payload={"view": view_code})
                return BotReply(
                    text=("Введите период: две даты через дефис, например "
                          f"{custom_period_example(self._panel.today())}, или одну дату."),
                    show_cancel_button=True,
                )
            if period not in cb.PERIODS:
                period = cb.PERIOD_VIEWS[view_code]
            return self._period_view(view_code, period)
        if view_code == cb.VIEW_DYNAMICS:
            if period not in cb.PERIODS:
                period = cb.PERIOD_VIEWS[view_code]
            kind = {"d": "day", "w": "week", "m": "month"}[period]
            return BotReply(text=self._panel.dynamics_text(kind),
                            inline_rows=self._period_rows(cb.VIEW_DYNAMICS, period, custom=False))
        back = [[(BACK_BUTTON_LABEL, cb.home())]]
        if view_code == cb.VIEW_SOURCES:
            return BotReply(text=self._panel.sources_text(),
                            inline_rows=[[("🔄 Обновить", cb.view(cb.VIEW_SOURCES))]] + back)
        if view_code == cb.VIEW_SETTINGS:
            return BotReply(text=self._panel.settings_text(), inline_rows=back)
        if view_code == cb.VIEW_MANUAL:
            return self._manual({})
        return self._home()

    def _period_view(self, view_code: str, period_key: str, *, custom=None) -> BotReply:
        period = self._panel.period(period_key, custom)
        rows = self._period_rows(view_code, period_key)
        if view_code == cb.VIEW_EXCEL:
            file = self._panel.excel(period)
            return BotReply(text=file.caption, inline_rows=rows, document=(file.filename, file.content))
        render = self._panel.summary_text if view_code == cb.VIEW_SUMMARY else self._panel.rating_text
        return BotReply(text=render(period), inline_rows=rows)

    # ---- очередь и карточка ----

    def _queue(self, flt: str, page: int, viewer: int) -> BotReply:
        q = self._panel.queue(flt, page, viewer)
        rows: InlineRows = [
            [(f"#{c.id} · {self._panel.drug_name(c.drug)} · {ap.STATUS_LABELS.get(c.status, c.status)}", cb.card(c.id))]
            for c in q.items
        ]
        rows.append([
            (("• " if key == flt else "") + label, cb.queue(key)) for key, (label, _, _) in ap.QUEUE_FILTERS.items()
        ])
        nav = []
        if q.has_prev:
            nav.append(("◀️", cb.queue(flt, q.page - 1)))
        if q.has_next:
            nav.append(("▶️", cb.queue(flt, q.page + 1)))
        if nav:
            rows.append(nav)
        rows.append([("🔄 Обновить", cb.queue(flt, q.page)), (BACK_BUTTON_LABEL, cb.home())])
        return BotReply(text=q.text, inline_rows=rows)

    def _card(self, contact_id: int, viewer: int, *, prefix: str | None = None) -> BotReply:
        card = self._panel.card(contact_id, viewer)
        rows: InlineRows = []
        if card.request is not None:
            first = []
            if card.can_take:
                first.append(("🙋 Взять себе", cb.take(contact_id)))
            if card.can_assign:
                first.append(("👤 Назначить", cb.assign_menu(contact_id)))
            if first:
                rows.append(first)
            labels = dict(ap.STATUS_ACTIONS)
            buttons = [(labels[s], cb.status(contact_id, s)) for s in card.actions]
            rows += [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
        rows.append([("⬅️ К очереди", cb.queue("a")), (HOME_LABEL, cb.home())])
        return BotReply(text=_with_prefix(prefix, card.text), inline_rows=rows)

    def _assign_menu(self, contact_id: int, viewer: int) -> BotReply:
        card = self._panel.card(contact_id, viewer)
        if card.request is None or not card.can_assign:
            return self._card(contact_id, viewer, prefix=STALE_TEXT)
        rows: InlineRows = [
            [(("• " if m.id == card.request.manager_id else "") + m.name, cb.assign(contact_id, m.id))]
            for m in self._panel.managers()
        ]
        rows.append([("⬅️ К обращению", cb.card(contact_id))])
        return BotReply(text=f"👤 Кого назначить ответственным за обращение #{contact_id}?", inline_rows=rows)

    # ---- ручной ввод ----

    def _valid_drug(self, drug: str) -> bool:
        return drug in self._panel.survey_drugs() or drug == DRUG_OTHER

    def _manual(self, picked: dict) -> BotReply:
        if picked.get("drug") is not None and not self._valid_drug(picked["drug"]):
            return BotReply(text=STALE_TEXT, inline_rows=[[(HOME_LABEL, cb.home())]])
        back_to = {k: v for k, v in picked.items()}
        # «Назад» — на шаг раньше: убрать последнее выбранное поле.
        for key in ("day", "channel", "count", "kind", "drug"):
            if key in back_to:
                back_to.pop(key)
                break
        back = (BACK_BUTTON_LABEL, cb.manual(back_to) if picked else cb.home())
        if "drug" not in picked:
            drugs = list(self._panel.survey_drugs()) + [DRUG_OTHER]
            buttons = [(self._panel.drug_name(d), cb.manual({"drug": d})) for d in drugs]
            rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
            rows.append([("📋 Мои записи", cb.manual_list()), back])
            return BotReply(text=self._panel.manual_intro(), inline_rows=rows)
        if "kind" not in picked:
            buttons = [(label, cb.manual({**picked, "kind": k})) for k, label in ap.KIND_BUTTONS]
            return BotReply(text=self._panel.manual_step_text(2, picked), inline_rows=[buttons[:2], buttons[2:], [back]])
        if "count" not in picked:
            buttons = [(str(n), cb.manual({**picked, "count": n})) for n in ap.COUNT_BUTTONS]
            return BotReply(text=self._panel.manual_step_text(3, picked), inline_rows=[
                buttons, [("✏️ Другое число", cb.manual_count(picked["drug"], picked["kind"])), back],
            ])
        if "channel" not in picked:
            buttons = [(label, cb.manual({**picked, "channel": k})) for k, label in ap.CHANNEL_LABELS.items()]
            return BotReply(text=self._panel.manual_step_text(4, picked), inline_rows=[buttons[:2], buttons[2:], [back]])
        if "day" not in picked:
            today = self._panel.today()
            buttons = [(label, cb.manual({**picked, "day": today - timedelta(days=off)})) for off, label in ap.DAY_BUTTONS]
            return BotReply(text=self._panel.manual_step_text(5, picked), inline_rows=[buttons, [back]])
        nonce = self._panel.new_nonce()
        return BotReply(text=self._panel.manual_confirm_text(picked), inline_rows=[
            [("💾 Сохранить", cb.manual_save(picked, nonce)), ("✖ Отмена", cb.manual())],
            [back],
        ])

    def _manual_save(self, picked: dict, nonce: str, viewer: int) -> BotReply:
        if not self._valid_drug(picked["drug"]):
            return BotReply(text=STALE_TEXT, inline_rows=[[(HOME_LABEL, cb.home())]])
        try:
            obs_id = self._panel.save_observation(picked, viewer, nonce)
        except ValueError:          # дата вне допустимого окна (старая кнопка)
            return BotReply(text=STALE_TEXT, inline_rows=[[(HOME_LABEL, cb.home())]])
        text = (f"✅ Наблюдение #{obs_id} сохранено: {self._panel._picked_line(picked)}" if obs_id is not None
                else "Это наблюдение уже сохранено — повторное нажатие ничего не добавило.")
        return BotReply(text=text, inline_rows=[
            [("➕ Ещё наблюдение", cb.manual()), ("📋 Мои записи", cb.manual_list())],
            [(HOME_LABEL, cb.home())],
        ])

    def _my_observations(self, viewer: int, *, prefix: str | None = None) -> BotReply:
        text, items = self._panel.my_observations(viewer)
        rows: InlineRows = [[(f"🗑 #{o.id}", cb.manual_delete(o.id)) for o in items]] if items else []
        rows.append([("➕ Новое наблюдение", cb.manual()), (HOME_LABEL, cb.home())])
        return BotReply(text=_with_prefix(prefix, text), inline_rows=rows)


def _denied() -> BotReply:
    return BotReply(text=ACCESS_DENIED_TEXT)


def _with_prefix(prefix: str | None, text: str) -> str:
    return f"{prefix}\n\n{text}" if prefix else text
