# План запуска: Threads-монитор + «ФармМост» (production)

Дата: 28.12.2026. Сейчас **ничего не развёрнуто**: ветка
`feat/threads-medicine-tbilisi` локальная, не опубликована. Каждый шаг с
пометкой **GO** выполняется только после отдельного «да» владельца.
Сервер — DE `2.31.90.121` (systemd, пользователь `leadradar`, git только
от `leadradar`).

## Этап 0. Решения владельца (до любых изменений на сервере)

| # | Решение | Варианты | Влияет на |
|---|---|---|---|
| 0.1 | Ручной мониторинг Threads.com | A / B / C из MANUAL_MONITORING.md §0 (до юриста — B) | обучение менеджеров |
| 0.2 | Адрес для политики и callbacks | A rDNS DE / B свой поддомен / C GitHub Pages (APP_REVIEW.md §2) | App Review, OAuth на сервере |
| 0.3 | Реквизиты оператора, e-mail для запросов | — | privacy.html, data-deletion.html |
| 0.4 | Business Verification | да / нет | публичный поиск |
| 0.5 | Скринкаст: подать как есть / экран выдачи для проверяющих | APP_REVIEW.md §5 | шансы App Review |
| 0.6 | Клиентский бот ФармМост: создать у BotFather | владелец | этап 3 |
| 0.7 | Менеджеры ФармМоста | id из trusted_admin_user_ids | этап 3 |
| 0.8 | Вычитка KA/EN носителем, юрист по условиям связи с оператором | — | `test_mode: false` |

## Этап 1. Публикация кода (GO)

1. Push ветки, PR в `main`, ревью. Мерж — владелец.
2. Деплой на DE: `git merge --ff-only origin/main` от `leadradar`. Проверить,
   что дифф не трогает `config/config.yaml` (на prod он изменён локально).
3. По умолчанию `admin_panel.enabled: false` (Threads и ФармМост), клиентский
   бот выключен: **ни одно меню и ни один процесс не меняются**.
4. Проверка: `git log -1`; процессы ботов не перезапускались; `pytest`
   по файлам `tests/test_threads_*`, `test_pharmbridge*`, `test_meta_callbacks`.
   Откат: revert-коммит в `main` и снова `merge --ff-only` на сервере
   (`reset`, `stash`, `checkout .` на prod не используются).

## Этап 2. Публичные адреса и токен (GO на каждый пункт)

1. `.env` на сервере: `THREADS_APP_ID`, `THREADS_APP_SECRET`,
   `THREADS_REDIRECT_URI`, `THREADS_CALLBACK_BASE_URL` (вписывает владелец
   или я напрямую в файл, без вывода в чат).
2. Юнит `ai-lead-radar-meta-callbacks.service`:
   `python -m reader.threads_monitor.meta_callbacks --serve --port 8799`
   (только 127.0.0.1).
3. Caddy: блок `handle /threads/*` → `127.0.0.1:8799` (бэкап Caddyfile,
   `caddy validate`, `systemctl reload caddy`). Откат: вернуть бэкап + reload.
4. Проверка снаружи: `/threads/privacy` и `/threads/data-deletion-instructions`
   отдают 200; `POST /threads/deauthorize` без подписи — 400.
5. В дашборде Meta: Privacy Policy URL, Deauthorize и Data Deletion URL,
   Redirect URI.
6. `oauth_cli auth-url` → владелец разрешает → `oauth_cli exchange` →
   `oauth_cli status` и `access-check`.

## Этап 3. Сбор и разделы админки (GO)

1. Юнит `deploy/ai-lead-radar-threads-monitor.service` (черновик в репо):
   установка, `enable --now`. Пока нет одобрения App Review, раздел честно
   покажет «🟡 только свои посты», и рыночная статистика скрыта.
2. `config/threads_directions.yaml` → `admin_panel.enabled: true`,
   `config/pharmbridge.yaml` → `admin_panel.enabled: true` + `managers`.
   Перезапуск **только** `ai-lead-radar-inviter-admin-bot` вне минут
   опроса коллектора. Проверка: старое меню на месте, новые разделы видны
   только доверенным.
3. Клиентский бот: `PHARMBRIDGE_BOT_TOKEN` в `.env`,
   `client_bot.enabled: true`, отдельный юнит `ai-lead-radar-pharmbridge-bot`
   (черновик написать на этом этапе). Сначала `test_mode: true`, проверка
   владельцем сценария RU/KA/EN, затем `test_mode: false` (решение 0.8).

## Этап 4. App Review (владелец отправляет)

1. ≥ 1 успешного вызова каждого разрешения (этап 2.6), подождать, пока
   кнопка «Request advanced access» станет активной (до 2 дней).
2. Business Verification (решение 0.4).
3. Заполнить описания (APP_REVIEW.md §4), скринкаст (§5), доступ для
   проверяющих (§6), data handling (§7). **Отправку нажимает владелец.**
4. После одобрения `access-check` должен показать «🟢 чужие публикации есть».
   Только тогда раздел покажет рыночную статистику Threads.

## Наблюдение после запуска

- Ежедневный отчёт Threads 09:00 Тбилиси (получатель — в конфиге).
- Предупреждения: токен < 7 дней, 429/пауза, остановка сбора, полнота < 90 %.
- ФармМост: уведомление менеджерам о новой заявке; ежечасная очистка
  истёкших контактов (purge_loop).
- Платный AI (`ai.enabled`) — выключен и без отдельного согласования не
  включается.
