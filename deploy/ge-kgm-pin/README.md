# KGM: временная запись в /etc/hosts на грузинском сервере (relay)

## Зачем

С 21.12.2026 Cloudflare (1.1.1.1 и 1.0.0.1) отвечает на имена зоны `kgm.gov.tr`
ошибкой SERVFAIL с пометкой «EDE 22: No Reachable Authority». Грузинский сервер,
на котором работает `kgm-relay`, пользуется только Cloudflare. Поэтому relay не
может открыть сессию с `webihlaltakip.kgm.gov.tr`, и проверки KGM и Otoyol в
@ProtocolTRbot падают с `transport_error`.

Google, Quad9, OpenDNS, AdGuard и оба авторитетных сервера KGM
(`publicdns1/2.kgm.gov.tr`) отдают один и тот же адрес. Запись в `/etc/hosts`
закрепляет только это одно имя:

- остальные имена (police.ge, ss.ge, Telegram, apt) по-прежнему разрешаются
  обычным резолвером;
- глобальные настройки DNS и маршрутизация не меняются;
- TLS по-прежнему проверяется по имени хоста: запись меняет, куда подключаться,
  но не то, кому доверять;
- relay создаёт новое соединение на каждую сессию через системный getaddrinfo,
  поэтому перезапуск не нужен.

## Скрипт `kgm-hosts-pin.sh`

| Режим | Что делает | Меняет систему |
|---|---|---|
| `precheck` | все проверки `apply`, без изменений | нет |
| `apply` | проверки → резервная копия `/etc/hosts` → запись → проверка из окружения сервиса; при ошибке сам удаляет запись | да |
| `verify` | подробное состояние записи | нет |
| `check` | одна строка статуса для таймера или мониторинга: 0 = OK, 1 = WARNING, 2 = CRITICAL | нет (пишет `/var/lib/kgm-hosts-pin/last-check`) |
| `rollback` | резервная копия `/etc/hosts` → удаление строки записи | да |

`apply` ставит запись, только если:

1. не меньше 3 из 4 публичных резолверов разных операторов (Google 8.8.8.8,
   Quad9 9.9.9.9, OpenDNS 208.67.222.222, AdGuard 94.140.14.14) дают один и тот
   же единственный IPv4-адрес;
2. ни один ответивший авторитетный сервер зоны `kgm.gov.tr` не называет другой
   адрес;
3. TLS к этому адресу с SNI и проверкой имени (`-verify_hostname`,
   `-verify_return_error`) проходит по системному хранилищу сертификатов;
4. системный резолвер сейчас этот адрес не даёт (иначе запись не нужна).

После записи `apply` проверяет, что `getent` на сервере даёт закреплённый адрес.
Затем он проверяет то же изнутри `kgm-relay`: в пространстве имён монтирования
сервиса, от его пользователя и его Python выполняются getaddrinfo и TLS-рукопожатие
через certifi, то есть то же хранилище, что у httpx. HTTP-запросов к KGM скрипт
не отправляет. Если любая проверка не прошла, строка удаляется, а файл сверяется
с резервной копией.

Резервные копии лежат в `/var/backups/kgm-hosts-pin/hosts.<режим>.<время UTC>`
(каталог 0700, root).

## Установка и включение (на сервере GE, от root)

```bash
install -m 0755 kgm-hosts-pin.sh /usr/local/sbin/kgm-hosts-pin
kgm-hosts-pin precheck     # ничего не меняет
kgm-hosts-pin apply        # ставит запись только при успехе всех проверок
kgm-hosts-pin verify
```

Строка в `/etc/hosts` выглядит так (адрес даёт публичный DNS на момент записи):

```
<адрес> webihlaltakip.kgm.gov.tr  # kgm-hosts-pin <дата>; Cloudflare SERVFAIL EDE 22 since 2026-12-21; remove: kgm-hosts-pin rollback
```

## Автоматическая проверка актуальности

`kgm-hosts-pin check` сравнивает закреплённый адрес с публичным DNS, проверяет TLS
и то, что relay видит запись. Результат такой:

- **OK**: запись совпадает с публичным DNS, TLS проходит, relay её видит, а
  Cloudflare по-прежнему не отвечает (запись нужна);
- **WARNING** (код 1): Cloudflare снова отвечает, и запись можно удалять; или
  публичный DNS не дал согласованного ответа, и подтвердить запись нельзя;
- **CRITICAL** (код 2): запись устарела (KGM переехал на другой адрес); или TLS к
  закреплённому адресу не проходит; или relay записи не видит; или записи нет, а
  имя не разрешается.

Таймер запускает проверку 4 раза в сутки: 05:30, 11:30, 17:30 и 23:30 UTC.
Проверка в 17:30 идёт за 30 минут до ежедневного прохода TR. Установка таймера:

```bash
install -m 0644 kgm-hosts-pin-check.service kgm-hosts-pin-check.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now kgm-hosts-pin-check.timer
systemctl start kgm-hosts-pin-check.service; journalctl -u kgm-hosts-pin-check -n 5 --no-pager
```

Код 2 переводит юнит в failed: его видно в `systemctl --failed` и в
infra-monitor (секция `[[timer]] kgm-hosts-pin` в `probe.ge.example.toml`).
Последний статус на GE: `cat /var/lib/kgm-hosts-pin/last-check`. Сам таймер на GE
никого не уведомляет: токена бота на этом сервере нет. Уведомления шлёт
сторож на DE (следующий раздел).

## Сторож на DE с уведомлением администратору (`kgm_pin_watch.py`)

Работает на DE, где живёт @ProtocolTRbot и его токен, и проверяет то же, что
видит бот:

1. публичный DNS (Google, Quad9, OpenDNS, AdGuard): не меньше 3 из 4 дают один и
   тот же адрес, и он совпадает с ожидаемым `KGM_PIN_EXPECTED_IP`;
2. Cloudflare 1.1.1.1 по-прежнему не отвечает (иначе запись на GE можно удалять);
3. настоящий старт сессии KGM через relay кодом бота (`RelayKgmSession.start`,
   маршрут и ключ из `turkeybot-kgm-relay.env`). Это одна загрузка страницы
   с CAPTCHA, без отправки номера.

Статус: OK; WARNING, если нет согласия DNS, адрес сменился или Cloudflare снова
отвечает; CRITICAL, если relay не открывает сессию. Скрипт **ничего не меняет
сам**: при смене адреса он только сообщает, а `rollback` и `apply` на GE
выполняет человек после проверки.

Уведомление уходит в Telegram от @ProtocolTRbot на ID из `KGM_PIN_NOTIFY_CHAT_IDS`:

- при смене статуса (первый запуск с OK молчит);
- повторно раз в 20 ч, пока статус не OK;
- при возврате в OK, с пометкой «восстановлено».

Если отправить не удалось, прежний статус сохраняется, и следующий запуск
пробует снова. Состояние хранится в `/var/lib/kgm-pin-watch/state.json`.
Коды выхода: 0 OK, 1 WARNING (юнит не падает), 2 CRITICAL (юнит failed).

Таймер: 05:30, 11:30, 17:30 и 23:30 UTC, со случайной задержкой до 3 минут.

Установка на DE (от root):

```bash
install -d -m 0755 /usr/local/lib/kgm-pin-watch
install -m 0644 kgm_pin_watch.py /usr/local/lib/kgm-pin-watch/
install -m 0600 /dev/null /etc/ai-lead-radar/kgm-pin-watch.env
# в файл: KGM_PIN_EXPECTED_IP=<адрес из публичного DNS>
#         KGM_PIN_NOTIFY_CHAT_IDS=<Telegram ID администратора, через запятую>
install -m 0644 kgm-pin-watch.service kgm-pin-watch.timer /etc/systemd/system/
systemctl daemon-reload
sudo -u leadradar /home/leadradar/.venv/bin/python -I \
  /usr/local/lib/kgm-pin-watch/kgm_pin_watch.py --dry-run         # без отправки
# --test-message отправляет пробное сообщение администратору
systemctl enable --now kgm-pin-watch.timer
```

Для `--dry-run` вручную нужны переменные обоих env-файлов, например
`set -a; . /etc/ai-lead-radar/turkeybot-kgm-relay.env; . /etc/ai-lead-radar/kgm-pin-watch.env; set +a`.

После того как запись на GE заменена новым адресом, нужно поправить
`KGM_PIN_EXPECTED_IP` в env-файле. Перезапуск не нужен: юнит oneshot.

Удаление: `systemctl disable --now kgm-pin-watch.timer`, затем удалить
`/etc/systemd/system/kgm-pin-watch.{service,timer}`, `/usr/local/lib/kgm-pin-watch`,
`/etc/ai-lead-radar/kgm-pin-watch.env`, `/var/lib/kgm-pin-watch` и выполнить
`systemctl daemon-reload`.

## Когда удалять запись

- `check` пишет WARNING «the pin can be removed»: Cloudflare снова отвечает;
- KGM переведён на турецкий прокси (`TURKEY_KGM_ROUTE=proxy`), и relay на GE
  больше не основной маршрут. Запись можно оставить для резерва, но тогда её
  должен проверять таймер;
- `check` пишет CRITICAL «STALE pin»: KGM сменил адрес. Тогда выполнить
  `kgm-hosts-pin rollback`, затем `kgm-hosts-pin apply` (он возьмёт новый адрес из
  публичного DNS и снова всё проверит).

## Удаление (откат)

```bash
kgm-hosts-pin rollback            # копия /etc/hosts, затем удаление строки с меткой
kgm-hosts-pin verify              # записи нет; getent снова пуст, пока Cloudflare не починится
```

Перезапуск relay не нужен. Если скрипта на сервере нет:

```bash
cp -a /etc/hosts /var/backups/hosts.pre-unpin.$(date -u +%Y%m%dT%H%M%SZ)
grep -vF '# kgm-hosts-pin' /etc/hosts > /tmp/hosts.new && cat /tmp/hosts.new > /etc/hosts && rm /tmp/hosts.new
```

Можно вернуть и исходный файл целиком:
`cp /var/backups/kgm-hosts-pin/hosts.pre-pin.<время> /etc/hosts`. Но так
пропадут изменения, сделанные в файле после записи.

Удалить таймер:

```bash
systemctl disable --now kgm-hosts-pin-check.timer
rm /etc/systemd/system/kgm-hosts-pin-check.{service,timer}; systemctl daemon-reload
```

## Тесты

`tests/test_kgm_hosts_pin.py` запускает настоящий скрипт под bash. `dig`, `getent`,
`openssl`, `systemctl`, `nsenter`, `setpriv`, `resolvectl` и Python сервиса там
заглушки, поэтому сеть и настоящий `/etc/hosts` не используются. Под Git Bash на
Windows тесты медленные: каждый шаг конвейера — отдельный процесс.
