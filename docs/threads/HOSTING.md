# Размещение публичных страниц Lead Radar на DE-сервере (план, ничего не изменено)

Дата: 28.12.2026. На сервере и в DNS **ничего не менялось**. Ниже —
результаты диагностики только чтением и готовые черновики. Каждый шаг
внедрения — отдельный GO владельца.

## 1. Что нужно разместить

Все пути обслуживает один процесс без внешних зависимостей
(`python -m reader.threads_monitor.meta_callbacks --serve --port 8099`,
слушает только `127.0.0.1`):

| Путь | Назначение | Поле в кабинете Meta |
|---|---|---|
| `/` и `/threads` | landing: что это, ссылки (черновик `docs/threads/legal/index.html`) | App domain / Website |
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

**Рекомендация:** B — для подачи App Review (вид и почта на домене). A —
если нужно быстро и бесплатно проверить всё на публичном HTTPS до покупки
домена.

## 4. Черновики (не применены)

### 4.1 systemd-юнит `ai-lead-radar-meta-callbacks.service`

```ini
[Unit]
Description=Lead Radar — Meta callbacks and public pages (Threads)
After=network-online.target

[Service]
User=leadradar
WorkingDirectory=/home/leadradar/ai-lead-radar
EnvironmentFile=/home/leadradar/ai-lead-radar/.env
# путь к интерпретатору — тот же, что в действующем юните ai-lead-radar (сверить: systemctl cat ai-lead-radar)
ExecStart=<venv>/bin/python -m reader.threads_monitor.meta_callbacks --serve --port 8099
Restart=on-failure
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Переменные в `.env`, без значений в отчётах:

- `THREADS_APP_ID`, `THREADS_APP_SECRET` (подпись обратных вызовов);
- `THREADS_REDIRECT_URI=https://<host>/threads/oauth/callback` — точно как в
  кабинете;
- `THREADS_CALLBACK_BASE_URL=https://<host>`;
- `THREADS_REVIEW_ACCESS_CODE` — только на время App Review; без него поиск
  на `/threads/review` выключен.

### 4.2 Caddy, вариант B (новый сайт, существующие блоки не трогаются)

```caddy
radar.pharmmost.<tld> {
	encode gzip
	header {
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options nosniff
		Referrer-Policy no-referrer
		-Server
	}
	@leadradar path / /threads /threads/*
	handle @leadradar {
		reverse_proxy 127.0.0.1:8099
	}
	handle {
		respond 404
	}
}
```

### 4.3 Caddy, вариант A (внутри существующего блока rDNS-хоста)

```caddy
	# … существующие handle /max/… без изменений …
	handle /threads* {
		reverse_proxy 127.0.0.1:8099
	}
	handle / {
		reverse_proxy 127.0.0.1:8099
	}
```

## 5. Порядок внедрения (каждый шаг — GO)

1. Код ветки на сервер — после решения о публикации ветки.
2. Юнит: `systemctl enable --now ai-lead-radar-meta-callbacks`. Проверка:
   `curl -s 127.0.0.1:8099/threads/privacy | head` на сервере.
3. Только для B: владелец создаёт A-запись `radar.pharmmost.<tld>` →
   `2.31.90.121`.
4. Caddy: добавить блок, `caddy validate`, затем `systemctl reload caddy`.
   Reload проходит без простоя для действующих сайтов.
5. Снаружи проверить:
   - `/`, `/threads/privacy`, `/threads/terms`,
     `/threads/data-deletion-instructions` → 200;
   - POST `/threads/data-deletion` без подписи → 400;
   - `/threads/review` → 200.
6. Кабинет Meta: Privacy, Terms, Data deletion, Deauthorize, Redirect URI,
   App domain. Redirect `https://localhost/...` удалить после проверки
   нового адреса.

Откат: убрать блок → `systemctl reload caddy`;
`systemctl disable --now ai-lead-radar-meta-callbacks`. Действующие боты,
монитор и вебхуки MAX не затрагиваются.
