# App Review: полный пакет для `threads_keyword_search` (черновик к подаче)

Дата: 28.12.2026. Приложение «Lead Radar» в режиме разработки, не
опубликовано. Разрешения — только `threads_basic` и
`threads_keyword_search`. **Заявку отправляет владелец после
подтверждения.** Документы ИП не загружались, Business Verification и
«поставщик технологий» не запускались, ничего не оплачивалось.

Технические детали (OAuth, обратные вызовы, проверенные факты):
[APP_REVIEW.md](APP_REVIEW.md). Размещение: [HOSTING.md](HOSTING.md).

## 0. Что фактически требует кабинет Meta (просмотр 28.12, ничего не отправлялось)

Приложение «Lead Radar», ID 3658528027653868, режим разработки.

| Раздел кабинета | Что показано | Что нужно сделать |
|---|---|---|
| Проверка → Заявки | «Не отправлено», заявок нет. Новое правило Meta: проверяется приложение целиком — значок, название, URL политики, удаление данных. Отправленную заявку изменить нельзя | подавать только после заполнения всех полей ниже |
| Варианты использования → «Доступ к Threads API» | `threads_basic` и `threads_keyword_search` — «Готово к тестированию»; счётчик вызовов API — **0** | нужен хотя бы один успешный вызов по каждому разрешению. Кабинет обновляет счётчик с задержкой до 24 ч; ночные вызовы монитора и `oauth_cli access-check` уже были |
| Действия → «Добавить в запрос на проверку приложения» | Диалог: «необходимо стать поставщиком технологий… это решение нельзя будет отменить. Подтверждение компании… ответьте на все вопросы об использовании, обработке и защите данных» | **решение владельца** — необратимо. Я диалог закрыл, не продолжая |
| Настройки → Основное | название «Lead Radar», контактный email задан. **Пусто:** URL политики конфиденциальности, URL условий, URL удаления данных, значок, категория, домены приложения, данные ответственного за защиту данных (страна по умолчанию — США) | после размещения: вставить адреса из `deploy/threads/Caddyfile.threads`; значок — `docs/threads/assets/app_icon_1024.png`; категория — «Business and pages» (или ближайшая к «Бизнес») |
| Threads API → Настройки | Redirect: `https://localhost/threads/oauth/callback`. **Пусто:** Uninstall callback URL, Delete callback URL. Тестировщик — pharmmosttbilisi | после размещения: `…/threads/oauth/callback`, `…/threads/deauthorize`, `…/threads/data-deletion` |
| Опубликовать | требует URL политики конфиденциальности | публикация **не нужна** для подачи и не выполнялась |

### Минимальный путь до отправки заявки

Шаги владельца выделены. Остальное подготовлено или выполняется мной по GO.

1. GO на размещение страниц. Приоритет владельца (29.12) — вариант A,
   бесплатный rDNS-хост DE-сервера: по документации Meta он подходит для
   App Settings, App Review и колбэков ([HOSTING.md](HOSTING.md) §3).
   Вариант B (свой домен, платно) — только если понадобится для Business
   Verification. Я разворачиваю по [HOSTING.md](HOSTING.md) §5, шаги 3–6.
   Около 30 минут, действующие сервисы не меняются.
2. Я заполняю в кабинете URL политики, условий и удаления данных, Uninstall
   и Delete callback, Redirect URI, значок и категорию. Поля обычные, не
   юридические. Если кабинет попросит пароль, его вводит **владелец**.
3. **Владелец**: реквизиты в политике и условиях (`[BUSINESS NAME]`,
   адрес, email) — только реальные данные.
4. **Владелец**: решение «Стать поставщиком технологий» (необратимо) и подтверждение
   компании (Business Verification, до 14 рабочих дней, нужен реальный
   зарегистрированный бизнес). Решение 29.12: статус Tech Provider **пока
   не активировать**. 28.12 кабинет требовал его для добавления разрешений в
   заявку, поэтому отправка заявки ждёт этого решения. Всё остальное
   готовится. При варианте A подтверждение BV возможно только по телефону,
   SMS или WhatsApp ([HOSTING.md](HOSTING.md) §3).
5. Скринкаст (§5): я записываю по GO после шага 1. Синтетические
   Telegram-кадры берутся из демо-режима админ-бота: уведомление «🧪 ТЕСТ»
   со ссылкой → карточка с кнопками ([OPERATOR_QUEUE.md](OPERATOR_QUEUE.md) §4b).
6. **Владелец**: ответы на вопросы об обработке данных (черновики — §8) и
   нажатие «Отправить».

## 1. Требования Meta (официальная документация, проверено 28.12)

| Требование | Источник | Наш статус |
|---|---|---|
| Публичный поиск требует одобрения: «If your app has not been approved for the threads_keyword_search permission, the search is performed only on posts owned by the authenticated user» | developers.facebook.com/documentation/threads/keyword-search | подтверждено на практике: 36 запросов — 0 чужих публикаций (🟡) |
| Business Verification: «Business Verification is required to get Advanced Access» | …/graph-api/overview/access-levels; /docs/permissions | ❌ нет business portfolio и проверенного юрлица |
| App Review нужен и для приложения «для себя» | общее правило «only users with a role → App Review not required» перекрывается правилом keyword search выше | — |
| Tech Provider | Блог Meta от 09.10.2026: «Access Verification will no longer be required in the Tech Provider onboarding flow»; статус следует из запроса продвинутых разрешений; «App Review is still required» | кабинет показывает «Стать поставщиком технологий» как вход в App Review. Нажимать — решение владельца |
| App Purpose | Submission guide: «Yourself or your own business if your app is only available to people who have a role on your app…» | честно — «own business» |
| Допустимое использование: «help the user manage their social media presence»; «in a consumer app is strictly prohibited»; аналитика — «aggregated and de-identified … cannot be re-identified» | /docs/permissions | см. §3: режим операторов — это управление присутствием бренда |
| Скринкаст: (1) привязка аккаунта и запрашиваемые разрешения; (2) поиск по ключевому слову с показом публичного контента; (3) «results of the post creation in your app and in the native Threads App» | /docs/permissions | (1) и (2) — да (`/threads/review`); (3) — ручной ответ в приложении Threads + отметка в нашем инструменте, через API ничего не публикуем (§5) |
| Видео 1080p+, интерфейс на английском, субтитры, без звука; доступ к приложению или инструкция | Submission guide | §5–6 |
| Иконка 512–1024 px (рекомендуется 1024×1024), < 5 МБ, без товарных знаков Meta; категория | Threads use case; Submission guide | иконка готова: `docs/threads/assets/app_icon_1024.png` (1024×1024, PNG); категория — при заполнении |
| Privacy Policy URL (публичный, доступный краулерам), Data deletion URL или callback, Deauthorize URL | Platform Terms 4; Threads create-an-app | реализованы, нужен публичный HTTPS-адрес ([HOSTING.md](HOSTING.md)) |
| Data Handling Questions (ежегодно) | App Review | черновые ответы — §8 |
| Лимиты заявок: не более 3 одновременно; за 30 дней — 15 для разработчика, 30 для portfolio | App Review | — |
| С 22.03.2027 только публичные профили 18+ смогут использовать Threads API | developers.facebook.com/documentation/threads/overview | @pharmmosttbilisi публичный; возраст владельца аккаунта — его данные |

### Business Verification и юрлицо

- Запуск: Settings → Basic → Verification → «Start Verification». Требуется
  business portfolio, к которому привязано приложение.
- Документы. Страницы Help Center не читаются без JS, поэтому список взят из
  вторичных источников. Принимаются: свидетельство о регистрации или устав;
  регистрация или лицензия бизнеса; налоговый документ от госоргана (не
  поданный самостоятельно); банковская выписка бизнеса; счёт за коммунальные
  услуги — только для адреса или телефона, на юридическое название.
  Подтверждение — код по email (может понадобиться почта на домене), телефону
  или WhatsApp либо верификация домена. Срок — до 14 рабочих дней.
- ИП (sole proprietor). По вторичным источникам допускается, если бизнес
  зарегистрирован в местных органах. Официального подтверждения нет.
  Уверенность средняя или низкая.
- **Российское ИП.** Официального заявления Meta о BV для российских лиц не
  найдено.
  - Commercial Terms запрещают коммерческую деятельность лицам из стран под
    эмбарго США и из списка SDN, а также пользование продуктами тем, кому это
    запрещено законом. Конкретные страны не перечислены.
  - Косвенные негативные сигналы есть: с 2022 года реклама недоступна
    рекламодателям из России; в другой системе верификации Meta (Horizon)
    Россия не поддерживается.
  - Отдельный риск на российской стороне: Meta признана в РФ «экстремистской
    организацией».
  - **Вывод: не подтверждено, рискованно; нужна юридическая проверка до
    подачи.**
- **Грузия.** Не под эмбарго США. Выписка NAPR для грузинского ИП по смыслу
  подходит как «Business Registration document». Это вывод, а не цитата.
  Применимо, только если такое ИП реально существует. Недостоверные сведения
  указывать нельзя.

## 2. App description (EN)

> **Lead Radar** is an internal tool of [BUSINESS NAME] for our Threads business
> account **ФармМост | Тбилиси** (@pharmmosttbilisi) in Tbilisi, Georgia. It helps
> our small team manage the account's presence on Threads: it finds public posts in
> which people in Tbilisi ask where a medicine is available, how much it costs or
> how to get it delivered, so that a staff member can open the post in the Threads
> app and, at their discretion, reply manually from our brand account with general,
> lawful information (for example, that a prescription and a doctor are required and
> which licensed pharmacies to contact). It also shows our team aggregated,
> de-identified daily counts of such questions. Lead Radar never posts, replies,
> likes, follows or sends messages by itself; it does not store post texts or
> usernames, does not build profiles of people and does not share data with anyone.
> It is used only by people who have a role on the app or in our business.

## 3. Justification per permission (EN, different texts)

**threads_keyword_search**

> Our business account uses keyword search to find public Threads posts that mention
> specific medicines together with Tbilisi in Russian, Georgian and English (for
> example "Ozempic Tbilisi"). This lets us manage our brand's presence on Threads:
> results are shown in our internal tool to a short list of authorised staff, who open
> a post in the Threads app and may reply to it manually from our brand account. A link
> to a matching post is kept for at most 72 hours and deleted when the task is closed;
> post texts and usernames are never stored. In addition, we keep aggregated,
> de-identified daily counts (for example "availability questions mentioning
> brand X: 5") and a keyed hash of the post ID for 30 days to avoid double counting;
> these cannot be re-identified. We do not publish via the API, do not send messages,
> do not build profiles, and do not sell, license or share Platform Data.

**threads_basic**

> threads_basic authenticates our own business Threads account and allows keyword
> search to run on its behalf. Lead Radar reads the ID of the authenticated account and
> the IDs of its own posts (GET /me/threads?fields=id) so that our own posts are never
> counted as public demand or shown to staff as questions to answer. It does not
> display, store or publish profile data or post content.

Где описание расходится с основной формулировкой разрешения: поиск
служит для управления присутствием бренда — ручные ответы. Аналитика
опирается на отдельно разрешённую агрегированную обезличенную аналитику.
Ответы публикуются вручную в приложении Threads, а не через API. Это нужно
сказать прямо, скрывать нельзя.

## 4. Интерфейс для проверяющего: `/threads/review`

`reader/threads_monitor/review_demo.py`, тесты — `tests/test_threads_review_demo.py`.

- Шаг 1. «Connect Threads account»: окно авторизации Threads с
  `threads_basic,threads_keyword_search`. Подписанный state: колбэк
  показывает «connected (review)», код проверяющего не сохраняется и не
  обменивается.
- Шаг 2. Поиск по ключевому слову: форма с кодом доступа
  (`THREADS_REVIEW_ACCESS_CODE`, передаётся в «How to test»), POST.
  Результаты показываются, но не сохраняются и не логируются:
  - время;
  - фрагмент до 280 символов без контактов;
  - «Open in Threads» — только адреса `https://www.threads.…`.
  Лимиты: 20 поисков в час и 100 в сутки — защита квоты 2 200 / 24 ч.
- Шаг 3. Как используются результаты: агрегаты, режим операторов, никакой
  автоматизации. Ссылки на политику, условия и удаление данных.
- Экраны админ-бота (Telegram) для видео: карточка оператора и статистика
  — демо на синтетике [demo/operator_queue.md](demo/operator_queue.md).

Открытый вопрос. Поиск на странице идёт токеном бизнес-аккаунта (пользователь
приложения — бренд). Если Meta потребует искать токеном вошедшего
проверяющего, нужно добавить обмен кода и токен в памяти на 1 час. Это
0,5 дня работы, без хранения на диске.

## 5. Сценарий видео (1080p, английский интерфейс, без звука, субтитры)

| # | Кадр | Субтитр (EN) |
|---|---|---|
| 1 | `https://<host>/` — описание, ссылки на Privacy, Terms, Data deletion | "Lead Radar is an internal tool of [BUSINESS NAME] for our Threads account @pharmmosttbilisi." |
| 2 | `/threads/review` → «Connect Threads account» → окно Threads с двумя разрешениями → Allow → «connected» | "We connect our Threads account. The app requests threads_basic and threads_keyword_search." |
| 3 | Ввести `Ozempic Tbilisi` → результаты (время, фрагмент, Open in Threads) | "Keyword search shows public posts. Results are displayed only and not stored." |
| 4 | «Open in Threads» → та же публикация в приложении Threads | "A staff member opens the post in the Threads app." |
| 5 | Ручной ответ от @pharmmosttbilisi в приложении Threads — справочный текст (пример ниже) | "The reply is written manually in the native Threads app. Lead Radar does not post via the API." |
| 6 | Telegram (демо-режим админ-бота): карточка «💊 Медицина \| Новое обсуждение №…» → «🙋 Взять в работу» → «✅ Обработано» → копия у второго оператора «🔒» | "Our internal tool assigns the conversation to one staff member and records the outcome." |
| 7 | «🙋 Операторы» и «📊 Спрос по источникам» — агрегаты без текстов | "Only aggregated, de-identified counts are kept." |
| 8 | `/threads/privacy` раздел 2a | "Links are deleted within 72 hours. No private messages, no automated replies." |

Пример справочного ответа для кадра 5 — согласовать с юристом:

> «Это рецептурный препарат: в Грузии его отпускают только аптеки по рецепту врача.
> Наличие лучше уточнить в лицензированных аптеках или у вашего врача.»

Ответ без названия «где взять» и без предложения помощи с покупкой.

Видео снимает владелец (или я — по отдельному разрешению) на тестовой
публикации. Реальные публикации людей в кадр не попадают. Ответ в кадре
5 — под собственной публикацией бренда либо под публикацией тестового
аккаунта с согласия его владельца.

## 6. Инструкция для проверяющего («How to test», EN)

> 1. Open https://<host>/threads/review.
> 2. Click "Connect Threads account" and approve the requested permissions with your
>    Threads test account (the authorization is only demonstrated; your code is not
>    stored).
> 3. Enter the access code `<CODE>` and a keyword such as `Ozempic Tbilisi`,
>    `Mounjaro Tbilisi` or `pharmacy Tbilisi`, then click "Search".
> 4. Matching public posts are displayed with "Open in Threads". Nothing is stored.
> 5. The operator workflow (assigning a post to a staff member, manual reply in the
>    Threads app, recording the outcome) is shown in the screencast; it runs in our
>    private Telegram tool available only to our staff.
> Note: before approval, Threads returns only posts of the connected account, so the
> result list may be empty.

## 7. Что осталось (препятствия)

| # | Препятствие | Кто | Стоимость |
|---|---|---|---|
| 1 | Юрлицо для Business Verification. Российское ИП не подтверждено и рискованно. Грузинское — только если существует. Нужна юридическая проверка | владелец + юрист | — |
| 2 | Business portfolio, привязка приложения, BV (до 14 рабочих дней) | владелец | бесплатно |
| 3 | ✅ 29.12: страницы и обратные вызовы на rDNS-хосте DE (HOSTING.md §0), краулер Meta получает 200. Свой домен — только если потребует BV | — | 0 |
| 4 | Реквизиты оператора на страницах: юридическое название, адрес, e-mail для связи → `THREADS_LEGAL_OPERATOR/ADDRESS/EMAIL` в `/etc/ai-lead-radar/threads-meta.env` + перезапуск страниц. Пока не заданы, страницы их не показывают. Вычитка текстов юристом | владелец + юрист | — |
| 5 | ✅ 29.12: иконка, Privacy/Terms/Data deletion, App Domains, Redirect/Uninstall/Delete callbacks заполнены. Осталась категория приложения | владелец (выбор) | — |
| 6 | «Стать поставщиком технологий» — кабинет требует это для добавления разрешений в заявку (проверено 28.12); решение необратимое. Решение 29.12: пока не активировать. App Purpose — «own business» | **владелец** | — |
| 7 | Видео (§5) и код доступа для `/threads/review` | владелец / я по разрешению | — |
| 8 | Пункт «post creation» в скринкасте: публикаций через API не делаем. Показ ручного ответа в приложении может не устроить ревьюера; тогда — отдельное решение о `threads_content_publish` / `threads_manage_replies` (не рекомендуется) | владелец | — |
| 9 | Ревьюер может не счесть «спрос на лекарства» управлением присутствием бренда — риск отказа | — | — |
| 10 | Названия препаратов могут быть «sensitive keywords»: тогда пусто даже после одобрения | Meta | — |
| 11 | Data Handling Questions — сверить черновики §8 | владелец | — |
| 11a | Счётчик вызовов API в кабинете = 0 на 28.12. После размещения и работы монитора проверить, что по обоим разрешениям есть вызовы | я | — |
| 12 | Отправка заявки | **владелец** | — |

## 8. Вопросы об обработке данных — черновики ответов (EN)

Формулировки вопросов в кабинете откроются только после шага «поставщик
технологий». Ниже — ответы по стандартному набору Meta Data Handling.
Владелец сверяет их и подтверждает.

| Тема | Ответ (EN) |
|---|---|
| Data processors / service providers with access to Platform Data | "None. Platform Data is processed only on our own server (Hetzner, Germany) by our own software. It is not sent to AI services or other third parties." |
| Responsible entity | "[BUSINESS NAME], the owner of the app and of the Threads account @pharmmosttbilisi." — только реальные реквизиты |
| Requests from public authorities in the last 12 months | "No." |
| Policies for public authority requests | "We review every request for legality, challenge overbroad requests, and disclose the minimum data required. We hold no post texts, usernames or user profiles; only aggregated counts and, for at most 72 hours, links to public posts." |
| Data retention and deletion | "Post texts and usernames are never stored. Links to public posts are kept only while a task is open (max 72 hours) and are deleted on closing. Keyed hashes of post IDs and non-reversible text fingerprints are kept for 30 days for de-duplication only. Task records without links (status and timestamps, for staff statistics) are kept for 180 days. Aggregated, de-identified daily counts are kept for analytics. Users can request deletion at /threads/data-deletion-instructions; the deletion callback removes our access token immediately." |
| Security | "TLS for all endpoints; the access token is stored with owner-only file permissions outside the code repository; administrative access to the server is limited to the owner; backups exclude the token and post links." |
