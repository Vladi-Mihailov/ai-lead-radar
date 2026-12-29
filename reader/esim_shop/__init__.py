"""«📶 Интернет в Грузии / Турции» — тонкий клиент единого сервиса заказов eSIM (esim-reseller).

Боты штрафов НЕ решают цены, статусы и права: они пересылают нажатие (`esim:`-кнопку или пункт
меню) с Telegram id пользователя в сервис заказов, рисуют полученный экран и доставляют
подготовленные сообщения (outbox) своим токеном. Флаги GESHTRAFBOT_ESIM_ENABLED /
TURKEYBOT_ESIM_ENABLED по умолчанию выключены: тогда ни меню, ни поведение ботов не меняются.
Включённый раздел виден только допущенным (`*_ESIM_ALLOWED_IDS`) или всем (`*_ESIM_PUBLIC=1` при
пустом списке); без того и другого он скрыт. Оплата Telegram Stars — отдельный флаг `*_ESIM_STARS`.
Недоступность сервиса eSIM не влияет на штрафы, и наоборот (fail-open с обеих сторон).
Уже принятые оплаты Stars, не записанные сервисом, повторяются и после выключения раздела или Stars
(build_stars_recovery / run_stars_recovery; без файла очереди — ничего не делают).
"""

from reader.esim_shop.config import EsimShopSettings, load_esim_shop_settings
from reader.esim_shop.shop import (
    EsimShop,
    StarsRecovery,
    build_esim_shop,
    build_stars_recovery,
    run_esim_delivery_poller,
    run_stars_recovery,
)

__all__ = ["EsimShop", "EsimShopSettings", "StarsRecovery", "build_esim_shop", "build_stars_recovery",
           "load_esim_shop_settings", "run_esim_delivery_poller", "run_stars_recovery"]
