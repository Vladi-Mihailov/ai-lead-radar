"""Тексты MAX-бота Турции, которых нет у Telegram-бота (приветствие и
справка для MAX, сообщение «на момент подключения», лимит машин). Результат
проверки, карточка, история и уведомления об изменениях — общие
reader/turkey_bot/texts.py и reader/turkey_bot/monitoring/notification_texts.py
без изменений: в обоих мессенджерах клиент видит одно и то же.
"""

from __future__ import annotations

from reader.max_bot.turkey.repository import MaxTrCar
from reader.turkey_bot import texts as tr_texts
from reader.turkey_bot.models import TurkeyUserCar
from reader.turkey_bot.monitoring.notification_texts import _PROVIDER_DISPLAY_NAMES, _format_try_amount
from reader.turkey_bot.unified.models import ProviderCheckResult

MENU_TEXT = tr_texts.MAIN_MENU_TEXT
GREETING_TEXT = f"{tr_texts.MAIN_MENU_TEXT}\n\n{tr_texts.WELCOME_TEXT}\n\nМожно просто отправить гос. номер сообщением."
HELP_TEXT = (
    "ℹ️ Справка\n\n"
    "• ➕ Добавить авто — отправьте гос. номер (например, A123AA123).\n"
    "• 📋 Мои авто — 🟢 мониторинг включён, ⚪ выключен.\n"
    "• 🔎 Проверить сейчас — сразу проверяет платные дороги KGM (Avrasya Tüneli — "
    "когда её проверка включена). Штрафы GİB проверяются автоматически раз в день "
    "(21:00 по времени Турции) — для автомобилей с включённым мониторингом, "
    "в общей очереди с ограничением числа запросов в сутки, поэтому данные GİB "
    "могут обновляться не каждый день; в результате показывается последняя "
    "проверка GİB с датой.\n"
    "• ▶️/⏹ Мониторинг — уведомление, если задолженность появилась, изменилась "
    "или погашена.\n"
    "• 📜 История — ваши прошлые проверки.\n\n"
    "🚔 GİB — дорожные штрафы. 🚇 Avrasya Tüneli и 🚧 KGM — платные дороги, "
    "мосты и тоннели.\n\n"
    "Бот сам не принимает оплату: кнопка «💳 Оплатить в рублях» под результатом "
    "с задолженностью откроет чат с оператором.\n\n"
    "Автомобили и уведомления в MAX и в Telegram — независимые."
)
UNKNOWN_TEXT = "Не понял сообщение. Отправьте гос. номер или выберите действие в меню."
STALE_BUTTON_TEXT = tr_texts.UNKNOWN_BUTTON_TEXT
NOT_YOURS_TEXT = tr_texts.UNKNOWN_BUTTON_TEXT
CHECKING_TEXT = "⏳ Проверяю платные дороги — это может занять пару минут…"
IN_PROGRESS_TEXT = "⏳ Этот номер уже проверяется, дождитесь результата."
CHECK_PICK_PROMPT = "🔎 Выберите автомобиль для проверки:"
CAR_LIMIT_TEXT = (
    "В списке уже {limit} автомобилей — это максимум для одного аккаунта. "
    "Удалите ненужный автомобиль, чтобы добавить новый."
)
MONITORED_PLATES_LIMIT_TEXT = (
    "🔒 Сейчас идёт закрытое тестирование: мониторинг новых номеров временно ограничен. "
    "«🔎 Проверить сейчас» доступна."
)


def as_user_car(car: MaxTrCar) -> TurkeyUserCar:
    """MAX-машина в виде модели Telegram-бота — чтобы общие тексты карточки
    и кнопок списка выглядели одинаково в обоих мессенджерах."""
    return TurkeyUserCar(
        id=car.id, telegram_user_id=0, car_number=car.plate, created_at=car.created_at,
        last_checked_at=car.last_checked_at or car.created_at,
        last_overall_status=car.last_overall_status, last_total_amount=car.last_total_amount,
    )


def format_car_card(car: MaxTrCar, *, monitoring_active: bool) -> str:
    return tr_texts.format_car_card_text(as_user_car(car), monitoring_active=monitoring_active)


def format_car_button(car: MaxTrCar, *, monitoring_active: bool) -> str:
    return tr_texts.format_car_button_label(as_user_car(car), monitoring_active=monitoring_active)


def format_car_added(car: MaxTrCar, *, created: bool, monitoring_active: bool) -> str:
    template = tr_texts.CAR_ADDED_TEMPLATE if created else tr_texts.CAR_ALREADY_EXISTS_TEMPLATE
    return f"{template.format(plate=car.plate)}\n\n{format_car_card(car, monitoring_active=monitoring_active)}"


def format_initial_state_notification(plate: str, result: ProviderCheckResult) -> str:
    """Первая проверка мониторинга нашла задолженность: это состояние на
    момент подключения, а не новое начисление."""
    provider_name = _PROVIDER_DISPLAY_NAMES.get(result.provider, result.provider)
    return "\n".join([
        "📋 Задолженность на момент подключения мониторинга",
        "",
        f"🚗 {plate}",
        provider_name,
        "",
        f"Сумма: {_format_try_amount(result.total_amount)}",
        "",
        "Это не новое начисление: задолженность уже была, когда мониторинг был включён. "
        "Дальше бот сообщит, если она изменится или будет погашена.",
    ])
