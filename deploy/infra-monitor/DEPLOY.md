# Централизованный мониторинг: план развёртывания

Ничего из этого ещё не развёрнуто. Каждый шаг, который трогает прод (DE, GE) или требует оплаты, выполняется только после отдельного «го».

## Где работает (решение 28.12)

Мониторинг ставится на **tr-fines-vps** (Netlen, Стамбул; см. [deploy/tr-vps/SETUP.md](../tr-vps/SETUP.md)). Это другой провайдер, страна и ДЦ, чем DE (Hetzner) и GE (REDNET), поэтому отдельный платный сервер не нужен. Сам TR-сервер проверяют:
- сторож на DE (`INFRA_WATCHDOG_PEER=<TR_IP>:22`) — различает «сервер TR недоступен (выключен, оплата, сеть)» и «сервер жив, но служба мониторинга стоит»;
- внешний dead-man (healthchecks.io) — третья сторона.

Если владелец решит держать мониторинг на отдельной машине, всё ниже работает без изменений: меняется только адрес в `[[host]] id="tr"`.

## Как устроено

```
            ┌──────────── сервер мониторинга (tr-fines-vps, не DE и не GE) ─────────┐
            │  infra-monitor.service  (python3 -m infra_monitor serve, stdlib)      │
            │   • TCP/HTTP/TLS/DNS-проверки снаружи                                 │
            │   • раз в 2 мин: ssh infraprobe@DE / @GE → probe.py → JSON            │
            │   • движок инцидентов → очередь → Telegram (личный чат админа)        │
            │   • пинг dead-man (healthchecks.io) каждую минуту                     │
            └──────────────┬────────────────────────────────┬──────────────────────┘
                           │ ssh (forced command)           │
                 ┌─────────▼─────────┐            ┌─────────▼─────────┐
                 │ DE prod           │            │ REDNET Georgia    │
                 │ probe.py (root    │            │ probe.py          │
                 │  через sudo)      │            │                   │
                 │ infra-watchdog    │            │                   │
                 │  .timer           │            │                   │
                 └───────────────────┘            └───────────────────┘
```

Кто следит за мониторингом:
1. **healthchecks.io** (или аналог): если пинги прекратились, он сам пишет в Telegram.
2. **infra-watchdog.timer на DE**: если зонд на DE не вызывался больше 15 минут, сторож шлёт «🔴 сервер мониторинга не опрашивает DE prod».
3. Если упал DE, о сбое сообщает сам мониторинг. Если упал мониторинг, сообщают пункты 1 и 2.

## Что проверяется

| Область | Как |
|---|---|
| Доступность серверов | TCP :22 снаружи, раз в минуту; сбой засчитывается после 2 подряд неудачных проверок |
| systemd-сервисы, таймеры, контейнеры | зонд: состояние, перезапуски, время и результат последнего запуска таймера |
| Диск / RAM / CPU / упавшие юниты / нужна перезагрузка | зонд |
| WireGuard DE↔GE | зонд: возраст последнего рукопожатия |
| **Фактическое поступление данных** | зонд: только чтение БД. police.ge (перепроверка + `observed_at`), mpi.gc.ge, KGM (полные ответы, включая Otoyol), GİB, SS.ge / Home.ge / Rentown (новые объявления), пульс рент-бота, сообщения из групп, цикл инвайтера, лента коллектора (журнал на GE) |
| Очереди | GE: номера без первичной проверки больше суток |
| Резервные копии | DE: результат и возраст таймера бэкапа; GE: время самого свежего полученного файла `rent-*.dump.gpg`. Время изменения каталога не годится: файл heartbeat меняет его каждые несколько минут |
| Переводчик / OpenAI | `/v1/models/<модель>`: 404 → 🔴; дата отключения ближе 30 дней → 🟠, ближе 7 дней → 🔴. Плюс счётчик ошибок модели в журналах |
| Telegram-боты | `getMe` + `getWebhookInfo` (очередь необработанных обновлений) — токены читаются на сервере и не покидают его |
| DNS на GE | `webihlaltakip.kgm.gov.tr`, `police.ge`, `home.ss.ge` — резолвером самого GE |
| SSL | сертификат osagogo24.ru на нашем IP (по SNI) |
| Домены | osagogo24.ru → указывает ли на DE; срок домена — вручную (у .ru нет RDAP) |
| Оплаты | REDNET и Netlen: 🟡 за 7, 3 и 1 день (`stages` настраивается для каждой услуги), затем 🔴 каждый день с 09:00 до 21:00 по Тбилиси; `/paid` переносит дату |
| Турецкий сервер | зонд TR: tinyproxy, WireGuard, обновления, ресурсы (25 ГБ / 2 ГБ), DNS KGM против публичного, TCP до KGM:443 раз в 30 мин, отказы прокси |
| Маршрут KGM с DE | TCP с DE до прокси TR (10.60.0.2:3128) и до резервного relay GE (10.50.0.2:8767), рукопожатие `wg-tr` |
| Источники TR | KGM: полный ответ не старше 26/50 ч, ошибки соединения KGM за 26 ч (>10 🟠, >40 🔴); GİB: свежесть, ошибки за 26 ч, паузы лимитера 429; проход 21:00 Стамбул не старше 26 ч |
| Критические ошибки | `[ERROR]`/`[CRITICAL]`/`Traceback` в журналах turkeybot и geshtrafbot за час (только количество) |
| Коллектор police.ge | «recovery could not reach rows» — цикл перечитывает 300 страниц, 🟠 |

Не проверяется намеренно:
- **Avrasya**: выключена до разрешения ATAŞ.
- **Источники напрямую**: мониторинг не делает запросов к police.ge, KGM, GİB или SS.ge. Свежесть видна по базе, поэтому лимиты источников не тратятся и CAPTCHA не затрагивается.

## Сообщения

- 🔴 КРИТИЧЕСКАЯ ОШИБКА / 🟠 ЧАСТИЧНАЯ ДЕГРАДАЦИЯ / 🟡 оплата / 🟢 ВОССТАНОВЛЕНО — в формате из задачи.
- **Зависимости.** Пока сервер недоступен, его сервисы не шлют отдельных сообщений: они перечислены в «Затронутые сервисы». После восстановления сервера у дочерних проверок есть 10 минут, чтобы подняться самим.
- **Напоминания.** 🔴: через 1 ч, 3 ч, 6 ч, 12 ч, затем каждые 12 ч. 🟠: через 6 ч, 24 ч, затем раз в сутки.
- **«Мигание».** Повтор в течение 15 минут считается тем же инцидентом. После 3 повторов уведомления по проверке приостанавливаются на 1 ч.
- **Много сбоев сразу.** Если за один тик больше 4 новых сбоев, они приходят одним сообщением.
- **Сводка** в 09:00 по Тбилиси: открытые проблемы, итоги за сутки, поступление данных, оплаты на 30 дней.
- **Команды:** `/status`, `/payments`, `/paid <id> [ГГГГ-ММ-ДД]`, `/mute <проверка> <часы>`, `/unmute`, `/report`. Принимаются только из чата админа.

Проверка на сценарии сбоя REDNET 24–27.12 (тест `test_rednet_outage_replay`): за 2 дня 22 ч — 1 сообщение о сбое, 8 напоминаний, 1 о восстановлении и 3 сводки.

## Шаги развёртывания

### 0. Решения владельца (до начала)
1. **Где мониторинг:** рекомендовано на tr-fines-vps (уже заказывается, дополнительно не платится). Альтернатива — отдельная машина у четвёртого провайдера.
2. **Новый Telegram-бот** только для мониторинга (через @BotFather): токен вписывается сразу в `/etc/infra-monitor/env` на сервере мониторинга, в чат его не вставлять. Админ один раз пишет боту `/start`.
3. **healthchecks.io** (бесплатный тариф): одна проверка, период 2 мин, grace 5 мин, интеграция Telegram.
4. Даты оплат: REDNET уже стоит (25.01.2027). После заказа — дата «оплачено до» Netlen (блок `netlen` в `monitor.toml`). По желанию — домен osagogo24.ru и Hetzner.

### 1. Сервер мониторинга (после «го» и покупки)
```bash
adduser --system --group --home /var/lib/infra-monitor infra-monitor
mkdir -p /opt/infra-monitor /etc/infra-monitor
# скопировать пакет infra_monitor/ в /opt/infra-monitor/infra_monitor/
install -m 600 -o infra-monitor monitor.example.toml /etc/infra-monitor/monitor.toml   # заполнить FILL IN
printf 'INFRA_MONITOR_BOT_TOKEN=%s\n' '<token>' > /etc/infra-monitor/env; chmod 600 /etc/infra-monitor/env
ssh-keygen -t ed25519 -N '' -C infra-monitor -f /etc/infra-monitor/probe_ed25519
chown infra-monitor /etc/infra-monitor/probe_ed25519
ssh-keyscan -t ed25519 <DE_IP> <GE_IP> 127.0.0.1 > /etc/infra-monitor/known_hosts   # сверить отпечатки
# CLI with the service's own user, directory and env file (the token is read by systemd from the root-only file;
# `-E -s`, not `-I`: -I would hide the package in the working directory).
mon() { systemd-run --quiet --wait --pipe --collect -p User=infra-monitor -p WorkingDirectory=/opt/infra-monitor \
          -p EnvironmentFile=/etc/infra-monitor/env -p StateDirectory=infra-monitor \
          /usr/bin/python3 -E -s -m infra_monitor "$@" --config /etc/infra-monitor/monitor.toml; }
mon check-config      # telegram=yes chat=set
mon test-alert        # sent=1
```

### 2. Зонд на GE (после «го»; сервисы не перезапускаются)
```bash
adduser --disabled-password --gecos '' infraprobe
install -d -m 755 /opt/infra-probe /etc/infra-probe /var/lib/infra-probe
install -m 644 -o root probe.py /opt/infra-probe/probe.py
install -m 600 -o root probe.ge.example.toml /etc/infra-probe/probe.toml
install -m 440 sudoers.infraprobe /etc/sudoers.d/infraprobe && visudo -cf /etc/sudoers.d/infraprobe
# authorized_keys.example → /home/infraprobe/.ssh/authorized_keys (подставить IP монитора и ключ)
sudo -n /usr/bin/python3 -I /opt/infra-probe/probe.py | python3 -m json.tool | head   # ручная проверка
```
ufw на GE: разрешить 22/tcp с IP монитора (если правило ограничивает SSH).

### 2a. Зонд на самом TR
Те же команды, что и для GE, с `probe.tr.example.toml`; в `authorized_keys` — `from="127.0.0.1"`.

### 3. Зонд и сторож на DE (после «го»; сервисы не перезапускаются)
Те же команды, что и для GE, с `probe.de.example.toml` (секции `wg-tr` и `kgm-proxy-tr` закомментированы: раскомментировать после шага 4 SETUP.md TR). Затем:
```bash
install -m 644 watchdog.py /opt/infra-probe/watchdog.py
printf 'INFRA_WATCHDOG_TOKEN=%s\nINFRA_WATCHDOG_CHAT=%s\nINFRA_WATCHDOG_HOST=DE prod\nINFRA_WATCHDOG_PEER=%s:22\n' '<token>' '<chat>' '<TR_IP>' > /etc/infra-probe/watchdog.env
chmod 600 /etc/infra-probe/watchdog.env
cp infra-watchdog.service infra-watchdog.timer /etc/systemd/system/ && systemctl daemon-reload
systemctl enable --now infra-watchdog.timer
```

### 4. Запуск мониторинга
```bash
cp infra-monitor.service /etc/systemd/system/ && systemctl daemon-reload
mon once   # первый прогон вручную (функция mon — из шага 1)
systemctl enable --now infra-monitor
```
Первые сутки: известные открытые проблемы (KGM DNS, модель OpenAI, если исправление ещё не выкачено, pending bootstrap, reboot-required на DE) придут сразу. Это ожидаемо: они реальные.

### 5. Приёмка (каждый тест — с «го», в спокойное время)
| Тест | Как | Ожидается |
|---|---|---|
| Падение сервиса | `systemctl stop ss-relay` на GE на 5 мин | 🔴 через 2–4 мин, 🟢 после запуска |
| Падение сервера | правило ufw на мониторе блокирует <GE_IP> на 10 мин | одно 🔴 «Сервер: REDNET Georgia» со списком затронутых, без лавины |
| Остановка фоновой задачи | `systemctl stop rent-agency-watch.timer` на 25 мин | 🔴 «таймер не активен» |
| Смерть мониторинга | `systemctl stop infra-monitor` на 20 мин | сообщение от healthchecks и 🔴 от сторожа на DE |
| Оплата | `/paid rednet 2027-02-25`, затем `/payments` | новая дата |

## Откат
- Монитор: `systemctl disable --now infra-monitor`.
- DE и GE: удалить `/etc/sudoers.d/infraprobe` и `/home/infraprobe/.ssh/authorized_keys`, затем `systemctl disable --now infra-watchdog.timer`.
- Зонд ничего не меняет на серверах, кроме `/var/lib/infra-probe/`.
