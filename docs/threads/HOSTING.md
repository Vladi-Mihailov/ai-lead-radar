# Размещение публичных страниц Lead Radar на DE-сервере

Дата: 28.12.2026, решение по адресу и установка варианта A — 29.12.2026
(GO владельца «первый этап production-деплоя»). DNS не менялся.

## 0. Установлено 29.12.2026

- Код: `main` d354968 (PR #109, #110) в `/home/leadradar/ai-lead-radar`
  (ff-only от c0f7a50, git от имени leadradar; локальные правки
  `config/config.yaml` сохранены). Перезапущен только админ-бот (05:24 UTC):
  раздел «💊 Медицина | Тбилиси» и демо для администраторов. Рабочая очередь,
  монитор и таймеры (`ai-lead-radar-threads-*`) **не** установлены;
  `ai-lead-radar.service` не перезапускался.
- `ai-lead-radar-meta-callbacks` (127.0.0.1:8099), переменные —
  `/etc/ai-lead-radar/threads-meta.env` (root, 600): ID и секрет приложения
  Threads, redirect и базовый адрес. `THREADS_LEGAL_*` не заданы: реквизитов
  от владельца ещё нет.
- Caddy: один `handle /threads*` в блоке rDNS-хоста (после `/max/setup/*`),
  `caddy validate` + `reload` без простоя; `/max/*` отвечают как раньше.
- Резервные копии до изменений: `/home/leadradar/backups/threads-release-20261229/`
  (users.db и ai_lead_radar.db через backup API + integrity_check,
  config.yaml, .env), `/etc/caddy/Caddyfile.bak-pre-threads-20261229052153`,
  снимок PID/портов — `/root/threads-release-20261229/`.
- Откат (каждый шаг независим):
  - страницы: удалить блок `handle /threads*` (или вернуть
    `Caddyfile.bak-pre-threads-20261229052153`), затем `caddy validate` и
    `systemctl reload caddy`; `systemctl disable --now ai-lead-radar-meta-callbacks`;
  - раздел: `admin_panel.enabled: false` в `config/threads_directions.yaml`
    на сервере (от leadradar), затем `systemctl restart ai-lead-radar-inviter-admin-bot`;
  - код: revert-PR в `main` и `merge --ff-only` (на сервере `reset --hard`
    запрещён). До перезапуска reader и остальные сервисы работают на прежнем
    коде (c0f7a50).
- Кабинет Meta (сохранено и перепроверено после перезагрузки страницы):

  | Поле | Значение |
  |---|---|
  | App Domains | `static.121.90.31.2.clients.your-server.de` |
  | Privacy Policy URL | `https://static.121.90.31.2.clients.your-server.de/threads/privacy` |
  | Terms of Service URL | `https://static.121.90.31.2.clients.your-server.de/threads/terms` |
  | User data deletion → Data deletion instructions URL | `https://static.121.90.31.2.clients.your-server.de/threads/data-deletion-instructions/` (со слэшем, см. ниже) |
  | App icon | `docs/threads/assets/app_icon_1024_meta.png` (с полями: окно обрезки Meta срезает края) |
  | Threads → Redirect Callback URLs | `https://static.121.90.31.2.clients.your-server.de/threads/oauth/callback` (+ прежний `https://localhost/...` — убрать после первой авторизации через сервер) |
  | Threads → Uninstall callback URL | `https://static.121.90.31.2.clients.your-server.de/threads/deauthorize` |
  | Threads → Delete callback URL | `https://static.121.90.31.2.clients.your-server.de/threads/data-deletion` |

  Категория не выбрана. Tech Provider не активирован, App Review не отправлялся.
- Наблюдения:
  - Кабинет проверяет адрес удаления запросом HEAD. Встроенный сервер
    отвечал 501, поэтому сохранение отклонялось («should represent a valid
    URL»). Исправлено в PR #110: HEAD = статус и заголовки GET.
  - Неудачную проверку Meta закэшировала: Sharing Debugger показывал 403, а
    до сервера соединений не доходило (tcpdump). Тот же адрес со слэшем на
    конце Meta открывает с кодом 200, его и сохранили. Краулер Meta открывает
    `/threads/privacy` и `/threads/terms` с кодом 200.

## 1. Что нужно разместить

Все пути обслуживает один процесс без внешних зависимостей
(`python -m reader.threads_monitor.meta_callbacks --serve --port 8099`,
слушает только `127.0.0.1`):

| Путь | Назначение | Поле в кабинете Meta |
|---|---|---|
| `/threads` (и `/` в варианте B) | landing: что это, ссылки (черновик `docs/threads/legal/index.html`) | App domain / Website |
| `/threads/privacy` | политика конфиденциальности (черновик, раздел 2a — режим операторов) | Privacy Policy URL |
| `/threads/terms` | условия использования (черновик) | Terms of Service URL |
| `/threads/oauth/callback` | redirect URI окна авторизации | Redirect Callback URLs |
| `/threads/deauthorize` (POST) | отзыв доступа: удаляет токен владельца | Uninstall / Deauthorize callback URL |
| `/threads/data-deletion` (POST) + `/threads/deletion-status` | удаление данных: JSON `{url, confirmation_code}` и страница статуса | Data Deletion Request URL |
| `/threads/data-deletion-instructions` | инструкция по удалению | (резерв, если нужен URL с инструкцией) |
| `/threads/review` (GET, поиск — POST) | страница для проверяющего Meta | «How to test» в App Review |

## 2. Состояние DE-сервера (2.31.90.121, чтение 28.12)

- Caddy 2.6.2 активен, автоматический HTTPS, журналов доступа нет. ufw
  открыт: 22, 80, 443, 51820.
- Сайты:
  - `osagogo24.ru` → 127.0.0.1:8900, но DNS указывает на другой сервер
    (178.104.22.185) — не подходит;
  - `static.185.22.104.178.clients.your-server.de` — старый IP;
  - `static.121.90.31.2.clients.your-server.de` — `/max/tr/webhook` → 8782,
    `/max/ge/webhook` → 8781, `/max/setup/*` → 8790, остальное — 404.
    Сертификат LE действует.
- Свободны порты 8099–8101. Python 3.14.4, свободно около 4,5 ГБ ОЗУ и
  20 ГБ диска.
- Репозиторий — `/home/leadradar/ai-lead-radar`, сервисы `ai-lead-radar*`.
  Git на сервере — только `sudo -u leadradar -H git`.

## 3. Домен

| Вариант | Адрес | Плюсы | Минусы |
|---|---|---|---|
| **A. rDNS-хост Hetzner** | `https://static.121.90.31.2.clients.your-server.de/threads/…` | бесплатно, без DNS, сертификат уже есть | технический вид. Тот же хост, что и вебхуки MAX: изменение их Caddy-блока (добавляются только новые `handle`) |
| **B. Свой домен бренда** | например, `pharmmost.<tld>` (landing) + `radar.pharmmost.<tld>` (Lead Radar) | профессиональный вид; почта на домене пригодится для подтверждения в Business Verification | покупка домена — платно, решение владельца; A-запись — действие владельца |

Проверка RDAP 28.12: `pharmmost.com`, `.net`, `.org`, `.app`, `.info` и
`farmmost.com` **не зарегистрированы** (ответ 404). `.ge` не проверялся. Цену
не указываю: её нужно уточнить у регистратора, а покупка — решение
владельца.

**Решение владельца 29.12: приоритет — A** (бесплатный технический адрес
DE-сервера), если он соответствует требованиям Meta. B — только если
сработает одно из условий ниже.

### Проверка варианта A по документации Meta (29.12)

Вердикт: **для App Settings, App Review и обратных вызовов Threads вариант A
подходит.** Запрета на поддомены хостинга в документации нет.

| Требование | Источник (просмотрено 29.12.2026) | Вариант A |
|---|---|---|
| Privacy Policy — «active, publicly available, easily accessible (including by our crawlers), and non-geoblocked URL», своя страница, явно названа политикой, описывает данные и удаление | Platform Terms §4.a (ред. 03.02.2026), developers.facebook.com/terms; …/docs/development/terms-and-policies/privacy-policy | ✅ при условии: 200 без логина, редиректов и гео-блокировки; краулер `facebookexternalhit` не блокируется; проверить в Sharing Debugger |
| Terms of Service URL, Data Deletion — страница-инструкция или HTTPS-колбэк с JSON `{url, confirmation_code}` | …/create-an-app/app-dashboard/basic-settings, …/data-deletion-callback | ✅ реализовано (`/threads/terms`, `/threads/data-deletion`) |
| App Domains — «Domains and subdomains of your app» | basic-settings | ✅ указывать весь хост `static.121.90.31.2.clients.your-server.de` |
| Redirect URI — HTTPS, точное совпадение (с учётом `/` в конце), не localhost; Deauthorize и Data Deletion URL | …/threads/get-started/get-access-tokens-and-permissions; …/create-an-app/threads-use-case | ✅ ограничений по домену нет |
| Public Suffix List (версия 23.12.2026) | publicsuffix.org | `your-server.de` в списке нет → eTLD+1 = `your-server.de` (домен Hetzner) |
| Domain verification в Meta Business — только корневой домен (мета-тег, файл в корне или DNS TXT) | facebook.com/business/help/321167023127050 | ❌ невозможна (нет доступа к `your-server.de`). Для App Review не требуется |
| Business Verification — сайт должен открываться по HTTPS; подтверждение: email, телефон, SMS, WhatsApp или domain verification; при email Meta может запросить владение доменом сайта | facebook.com/business/help/2058515294227817, …/159334372093366, …/2342133782492969 | ⚠️ остаются только телефон, SMS или WhatsApp; телефон должен совпадать с документами |

Риски варианта A:

- **BV.** Технический хост без реквизитов бизнеса может стать поводом для
  отказа. Это предположение, а не правило Meta. Снижение риска: на landing
  разместить юридическое название, адрес и телефон, те же, что в Business
  Info.
- **Имя привязано к IP.** При смене сервера или IP все URL в кабинете
  ломаются. Имя контролирует Hetzner.
- **Let's Encrypt.** Лимит 50 новых сертификатов за 7 дней общий для всех
  `*.your-server.de`. Продления от лимита освобождены, сертификат уже
  выпущен, поэтому риск низкий.
- **Восприятие ревьюером.** Технический домен может выглядеть ненадёжно.
  Это предположение, документально не подтверждено.

Переход на B нужен, если:

- в подтверждении компании нет способа «телефон / SMS / WhatsApp» или
  телефон не совпадает с документами;
- BV отклонена из-за сайта;
- понадобится email на домене, верификация домена или Commerce;
- планируется смена сервера или IP.

## 4. Готовые файлы (в репозитории, на сервере не установлены)

Каталог `deploy/threads/`:

| Файл | Что делает |
|---|---|
| `ai-lead-radar-meta-callbacks.service` | публичные страницы и обратные вызовы Meta, `127.0.0.1:8099`, `MemoryMax=256M`; переменные — из `.env` репозитория (процесс сам читает `.env`, как остальные) |
| `Caddyfile.threads` | вариант A — один `handle /threads*` в существующий блок rDNS-хоста; вариант B — отдельный блок своего домена |
| `ai-lead-radar-threads-backup.{service,timer}` | ежедневно 03:40 UTC: `scripts/threads_backup.py` → `/home/leadradar/backups/threads`, 14 дней (минимум 3 последние копии), права 600 |
| `ai-lead-radar-threads-health.{service,timer}` | каждые 10 мин снаружи монитора: `python -m reader.threads_monitor.health --external --notify` |
| `ai-lead-radar-threads-token.{service,timer}` | ежедневно: `oauth_cli refresh --if-due` — запасное продление токена |
| `../ai-lead-radar-threads-monitor.service` | сам монитор (сбор, очередь карточек, отчёты, самопроверка) — без изменений |

**Резервная копия.** Штатный backup API SQLite (безопасно при работающем
мониторе), `PRAGMA integrity_check`, gzip. В копии ссылки на публикации
обнуляются у всех карточек: в рабочей БД ссылка живёт, только пока карточка
открыта, а копия хранится 14 дней. Токен в копию не попадает: после потери
сервера его выдаёт повторная авторизация владельца. Восстановление — при
остановленном мониторе: `gunzip -c <копия>.db.gz > data/threads_monitor.db`.

**Контроль работоспособности — два уровня.**

1. Внутри монитора (`ThreadsHealthJob`, каждые 5 мин): источник и ошибки API,
   токен, диспетчер карточек, зависшая очередь, задержка обнаружения.
   Сообщения получают администраторы раздела (`collector_alerts.recipients`) —
   только при смене состояния, плюс одно сообщение о восстановлении.
2. Снаружи (таймер `threads-health`): то же, плюс «жив ли сам монитор» —
   самопроверка старше 15 минут означает critical. Без этого уровня падение
   монитора прошло бы молча. Своё состояние уведомлений, без повторов.
   Отправитель — существующий админ-бот (`INVITER_ADMIN_BOT_TOKEN`, отдельного
   бота нет). Если токена
   нет, текст пишется только в журнал.

**Токен.** Основной путь — сам монитор (`ThreadsTokenJob`) продлевает токен,
когда до истечения остаётся `api.token.refresh_when_days_left` (10) дней.
Таймер `threads-token` — запасной путь на случай, если монитор долго не
работал: с `--if-due` он продлевает, только когда пора. Токен в журнал не пишется,
показываются только последние 4 символа. Если токен всё же истёк, его
восстанавливает только владелец, повторно пройдя авторизацию. За 7 дней до
истечения (`api.token.warn_when_days_left`) обе проверки присылают warning.

Переменные в `.env` (значения в отчётах не приводятся):

- `THREADS_APP_ID`, `THREADS_APP_SECRET` — подпись обратных вызовов, обмен кода;
- `THREADS_REDIRECT_URI=https://<host>/threads/oauth/callback` — точно как в
  кабинете;
- `THREADS_CALLBACK_BASE_URL=https://<host>`;
- `INVITER_ADMIN_BOT_TOKEN` — уже есть в `.env`: им же монитор отправляет
  отчёты и сигналы о сбоях (`notifications.transport: bot_api`);
- `THREADS_LEGAL_OPERATOR`, `THREADS_LEGAL_ADDRESS`, `THREADS_LEGAL_EMAIL` —
  реквизиты оператора на публичных страницах. Пока значения не заданы,
  страницы их не показывают (никаких вымышленных данных) и сообщают, что
  реквизиты ещё будут опубликованы. Значения — только от владельца;
  после изменения — перезапуск `ai-lead-radar-meta-callbacks`;
- `THREADS_REVIEW_ACCESS_CODE` — только на время App Review; без него поиск
  на `/threads/review` выключен.

## 5. Порядок внедрения (каждый шаг — GO)

1. Код ветки на сервер — после решения о публикации ветки
   (`sudo -u leadradar -H git …`).
2. Скопировать данные: `data/threads/token.json` (права 600, владелец
   `leadradar`). Без него монитор работает, но сбор простаивает.
3. Юнит страниц: скопировать `ai-lead-radar-meta-callbacks.service` в
   `/etc/systemd/system/`, затем `systemctl daemon-reload && systemctl enable --now ai-lead-radar-meta-callbacks`.
   Проверка на сервере: `curl -s 127.0.0.1:8099/threads/privacy | head`.
4. Только для B: владелец создаёт A-запись `<имя>` → `2.31.90.121`.
5. Caddy: вставить блок из `Caddyfile.threads`, затем `caddy validate --config /etc/caddy/Caddyfile`,
   затем `systemctl reload caddy`. Reload проходит без простоя для действующих
   сайтов и вебхуков MAX.
6. Снаружи проверить:
   - `/threads`, `/threads/privacy`, `/threads/terms`,
     `/threads/data-deletion-instructions` → 200;
   - POST `/threads/data-deletion` без подписи → 400;
   - `/threads/review` → 200;
   - `/max/tr/webhook` отвечает как раньше.
7. Кабинет Meta: Privacy, Terms, Data deletion, Uninstall, Redirect URI,
   App domain, иконка (`docs/threads/assets/app_icon_1024.png`), категория.
   Redirect `https://localhost/...` удалить после проверки нового адреса.
8. Монитор и таймеры: `ai-lead-radar-threads-monitor.service` и три пары
   `*.service` + `*.timer` → `/etc/systemd/system/`, затем `daemon-reload`, затем
   `systemctl enable --now ai-lead-radar-threads-monitor ai-lead-radar-threads-{backup,health,token}.timer`.
   Очередь карточек и раздел в админ-боте включаются отдельно
   (`operator_queue.enabled`, `admin_panel.enabled` в
   `config/threads_directions.yaml`) и требуют перезапуска админ-бота —
   отдельное GO (бот рабочий, перезапуск — короткий простой). Единая лента
   уведомлений (`delivery: user_account`) стартует в `ai-lead-radar.service`
   только при включённой очереди — её перезапуск тоже отдельное GO
   ([TELEGRAM_INTEGRATION.md](TELEGRAM_INTEGRATION.md) §6).
9. Первая проверка: `python -m reader.threads_monitor.health --external`,
   `systemctl list-timers 'ai-lead-radar-threads-*'`,
   `journalctl -u ai-lead-radar-threads-monitor -n 50`.

Ресурсы: монитор и страницы — два небольших Python-процесса. Сервер уже
оплачен, дополнительных ежемесячных расходов нет. Платным может быть только
свой домен (вариант B).

Откат: убрать блок Caddy → `systemctl reload caddy`;
`systemctl disable --now ai-lead-radar-meta-callbacks ai-lead-radar-threads-monitor ai-lead-radar-threads-{backup,health,token}.timer`.
Действующие боты и вебхуки MAX не затрагиваются. Раздел в админ-боте
выключается флагом `admin_panel.enabled: false`.
