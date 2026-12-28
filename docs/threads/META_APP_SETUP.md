# Threads API: приложение Meta и подключение ai-lead-radar

Сверено с официальной документацией Meta **28.12.2026**. Старые адреса
`developers.facebook.com/docs/...` теперь перенаправляют на
`/documentation/...`. Цитаты ниже — дословные.

Токены, секрет приложения, пароли, коды авторизации и SMS-коды не
вставлять ни в этот файл, ни в чаты, ни в коммиты.

## Статус на 28.12.2026 (21:30 Тбилиси)

| Шаг | Состояние |
|---|---|
| Регистрация разработчика | ✅ пройдена владельцем (подтверждение банковской картой), региональных ограничений нет |
| Приложение «Lead Radar» | ✅ создано (сценарий «Доступ к Threads API», без бизнес-портфолио), режим «В разработке», не опубликовано |
| Разрешения | ✅ только `threads_basic` и `threads_keyword_search` («Готово к тестированию»). Остальные, включая `threads_trending_topics`, не добавлялись |
| Threads App ID / Secret | ✅ в `.env` рабочей копии (вне git). Пара проверена: `client_credentials` → HTTP 200 на graph.threads.com и .net |
| Redirect URI | ✅ `https://localhost/threads/oauth/callback` принят дашбордом. Код читается из адресной строки, сервер не нужен |
| Uninstall / Delete callback | ⬜ пусто: нужен публичный HTTPS (решение по хостингу, [APP_REVIEW.md](APP_REVIEW.md)) |
| Профиль Threads | ✅ `@pharmmosttbilisi` «ФармМост \| Тбилиси» (через новый Instagram того же имени), общедоступный, 0 публикаций, 0 подписок |
| Тестировщик Threads | ✅ приглашён и принят |
| OAuth / токен | ✅ долгоживущий токен (60 дней, до 26.02.2027) в `data/threads/token.json`, владелец — в `token_owner`. Refresh возможен после 29.12.2026 ~17:16 UTC (правило Meta ≥ 24 ч) |
| Поиск по ключевым словам | 🟡 36 вызовов RU/KA/EN (RECENT + TOP) и 2 контрольных («coffee», «Tbilisi»): все HTTP 200 и пустые. Поиск чужих публикаций **не подтверждён**: без одобрения Meta ищет только по своим публикациям, а их 0 |
| App Review / Business Verification | не отправлялись (решение владельца). Для подачи панель требует статус «поставщик технологий» (Tech Provider). Техническая часть: [APP_REVIEW.md](APP_REVIEW.md) |
| Локальная часть | готова: режимы источника, демо, ФармМост ([PHARMBRIDGE.md](PHARMBRIDGE.md)), callbacks и страницы для App Review, `oauth_cli access-check`; один тик монитора на реальном токене → «⛔ нет доступа», рыночная статистика скрыта |

Подписи в живом дашборде (русский интерфейс): «URL обратного вызова для
перенаправления», «URL обратного вызова для удаления приложения»
(deauthorize), «URL обратного звонка для удаления» (data deletion),
«Генератор маркеров пользователя» (только для общедоступных профилей
тестировщиков), «Добавить или удалить тестировщиков Threads». Показ App
Secret и создание приложения требуют повторного ввода пароля Facebook.

Экран согласия Threads показывает: «Access and display Your Threads
information and posts (Required)», «Search and reply to public Threads
posts (Optional)» и ссылку «Политика конфиденциальности приложения Lead
Radar» — URL политики в приложении пока не задан.

Бизнес-портфолио при создании приложения **не обязательно** (вариант «Я пока
не хочу подключать бизнес-портфолио»). Для Advanced Access к
`threads_keyword_search` (поиск по чужим публикациям) понадобятся
подтверждённое портфолио и Business Verification — решение и документы
владельца.

## 0. Честная оценка: подходит ли наш сценарий (прочитать до App Review)

Что Meta пишет о `threads_keyword_search` (Permissions reference):

> «The allowed usage for this permission is to help the user manage their
> social media presence. It is not intended for any other purpose.»
>
> Allowed Usage: «Showing public content and the public content tree that a
> business app user searches using a specific keyword» · «Giving the business
> app user the ability to sort user's own mentioned threads» · «Giving the
> business app user the ability to publish responses to public content that
> the user searches for.»
>
> «You may also use this permission to request analytics insights to improve
> your business app and for marketing or advertising purposes, through the
> use of aggregated and de-identified or anonymized information (provided
> such data cannot be re-identified).»

Без одобрения поиск ограничен: «If your app has not been approved for the
`threads_keyword_search` permission, the search is performed only on posts
owned by the authenticated user. After approval, public posts are
searchable.»

| Требование Meta | Что делает Lead Radar | Совпадает? |
|---|---|---|
| Основное назначение — помогать пользователю **управлять своим присутствием** в соцсети: показывать найденные публикации, сортировать упоминания, публиковать ответы | Считает обезличенные агрегаты публичных вопросов о препаратах в Тбилиси. Ничего не публикует, ни на что не отвечает, профилем не управляет | **Нет** |
| Дополнительная оговорка: аналитика «aggregated and de-identified… to improve your business app and for marketing or advertising purposes» | Агрегаты обезличены: тексты, авторы и ссылки не хранятся, id — только HMAC на 30 дней. Но цель — исследование спроса для отдельного бизнеса, а не улучшение приложения или маркетинг | **Частично, спорно** |
| Скринкаст: связать аккаунт Threads, найти по ключевому слову **публичный контент**, показать **созданную публикацию** в приложении и в Threads | Lead Radar не показывает найденные публикации и не создаёт публикаций | **Честно показать нельзя** |
| Агрегаты остаются Platform Data (Platform Terms, def. l: «data anonymized, aggregated, or derived»). Запрещено «Selling, licensing, or purchasing Platform Data» (§3.a.iv) | Отчёты для внутреннего использования | Да, **если не продавать и не передавать** отчёты из Threads третьим лицам без договора (§3.c) |
| Здоровье — чувствительные данные («data concerning health»). Запрещена дискриминация по «medical or genetic condition» (§3.a.i) | Нет текстов и авторов, только счётчики по препаратам | Формально да; проверяющие отнесутся строже |

**Вывод.** В текущем виде (только агрегаты спроса) сценарий **не
соответствует основному допустимому использованию** `threads_keyword_search`.
Опереться можно только на дополнительную оговорку об аналитике. Решает App
Review, и вероятность отказа высокая. Выдавать Lead Radar за инструмент
управления профилем нельзя: такой функции нет.

Варианты (выбирает владелец):

- **A. Подать честно как есть** — описание в разделе 5. Это потребует
  все настройки из раздела 4 и Business Verification. Риск — отказ или
  несколько раундов. Технически ничего не теряем.
- **B. Сделать реальную функцию управления присутствием.** У сервиса
  (например, «ФармМост») есть свой профиль Threads. Оператор находит
  вопросы по ключевым словам и **вручную** отвечает от имени профиля. Это
  совпадает с основным назначением, но нужно отдельное разрешение на
  ответы, отдельный Review и ответы людям. Это противоречит текущим
  ограничениям проекта («не выполнять рассылки», «не писать людям»), а
  ответы о лекарствах — регуляторный риск. Только отдельным решением.
- **C. Не зависеть от Threads.** Основной источник — добровольный опрос
  «ФармМост» и заявки (`docs/threads/PHARMBRIDGE.md`, экраны — `docs/threads/demo/pharmbridge_bot.md` и `pharmbridge_admin.md`). Threads
  подключается, только если Meta одобрит.

Рекомендация: **C сейчас; A параллельно, если владелец готов к Business
Verification и возможному отказу.**

## 1. Регистрация разработчика (Register as a Meta Developer)

1. Войти в Facebook → https://developers.facebook.com/async/registration.
2. **Platform Terms и Developer Policies принимает владелец сам** («Click
   Next to agree to our Platform Terms and Developer Policies»).
3. Подтвердить телефон и e-mail кодом: «We will send a confirmation code
   to the phone number and email address that you provide».
4. Выбрать род занятий («Select an occupation…»).
5. Developer Policies §1: «Develop and manage your App with an authentic
   account» — только настоящий аккаунт, без дополнительных и чужих.

## 2. Приложение и пара Threads App ID / Secret

1. https://developers.facebook.com/apps/creation/ → создать приложение
   **Lead Radar**, сценарий **Access the Threads API**.
2. **У приложения два ID и два секрета:** «When you create your app, it has
   2 app IDs and app secrets. For Threads API implementation purposes, use
   the Threads app ID and its corresponding app secret.» Где взять:
   **App Dashboard → App settings → Basic → Threads App ID / Threads App
   secret** (в сценарии — **Settings**).
3. В `.env` сервера записать **Threads** App ID → `THREADS_APP_ID` и
   **Threads** App secret → `THREADS_APP_SECRET`. ID приложения Facebook
   не подходит.

Как это используется в коде (`reader/threads_monitor/oauth_cli.py`, проверено):

| Где | Что уходит |
|---|---|
| `https://threads.com/oauth/authorize` | `client_id=THREADS_APP_ID`, `redirect_uri`, `scope=threads_basic,threads_keyword_search`, `response_type=code`, `state` |
| `POST https://graph.threads.com/oauth/access_token` | `client_id`, `client_secret=THREADS_APP_SECRET`, `code`, `grant_type=authorization_code`, `redirect_uri` |
| `GET https://graph.threads.com/access_token` | `grant_type=th_exchange_token`, `client_secret`, короткий токен → долгоживущий (60 дней) |
| `GET https://graph.threads.com/refresh_access_token` | `grant_type=th_refresh_token` — когда токену ≥ 24 ч |

- Разрешения **минимальные**: `threads_basic` (обязательное, «Cannot be
  removed») и `threads_keyword_search`. Лишние разрешения — «a common
  reason for rejection».
- Список scope на странице токенов не называет `threads_keyword_search`;
  оно есть в таблице сценария и в справочнике разрешений. В окне
  авторизации проверить, что показаны оба разрешения.
- Отказ в окне авторизации (`error=access_denied`): `oauth_cli exchange`
  пишет понятную причину, токен не создаётся.
- `user_id` в ответе Meta — число, которое теряет точность в JSON. Наш код
  его не использует.
- Хост API: `graph.threads.com`. Meta допускает и `graph.threads.net`.

## 3. Настройки сценария Threads

1. **Use cases → Access the Threads API → Customize → Permissions:**
   `threads_basic` и `threads_keyword_search`.
2. **Settings:**
   - **Client OAuth Settings — valid OAuth redirect URIs:** HTTPS-адрес,
     ровно такой же, как `THREADS_REDIRECT_URI`. Дашборд может сам добавить
     «/» в конце.
   - **Deauthorize callback URL** — сюда Meta сообщает об отзыве доступа.
   - **Data Deletion Requests URL** — запросы на удаление данных.
   - В старом дашборде эти поля назывались «Uninstall / Delete Callback
     URL». Проверено 28.12 в живом дашборде: «URL обратного вызова для
     удаления приложения» и «URL обратного звонка для удаления»; оба можно
     оставить пустыми, сохранение проходит.
3. **Add or Remove Threads Test Users** → свой профиль Threads. Приглашение
   принимается в Threads: **Settings → Account → Website permissions**.

## 4. Чего не хватает для App Review

| Настройка | Требование Meta | Статус |
|---|---|---|
| HTTPS redirect URI на своём домене | Client OAuth Settings | ❌ домен не выбран |
| Privacy Policy URL | «active, publicly available, easily accessible… non-geoblocked URL» (PT §4.a) | ❌ текста и страницы нет |
| Data deletion URL / callback | «A data deletion URL with instructions or a callback» | ❌ достаточно страницы с инструкцией: у нас нет данных пользователей, кроме токена владельца |
| Deauthorize callback URL | Settings | ❌ endpoint не сделан |
| Иконка | 512×512–1024×1024, < 5 МБ, JPEG/GIF/PNG | ❌ |
| Категория, business e-mail, платформы | App settings для App Review | ❌ |
| App Purpose | «Yourself or your own business» только для пользователей с ролью; иначе «Clients» | решение владельца. Публичному поиску всё равно нужно одобрение |
| Business Verification | «required for all apps making requests for Advanced Access» | ❌ нужен бизнес-портфель и документы владельца |
| Data handling questions | часть App Review | ❌ |
| Доступ для проверяющих | «If we are unable to access your app to test it, your entire submission will be rejected» | ❌ раздел бота открыт только доверенным id: нужен путь для тестовых аккаунтов Meta |
| Успешный вызов API | «at least 1 successful API call… within 30 days of submitting» | ✅ 28.12: GET /me/threads и keyword_search (HTTP 200). Срок 30 дней — до 27.01.2027 |
| Статус поставщика технологий | панель: «Получите статус поставщика технологий, чтобы подать заявку на проверку приложения» | ❌ не запрашивался (решение владельца) |
| Скринкаст | 1080p+, английский интерфейс или субтитры, без звука | ❌ план в разделе 6 |
| DPO | только «if you are doing business in the European Union» | вероятно, не нужно |

## 5. Описание сценария для App Review (честный текст)

Подставить название бизнеса. Не копировать один текст в несколько
разрешений («Do not copy and paste»).

**threads_keyword_search — Use case description (EN):**

> Lead Radar is an internal analytics tool of [BUSINESS NAME], a service in
> Tbilisi, Georgia. Our business account uses keyword search to find public
> Threads posts in which people ask about the availability, price or delivery
> of specific medicines in Tbilisi. Each post is classified in memory and
> immediately discarded: we do not store, display or republish post text,
> usernames, links or media. We store only de-identified daily counts (for
> example, "availability questions mentioning brand X: 5") and a salted hash
> of the post ID for de-duplication, which is deleted after 30 days. The
> counts are visible only to our administrators in a private internal
> dashboard. We do not reply to, message or contact Threads users, do not
> build profiles, and do not sell or share the data. We understand that the
> primary allowed usage of threads_keyword_search is managing a social media
> presence; our use relies on the provision for analytics insights based on
> aggregated and de-identified information that cannot be re-identified.

**threads_basic (EN):** *Required dependency of threads_keyword_search. Used
only to authenticate our own business account; we do not display or
store posts.*

Перевод для владельца: Lead Radar — внутренний инструмент аналитики. Наш
бизнес-аккаунт ищет по ключевым словам публичные вопросы о наличии, цене
и доставке препаратов в Тбилиси. Каждая публикация классифицируется в
памяти и сразу отбрасывается. Храним только обезличенные счётчики и
хеш id на 30 дней. Видят их только наши администраторы. Мы никому не
пишем, профилей не строим, данные не продаём. Последнее предложение прямо
признаёт, что основное назначение разрешения — другое.

## 6. План демонстрации OAuth и поиска (скринкаст)

Условия Meta: показать «the full flow of linking a Threads account… and
show what permissions are being requested», «Enter a keyword and
demonstrate how to search for public content», «Show the results of the
post creation in your app and in the native Threads App».

1. **Подготовка:** HTTPS redirect URI, токен получен, хотя бы один
   успешный вызов `keyword_search` за последние 30 дней.
2. **Linking:** `python -m reader.threads_monitor.oauth_cli auth-url` →
   окно авторизации Threads с двумя разрешениями → **Allow** → redirect →
   `exchange`. Секрет и токен в кадр не попадают; видно «token saved,
   expires in 60 days».
3. **Keyword search:** `oauth_cli probe "ozempic tbilisi"` (печатает только
   число результатов и диапазон дат), затем экран бота «📡 Источник
   данных». До одобрения там будет «🟡 только свои посты», после — «🟢
   публичный поиск подтверждён».
4. **Расхождение, которое нужно назвать прямо:** Lead Radar не показывает
   найденный публичный контент и не создаёт публикаций. Пункты «search for
   public content» и «post creation» честно показать нельзя. Чтобы их
   показать, нужен экран просмотра выдачи (только на экране, без
   сохранения) — это изменение продукта и решение владельца (вариант B).
   До решения в скринкасте показываем, что есть, и пишем об этом в
   описании.
5. Записывать с английским интерфейсом Threads, 1080p, без звука, с
   субтитрами к шагам.

## 7. Изменения Meta, которые касаются нас

- «Starting March 22, 2027, only public 18+ profiles will be able to use
  the Threads API.» Профиль Threads владельца должен быть публичным, 18+.
- Права доступа живут 90 дней. Обновление токена продлевает их, только
  если профиль публичный.
- Лимит поиска — 2 200 запросов за скользящие 24 часа на пользователя (по
  всем приложениям). Пустые ответы не считаются. На «чувствительные»
  слова API возвращает пустой массив. Поэтому пустой ответ нельзя считать
  «спроса нет»: в отчётах это учтено.
- Пагинация `keyword_search` не задокументирована. Ответ ровно в `limit`
  дочитывается запросами с `until`, иначе окно помечается «обрезанным».

## 8. Если регистрация не проходит (регион или телефон)

- Официального списка регионов и FAQ «Meta for Developers is not available
  in your region» 28.12 найти не удалось. Цитата о санкциях из версии этого
  документа от 27.12 повторно не подтвердилась. Грузия не входит в страны
  под всеобъемлющими санкциями США.
- В Условиях платформы нет оговорок о странах. Официальные каналы:
  Developer Support https://developers.facebook.com/support/ и сообщение
  об ошибке https://developers.facebook.com/support/bugs/.
- Не создавать другие аккаунты, не использовать VPN и чужие номера.
  Сторонние «сервисы приёма SMS» запрещены: Developer Policies требуют
  настоящий аккаунт.

## 9. Токен на сервере

В папке проекта на сервере. `.env` содержит `THREADS_APP_ID`,
`THREADS_APP_SECRET`, `THREADS_REDIRECT_URI`:

```bash
python -m reader.threads_monitor.oauth_cli auth-url
```

1. Открыть ссылку и разрешить доступ.
2. Скопировать **всю** адресную строку после перехода в файл, например
   `~/threads_code.txt` (не в чат).
3. Выполнить:

```bash
python -m reader.threads_monitor.oauth_cli exchange --code-file ~/threads_code.txt
rm ~/threads_code.txt
python -m reader.threads_monitor.oauth_cli status
```

- Код одноразовый и живёт 1 час.
- `exchange` проверяет `state` и пишет долгоживущий токен в
  `data/threads/token.json` (chmod 600, папка в `.gitignore`).
- Монитор обновляет токен за 10 дней до истечения и предупреждает за 7.
  Meta разрешает продление не раньше чем через 24 часа после выдачи
  (`th_refresh_token`). Текущий токен — с 29.12.2026 17:16 UTC; проверка
  реального продления назначена на 29.12.
- **Сбой продления — уведомление администратору** (добавлено 28.12):
  - ошибка API — «⚠️ Threads: не удалось продлить токен (status, code),
    попытка N, осталось X дн.» не чаще раза в сутки, повтор через 6 ч;
  - недействительный токен — отдельное сообщение «нужна повторная
    авторизация»;
  - после восстановления — «✅ токен продлён после N неудачных попыток».

  Сам токен в сообщения и логи не попадает (тесты `test_token_refresh_*`).
- Если токен отозван, сбор останавливается с уведомлением, а права
  источника сбрасываются в «не подтверждены». Статистика рынка скрывается,
  пока в выдаче снова не появятся чужие публикации.

## 10. Проверка поиска

```bash
python -m reader.threads_monitor.oauth_cli probe "оземпик"
python -m reader.threads_monitor.oauth_cli probe "ozempic tbilisi"
```

Печатаются только число результатов, типы медиа, есть ли пагинация и
диапазон дат. До App Review — только собственные публикации, часто 0.

Факт 28.12.2026 (токен тестировщика `@pharmmosttbilisi`, 0 своих
публикаций): `access-check --langs ru,ka,en --max-queries 6 --types
RECENT,TOP` — 36 вызовов, все HTTP 200 и пустые, usage 0–1 %; `probe
"coffee"` и `probe "Tbilisi"` — тоже 0. Пустота не из-за чувствительных
слов: в режиме разработки поиск идёт только по своим публикациям. Публиковать
тестовую ветку ради проверки нельзя без решения владельца (ограничение
проекта «ничего не публиковать»).
Права определяются по факту, а не по HTTP 200: в «📡 Источник данных»
режим «🟢 публичный поиск подтверждён» появится только после чужой
публикации в выдаче.

## 11. Включение сбора (только по решению владельца)

1. Юнит `deploy/ai-lead-radar-threads-monitor.service` — черновик, не
   установлен.
2. Раздел бота: `admin_panel.enabled: true` (в репозитории `false`) и
   перезапуск production-бота — отдельным решением.
3. Платный AI (`ai.enabled`) выключен и остаётся выключенным без
   отдельного согласования.
