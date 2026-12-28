# App Review для `threads_keyword_search`: техническая часть

Дата: 28.12.2026. Ветка `feat/threads-medicine-tbilisi`, только локально.
**Заявку отправляет владелец после подтверждения.** Сам я ничего не отправляю,
юридических соглашений не принимаю и Business Verification не начинаю.

> **Обновление 28.12 (вечер):** полный пакет к подаче — описание,
> обоснования разрешений, страница `/threads/review`, сценарий видео,
> инструкция проверяющему, препятствия, BV, Tech Provider, вопрос ИП — в
> [APP_REVIEW_PACKAGE.md](APP_REVIEW_PACKAGE.md). Размещение — в
> [HOSTING.md](HOSTING.md) (порт 8099, а не 8799). Тексты §4 ниже
> устарели: в них нет режима операторов и страницы проверяющего.

Связанные документы:
- [META_APP_SETUP.md](META_APP_SETUP.md) — шаги в дашборде, честная оценка
  соответствия сценария, токен на сервере;
- [MANUAL_MONITORING.md](MANUAL_MONITORING.md) — ручной мониторинг и
  юридический риск;
- `docs/threads/legal/` — черновики публичных страниц.

## 1. Что требуется Meta и что готово

| Требование | Где в Meta | Что готово у нас | Чего не хватает |
|---|---|---|---|
| Privacy Policy URL (публичный, без геоблока) | App settings → Basic | черновик `docs/threads/legal/privacy.html`, отдаётся по `/threads/privacy` | реквизиты оператора, вычитка юристом, публичный HTTPS-адрес |
| Data deletion: URL с инструкцией **или** callback | Use case → Settings: «Data Deletion Requests URL» | callback `POST /threads/data-deletion` (signed_request, HMAC-SHA256, JSON `{url, confirmation_code}`) + статус `/threads/deletion-status` + страница-инструкция `/threads/data-deletion-instructions` | публичный HTTPS-адрес |
| Deauthorize callback URL | Use case → Settings | `POST /threads/deauthorize`: удаляет токен и сбрасывает признак прав | публичный HTTPS-адрес |
| OAuth redirect URI (HTTPS) | Use case → Settings: Redirect Callback URLs | `/threads/oauth/callback`: принимает код, только если `state` совпал с выданным `auth-url`; код пишется в `data/threads/oauth_code.txt` (0600), не логируется и не показывается | публичный HTTPS-адрес |
| Минимум разрешений | Use case → Permissions | только `threads_basic` + `threads_keyword_search` | — |
| ≥ 1 успешный вызов каждого разрешения за 30 дней | — | `oauth_cli status`, `oauth_cli access-check` | токен (после OAuth) |
| Описания по каждому разрешению (разные тексты) | App Review → Permissions | раздел 4 | реквизиты |
| Скринкаст | App Review | сценарий в разделе 5 | экран просмотра выдачи (решение владельца, см. §5) |
| Доступ для проверяющих | App Review → «How to test» | раздел 6 | выбрать вариант |
| Business Verification | Business portfolio | — | **владелец:** портфолио + документы |
| Иконка 1024×1024, категория, контактный e-mail | App settings → Basic | — | владелец |
| Data handling questions | App Review | ответы в разделе 7 | подтверждение владельца |

## 2. Где разместить публичные адреса (анализ, проверено только чтением 28.12)

Все страницы и обработчики — один маленький процесс без зависимостей:
`python -m reader.threads_monitor.meta_callbacks --serve --port 8799`. Он
слушает только `127.0.0.1`, а наружу публикуется через HTTPS-прокси.

DE-сервер `2.31.90.121`: Caddy активен, автоматический HTTPS, логов доступа
нет. Сайты в `/etc/caddy/Caddyfile`:

| Хост | Сейчас | Для Meta |
|---|---|---|
| `osagogo24.ru`, `www.osagogo24.ru` | сайт страхования (127.0.0.1:8900). DNS указывает на **старый** IP, сертификат до 18.01.2027 и не продлевается | неуместен по смыслу: чужой бренд. Пригоден только как поддомен после исправления DNS владельцем |
| `static.121.90.31.2.clients.your-server.de` (rDNS Hetzner) | MAX-вебхуки `/max/...`, остальное — 404, сертификат LE действует | **технически готов сейчас**, DNS менять не нужно |
| `static.185.22.104.178.clients.your-server.de` | старый IP | не использовать |

Варианты (решает владелец):

| Вариант | Что сделать | Плюсы | Минусы |
|---|---|---|---|
| **A. rDNS-хост DE** | Caddy: `handle /threads/*` → `127.0.0.1:8799`; systemd-юнит `ai-lead-radar-meta-callbacks`; `.env`: `THREADS_CALLBACK_BASE_URL` | бесплатно, без DNS, за 15 минут | изменение production (Caddy reload + новый юнит) — нужен GO; адрес выглядит технически, проверяющий может счесть приложение несерьёзным |
| **B. Поддомен своего домена** (например, `radar.<домен>`) | A-запись у регистратора → 2.31.90.121, блок Caddy с тем же `handle` | профессиональный вид | DNS — действие владельца; если домена нет — покупка (расход) |
| **C. Статическая политика на GitHub Pages + callbacks на DE** | включить Pages в публичном репозитории | бесплатно | публикация из репозитория и изменение его настроек — нужно согласие; callbacks всё равно на DE |

Рекомендация: **B**, если есть подходящий домен. Иначе **A** для теста и
первой подачи. Для получения собственного токена сейчас ни один вариант не
нужен: redirect читается из адресной строки браузера (раздел 3).

Черновик блока Caddy (не применён):

```caddy
static.121.90.31.2.clients.your-server.de {
	# … существующие handle /max/… без изменений …
	handle /threads/* {
		reverse_proxy 127.0.0.1:8799
	}
	handle {
		respond 404
	}
}
```

## 3. OAuth и токен (уже работает локально)

1. В Settings сценария указать Redirect Callback URL. Сейчас это
   `https://localhost/threads/oauth/callback`, если Meta его примет, иначе
   адрес из раздела 2. В `.env`: `THREADS_REDIRECT_URI` — точно тот же адрес.
2. `oauth_cli auth-url` → владелец открывает ссылку, входит в Threads и
   нажимает «Разрешить».
3. Браузер уходит на redirect URI. Без сервера страница не откроется, но
   адрес с кодом остаётся в адресной строке. Адрес сохраняется в файл, а
   выполняется `oauth_cli exchange --code-file <файл>`. На сервере (вариант A/B)
   код примет `/threads/oauth/callback`: `exchange --code-file data/threads/oauth_code.txt`.
4. Долгоживущий токен (60 дней) — в `data/threads/token.json`. Монитор
   обновляет его за 10 дней до истечения.

**Проверено 28.12.2026 на реальном приложении.** `https://localhost/...`
дашборд принял. Тестировщик — `@pharmmosttbilisi` (общедоступный профиль
бренда). Экран согласия: «Access and display Your Threads information and
posts (Required)» и «Search and reply to public Threads posts (Optional)».
Код пойман из адреса вкладки, `exchange` выдал токен на 60 дней (до
26.02.2027), код удалён после обмена. На Windows `chmod 600` не действует:
`token.json` защищён только правами профиля пользователя — на сервере
(Linux) права 600 сработают.

Для App Review localhost не годится: проверяющий проходит OAuth сам, нужен
публичный HTTPS (раздел 2). Там же должны работать Privacy Policy URL и
адреса удаления — экран согласия уже показывает ссылку «Политика
конфиденциальности приложения Lead Radar», а URL пока не задан.

**Ещё два условия из дашборда:**
- Для подачи на проверку панель требует статус «поставщик технологий»
  (Tech Provider): «Получите статус поставщика технологий, чтобы подать
  заявку на проверку приложения и запросить доступ к данным пользователей
  и других компаний». Не запрашивался.
- В сценарии есть функция `threads_trending_topics` («популярные темы и
  связанный с ними общедоступный контент»). Возможно, она ближе к анализу
  спроса, чем `threads_keyword_search`. Не добавлялась (не запрашивать
  лишних разрешений); оценить отдельно до подачи.

## 4. Описания разрешений (EN, разные тексты — «Do not copy and paste»)

Подставить `[BUSINESS NAME]`. Обязательно сказать о расхождении с основным
назначением разрешения: скрывать его нельзя.

**threads_keyword_search**

> Lead Radar is an internal analytics tool of [BUSINESS NAME] in Tbilisi,
> Georgia. Our own business account uses keyword search with a fixed list of
> keywords (Russian, Georgian and English) to find public Threads posts in
> which people ask about the availability, price or delivery of specific
> medicines in Tbilisi. Each returned post is classified in memory by fixed
> rules and immediately discarded: we request only id, text, timestamp and
> media_type, and never store, display or republish post text, usernames,
> links or media. We keep only de-identified daily counts (for example
> "availability questions mentioning brand X: 5") and a keyed hash of the
> post ID for 30 days to avoid double counting. The counts are visible only
> to our administrators in a private dashboard. We do not reply to, message
> or contact anyone, do not build profiles, and do not sell or share data.
> We are aware that the primary allowed usage of this permission is managing
> a social media presence; our use relies on the provision for analytics
> insights based on aggregated and de-identified information that cannot be
> re-identified.

**threads_basic**

> threads_basic is required to authenticate our own business Threads account
> and to call keyword search on its behalf. Lead Radar reads only the ID of the
> authenticated account and the IDs of its own posts (GET /me/threads?fields=id),
> which it uses to tell our own posts apart from public results in a health
> check. It does not display, store or publish posts or profile data.

## 5. Скринкаст (1080p, английский интерфейс, без звука, с субтитрами)

Требования Meta к `threads_keyword_search`: показать привязку аккаунта,
поиск по ключевому слову **с показом публичного контента** и создание
публикации — в приложении и в Threads. У `threads_basic`: вход и список
своих публикаций с деталями.

| # | Кадр | Есть у нас? |
|---|---|---|
| 1 | Привязка: `oauth_cli auth-url` → окно Threads с двумя разрешениями → Allow → «token saved, expires in 60 days» (секрет и токен вне кадра) | да |
| 2 | `oauth_cli access-check --langs en --max-queries 3`: счётчики «всего / свои / чужие», вывод по фактам | да |
| 3 | Админ-бот: «📡 Источники данных» и «📊 Спрос по источникам» — агрегаты | да |
| 4 | Показ найденного публичного контента | **нет** — продукт его не показывает (конфиденциальность) |
| 5 | Создание публикации | **нет** — продукт ничего не публикует |

Пункты 4–5 честно показать нельзя. Варианты (решает владелец):
**(а)** подать как есть и объяснить в описании, почему контент не
показывается; риск отказа высокий. **(б)** Добавить экран для проверяющих:
показ результатов поиска только в браузере, без сохранения. Это изменение
продукта и политики, делаем отдельным решением. Создание публикаций в любом
случае не делаем.

## 6. Доступ для проверяющих

Meta: «If we are unable to access your app to test it, your entire submission
will be rejected». Проверяющие входят своими тестовыми аккаунтами Threads.

- Сейчас Lead Radar — это CLI и закрытый раздел Telegram-бота: проверяющим
  он недоступен.
- Минимальный вариант: веб-страница на адресе из §2 (`/threads/review`),
  с входом через Threads OAuth и поиском по одному ключевому слову. Показывает
  только счётчики (или выдачу на экране, если выбран вариант (б) из §5).
  Работы на 0,5–1 день плюс размещение (GO на production).
- В поле «How to test» — пошаговая инструкция и тестовые ключевые слова,
  например `pharmacy Tbilisi`.

## 7. Data handling questions (черновые ответы)

| Вопрос | Ответ |
|---|---|
| Who processes Platform Data | только [BUSINESS NAME]; подрядчиков-обработчиков нет |
| Data sharing / transfer | не передаём; сервер — Hetzner, Германия (ЕС) |
| Retention | токен — до истечения/отзыва; HMAC-отпечатки — 30 дней; тексты — не хранятся |
| Deletion on request | callback + e-mail, ответ ≤ 30 дней |
| Requests from public authorities | политика: только по законному требованию, с уведомлением, если допустимо (сформулировать юристу) |
| Data protection officer | не назначен (вероятно, не требуется — уточнить у юриста) |

## 8. Ограничения, которые не обойти

- Публичный поиск появится только после одобрения `threads_keyword_search`
  и Business Verification. До этого Meta ищет только по своим
  публикациям токена. Наш `access-check` это и показывает, независимо от
  HTTP 200.
- Медицинские запросы могут попадать под «чувствительные ключевые слова»:
  тогда API возвращает пустой массив даже после одобрения. Пустой ответ ≠
  «спроса нет», в отчётах это уже учтено.
- Лимит — 2 200 запросов за скользящие 24 часа на пользователя по всем
  приложениям.
- С 22.03.2027 API доступен только публичным профилям 18+: профиль Threads,
  который выдаёт токен, должен быть публичным.
