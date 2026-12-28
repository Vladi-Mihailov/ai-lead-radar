import os
import re
from datetime import date, time
from pathlib import Path
from typing import Annotated, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field


class ConfigError(Exception):
    """Ошибка загрузки или валидации конфигурации."""


# см. reader/settings.py::CheckoutSettings и reader/checkout/models.py::PaymentBank
_VALID_PAYMENT_BANKS = {"bank_of_georgia"}
_POLICY_PERIOD_RE = re.compile(r"^\d+-[DY]$")

# Модель OpenAI по умолчанию для всех AI-функций (перевод штрафов GE/TR, OCR,
# Lead AI, черновики ЛС). gpt-5-mini отключена OpenAI 2026-12-11 (shutdown_date
# в /v1/models) — с 11.12 17:10 UTC все вызовы получали 404. При следующем
# отключении меняется одна строка здесь (и явные значения в config.yaml, если есть).
DEFAULT_OPENAI_MODEL = "gpt-5.4-mini"


_LEGACY_SESSION_NAME = "reader_session"
_DEFAULT_SESSION_NAME_LIVE = "reader_live"
_DEFAULT_SESSION_NAME_NOTIFIER = "reader_notifier"


def _session_file(session_path: Path) -> Path:
    """Реальное имя файла на диске — Telethon сам добавляет .session."""
    return session_path.parent / f"{session_path.name}.session"


def _migrate_legacy_session(session_name_live: str, session_path_live: Path) -> None:
    """Одноразовая миграция: до разделения на live/sync была одна сессия
    reader_session.session. Если reader_live.session ещё не существует, а
    старая сессия есть — переименовываем её, чтобы не заставлять
    пользователя заново авторизовывать main.py.

    Срабатывает только для имени сессии по умолчанию (reader_live).
    Если TELEGRAM_SESSION_NAME задаёт кастомное имя (например, reader_dev на
    локальной машине) — миграция не выполняется: старая prod-сессия не
    должна молча переименовываться в произвольное имя, случайно оказавшееся
    рядом на диске (например, при копировании data/ из бэкапа).

    Для reader_sync ничего не переносим: клонирование того же auth_key в
    два файла означало бы, что оба процесса работают под ОДНОЙ и той же
    авторизованной Telegram-сессией, а не двумя независимыми — именно то,
    ради чего их разделили. sync_users.py один раз пройдёт авторизацию
    самостоятельно.
    """
    if session_name_live != _DEFAULT_SESSION_NAME_LIVE:
        return

    live_file = _session_file(session_path_live)
    if live_file.exists():
        return  # уже мигрировали, либо это не первый запуск после обновления

    legacy_file = session_path_live.parent / f"{_LEGACY_SESSION_NAME}.session"
    if not legacy_file.exists():
        return  # старой сессии нет — свежая установка, переносить нечего

    try:
        legacy_file.rename(live_file)
        print(
            f"✔ Обнаружена сессия старого формата — перенесена "
            f"{legacy_file.name} -> {live_file.name}, повторная "
            f"авторизация main.py не потребуется"
        )

        legacy_journal = legacy_file.parent / f"{_LEGACY_SESSION_NAME}.session-journal"
        if legacy_journal.exists():
            legacy_journal.rename(live_file.parent / f"{live_file.name}-journal")
    except OSError as exc:
        print(
            f"⚠ Не удалось перенести старую сессию {legacy_file.name} "
            f"в {live_file.name} ({exc}) — потребуется повторная "
            f"авторизация main.py"
        )


class TelegramSettings(BaseModel):
    session_path_live: Path
    session_path_sync: Path
    # Опционален (в отличие от live/sync) — используется только
    # reader/inviter (уведомления оператору о ходе приглашений, см.
    # OperatorNotifier); прямое построение TelegramSettings(...) в
    # существующих тестах/коде не обязано его задавать.
    session_path_notifier: Path | None = None
    api_id: int
    api_hash: str
    phone: str
    ignored_sender_ids: list[int] = Field(default_factory=list)
    ignored_usernames: list[str] = Field(default_factory=list)
    ignored_display_names: list[str] = Field(default_factory=list)


class AppSettings(BaseModel):
    log_level: str = "INFO"
    groups_file: Path
    scenarios_file: Path
    leads_output_file: Path
    users_db_file: Path
    lead_forward_to: list[int | str] = Field(default_factory=list)
    debug_telegram_events: bool = False


class FineMonitorSettings(BaseModel):
    enabled: bool = False
    timezone: str = "Asia/Tbilisi"
    check_times: list[time] = Field(default_factory=lambda: [time(9, 0), time(15, 0), time(21, 0)])
    # Расписание ВТОРОГО, независимого FineJob-инстанса — только для задач
    # monitoring_scope='client_bot' (см. reader/fines/models.py, design
    # report Stage 4про "минимальную и чистую scheduling-модель"). Не
    # пересекается с check_times выше: monitoring_scope партиционирует
    # задачи взаимоисключающе, поэтому ни одна задача не проверяется по
    # обоим расписаниям сразу.
    client_check_times: list[time] = Field(default_factory=lambda: [time(8, 0), time(20, 0)])
    source_url: str = "https://police.ge/protocol/index.php?lang=en"
    request_timeout: float = 30.0
    notification_chat_ids: list[int | str] = Field(default_factory=list)
    allowed_user_ids: list[int] = Field(default_factory=list)

    # Архивный режим (см. reader/jobs/archive_fine_job.py) — автомобили,
    # у которых закончился обычный период (check_times, несколько раз в
    # сутки), продолжают изредка проверяться, а не выпадают из мониторинга
    # совсем. archive_check_enabled — независимый от `enabled` выключатель:
    # можно держать обычный мониторинг включённым, а архивный — нет (и
    # наоборот было бы бессмысленно, но проверка этого — забота
    # validate_fine_monitor_config, а не самой модели настроек).
    archive_check_enabled: bool = True
    archive_check_hour: int = 4
    archive_interval_days: int = 30
    # Safety limit на один запуск ArchiveFineJob (см. её докстрок про
    # downtime/backlog) — с запасом относительно текущего объёма (~1000
    # машин/30 дней ≈ 34 проверки в день), чтобы после нескольких дней
    # простоя backlog разбирался за разумное число запусков, а не за один
    # неограниченный проход.
    archive_daily_limit: int = 200

    # Перевод грузинского protocolPlace/protocolLawDescription на русский
    # (см. reader/fines/translation.py::FineTranslationService) — тот же
    # общий OPENAI_API_KEY (settings.ocr.openai_api_key), второй ключ не
    # заводится. Функция включается автоматически, когда этот ключ задан
    # (см. reader/main.py/reader/public_bot/main.py — тот же приём, что и
    # "insurance ocr": отсутствие ключа не ошибка запуска, просто клиенты
    # видят оригинальный грузинский текст вместо перевода).
    translation_model: str = DEFAULT_OPENAI_MODEL

    # GeorgiaPublicFineFeedJob (см. задачу "Georgia fines incremental
    # public-feed monitoring") — ОТДЕЛЬНЫЙ от per-car check_times/
    # client_check_times режим: ОДИН периодический обход публичного feed'а
    # ("Receipts of fines published", см. audit report) вместо N отдельных
    # search_by_plate() на bootstrap-completed машинах (см.
    # reader/fines/plate_bootstrap_repository.py). public_feed_enabled по
    # умолчанию False — существующий production config.yaml не обязан
    # ничего менять, пока архитектура явно не включена; при False
    # GeorgiaPublicFineFeedJob не регистрируется в Scheduler'е вовсе, а
    # FineJob/ArchiveFineJob продолжают проверять ВСЕ активные задачи как
    # раньше (bootstrap_status игнорируется, см. reader/jobs/fine_job.py —
    # plate_bootstrap_repository=None).
    public_feed_enabled: bool = False
    # Расписание ЧЕТЫРЁХ фиксированных моментов суток (см. задачу "schedule
    # Georgia public feed three times daily" + корректирующую задачу
    # "IMPORTANT SCHEDULE UPDATE": добавлен 23:55 как намеренный
    # end-of-day sweep — подбирает публикации между обычным циклом 21:00 и
    # концом календарного дня, чтобы минимизировать риск оставить
    # сегодняшние публикации необработанными на ночь) — заменяет прежний
    # public_feed_poll_interval_minutes ("каждые N минут от момента
    # запуска"): этот подход не давал точного wall-clock расписания и к
    # тому же запускал первый цикл немедленно при старте процесса,
    # независимо от времени суток (см. GeorgiaPublicFineFeedJob.
    # should_run() докстрок). 23:55, а НЕ 00:00 — намеренно: 23:55 ещё
    # относится к ТОМУ ЖЕ грузинскому календарному дню (local_now.date()
    # не перескакивает), 00:00 относился бы уже к следующему. ТОТ ЖЕ
    # формат/парсинг, что и check_times/client_check_times выше (список
    # "HH:MM"), и ТА ЖЕ timezone — public_feed_times читается в этом же
    # self.timezone (Asia/Tbilisi по умолчанию), отдельная настройка
    # timezone для public feed не заводится (один canonical Georgia
    # timezone на весь fine_monitor).
    public_feed_times: list[time] = Field(
        default_factory=lambda: [time(9, 0), time(15, 0), time(21, 0), time(23, 55)]
    )
    # Safety cap страниц (по 30 строк) на ОДИН ОБЫЧНЫЙ (FAST-режим, см.
    # reader/jobs/georgia_public_feed_job.py докстрок) ЛИБО
    # восстановительный (после сбоя или прерывания предыдущего цикла)
    # проход. FAST останавливается после первой страницы без новых строк и
    # ещё FAST_LOOKAHEAD_PAGES (2) таких страниц look-ahead; восстановление — так
    # же после первой страницы, все строки которой уже обработаны последним
    # успешным циклом (DEEP-горизонт), и ещё 2 таких. Пустая или неполная
    # страница до data.count — ошибка, а не конец списка. При ~5–6,3 тыс.
    # публикаций в сутки (ноябрь 2026, а не ~670
    # из исходного audit report) самый загруженный цикл (21:00 Тбилиси)
    # приносит ~3–3,5 тыс. строк ≈ 100–117 страниц, поэтому 300 — тот же
    # лимит, что и у REDNET-коллектора (GEORGIA_COLLECTOR_MAX_PAGES_PER_CYCLE).
    # Восстановление, не уложившееся в лимит, само не завершится — лимит
    # нужно поднять (см. текст ошибки в georgia_public_feed_state).
    public_feed_max_pages_per_cycle: int = 300
    # Safety cap ТОЛЬКО для истинного первого запуска (cutover catch-up,
    # когда georgia_public_feed_state.last_successful_poll_at ещё ни разу
    # не был установлен). Первый запуск читает только сегодняшние
    # публикации (до первой страницы, целиком опубликованной раньше
    # сегодняшнего дня; более ранние штрафы находит bootstrap-поиск номера)
    # — до ~6,3 тыс. строк ≈ 210 страниц к концу дня; пустой страницы в
    # реальном feed'е (~10 тыс. страниц) не бывает. ОДНОразовая операция
    # (см. задачу: "That is a ONE-TIME operation. It must not become the
    # normal polling strategy") — после первого успешного завершения больше
    # никогда не используется. 300 — как у REDNET-коллектора
    # (GEORGIA_COLLECTOR_FIRST_RUN_MAX_PAGES).
    public_feed_first_run_max_pages: int = 300
    # Retention для georgia_public_feed_seen (см.
    # reader/fines/public_feed_seen_repository.py) — "видели ли мы уже
    # этот protocolNo" нужно знать только для недавних записей (текущая
    # FAST-граница всегда среди самых свежих publishDate); при
    # наблюдаемой скорости публикации (~5–6,3 тыс./сутки) 7 дней хранения —
    # это ~40–45 тыс. строк, всё ещё тривиально для SQLite.
    public_feed_seen_retention_days: int = 7

    # Внутренний collector API (см. задачу "Georgia remote collector
    # architecture (REDNET)") — узкий HMAC-подписанный HTTP API, которым
    # REDNET-коллектор (отдельный процесс на отдельном Georgia-VPS, видит
    # police.ge напрямую, но НЕ имеет доступа к production DB/Telegram)
    # передаёт сюда уже нормализованные результаты (plates/bootstrap-pending
    # запросы, feed-match/bootstrap-result отправки). Production остаётся
    # единственным источником истины: дедуп/persist/bootstrap-completion
    # идут через ТЕ ЖЕ canonical FineCheckService.persist_feed_match()/
    # GeorgiaPlateBootstrapRepository, что и обычный in-process
    # GeorgiaPublicFineFeedJob — см. reader/public_bot/collector_api.py.
    # По умолчанию выключен — существующий production config.yaml ничего
    # менять не обязан.
    collector_api_enabled: bool = False
    # 127.0.0.1 по умолчанию — НЕ предназначен быть напрямую доступным из
    # интернета; REDNET достаёт его через HTTPS reverse-proxy (см.
    # docs/georgia-remote-collector.md), который разворачивается отдельно,
    # вручную, при деплое — этот процесс сам TLS не терминирует.
    collector_api_host: str = "127.0.0.1"
    collector_api_port: int = 8765
    # НЕ читается из config.yaml (секрет!) — см. load_settings() ниже:
    # заполняется ИСКЛЮЧИТЕЛЬНО из переменной окружения
    # GEORGIA_COLLECTOR_HMAC_SECRET (тот же приём, что и TELEGRAM_API_HASH/
    # OPENAI_API_KEY — секреты только через .env, никогда через YAML).
    # None, пока collector_api_enabled=False — ни во что не используется.
    collector_hmac_secret: str | None = None

    # "Fix the Georgia public bot Check Now flow" — противоположное
    # направление от collector_api_host/port выше: ТАМ production слушает,
    # СЮДА production стучится (REDNET'овский check-now сервер, см. reader/
    # georgia_collector/check_now_server.py). Не секрет (как и
    # collector_api_host выше) — HMAC-секрет тот же самый, общий
    # collector_hmac_secret. None, пока не настроен — валидируется как
    # обязательный только когда он реально может понадобиться (см.
    # validate_collector_api_config() в reader/public_bot/main.py:
    # collector_api_enabled=true И georgia_checknow_routing != "local").
    collector_checknow_base_url: str | None = None
    # "auto" (по умолчанию) — REDNET ОСТАЁТСЯ fallback-транспортом, не
    # обязательной зависимостью: сначала всегда пробуется локальный
    # PoliceGeSession (с его же circuit breaker'ом), REDNET — только при
    # его сбое (см. reader/fines/rednet_check_now_provider.py::
    # AutoFailoverCheckNowProvider модульный докстрок про то, почему это не
    # требует отдельного "прощупывания" восстановления: тот же breaker уже
    # решает, когда снова пробовать local). "local" — поведение БЕЗ единого
    # изменения (игнорирует REDNET вовсе, даже если collector_api_enabled=
    # true). "rednet" — наоборот, ВСЕГДА через REDNET, local не трогается
    # (для диагностики/принудительного тестирования REDNET-пути). Значение
    # учитывается ТОЛЬКО когда collector_api_enabled=true — при False Check
    # Now всегда локальный, этот флаг тогда не читается вовсе (см. reader/
    # public_bot/main.py).
    georgia_checknow_routing: Literal["auto", "local", "rednet"] = "auto"
    # Production incident (2026-10-26): the local leg of AUTO routing above
    # inherited the general request_timeout (30s) — a user clicking Check
    # Now could wait up to ~30s before AutoFailoverCheckNowProvider gave up
    # on Germany and fell back to REDNET. This is a SEPARATE, deliberately
    # short timeout for ONLY that interactive probe (see PoliceGeSession.
    # with_timeout()/build_check_now_provider() in reader/public_bot/
    # main.py) — request_timeout above stays untouched and keeps governing
    # every other PoliceGeSession consumer (scheduled FineJob/ArchiveFineJob
    # in reader/main.py, the public feed job, REDNET's own collector, the
    # "Videos"/protocol-check session). A fast local failure here still
    # records against the SAME circuit breaker local Check Now otherwise
    # uses, so "breaker already open -> immediate REDNET fallback" is
    # unaffected either way.
    georgia_checknow_local_timeout: float = 3.0
    # Ежедневная вечерняя перепроверка известных штрафов через REDNET (см.
    # reader/public_bot/daily_recheck.py). Выключена по умолчанию: включение
    # добавляет запросы к police.ge (~1 searchByAuto на номер с известными
    # штрафами в день + 1 GET страницы) и делается отдельным решением.
    # Окно — по fine_monitor.timezone, между циклами коллектора 21:00/23:55.
    daily_recheck_enabled: bool = False
    daily_recheck_time: time = time(23, 0)
    daily_recheck_cutoff_time: time = time(23, 45)
    daily_recheck_inter_car_delay_seconds: float = 8.0
    daily_recheck_batch_size: int = 10
    daily_recheck_batch_pause_seconds: float = 60.0
    daily_recheck_max_plates: int = 200
    daily_recheck_max_consecutive_errors: int = 2
    # "all" — все номера с известными штрафами (включая только ⏳ историю);
    # "debt" — только с известным долгом: пилот на ограниченной группе вместе
    # с daily_recheck_max_plates (см. DailyRecheckService.select_plates).
    daily_recheck_scope: str = "all"
    # ⏳ номера без новой полной проверки (правило «нет в полной проверке —
    # оплачен») добирать в проход на свободные места в пределах
    # daily_recheck_max_plates (см. DailyRecheckService._backlog_plates).
    daily_recheck_unverified_backlog: bool = False
    # Штраф считается исчезнувшим из базы полиции (⚪), если его нет в двух
    # успешных полных проверках, между которыми прошло не меньше этого
    # интервала (см. reader/fines/payment_status.py).
    fine_disappearance_min_gap_hours: float = 12.0
    # Фрагменты текста страницы оплаты (см. PaymentPageMarkers):
    # already_paid пуст, пока реальный ответ "уже оплачено" не наблюдался;
    # None у payment_failed — встроенный список (общий отказ МВД
    # "ჯარიმის გადახდა ვერ მოხერხდა!").
    payment_page_already_paid_markers: list[str] = Field(default_factory=list)
    payment_page_failed_markers: list[str] | None = None
    payment_page_technical_error_markers: list[str] = Field(default_factory=list)
    # Сумма к оплате с начислениями через платёжную страницу Georgian Card
    # (см. docs/georgia-payable-amount.md). Каждое получение суммы — сессия
    # Georgian Card (без карты и без оплаты). Выключено по умолчанию:
    # payable_amount_enabled — карточки/статистика с «💰 К оплате», кнопка
    # «🔄 Уточнить сумму» и уведомления об увеличении;
    # payable_amount_auto_checks_enabled — ещё и дневные автоматические
    # проверки в контрольных периодах. Без merch_id/page_id МВД (из
    # JavaScript police.ge) ни одной сессии не открывается.
    payable_amount_enabled: bool = False
    payable_amount_auto_checks_enabled: bool = False
    # Уведомления клиентам о подтверждённом увеличении суммы — отдельно от
    # показа суммы; события до включения не рассылаются никогда.
    payable_amount_increase_notifications_enabled: bool = False
    payable_amount_gc_base_url: str = "https://mpi.gc.ge"
    payable_amount_gc_merchant_id: str = ""
    payable_amount_gc_page_id: str = ""
    # В каких единицах amount ответа .../start: "minor" (тетри — так его
    # показывает сама страница: amount/100) или "major" (лари).
    payable_amount_gc_amount_unit: str = "minor"
    payable_amount_request_timeout_seconds: float = 20.0
    payable_amount_auto_time: time = time(13, 0)
    payable_amount_auto_cutoff_time: time = time(14, 0)
    payable_amount_auto_delay_seconds: float = 30.0
    payable_amount_max_sessions_per_day: int = 40
    # Необязательный отдельный предел автоматических проверок в сутки внутри
    # общего; не задан — отдельного предела нет.
    payable_amount_max_auto_sessions_per_day: int | None = None
    # Первоначальное уточнение уже просроченного штрафа без суммы Georgian Card
    # в ближайшем дневном проходе, не дожидаясь окна периода (решение
    # владельца 2026-12-06); работает только вместе с
    # payable_amount_auto_checks_enabled. false — выключить без отката кода.
    payable_amount_overdue_initial_enabled: bool = True
    # Таких сессий в сутки (внутри общего лимита); не задан — половина
    # payable_amount_max_sessions_per_day.
    payable_amount_max_overdue_initial_per_day: int | None = None
    # Немедленное уточнение (решение владельца 2026-12-06): просроченный штраф
    # без суммы уточняется сразу, как появился в базе (добавили номер, нашли
    # новый штраф), а не в дневном проходе, если свободная квота позволяет.
    # false — только дневной проход.
    payable_amount_immediate_enabled: bool = True
    # Автоматические проверки берут все номера с действующим мониторингом, в
    # том числе менеджерские без клиента (решение владельца 2026-12-06). false —
    # только номера с действующей клиентской подпиской.
    payable_amount_all_monitored_cars_enabled: bool = True
    # Догоняющие уточнения устаревших сумм номеров без клиента в сутки (0 —
    # не догонять).
    payable_amount_max_stale_refresh_per_day: int = 5
    payable_amount_max_consecutive_errors: int = 2
    payable_amount_manual_min_interval_hours: float = 12.0
    payable_amount_manual_max_sessions_per_user_per_day: int = 5
    payable_amount_blocked_suspension_hours: float = 24.0


class InviterWorkerSettings(BaseModel):
    """Постоянный фоновый режим инвайтера (см. reader/inviter/worker.py,
    python -m reader.inviter.main --worker) — равномерно распределяет
    приглашения во времени вместо разовой дневной пачки.

    invitations_per_account_per_hour — ДОПОЛНИТЕЛЬНОЕ ограничение поверх
    account.daily_limit (столбец telegram_accounts.daily_limit в БД, не
    здесь), а не вместо него: обе проверки применяются независимо, самая
    строгая побеждает (см. InviterService.run_one_worker_attempt).

    poll_interval_seconds — как часто worker проверяет ОДИН очередной
    аккаунт по кругу (round-robin, см. InviterWorker) — не интервал между
    приглашениями одного аккаунта. Поскольку за один тик обрабатывается
    не более одной пары (кампания, аккаунт), реальный интервал между
    приглашениями РАЗНЫХ аккаунтов не может быть меньше этого значения —
    так они не приглашают одновременно.

    lead_pool_refresh_interval_seconds — как часто worker дочитывает новые
    сообщения источников (после checkpoint) для ВКЛЮЧЁННЫХ кампаний с пулом
    лидов (source_chats, см. reader/inviter/pool_refresher.py); 0 —
    автосбор выключен. Только чтение истории — ни одного приглашения само
    по себе не отправляет и лимиты приглашений не меняет."""

    invitations_per_account_per_hour: int = 2
    poll_interval_seconds: int = 600
    lead_pool_refresh_interval_seconds: int = 3600


class InviterSettings(BaseModel):
    worker: InviterWorkerSettings = Field(default_factory=InviterWorkerSettings)


class CheckoutSettings(BaseModel):
    """Оформление полиса ОСАГО на tpl.ge по reply "pay"/исправленным полям
    на "insurance ocr" (см. reader/checkout/). Работает в ТОМ ЖЕ служебном
    чате, что и "insurance ocr" — не имеет собственного chat_id (см.
    reader/main.py). Допуск к checkout reply/pay/OTP БОЛЬШЕ НЕ проверяется
    по ocr.allowed_user_ids (см. reader/checkout/telegram_integration.py::
    CheckoutReplyHandler) — production показал, что sender_id вне этого
    списка молча игнорировался даже в правильном чате; единственная
    граница доступа теперь сам чат. Ownership конкретного checkout/payment
    flow при этом определяется тем, кто фактически прислал "pay" (см.
    reader/checkout/models.py::CheckoutState.operator_user_id) — код
    подтверждения принимает ТОЛЬКО тот же sender_id, см.
    reader/checkout/service.py::CheckoutService.handle_code_reply.

    payment_bank/policy_period — LEGACY, оставлены только ради backward
    compatibility со старыми config.yaml (не ломаем загрузку, если они
    заданы), но БОЛЬШЕ НИ НА ЧТО не влияют в runtime: банк-эквайер и период
    полиса теперь поля КОНКРЕТНОЙ Telegram-заявки — "Банк:"/"Период:" в
    черновике "Распознано: ..." (default "bog"/"15", см.
    reader/commands/insurance_ocr.py), которые оператор может
    скорректировать per-request correction-reply'ем (см.
    reader/checkout/mapping.py::resolve_payment_bank/resolve_policy_period).
    Не участвуют в is_checkout_configured()/fail-fast ниже.

    phone/email — значение ПО УМОЛЧАНИЮ для Email/Телефон в Telegram-черновике
    "Распознано: ..." (см. reader/commands/insurance_ocr.py) — оператор может
    скорректировать их под конкретную заявку correction-reply'ем, как и
    остальные поля; используются как контактные данные страхователя/
    водителя/владельца, см. reader/checkout/personal_info.py::
    OcrPersonalInfoProvider. Текущее production-значение зафиксировано в
    config/config.yaml — не секрет (телефон/email агентства, не персональные
    данные клиента), поэтому в config.yaml, а не в .env.

    Все четыре поля None по умолчанию. checkout поднимается, когда заданы
    phone И email (см. reader/main.py::is_checkout_configured) — как и
    "insurance ocr" при пустых ocr.service_chat_id/OPENAI_API_KEY, их
    отсутствие не ошибка запуска. Если задано только одно из phone/email —
    fail-fast (см. load_settings)."""

    payment_bank: str | None = None
    policy_period: str | None = None
    phone: str | None = None
    email: str | None = None


class OcrSettings(BaseModel):
    """`insurance ocr` — распознавание документов автомобиля через OpenAI
    (см. reader/ocr/, reader/commands/insurance_ocr.py). Независимая от
    fine_monitor команда/чат — свой service_chat_id (см. задачу: отдельный
    служебный чат, не Fine Monitor).

    allowed_user_ids — допуск к самому OCR по нему БОЛЬШЕ НЕ проверяется
    (см. reader/main.py::build_insurance_ocr_components — любой участник
    service_chat_id может прислать документы); это поле используется
    reader/main.py::build_checkout_components ТОЛЬКО как допуск к checkout
    reply/оплате (см. reader/checkout/telegram_integration.py) — отдельная,
    не затронутая этой задачей авторизация.

    openai_api_key — ТОЛЬКО из .env (OPENAI_API_KEY), никогда из
    config.yaml, как и остальные секреты проекта (TELEGRAM_API_HASH и
    т.п.). None (значение по умолчанию, если .env не задаёт переменную) —
    команда просто не поднимается (см. reader/main.py) — как и с
    app.lead_forward_to, отсутствие конфигурации не должно ронять запуск
    всего Reader."""

    openai_api_key: str | None = None
    vision_model: str = DEFAULT_OPENAI_MODEL
    service_chat_id: int | str | None = None
    allowed_user_ids: list[int] = Field(default_factory=list)
    # Сколько ждать без новых сообщений той же альбомной группы, прежде
    # чем считать альбом собранным целиком (см.
    # reader/commands/album_collector.py::AlbumCollector).
    album_debounce_seconds: float = 1.5


class LeadAiSettings(BaseModel):
    """AI-анализ найденного лида поверх keyword pipeline (см.
    reader/lead_ai/, reader/sinks/lead_ai_sink.py) — работает ТОЛЬКО для
    одного получателя (recipient), независимо от того, сколько получателей
    настроено в app.lead_forward_to/LEAD_FORWARD_TO, и НЕ зависит от их
    порядка. Явная настройка получателя (а не "первый"/"последний" элемент
    app.lead_forward_to) — так пересылка другим получателям остаётся
    буквально нетронутой этой функциональностью (см. задачу).

    openai_api_key отдельно не хранится — используется уже существующий
    ocr.openai_api_key (OPENAI_API_KEY из .env, см. reader/main.py): один
    и тот же секрет на весь проект, второй ключ не заводится.

    enabled=false (default) -> AI-анализ не поднимается вовсе, поведение
    pipeline/sinks идентично состоянию до этой задачи (см.
    reader/main.py::run())."""

    enabled: bool = False
    recipient: int | str | None = None
    model: str = DEFAULT_OPENAI_MODEL


class PublicBotSettings(BaseModel):
    """@GEShtrafbot (reader/public_bot/, отдельный процесс от main.py) —
    авторизация trusted-operator delegated flow (см. design report:
    "authorization trusted mode только по numeric Telegram user_id из
    config" — НИКОГДА по username). Токен самого бота (GESHTRAFBOT_TOKEN)
    сюда намеренно не входит — читается отдельно, напрямую из окружения
    (см. reader/public_bot/main.py::read_bot_token), не через Settings, и
    никогда не логируется.

    trusted_operator_user_ids пуст по умолчанию — без явной настройки в
    config.yaml никто не получает доступ к delegated-режиму, обычный
    self-service flow при этом не меняется ни для кого.

    ⚠️ БЕЗОПАСНОСТЬ: trusted_operator_user_ids — это НЕ только delegated
    Add Car. С момента введения task-level admin (см. design report:
    пересмотр архитектуры — fine_monitoring_tasks как единственный source
    of truth) этот allowlist даёт ПОЛНЫЙ operator-level доступ ко ВСЕМ
    fine_monitoring_tasks через @GEShtrafbot ("📋 Мои авто"/"🔎 Проверить
    сейчас"/"⛔ Остановить мониторинг" видят/проверяют/останавливают ЛЮБУЮ
    активную задачу мониторинга, включая исторические операторские без
    единой client-подписки) — ПОЛНЫЙ АНАЛОГ операторских команд "fine
    list"/"fine check"/"fine stop" (reader/commands/fine.py), просто через
    другой интерфейс. Добавлять сюда numeric id имеет смысл ТОЛЬКО для
    людей, которым и так уже доверено выполнять эти команды в операторском
    чате (см. fine_monitor.allowed_user_ids) — это ДВА независимых списка
    в config.yaml, синхронизировать их вручную обязан тот, кто редактирует
    config.

    payment_help_contact_username — destination коммерческих CTA-кнопок
    ("💳 Оплатить в рублях"/"🚗 ОСАГО Грузии") в owner-уведомлении о
    новом штрафе (см. reader/public_bot/delivery_texts.py,
    reader/public_bot/keyboards.py::owner_fine_cta_buttons) — БЕЗ ведущего
    "@" (тот же приём, что и bot_username в
    reader/public_bot/subscription_service.py). Намеренно не hardcoded в
    Python — только здесь, чтобы сменить destination можно было правкой
    config.yaml, без изменения кода."""

    trusted_operator_user_ids: list[int] = Field(default_factory=list)
    payment_help_contact_username: str = "tplgee"
    # Внутренняя группа менеджеров для живого диалога «👨‍💼 Оператор» обоих
    # Protocol-ботов: числовой chat_id (PROTOCOL_SUPPORT_CHAT_ID в .env или
    # public_bot.support_chat_id в config.yaml). None — функция выключена.
    support_chat_id: int | None = None


class InviterAdminBotSettings(BaseModel):
    """Закрытый control-plane бот над существующим reader/inviter/ (см.
    reader/inviter_admin_bot/) — НЕ второй инвайтер, только управление уже
    существующими telegram_accounts/campaigns и глобальной паузой (см.
    reader/inviter/runtime_state_repository.py). Токен самого бота
    (INVITER_ADMIN_BOT_TOKEN) сюда намеренно не входит — читается отдельно
    из окружения (см. reader/inviter_admin_bot/main.py::read_bot_token),
    никогда не через Settings, тот же принцип, что и у
    PublicBotSettings/GESHTRAFBOT_TOKEN выше.

    trusted_admin_user_ids пуст по умолчанию — без явной настройки в
    config.yaml НИКТО не получает доступ (см. design: "⛔ Нет доступа" для
    всех остальных) — авторизация ТОЛЬКО по numeric Telegram user_id,
    НИКОГДА по username (тот же security-инвариант, что и у
    trusted_operator_user_ids выше)."""

    trusted_admin_user_ids: list[int] = Field(default_factory=list)


class SenderPersonaSettings(BaseModel):
    gender: Literal["male", "female"]


class DmOutreachSettings(BaseModel):
    """ЛС-кампании, Phase 2 (reader/dm_campaigns/): генерация ЧЕРНОВИКОВ в
    процессе Reader, ничего не отправляется. Секция dm_outreach в
    config.yaml необязательна — значения по умолчанию ниже; включение
    конкретной кампании — только через admin-бот (dm_campaigns.enabled).
    OPENAI_API_KEY — общий (settings.ocr.openai_api_key), второй не заводится."""

    model: str = DEFAULT_OPENAI_MODEL
    # Сколько ждать после вопроса, чтобы собрать ответы других участников.
    context_wait_seconds: int = Field(default=180, ge=0)
    recent_message_retention_hours: float = Field(default=48, gt=0)
    # Окно свежих сообщений по теме (граница/бензин).
    fresh_context_hours: float = Field(default=3, gt=0)
    max_context_messages: int = Field(default=5, ge=0, le=20)
    max_evidence_messages: int = Field(default=15, ge=0, le=50)
    draft_processor_interval_seconds: float = Field(default=30, gt=0)
    # drafting дольше этого — процесс упал посреди генерации, вернуть в очередь.
    drafting_recovery_seconds: float = Field(default=600, gt=0)
    # Phase 3C (ручная отправка оператором): одному человеку — не чаще раза
    # в N дней по ВСЕМ ЛС-кампаниям. sender_daily_cap — общий потолок успешных
    # ЛС на аккаунт отправителя за скользящие 24 ч; null/0 — без потолка
    # (ручной режим: решает оператор). Защита Telegram (FloodWait, PeerFlood,
    # блокировка отправителя, кулдаун получателя, лимит пары кампания-аккаунт)
    # от этого не зависит.
    recipient_cooldown_days: float = Field(default=7, gt=0)
    sender_daily_cap: int | None = Field(default=None, ge=0, le=1000)
    # Явный потолок конкретного аккаунта (telegram_accounts.id -> ЛС за
    # скользящие 24 ч) вместо sender_daily_cap; 0 — без потолка. Только для
    # перечисленных id — по Premium автоматически не применяется.
    sender_daily_cap_overrides: dict[int, Annotated[int, Field(ge=0, le=1000)]] = Field(default_factory=dict)
    # Дата последнего личного оформления через @tplgee (факт от оператора): из
    # неё считается «я вчера / позавчера / несколько дней назад оформлял».
    tplgee_purchase_date: date = date(2026, 10, 5)
    # Пол отправителя по telegram_accounts.id — для формы речи от первого
    # лица в черновике («оформлял» / «оформляла»). Нет в списке — без рода.
    sender_personas: dict[int, SenderPersonaSettings] = Field(default_factory=lambda: {
        14: SenderPersonaSettings(gender="female"),  # @alenaogir
        1: SenderPersonaSettings(gender="male"),     # @vladimihailov
        15: SenderPersonaSettings(gender="male"),    # @Vladi_mihailov
    })
    # Feedback learning: отправленные (в т.ч. правленые оператором) ответы той
    # же кампании — примеры стиля в prompt. Выключено по умолчанию; данные в
    # dm_draft_feedback копятся всегда (запись — при успешной отправке).
    feedback_learning_enabled: bool = False
    feedback_learning_max_examples: int = Field(default=3, ge=1, le=5)
    feedback_learning_candidate_limit: int = Field(default=200, ge=1, le=2000)
    feedback_learning_embedding_model: str = "text-embedding-3-small"


class Settings(BaseModel):
    telegram: TelegramSettings
    app: AppSettings
    fine_monitor: FineMonitorSettings
    inviter: InviterSettings = Field(default_factory=InviterSettings)
    ocr: OcrSettings = Field(default_factory=OcrSettings)
    checkout: CheckoutSettings = Field(default_factory=CheckoutSettings)
    lead_ai: LeadAiSettings = Field(default_factory=LeadAiSettings)
    public_bot: PublicBotSettings = Field(default_factory=PublicBotSettings)
    inviter_admin_bot: InviterAdminBotSettings = Field(default_factory=InviterAdminBotSettings)
    dm_outreach: DmOutreachSettings = Field(default_factory=DmOutreachSettings)


def _parse_recheck_scope(value) -> str:
    """fine_monitor.daily_recheck_scope — "all" или "debt"; опечатка в
    конфиге должна остановить старт, а не тихо включить другую выборку."""
    if value not in ("all", "debt"):
        raise ConfigError(f'fine_monitor.daily_recheck_scope должен быть "all" или "debt", а не {value!r}')
    return value


def _parse_amount_unit(value) -> str:
    """fine_monitor.payable_amount_gc_amount_unit — "major" или "minor"."""
    if value not in ("major", "minor"):
        raise ConfigError(
            f'fine_monitor.payable_amount_gc_amount_unit должен быть "major" или "minor", а не {value!r}'
        )
    return value


def _parse_gc_base_url(value) -> str:
    """fine_monitor.payable_amount_gc_base_url — только https://mpi.gc.ge: при
    опечатке номер и квитанция ушли бы на другой хост."""
    text = str(value).strip().rstrip("/")
    if text != "https://mpi.gc.ge":
        raise ConfigError(f'fine_monitor.payable_amount_gc_base_url должен быть "https://mpi.gc.ge", а не {value!r}')
    return text


def _parse_request_timeout(value) -> float:
    """Тайм-аут запроса к Georgian Card: 1..60 с (сессия держит квитанцию 5
    минут, а вся сессия — до трёх тайм-аутов)."""
    timeout = float(value)
    if not 1.0 <= timeout <= 60.0:
        raise ConfigError("fine_monitor.payable_amount_request_timeout_seconds должен быть от 1 до 60")
    return timeout


def _parse_non_negative_int(raw: dict, key: str, default: int) -> int:
    value = int(raw.get(key, default))
    if value < 0:
        raise ConfigError(f"fine_monitor.{key} не может быть меньше 0")
    return value


def _parse_positive_int(raw: dict, key: str, default: int) -> int:
    value = int(raw.get(key, default))
    if value < 1:
        raise ConfigError(f"fine_monitor.{key} должен быть больше 0")
    return value


def load_settings(config_path: Path) -> Settings:
    config_path = Path(config_path)
    if not config_path.exists():
        raise ConfigError(f"Файл конфигурации не найден: {config_path}")

    load_dotenv()

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Некорректный YAML в {config_path}: {exc}") from exc

    project_root = config_path.resolve().parent.parent

    api_id = os.getenv("TELEGRAM_API_ID")
    api_hash = os.getenv("TELEGRAM_API_HASH")
    phone = os.getenv("TELEGRAM_PHONE")

    missing = [
        name
        for name, value in [
            ("TELEGRAM_API_ID", api_id),
            ("TELEGRAM_API_HASH", api_hash),
            ("TELEGRAM_PHONE", phone),
        ]
        if not value
    ]

    if missing:
        raise ConfigError(
            "Не заданы переменные окружения: "
            + ", ".join(missing)
            + ". Заполните .env на основе .env.example"
        )

    telegram_raw = raw.get("telegram", {})
    app_raw = raw.get("app", {})
    fine_monitor_raw = raw.get("fine_monitor", {})
    inviter_raw = raw.get("inviter", {})
    inviter_worker_raw = inviter_raw.get("worker", {})
    ocr_raw = raw.get("ocr", {})
    checkout_raw = raw.get("checkout", {})
    lead_ai_raw = raw.get("lead_ai", {})
    public_bot_raw = raw.get("public_bot", {})
    inviter_admin_bot_raw = raw.get("inviter_admin_bot", {})
    dm_outreach_raw = raw.get("dm_outreach") or {}

    # payment_bank/policy_period — LEGACY (см. reader/settings.py::
    # CheckoutSettings): формат по-прежнему валидируется, чтобы не молча
    # игнорировать явную опечатку в старом config.yaml, но больше НЕ
    # участвуют в решении "включён ли checkout" (см. ниже) — это поля
    # конкретной Telegram-заявки, а не runtime-настройка.
    payment_bank = checkout_raw.get("payment_bank") or None
    if payment_bank is not None and payment_bank not in _VALID_PAYMENT_BANKS:
        raise ConfigError(
            f"checkout.payment_bank='{payment_bank}' не поддержан. Единственное "
            f"подтверждённое browser research'ом значение: "
            + ", ".join(sorted(_VALID_PAYMENT_BANKS))
        )

    policy_period = checkout_raw.get("policy_period") or None
    if policy_period is not None and not _POLICY_PERIOD_RE.match(policy_period):
        raise ConfigError(
            f"checkout.policy_period='{policy_period}' имеет неверный формат — "
            "ожидается <число>-D или <число>-Y (например, 30-D или 1-Y), см. "
            "reader/checkout/reference_data.py::parse_policy_period"
        )

    checkout_phone = checkout_raw.get("phone") or None
    checkout_email = checkout_raw.get("email") or None

    if checkout_phone is not None or checkout_email is not None:
        missing_checkout_fields = [
            name
            for name, value in [("phone", checkout_phone), ("email", checkout_email)]
            if not value
        ]
        if missing_checkout_fields:
            raise ConfigError(
                "checkout.phone/checkout.email заданы не оба сразу — не задано: "
                + ", ".join(f"checkout.{name}" for name in missing_checkout_fields)
                + " (см. reader/settings.py::CheckoutSettings)"
            )

    # Имя live-сессии: TELEGRAM_SESSION_NAME (.env) имеет приоритет над
    # session_name_live (config.yaml), а если ничего не задано — reader_live.
    # Так на VPS и локально можно использовать один и тот же config.yaml,
    # различаясь только .env (например, TELEGRAM_SESSION_NAME=reader_dev).
    # session_name_sync — не затронуто, как и раньше, обязательный ключ.
    session_name_live = (
        os.getenv("TELEGRAM_SESSION_NAME")
        or telegram_raw.get("session_name_live")
        or _DEFAULT_SESSION_NAME_LIVE
    )

    # ---------- Диагностика ----------
    session_path_live = (
        project_root
        / "data"
        / "sessions"
        / session_name_live
    )
    session_path_sync = (
        project_root
        / "data"
        / "sessions"
        / telegram_raw["session_name_sync"]
    )
    # Опционален в config.yaml (в отличие от session_name_sync) — только
    # reader/inviter открывает эту сессию (уведомления оператору, см.
    # OperatorNotifier); её отсутствие не должно ломать существующие
    # config.yaml, у которых этого ключа никогда не было.
    session_name_notifier = (
        telegram_raw.get("session_name_notifier") or _DEFAULT_SESSION_NAME_NOTIFIER
    )
    session_path_notifier = (
        project_root
        / "data"
        / "sessions"
        / session_name_notifier
    )

    print("=" * 80)
    print("PROJECT ROOT      :", project_root)
    print("SESSION NAME LIVE :", session_name_live)
    print("SESSION PATH LIVE :", session_path_live)
    print("SESSION PATH SYNC :", session_path_sync)
    print("PARENT EXISTS     :", session_path_live.parent.exists())
    print("=" * 80)

    # Создаем каталог автоматически
    session_path_live.parent.mkdir(parents=True, exist_ok=True)
    session_path_sync.parent.mkdir(parents=True, exist_ok=True)
    session_path_notifier.parent.mkdir(parents=True, exist_ok=True)
    # -------------------------------

    _migrate_legacy_session(session_name_live, session_path_live)

    try:
        return Settings(
            telegram=TelegramSettings(
                session_path_live=session_path_live,
                session_path_sync=session_path_sync,
                session_path_notifier=session_path_notifier,
                api_id=int(api_id),
                api_hash=api_hash,
                phone=phone,
                ignored_sender_ids=telegram_raw.get("ignored_sender_ids", []),
                ignored_usernames=telegram_raw.get("ignored_usernames", []),
                ignored_display_names=telegram_raw.get("ignored_display_names", []),
            ),
            app=AppSettings(
                log_level=app_raw.get("log_level", "INFO"),
                groups_file=project_root / app_raw["groups_file"],
                scenarios_file=project_root / app_raw["scenarios_file"],
                leads_output_file=project_root / app_raw["leads_output_file"],
                users_db_file=project_root / app_raw.get("users_db_file", "data/users.db"),
                lead_forward_to=_parse_forward_targets(
                    os.getenv("LEAD_FORWARD_TO", "")
                ),
                debug_telegram_events=_parse_bool_env(
                    os.getenv("DEBUG_TELEGRAM_EVENTS")
                ),
            ),
            fine_monitor=FineMonitorSettings(
                enabled=bool(fine_monitor_raw.get("enabled", False)),
                timezone=fine_monitor_raw.get("timezone", "Asia/Tbilisi"),
                check_times=[
                    _parse_check_time(value)
                    for value in fine_monitor_raw.get(
                        "check_times", ["09:00", "15:00", "21:00"]
                    )
                ],
                client_check_times=[
                    _parse_check_time(value)
                    for value in fine_monitor_raw.get(
                        "client_check_times", ["08:00", "20:00"]
                    )
                ],
                source_url=fine_monitor_raw.get(
                    "source_url", "https://police.ge/protocol/index.php?lang=en"
                ),
                request_timeout=float(fine_monitor_raw.get("request_timeout", 30)),
                notification_chat_ids=[
                    _normalize_chat_id(value)
                    for value in fine_monitor_raw.get("notification_chat_ids", [])
                ],
                allowed_user_ids=list(fine_monitor_raw.get("allowed_user_ids", [])),
                archive_check_enabled=bool(fine_monitor_raw.get("archive_check_enabled", True)),
                archive_check_hour=int(fine_monitor_raw.get("archive_check_hour", 4)),
                archive_interval_days=int(fine_monitor_raw.get("archive_interval_days", 30)),
                archive_daily_limit=int(fine_monitor_raw.get("archive_daily_limit", 200)),
                translation_model=fine_monitor_raw.get("translation_model", DEFAULT_OPENAI_MODEL),
                public_feed_enabled=bool(fine_monitor_raw.get("public_feed_enabled", False)),
                public_feed_times=[
                    _parse_check_time(value)
                    for value in fine_monitor_raw.get(
                        "public_feed_times", ["09:00", "15:00", "21:00", "23:55"]
                    )
                ],
                public_feed_max_pages_per_cycle=int(
                    fine_monitor_raw.get("public_feed_max_pages_per_cycle", 300)
                ),
                public_feed_first_run_max_pages=int(
                    fine_monitor_raw.get("public_feed_first_run_max_pages", 300)
                ),
                public_feed_seen_retention_days=int(
                    fine_monitor_raw.get("public_feed_seen_retention_days", 7)
                ),
                collector_api_enabled=bool(fine_monitor_raw.get("collector_api_enabled", False)),
                collector_api_host=fine_monitor_raw.get("collector_api_host", "127.0.0.1"),
                collector_api_port=int(fine_monitor_raw.get("collector_api_port", 8765)),
                collector_hmac_secret=os.getenv("GEORGIA_COLLECTOR_HMAC_SECRET"),
                collector_checknow_base_url=fine_monitor_raw.get("collector_checknow_base_url"),
                georgia_checknow_routing=fine_monitor_raw.get("georgia_checknow_routing", "auto"),
                georgia_checknow_local_timeout=float(
                    fine_monitor_raw.get("georgia_checknow_local_timeout", 3.0)
                ),
                daily_recheck_enabled=bool(fine_monitor_raw.get("daily_recheck_enabled", False)),
                daily_recheck_time=_parse_check_time(fine_monitor_raw.get("daily_recheck_time", "23:00")),
                daily_recheck_cutoff_time=_parse_check_time(
                    fine_monitor_raw.get("daily_recheck_cutoff_time", "23:45")
                ),
                daily_recheck_inter_car_delay_seconds=float(
                    fine_monitor_raw.get("daily_recheck_inter_car_delay_seconds", 8.0)
                ),
                daily_recheck_batch_size=int(fine_monitor_raw.get("daily_recheck_batch_size", 10)),
                daily_recheck_batch_pause_seconds=float(
                    fine_monitor_raw.get("daily_recheck_batch_pause_seconds", 60.0)
                ),
                daily_recheck_max_plates=int(fine_monitor_raw.get("daily_recheck_max_plates", 200)),
                daily_recheck_max_consecutive_errors=int(
                    fine_monitor_raw.get("daily_recheck_max_consecutive_errors", 2)
                ),
                daily_recheck_scope=_parse_recheck_scope(fine_monitor_raw.get("daily_recheck_scope", "all")),
                daily_recheck_unverified_backlog=bool(fine_monitor_raw.get("daily_recheck_unverified_backlog", False)),
                fine_disappearance_min_gap_hours=float(
                    fine_monitor_raw.get("fine_disappearance_min_gap_hours", 12.0)
                ),
                payment_page_already_paid_markers=_parse_marker_list(
                    fine_monitor_raw, "payment_page_already_paid_markers",
                ) or [],
                payment_page_failed_markers=_parse_marker_list(fine_monitor_raw, "payment_page_failed_markers"),
                payment_page_technical_error_markers=_parse_marker_list(
                    fine_monitor_raw, "payment_page_technical_error_markers",
                ) or [],
                payable_amount_enabled=bool(fine_monitor_raw.get("payable_amount_enabled", False)),
                payable_amount_auto_checks_enabled=bool(
                    fine_monitor_raw.get("payable_amount_auto_checks_enabled", False)
                ),
                payable_amount_increase_notifications_enabled=bool(
                    fine_monitor_raw.get("payable_amount_increase_notifications_enabled", False)
                ),
                payable_amount_gc_base_url=_parse_gc_base_url(
                    fine_monitor_raw.get("payable_amount_gc_base_url", "https://mpi.gc.ge")
                ),
                payable_amount_gc_merchant_id=str(fine_monitor_raw.get("payable_amount_gc_merchant_id") or "").strip(),
                payable_amount_gc_page_id=str(fine_monitor_raw.get("payable_amount_gc_page_id") or "").strip(),
                payable_amount_gc_amount_unit=_parse_amount_unit(
                    fine_monitor_raw.get("payable_amount_gc_amount_unit", "minor")
                ),
                payable_amount_request_timeout_seconds=_parse_request_timeout(
                    fine_monitor_raw.get("payable_amount_request_timeout_seconds", 20.0)
                ),
                payable_amount_auto_time=_parse_check_time(fine_monitor_raw.get("payable_amount_auto_time", "13:00")),
                payable_amount_auto_cutoff_time=_parse_check_time(
                    fine_monitor_raw.get("payable_amount_auto_cutoff_time", "14:00")
                ),
                payable_amount_auto_delay_seconds=float(
                    fine_monitor_raw.get("payable_amount_auto_delay_seconds", 30.0)
                ),
                payable_amount_max_sessions_per_day=_parse_positive_int(
                    fine_monitor_raw, "payable_amount_max_sessions_per_day", 40,
                ),
                payable_amount_max_auto_sessions_per_day=(
                    _parse_positive_int(fine_monitor_raw, "payable_amount_max_auto_sessions_per_day", 1)
                    if fine_monitor_raw.get("payable_amount_max_auto_sessions_per_day") is not None else None
                ),
                payable_amount_overdue_initial_enabled=bool(
                    fine_monitor_raw.get("payable_amount_overdue_initial_enabled", True)
                ),
                payable_amount_max_overdue_initial_per_day=(
                    _parse_positive_int(fine_monitor_raw, "payable_amount_max_overdue_initial_per_day", 1)
                    if fine_monitor_raw.get("payable_amount_max_overdue_initial_per_day") is not None else None
                ),
                payable_amount_immediate_enabled=bool(
                    fine_monitor_raw.get("payable_amount_immediate_enabled", True)
                ),
                payable_amount_all_monitored_cars_enabled=bool(
                    fine_monitor_raw.get("payable_amount_all_monitored_cars_enabled", True)
                ),
                payable_amount_max_stale_refresh_per_day=_parse_non_negative_int(
                    fine_monitor_raw, "payable_amount_max_stale_refresh_per_day", 5,
                ),
                payable_amount_max_consecutive_errors=_parse_positive_int(
                    fine_monitor_raw, "payable_amount_max_consecutive_errors", 2,
                ),
                payable_amount_manual_min_interval_hours=float(
                    fine_monitor_raw.get("payable_amount_manual_min_interval_hours", 12.0)
                ),
                payable_amount_manual_max_sessions_per_user_per_day=_parse_positive_int(
                    fine_monitor_raw, "payable_amount_manual_max_sessions_per_user_per_day", 5,
                ),
                payable_amount_blocked_suspension_hours=float(
                    fine_monitor_raw.get("payable_amount_blocked_suspension_hours", 24.0)
                ),
            ),
            inviter=InviterSettings(
                worker=InviterWorkerSettings(
                    invitations_per_account_per_hour=int(
                        inviter_worker_raw.get("invitations_per_account_per_hour", 2)
                    ),
                    poll_interval_seconds=int(
                        inviter_worker_raw.get("poll_interval_seconds", 600)
                    ),
                    lead_pool_refresh_interval_seconds=int(
                        inviter_worker_raw.get("lead_pool_refresh_interval_seconds", 3600)
                    ),
                ),
            ),
            ocr=OcrSettings(
                openai_api_key=os.getenv("OPENAI_API_KEY") or None,
                vision_model=ocr_raw.get("vision_model", DEFAULT_OPENAI_MODEL),
                service_chat_id=(
                    _normalize_chat_id(ocr_raw["service_chat_id"])
                    if ocr_raw.get("service_chat_id") else None
                ),
                allowed_user_ids=list(ocr_raw.get("allowed_user_ids", [])),
                album_debounce_seconds=float(ocr_raw.get("album_debounce_seconds", 1.5)),
            ),
            checkout=CheckoutSettings(
                payment_bank=payment_bank,
                policy_period=policy_period,
                phone=checkout_phone,
                email=checkout_email,
            ),
            lead_ai=LeadAiSettings(
                enabled=bool(lead_ai_raw.get("enabled", False)),
                recipient=(
                    _normalize_chat_id(lead_ai_raw["recipient"])
                    if lead_ai_raw.get("recipient") else None
                ),
                model=lead_ai_raw.get("model", DEFAULT_OPENAI_MODEL),
            ),
            public_bot=PublicBotSettings(
                trusted_operator_user_ids=list(
                    public_bot_raw.get("trusted_operator_user_ids", [])
                ),
                payment_help_contact_username=public_bot_raw.get(
                    "payment_help_contact_username", "tplgee"
                ),
                support_chat_id=_support_chat_id(
                    os.getenv("PROTOCOL_SUPPORT_CHAT_ID") or public_bot_raw.get("support_chat_id")
                ),
            ),
            inviter_admin_bot=InviterAdminBotSettings(
                trusted_admin_user_ids=list(
                    inviter_admin_bot_raw.get("trusted_admin_user_ids", [])
                ),
            ),
            dm_outreach=DmOutreachSettings(**dm_outreach_raw),
        )
    except (KeyError, ValueError) as exc:
        raise ConfigError(
            f"Некорректная структура config.yaml: {exc}"
        ) from exc


def _parse_bool_env(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _parse_forward_targets(raw: str) -> list[int | str]:
    targets: list[int | str] = []

    for token in raw.split(","):
        token = token.strip().lstrip("@")

        if not token:
            continue

        try:
            targets.append(int(token))
        except ValueError:
            targets.append(token)

    return targets


def _parse_marker_list(raw: dict, key: str) -> list[str] | None:
    """fine_monitor.payment_page_*_markers — ТОЛЬКО список строк. Строка
    вместо списка — ConfigError: перебор строки дал бы маркеры из одной
    буквы, совпадающие с любым текстом (и общий отказ МВД стал бы
    "уже оплачено"). None/отсутствует — None (значение по умолчанию)."""
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"fine_monitor.{key} должен быть списком строк")
    return [item.strip() for item in value if item.strip()]


def _parse_check_time(value: str) -> time:
    hour_str, _, minute_str = str(value).partition(":")
    return time(int(hour_str), int(minute_str))


def _support_chat_id(value) -> int | None:
    """Группа менеджеров — только числовой chat_id (username группы не
    принимается: ответ не должен уйти не в тот чат)."""
    if value in (None, ""):
        return None
    normalized = _normalize_chat_id(value)
    if not isinstance(normalized, int):
        raise ValueError("PROTOCOL_SUPPORT_CHAT_ID должен быть числовым chat_id группы (например -100...)")
    return normalized


def _normalize_chat_id(value: int | str) -> int | str:
    if isinstance(value, str):
        token = value.strip().lstrip("@")
        try:
            return int(token)
        except ValueError:
            return token

    return value
