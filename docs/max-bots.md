# MAX-боты «Штрафы Грузии | Проверь авто!» и «Штрафы Турции | Проверь авто!»

Второй мессенджер для штрафботов. Особенности по странам —
[max-bots-tr.md](max-bots-tr.md) и [max-bots-ge.md](max-bots-ge.md).

## Архитектура

- MAX-бот страны работает **внутри процесса Telegram-бота этой страны**:
  Турция — `ai-lead-radar-turkeybot`, Грузия — `ai-lead-radar-geshtrafbot`.
  Отдельных процессов, планировщиков и systemd-юнитов у MAX нет.
- Проверки, лимиты, очереди и выключатели — общие с Telegram (тот же объект в
  том же процессе): MAX не добавляет своих запросов к GİB, KGM, Avrasya,
  police.ge и Georgian Card, а одна машина не проверяется дважды из-за
  подписчиков в двух мессенджерах.
- Отдельно хранятся только MAX-данные: таблицы `max_*` в той же БД
  (`data/users.db`). Telegram-таблицы MAX-кодом не меняются.
- Только клиентские функции. Менеджерские функции — только в Telegram.
- Привязки MAX ↔ Telegram на этом этапе нет: MAX-аккаунт не видит
  Telegram-данных, совпадение госномера ничего не подтверждает и не связывает.
- Изоляция: MAX-часть запускается в `run_supervised` — любая её ошибка (нет
  связи с MAX, занят порт, сбой обработчика) логируется, и MAX-часть
  перезапускается через паузу (60 с, растёт до 30 мин). Telegram-бот
  продолжает работу. Таймауты MAX API — 5 с на соединение, 15 с на запрос.

## Выключатели и настройки

Файл `/etc/ai-lead-radar/max-<bot>.env` (root, 0600), создаёт
`scripts/max_setup_secrets.py`; к процессу бота подключается drop-in'ом
(`deploy/max/turkeybot-max.conf`, `deploy/max/geshtrafbot-max.conf`).

| Переменная | Значение |
|---|---|
| `MAX_TR_ENABLED` / `MAX_GE_ENABLED` | `on` — включён; иначе (по умолчанию) выключен |
| `MAX_<bot>_BOT_TOKEN` | токен (только в этом файле) |
| `MAX_<bot>_WEBHOOK_SECRET` | секрет заголовка `X-Max-Bot-Api-Secret` |
| `MAX_<bot>_WEBHOOK_URL` | публичный https-адрес — для проверки подписки |
| `MAX_<bot>_WEBHOOK_PORT` | 8782 (TR) / 8781 (GE), слушает только 127.0.0.1 |
| `MAX_<bot>_ACCESS` | `allowlist` (по умолчанию) / `public` — только по решению владельца |
| `MAX_CA_BUNDLE` | корневой сертификат Минцифры — только для TLS MAX API |

Выключенный или неверно настроенный MAX — одна строка в журнале при старте,
Telegram-бот работает как без MAX.

## Сертификат Минцифры

`platform-api2.max.ru` подписан цепочкой *Russian Trusted Sub CA → Russian
Trusted Root CA* (проверено 18.12.2026), которой нет в стандартных
хранилищах. Сертификат (PEM) владелец скачивает с официальной страницы
Госуслуг, `max_setup_secrets.py` показывает отпечаток SHA-256 для сверки и
кладёт файл в `/etc/ai-lead-radar/max-ca-bundle.pem`. Он передаётся только
HTTP-клиенту MAX (`verify=`); системное хранилище и другие соединения
процесса не меняются.

## Webhook

- MAX доставляет события только на `https://`, порт 443, сертификат
  доверенного УЦ, ответ 200 за 30 с; после 8 часов неудачных доставок MAX
  снимает подписку. Бот раз в час проверяет `GET /subscriptions` и пишет
  ERROR, если подписки на наш адрес нет; сам подписку не создаёт.
- Снаружи — существующий Caddy (`deploy/max/Caddyfile.max`), отдельные пути:
  `/max/tr/webhook` → 127.0.0.1:8782, `/max/ge/webhook` → 127.0.0.1:8781,
  остальное — 404. Секреты у ботов разные.
- Адрес: технический домен сервера `static.121.90.31.2.clients.your-server.de`.
  Проверено 18.12.2026: DNS → 2.31.90.121; порт 443 отвечает (Caddy 2.6.2),
  сертификата для этого имени пока нет — Caddy получит его у Let's Encrypt при
  добавлении сайта. Риск: `your-server.de` не в Public Suffix List, поэтому
  лимит Let's Encrypt (50 сертификатов в неделю на домен) общий для всех
  клиентов Hetzner. Сертификат для другого такого имени на этом сервере уже
  выдавался (август 2026), но если выпуск упрётся в лимит — нужен свой
  поддомен.
- Повторная доставка: ключ апдейта сохраняется до обработки (сообщение — mid,
  нажатие — callback_id + момент нажатия), повтор не обрабатывается.

## Закрытое тестирование

- По умолчанию бот отвечает только MAX ID из списка допуска; остальным — одно
  сообщение «закрытое тестирование» с их MAX ID (не чаще раза в 10 минут),
  без записи и без обработки команд.
- Список меняется сразу, без перезапуска и без правки кода — от
  пользователя бота, не от root:

```
cd /home/leadradar/ai-lead-radar
sudo -u leadradar -H /home/leadradar/.venv/bin/python scripts/max_bot_admin.py tr allow <MAX ID>
sudo -u leadradar -H /home/leadradar/.venv/bin/python scripts/max_bot_admin.py tr revoke <MAX ID>
sudo -u leadradar -H /home/leadradar/.venv/bin/python scripts/max_bot_admin.py tr allowed
sudo -u leadradar -H /home/leadradar/.venv/bin/python scripts/max_bot_admin.py tr status
```

## Запуск (каждый шаг — отдельное согласование)

1. Merge PR и обычный deploy бота страны (backup, обновление, перезапуск
   только этого бота). MAX выключен — поведение Telegram не меняется.
2. Владелец: `max_setup_secrets.py <bot> --webhook-url https://<хост>/max/<bot>/webhook --ca-cert <pem>`
   (от root). Создаётся файл настроек с `MAX_<bot>_ENABLED=off`.
3. Drop-in из `deploy/max/` в `/etc/systemd/system/<unit>.service.d/max.conf`,
   `systemctl daemon-reload`. Применится при следующем перезапуске бота.
4. Caddy: сайт из `deploy/max/Caddyfile.max`, `caddy validate`,
   `systemctl reload caddy` (reload, не restart).
5. В окне без активных проверок: `MAX_<bot>_ENABLED=on`, перезапуск только
   этого бота. В журнале — `✔ MAX <bot> подключён`.
6. `scripts/max_bot_admin.py <bot> subscribe`, затем `subscriptions` — в
   журнале `✔ MAX <bot>: webhook-подписка активна`.
7. `allow <MAX ID>` для участников теста.

## Откат

- Мгновенный, без перезапуска: `max_bot_admin.py <bot> pause` (от
  пользователя бота) — MAX-бот перестаёт обрабатывать события и отправлять
  уведомления; Telegram-бот не затрагивается. Вернуть — `resume`.
- Выключение: `MAX_<bot>_ENABLED=off` в файле настроек и перезапуск только бота
  страны (в окне без активных проверок) — MAX-часть не запускается, Telegram
  работает как раньше. Подписку webhook можно оставить (MAX будет получать
  502 и через 8 часов снимет её) или снять: `max_bot_admin.py <bot> unsubscribe`.
- Полный: откат кода обычным deploy-скриптом на предыдущий коммит. Таблицы
  `max_*` остаются (их не читает Telegram-код); удалять их — только отдельным
  решением.
