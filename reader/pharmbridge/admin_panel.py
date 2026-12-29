"""Раздел «🌉 ФармМост | Тбилиси» в inviter_admin_bot — сервис без Telethon.

Доступ, кнопки и шаги диалога — reader/inviter_admin_bot/
pharmbridge_controller.py; здесь — что показать и что записать:
сводка спроса по источникам, рейтинг препаратов, динамика (день / неделя /
месяц), очередь добровольных обращений с ответственным менеджером и
статусами, ручной ввод обезличенных наблюдений, Excel.

Правила:
- источники не смешиваются (см. analytics.py);
- контакт из обращения виден целиком только ответственному менеджеру в
  карточке; в списке, уведомлениях и Excel контактов нет;
- менеджер — только из config.managers ∩ trusted_admin_user_ids; взять
  обращение себе может любой доверенный администратор;
- ручной ввод — только кнопки (препарат, тип, число, канал, дата), без
  свободного текста.
"""

import secrets
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from collections.abc import Callable

from reader.pharmbridge import analytics as an
from reader.pharmbridge import storage as st
from reader.pharmbridge.config import PharmBridgeConfig
from reader.pharmbridge.i18n import DRUG_LABELS
from reader.pharmbridge.storage import ContactRequest, PharmBridgeStore, parse_iso
from reader.pharmbridge.survey import CITY_TBILISI, DRUG_OTHER, QUESTION_KEYS, aggregates, mask_contact

STATUS_LABELS = {
    st.NEW: "🆕 новая", st.IN_PROGRESS: "🔄 в работе", st.ANSWERED: "💬 ответили",
    st.CLOSED: "🗂 закрыта", st.DECLINED: "✖ отклонена", st.WITHDRAWN: "↩️ отозвана клиентом",
    st.DELETED: "🗑 удалена по просьбе", st.EXPIRED: "⌛ срок хранения истёк",
}
# Кнопки смены статуса: (статус, подпись).
STATUS_ACTIONS = (
    (st.IN_PROGRESS, "🔄 В работу"), (st.ANSWERED, "💬 Ответили"), (st.CLOSED, "🗂 Закрыть"),
    (st.NEW, "↩ В новые"), (st.DECLINED, "✖ Отклонить"), (st.DELETED, "🗑 Удалить контакт"),
)
CHANNEL_LABELS = {
    "threads_manual": "Threads вручную", "social": "Другие соцсети и чаты",
    "inbound": "Обращения к нам", "offline": "Офлайн",
}
KIND_BUTTONS = (("availability", "Наличие"), ("purchase", "Покупка"), ("delivery", "Доставка"), ("price", "Стоимость"))
COUNT_BUTTONS = (1, 2, 3, 5, 10)
DAY_BUTTONS = ((0, "Сегодня"), (1, "Вчера"), (2, "Позавчера"))
QUEUE_FILTERS = {
    "n": ("Новые", (st.NEW,), False),
    "a": ("Активные", st.ACTIVE, False),
    "m": ("Мои", st.ACTIVE, True),
    "x": ("Все", None, False),
}
PAGE_SIZE = 5
MAX_CUSTOM_DAYS = 366
LANG_LABELS = {"ru": "RU", "ka": "KA", "en": "EN"}
PERIOD_KEYS = {"d": "today", "w": "7d", "m": "30d"}

MANUAL_RULES = (
    "Только обезличенные цифры: без имён, ников, ссылок, скриншотов, цитат и контактов.\n"
    "Один человек или одна публикация = 1. Продавцов и объявления не считайте. "
    "Только спрос в Тбилиси."
)
REPLY_RULES = (
    "Отвечаем только о наличии, стоимости или доставке. Без консультаций по лечению, "
    "без продажи, бронирования, оплаты и доставки с нашей стороны."
)


@dataclass(frozen=True)
class ExcelFile:
    filename: str
    content: bytes
    caption: str


@dataclass(frozen=True)
class QueuePage:
    text: str
    items: list
    page: int
    has_prev: bool
    has_next: bool


@dataclass(frozen=True)
class Card:
    text: str
    request: ContactRequest | None
    actions: tuple = ()           # допустимые статусы для кнопок
    can_assign: bool = False
    can_take: bool = False


# Дата ручного наблюдения: сегодня … 7 дней назад (кнопки дают 0–2 дня).
MANUAL_MAX_AGE_DAYS = 7


class PharmBridgePanel:
    def __init__(self, cfg: PharmBridgeConfig, store: PharmBridgeStore, analytics: an.DemandAnalytics, *,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 drug_names: dict[str, str] | None = None, client_bot_running: bool | None = None):
        self.cfg = cfg
        self._store = store
        self._an = analytics
        self._clock = clock
        self._names = dict(drug_names or {})
        self._names.update({k: v for k, v in DRUG_LABELS["ru"].items()})
        self._client_bot_running = client_bot_running

    @property
    def title(self) -> str:
        return self.cfg.title

    @property
    def store(self) -> PharmBridgeStore:
        return self._store

    # ---------------- справочники ----------------

    def drug_name(self, slug: str | None) -> str:
        if not slug:
            return "без названия препарата"
        return self._names.get(slug, slug)

    def managers(self):
        return self.cfg.managers

    def manager(self, tg_id: int):
        return next((m for m in self.cfg.managers if m.id == tg_id), None)

    def manager_name(self, tg_id: int | None) -> str:
        if tg_id is None:
            return "без ответственного"
        m = self.manager(tg_id)
        return m.name if m else f"сотрудник …{str(tg_id)[-4:]}"

    def survey_drugs(self) -> tuple[str, ...]:
        return self.cfg.drugs

    def _local(self, iso: str | None) -> str:
        if not iso:
            return "—"
        return parse_iso(iso).astimezone(self._store.tz).strftime("%d.%m %H:%M")

    def _header(self, line: str) -> list[str]:
        return [self.title, line, ""]

    # ---------------- периоды ----------------

    def today(self) -> date:
        return self._clock().astimezone(self._store.tz).date()

    def period(self, key: str, custom: tuple[date, date] | None = None):
        from reader.threads_monitor.stats import resolve_period
        return resolve_period(PERIOD_KEYS.get(key, key), self.today(), custom=custom)

    def check_custom(self, custom: tuple[date, date]) -> str | None:
        start, end = custom
        if end > self.today():
            return "Конец периода — в будущем."
        if (end - start).days + 1 > MAX_CUSTOM_DAYS:
            return f"Период длиннее {MAX_CUSTOM_DAYS} дней."
        return None

    @staticmethod
    def _period_line(p) -> str:
        # Свой период: метка уже состоит из дат — не повторять их в скобках.
        if p.key == "custom":
            return f"{p.start:%d.%m.%Y}" if p.start == p.end else p.label
        span = f"{p.start:%d.%m.%Y}" if p.start == p.end else f"{p.start:%d.%m}–{p.end:%d.%m.%Y}"
        return f"{p.label} ({span})"

    # ---------------- главный экран ----------------

    def home_text(self) -> str:
        self.purge()
        counts = self._store.status_counts()
        today = self.today()
        survey_today = sum(1 for r in self._store.survey_rows(today, today) if r[0] == CITY_TBILISI)
        mode = "🧪 тестовый режим" if self.cfg.test_mode else "боевой режим"
        bot = self.bot_status()
        return "\n".join([
            self.title,
            f"{mode} · клиентский бот: {bot}",
            "",
            f"Обращения: 🆕 {counts.get(st.NEW, 0)} новых · 🔄 {counts.get(st.IN_PROGRESS, 0)} в работе · "
            f"💬 {counts.get(st.ANSWERED, 0)} ответили",
            f"Ответов опроса сегодня: {survey_today}",
            "",
            "Продажа, оплата и доставка не включены. Авторы Threads не сохраняются, им ничего не отправляется.",
            "",
            "Выберите раздел:",
        ])

    def bot_status(self) -> str:
        if self._client_bot_running is True:
            return "запущен"
        if not self.cfg.client_bot_enabled:
            return "выключен в конфиге"
        return "включён в конфиге"

    # ---------------- сводка ----------------

    def _top(self, counter: Counter, n: int = 3) -> str:
        items = sorted(counter.items(), key=lambda kv: (-kv[1], self.drug_name(kv[0])))[:n]
        return " · ".join(f"{self.drug_name(k)} {v}" for k, v in items) or "—"

    @staticmethod
    def _kinds(counter: Counter) -> str:
        return " · ".join(f"{an.KIND_LABELS[k]} {counter[k]}" for k in an.KINDS if counter.get(k)) or "—"

    def summary_text(self, period) -> str:
        data = self._an.fetch_all(period.start, period.end)
        lines = self._header(f"📊 Спрос по источникам — {self._period_line(period)}")
        t = data[an.THREADS]
        cov_text = f" · полнота {t.extra['coverage']:.0%}" if t.available and "coverage" in t.extra else ""
        lines.append(f"🧵 Threads API · {t.status}{cov_text}")
        if t.available:
            lines += [
                f"  Запросов в публикациях: {t.total}",
                f"  Топ: {self._top(t.by_drug())}",
                f"  Тип: {self._kinds(t.by_kind())}",
            ]
        else:
            lines.append(f"  {t.note}")
        s = data[an.SURVEY]
        lines += [
            "",
            f"📝 Опрос в боте · {s.status}",
            f"  Ответов по Тбилиси: {s.total} (ещё «другой город»: {s.extra.get('out_of_area', 0)})",
            f"  Заявок на связь с оператором: {s.extra.get('contacts', 0)}",
            f"  Топ: {self._top(s.by_drug())}",
            f"  Тип: {self._kinds(s.by_kind())}",
        ]
        m = data[an.MANUAL]
        lines += [
            "",
            f"✍️ Ручной ввод · {m.status}",
            f"  Наблюдений: {m.total} (записей {m.extra.get('records', 0)}, менеджеров {m.extra.get('managers', 0)})",
            f"  Топ: {self._top(m.by_drug())}",
            f"  Тип: {self._kinds(m.by_kind())}",
            "",
            "ℹ️ Источники считают разное — публикации, ответы, наблюдения — и не суммируются.",
        ]
        funnel = self._store.source_funnel(period.start, period.end)
        if funnel:
            from reader.pharmbridge.survey import START_SOURCES
            lines += ["", "🔗 Каналы привлечения (код ссылки /start): опросы · заявки · обработано"]
            for key in sorted(funnel, key=lambda k: -funnel[k]["contacts"]):
                f = funnel[key]
                label = START_SOURCES.get(key, "без кода" if key == "direct" else key)
                lines.append(f"  {label}: {f['surveys']} · {f['contacts']} · {f['answered']}")
        if self.cfg.test_mode:
            lines.append("🧪 Опрос и обращения в тестовом режиме.")
        return "\n".join(lines)

    # ---------------- рейтинг ----------------

    def rating_text(self, period) -> str:
        data = self._an.fetch_all(period.start, period.end)
        rows = self._an.rating(data)
        shown = [k for k in an.SOURCES if data[k].available]
        lines = self._header(f"🏆 Рейтинг препаратов — {self._period_line(period)}")
        lines.append("Колонки: " + " · ".join(f"{an.SOURCE_ICONS[k]} {an.SOURCE_LABELS[k]}" for k in shown))
        lines.append("")
        if not rows:
            lines.append("Данных за период нет.")
        for i, r in enumerate(rows[:15], 1):
            cells = " · ".join(f"{an.SOURCE_ICONS[k]} {r.counts[k]}" for k in shown)
            lines.append(f"{i}. {self.drug_name(r.drug)} — {cells}")
        if len(rows) > 15:
            lines.append(f"… ещё {len(rows) - 15} — в Excel")
        no_drug = data[an.THREADS].no_drug() if data[an.THREADS].available else 0
        if no_drug:
            lines.append(f"Без названия препарата: 🧵 {no_drug}")
        lines += [
            "",
            "Порядок: сначала препараты, которые есть в большем числе источников, затем по сумме. "
            "Сумма — только ориентир: источники считают разное.",
        ]
        for k in an.SOURCES:
            if not data[k].available:
                lines.append(f"{an.SOURCE_ICONS[k]} {an.SOURCE_LABELS[k]}: {data[k].status} — колонка не показывается.")
        return "\n".join(lines)

    # ---------------- динамика ----------------

    def dynamics_text(self, kind: str) -> str:
        dyn = self._an.dynamics(kind)
        shown = [k for k in an.SOURCES if dyn.sources[k].available]
        lines = self._header(f"📈 Динамика — {dyn.title}")
        for b in dyn.buckets:
            cells = []
            for k in shown:
                mark = b.marks.get(k, "")
                value = b.counts[k]
                cells.append(f"{an.SOURCE_ICONS[k]} {'—' if mark == '—' else value}{'⚠️' if mark == '⚠️' else ''}")
            lines.append(f"{b.label}   " + " · ".join(cells) + ("  (идёт)" if b.partial else ""))
        if dyn.untimed:
            lines.append("Без времени (ручной ввод за день): "
                         + " · ".join(f"{an.SOURCE_ICONS[k]} {v}" for k, v in dyn.untimed.items()))
        lines += ["", f"Сравнение: {dyn.delta_label}"]
        for k in an.SOURCES:
            d = dyn.deltas.get(k)
            label = f"{an.SOURCE_ICONS[k]} {an.SOURCE_LABELS[k]}"
            if d is None:
                lines.append(f"{label}: {dyn.sources[k].status} — нет данных для сравнения")
            elif d.problem:
                lines.append(f"{label}: Δ не показывается — {d.problem}")
            else:
                lines.append(f"{label}: {d.current} против {d.previous} ({d.text()})")
        if any(b.marks for b in dyn.buckets):
            lines.append("⚠️ — полнота проверок Threads ниже 90 %; «—» — проверок не было.")
        lines.append("Сегодняшний неполный день в сравнение не входит.")
        for k in an.SOURCES:
            if not dyn.sources[k].available:
                lines.append(f"{an.SOURCE_ICONS[k]} {an.SOURCE_LABELS[k]}: {dyn.sources[k].status} — не показывается.")
        return "\n".join(lines)

    # ---------------- очередь обращений ----------------

    def purge(self) -> int:
        return self._store.purge_expired(self._clock())

    def queue(self, flt: str, page: int, viewer: int) -> QueuePage:
        self.purge()
        label, statuses, mine = QUEUE_FILTERS.get(flt, QUEUE_FILTERS["n"])
        manager = viewer if mine else None
        total = self._store.count_contacts(statuses=statuses, manager_id=manager)
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(max(0, page), pages - 1)
        items = self._store.contacts(limit=PAGE_SIZE, offset=page * PAGE_SIZE, statuses=statuses, manager_id=manager)
        counts = self._store.status_counts()
        mine_count = self._store.count_contacts(statuses=st.ACTIVE, manager_id=viewer)
        lines = self._header(f"📥 Очередь обращений — {label.lower()} ({total})")
        lines.append(
            f"Активных: {sum(counts.get(s, 0) for s in st.ACTIVE)} · новых {counts.get(st.NEW, 0)} · "
            f"в работе {counts.get(st.IN_PROGRESS, 0)} · ответили {counts.get(st.ANSWERED, 0)} · мои {mine_count}"
        )
        lines.append("")
        if not items:
            lines.append("Обращений нет.")
        for c in items:
            lines.append(self._queue_line(c))
        if pages > 1:
            lines += ["", f"Страница {page + 1} из {pages}"]
        lines += ["", "Контакты в списке не показываются — откройте карточку."]
        return QueuePage("\n".join(lines), items, page, page > 0, page < pages - 1)

    def _queue_line(self, c: ContactRequest) -> str:
        test = " · 🧪" if c.is_test else ""
        return (f"#{c.id} · {self._local(c.at)} · {STATUS_LABELS.get(c.status, c.status)} · {self.drug_name(c.drug)} · "
                f"{an.KIND_LABELS.get(c.question, c.question)} · {LANG_LABELS.get(c.lang or '', '—')} · "
                f"{self.manager_name(c.manager_id)}{test}")

    def card(self, contact_id: int, viewer: int) -> Card:
        self.purge()
        c = self._store.get_contact(contact_id)
        if c is None:
            return Card("Обращение не найдено.", None)
        lines = self._header(f"📇 Обращение #{c.id}" + (" · 🧪 тест" if c.is_test else ""))
        lines += [
            f"Создано: {self._local(c.at)} (Тбилиси) · язык ответа: {LANG_LABELS.get(c.lang or '', '—')}",
            f"Препарат: {self.drug_name(c.drug)} · вопрос: {an.KIND_LABELS.get(c.question, c.question)}",
            f"Статус: {STATUS_LABELS.get(c.status, c.status)} · ответственный: {self.manager_name(c.manager_id)}",
        ]
        if not c.contact:
            lines.append("Контакт: стёрт")
        elif c.manager_id == viewer:
            lines.append(f"Контакт: {c.contact}")
            lines.append(f"Хранить не дольше: {self._local(c.expires_at)}")
        else:
            lines.append(f"Контакт: {mask_contact(c.contact)} — виден только ответственному")
        history = self._store.log(c.id, limit=6)
        if history:
            lines += ["", "История:"]
            for e in reversed(history):
                lines.append(f"  {self._local(e.at)} — {self._log_text(e)}")
        lines += ["", REPLY_RULES]
        actions = tuple(s for s, _ in STATUS_ACTIONS if s in st.STAFF_TRANSITIONS.get(c.status, ()))
        return Card("\n".join(lines), c, actions, can_assign=c.active and bool(self.cfg.managers),
                    # «Взять себе» — только свободную заявку; переназначение чужой —
                    # осознанно через список менеджеров (фиксируется в журнале).
                    can_take=c.active and c.manager_id is None)

    def _actor(self, actor: str) -> str:
        if actor == "client":
            return "клиент"
        if actor == "system":
            return "система"
        if actor.startswith("staff:") and actor[6:].isdigit():
            return self.manager_name(int(actor[6:]))
        return actor

    def _log_text(self, e: st.LogEntry) -> str:
        who = self._actor(e.actor)
        if e.action == "created":
            return "создана клиентом"
        if e.action == "assigned":
            return f"{who}: ответственный — {self.manager_name(int(e.value)) if e.value and e.value.isdigit() else '?'}"
        return f"{who}: {STATUS_LABELS.get(e.value or '', e.value)}"

    def take(self, contact_id: int, viewer: int) -> bool:
        return self._store.assign(contact_id, viewer, by=viewer, at=self._clock())

    def assign(self, contact_id: int, manager_id: int, viewer: int) -> bool:
        if self.manager(manager_id) is None:
            return False
        return self._store.assign(contact_id, manager_id, by=viewer, at=self._clock())

    def set_status(self, contact_id: int, status: str, viewer: int) -> bool:
        return self._store.set_status(contact_id, status, by=viewer, at=self._clock())

    # ---------------- ручной ввод ----------------

    def manual_intro(self) -> str:
        return "\n".join(self._header("✍️ Ручное наблюдение — шаг 1 из 5: препарат") + [MANUAL_RULES])

    def manual_step_text(self, step: int, picked: dict) -> str:
        titles = {2: "тип спроса", 3: "сколько (людей или публикаций)", 4: "где замечено", 5: "дата"}
        chosen = self._picked_line(picked)
        return "\n".join(self._header(f"✍️ Ручное наблюдение — шаг {step} из 5: {titles[step]}")
                         + ([f"Выбрано: {chosen}"] if chosen else []))

    def _picked_line(self, picked: dict) -> str:
        parts = []
        if picked.get("drug"):
            parts.append(self.drug_name(picked["drug"]))
        if picked.get("kind"):
            parts.append(an.KIND_LABELS[picked["kind"]])
        if picked.get("count"):
            parts.append(str(picked["count"]))
        if picked.get("channel"):
            parts.append(CHANNEL_LABELS[picked["channel"]])
        if picked.get("day") is not None:
            parts.append(f"{picked['day']:%d.%m.%Y}")
        return " · ".join(parts)

    def manual_confirm_text(self, picked: dict) -> str:
        return "\n".join(self._header("✍️ Проверьте наблюдение") + [
            self._picked_line(picked), "", "Сохраняются только эти поля. Повторное нажатие «Сохранить» ничего не добавит.",
        ])

    @staticmethod
    def new_nonce() -> str:
        return secrets.token_hex(4)

    def save_observation(self, picked: dict, viewer: int, nonce: str) -> int | None:
        day = picked["day"]
        if not self.today() - timedelta(days=MANUAL_MAX_AGE_DAYS) <= day <= self.today():
            raise ValueError("день наблюдения вне окна")
        return self._store.add_observation(
            day=day, drug=picked["drug"], demand_type=picked["kind"], count=int(picked["count"]),
            channel=picked["channel"], entered_by=viewer, at=self._clock(), is_test=self.cfg.test_mode, nonce=nonce,
        )

    def my_observations(self, viewer: int) -> tuple[str, list[st.Observation]]:
        items = self._store.recent_observations(viewer, limit=5)
        lines = self._header("📋 Мои последние наблюдения")
        if not items:
            lines.append("Записей пока нет.")
        for o in items:
            lines.append(f"#{o.id} · {date.fromisoformat(o.day):%d.%m} · {self.drug_name(o.drug)} · "
                         f"{an.KIND_LABELS[o.demand_type]} · {o.count} · {CHANNEL_LABELS.get(o.channel, o.channel)}")
        if items:
            lines += ["", "🗑 — удалить ошибочную запись (только свою и не старше 7 дней)."]
        return "\n".join(lines), items

    def delete_observation(self, obs_id: int, viewer: int) -> bool:
        return self._store.delete_observation(obs_id, by=viewer, now=self._clock())

    # ---------------- источники и настройки ----------------

    def sources_text(self) -> str:
        today = self.today()
        week = (today - timedelta(days=6), today)
        lines = self._header("📡 Источники данных")
        threads = self._an.threads
        t = threads.fetch(today, today)
        if threads.connected:
            status = threads.status(today, today)
            last = (f"{status.last_success_at.astimezone(self._store.tz):%d.%m %H:%M}"
                    if status.last_success_at else "не было")
            cov_text = (f" · полнота сегодня {status.day.ratio:.0%}"
                        if status.day is not None and status.day.planned else "")
            lines.append(f"🧵 Threads API: {status.label} · последняя успешная проверка {last}{cov_text}")
            lines.append("   Подробно — «💊 Медицина | Тбилиси» → «📡 Источник данных».")
        else:
            lines.append(f"🧵 Threads API: {t.status}")
        last_survey = self._store.last_survey_at()
        lines.append(
            f"📝 Опрос в боте: бот {self.bot_status()} · {'🧪 тестовый режим' if self.cfg.test_mode else 'боевой режим'} · "
            f"ответов всего {self._store.survey_count()}, последний "
            f"{last_survey.astimezone(self._store.tz):%d.%m %H:%M}" if last_survey else
            f"📝 Опрос в боте: бот {self.bot_status()} · ответов пока нет"
        )
        week_obs = self._store.observations(*week)
        last_obs = self._store.last_observation_at()
        lines.append(
            f"✍️ Ручной ввод: записей за 7 дней {len(week_obs)} (наблюдений {sum(o.count for o in week_obs)}), "
            f"последняя {last_obs.astimezone(self._store.tz):%d.%m %H:%M}" if last_obs else
            "✍️ Ручной ввод: записей пока нет"
        )
        lines += [
            "",
            "Хранение раздельное: Threads — своя БД мониторинга (только обезличенные счётчики), "
            "опрос, обращения и ручной ввод — БД «ФармМост». В отчётах источники не суммируются.",
        ]
        return "\n".join(lines)

    def settings_text(self) -> str:
        managers = ", ".join(m.name for m in self.cfg.managers) or "не заданы (обращение может взять себе любой администратор)"
        return "\n".join(self._header("⚙️ Настройки") + [
            f"Режим: {'🧪 тестовый — ответы и обращения помечаются тестовыми' if self.cfg.test_mode else 'боевой'}",
            f"Клиентский бот: {self.bot_status()}",
            f"Препараты в опросе: {', '.join(self.drug_name(d) for d in self.cfg.drugs)} + «другой»",
            f"Лимиты на чат в день: {self.cfg.max_surveys_per_chat_per_day} ответов, "
            f"{self.cfg.max_contacts_per_chat_per_day} заявки",
            f"Контакт хранится не дольше {self.cfg.retention_days} дн.; стирается сразу при закрытии, "
            "отклонении, отзыве клиентом или удалении по просьбе",
            f"Согласие: {self.cfg.consent_version} (черновик, нужна юридическая проверка)",
            f"Менеджеры: {managers}",
            f"Уведомления о новых обращениях: "
            f"{'включены, раз в ' + str(self.cfg.notify_poll_seconds) + ' с' if self.cfg.notify_new_requests else 'выключены'}",
            "Продажа, оплата и доставка: не реализованы",
            "",
            "Меняется в config/pharmbridge.yaml (с перезапуском бота).",
        ])

    # ---------------- Excel ----------------

    def excel(self, period) -> ExcelFile:
        from reader.threads_monitor.excel_export import build_xlsx
        data = self._an.fetch_all(period.start, period.end)
        rows = self._an.rating(data)
        shown = [k for k in an.SOURCES if data[k].available]
        summary = [["Источник", "Состояние", "Единица", "Всего", "Топ-3", "Примечание"]]
        for k in an.SOURCES:
            d = data[k]
            summary.append([an.SOURCE_LABELS[k], d.status, an.SOURCE_UNITS[k], d.total if d.available else "—",
                            self._top(d.by_drug()) if d.available else "—", d.note or ""])
        summary += [[], ["Период", f"{period.start:%d.%m.%Y}–{period.end:%d.%m.%Y}"],
                    ["Сформировано", self._clock().astimezone(self._store.tz).strftime("%d.%m.%Y %H:%M")],
                    ["Режим", "тестовый" if self.cfg.test_mode else "боевой"],
                    ["Методика", "Источники считают разное и не суммируются; контактов в выгрузке нет."]]
        rating = [["Препарат"] + [an.SOURCE_LABELS[k] for k in shown] + ["Источников"]]
        for r in rows:
            rating.append([self.drug_name(r.drug)] + [r.counts[k] for k in shown] + [r.sources])
        per_day = {k: data[k].by_day() for k in shown}
        coverage = (self._an.threads.day_marks(period.start, period.end) if an.THREADS in shown else {})
        days = [["День"] + [an.SOURCE_LABELS[k] for k in shown] + (["Полнота Threads"] if an.THREADS in shown else [])]
        d = period.start
        while d <= period.end:
            iso = d.isoformat()
            row = [iso] + [per_day[k].get(iso, 0) for k in shown]
            if an.THREADS in shown:
                row.append({"—": "проверок не было", "⚠️": "ниже 90 %"}.get(coverage.get(iso, ""), "полная"))
            days.append(row)
            d += timedelta(days=1)
        kinds = [["Тип спроса"] + [an.SOURCE_LABELS[k] for k in shown]]
        for kind in an.KINDS:
            kinds.append([an.KIND_LABELS[kind]] + [data[k].by_kind().get(kind, 0) for k in shown])
        agg = aggregates(self._store, period.start, period.end)
        survey = [["Препарат"] + [an.KIND_LABELS[q] for q in QUESTION_KEYS] + ["Всего"]]
        for slug, count in agg.by_drug.most_common():
            q = agg.matrix.get(slug, Counter())
            survey.append([self.drug_name(slug)] + [q.get(k, 0) for k in QUESTION_KEYS] + [count])
        survey += [[], ["Ответов «другой город»", agg.out_of_area], ["Язык интерфейса", "Ответов"]]
        survey += [[LANG_LABELS.get(lang, lang), n] for lang, n in sorted(agg.by_lang.items())]
        contacts = [["№", "Создано (Тбилиси)", "Язык", "Препарат", "Вопрос", "Статус", "Ответственный",
                     "Обновлено", "Контакт хранится", "Тест"]]
        for c in self._store.contact_rows(period.start, period.end):
            contacts.append([c.id, self._local(c.at), LANG_LABELS.get(c.lang or "", "—"), self.drug_name(c.drug),
                             an.KIND_LABELS.get(c.question, c.question), STATUS_LABELS.get(c.status, c.status),
                             self.manager_name(c.manager_id), self._local(c.updated_at),
                             "да" if c.contact else "нет (стёрт)", "да" if c.is_test else "нет"])
        manual = [["День", "Препарат", "Тип спроса", "Число", "Где замечено", "Кто внёс", "Тест"]]
        for o in self._store.observations(period.start, period.end):
            manual.append([o.day, self.drug_name(o.drug), an.KIND_LABELS[o.demand_type], o.count,
                           CHANNEL_LABELS.get(o.channel, o.channel), self.manager_name(o.entered_by),
                           "да" if o.is_test else "нет"])
        sources = [["Источник", "Состояние"]] + [[an.SOURCE_LABELS[k], data[k].status] for k in an.SOURCES]
        content = build_xlsx([
            ("Сводка", summary), ("Рейтинг", rating), ("По дням", days), ("Типы спроса", kinds),
            ("Опрос", survey), ("Обращения", contacts), ("Ручной ввод", manual), ("Источники", sources),
        ])
        filename = f"pharmbridge_{period.start:%Y%m%d}_{period.end:%Y%m%d}.xlsx"
        caption = (f"{self.title}\n📤 Выгрузка — {self._period_line(period)}\n"
                   "Источники — отдельными колонками; контактов в файле нет.")
        return ExcelFile(filename, content, caption)
