# tr-fines-vps: турецкий сервер для разрешённых интеграций

Netlen Cloud-2, Стамбул, 1 vCPU / 2 ГБ / 25 ГБ SSD, Ubuntu 24.04, $5.49 в месяц. Хост `tr-fines-vps`, вход только по ключу заказа `tr_fines_vps_ed25519` (хранится у владельца; его отпечаток SHA256 передаётся скрипту в `TR_SSH_KEY_FP`).

Ничего из этого ещё не сделано. Шаги, которые меняют прод (DE, GE), маршрутизацию или требуют оплаты, выполняются только после отдельного «го».

## Зачем он нужен и что на нём будет

| Задача | Как | Почему так |
|---|---|---|
| KGM и Otoyol для @ProtocolTRbot | tinyproxy: только `CONNECT webihlaltakip.kgm.gov.tr:443`, только с 10.60.0.1 через WireGuard | KGM отвечает только турецким и некоторым соседним адресам; Hetzner (DE) он не пускает |
| Мониторинг DE и GE | `infra-monitor` (Python stdlib) + зонд | другой провайдер, страна и ДЦ: мониторинг не падает вместе с тем, за чем следит |
| Avrasya | **не включается.** В белом списке прокси её нет | только после письменного разрешения ATAŞ: тогда одна строка в allowlist и отдельный «го» |

Чего на сервере НЕТ и не будет: базы production, номеров машин, Telegram-токенов ботов, секретов relay, кода бота. TLS идёт от DE до KGM насквозь: прокси видит только имя хоста. Единственный секрет на сервере — токен нового бота мониторинга.

```
 DE prod (Hetzner)                          TR (Netlen, Стамбул)                 KGM
 turkeybot: KgmSession, OCR, парсер         tinyproxy 10.60.0.2:3128
   httpx proxy=http://10.60.0.2:3128 ──WG──► allowlist: только KGM:443 ──TCP──► webihlaltakip.kgm.gov.tr
   TLS + проверка сертификата KGM ═══════════════════════════════════════════════► (сквозной TLS)
 wg-tr 10.60.0.1/30 (новый интерфейс,       wg0 10.60.0.2/30, UDP 51820 только
   wg0 к GE не трогается)                     с IP DE (TR_DE_IP)
```

GİB по-прежнему ходит напрямую с DE (работает). Relay на GE остаётся резервным маршрутом KGM: переключение — один drop-in.

## Шаг 0. Заказ (владелец)
Инструкция по регистрации и оплате: [NETLEN_ORDER.md](NETLEN_ORDER.md). После оплаты нужны: публичный IPv4, дата «оплачено до», подтверждение, что ключ `tr-fines-vps` добавлен при заказе (или root-пароль для первого входа, который сразу меняется на ключ).

## Шаг 1. Первый вход и проверка (без изменений)
```bash
# IdentitiesOnly: ключи из ssh-agent не тратят попытки входа (MaxAuthTries)
ssh -o IdentitiesOnly=yes -i ~/.ssh/tr_fines_vps_ed25519 root@<TR_IP>
# с ноутбука: scp -o IdentitiesOnly=yes -i ~/.ssh/tr_fines_vps_ed25519 -r deploy/tr-vps root@<TR_IP>:/opt/tr-vps
export TR_SSH_KEY_FP='SHA256:…'   # отпечаток ключа заказа: ssh-keygen -lf tr_fines_vps_ed25519.pub
bash /opt/tr-vps/bootstrap.sh check
```
Проверяет ОС, имя, IP, порт SSH, тип виртуализации и поддержку WireGuard, TCP к KGM:443 и GİB:443, TLS-рукопожатие с KGM с проверкой сертификата (без HTTP-запроса), DNS-серверы, наличие ключа. **Если TCP или TLS до KGM с этого IP не проходит, или WireGuard невозможен (OpenVZ/LXC без модуля) — стоп:** в течение 48 часов можно отказаться (возврат только на баланс Netlen).

## Шаг 2. Базовая защита
```bash
bash /opt/tr-vps/bootstrap.sh harden
```
- `apt full-upgrade` (без автоматической перезагрузки);
- SSH только по ключу (`PasswordAuthentication no`, `PermitRootLogin prohibit-password`); скрипт **отказывается**, если ключа с отпечатком `TR_SSH_KEY_FP` нет в `authorized_keys`. Если `sshd -t` не принимает конфиг, drop-in удаляется (прежний конфиг остаётся в силе). После шага открыть НОВУЮ сессию по ключу (`-o IdentitiesOnly=yes`), не закрывая текущую;
- ufw: входящие запрещены, кроме порта SSH (берётся из `sshd -T`, `limit`) и 51820/udp только с IP DE (`export TR_DE_IP=…` перед `harden`, в репозитории адреса нет);
- автообновления только security, без автоперезагрузки (перезагрузка — по согласованному окну; мониторинг напоминает);
- DNS: Quad9 + Google (Cloudflare не резолвит kgm.gov.tr с 21.12).

## Шаг 3. Туннель и прокси на TR
На DE (после «го», ничего не перезапускается): `umask 077; wg genkey | tee /etc/wireguard/wg-tr.key | wg pubkey` — получить публичный ключ DE.
```bash
bash /opt/tr-vps/bootstrap.sh egress <DE_PUBLIC_KEY>   # печатает публичный ключ TR
```
Ставит wg0 (10.60.0.2/30, пир только 10.60.0.1) и tinyproxy (`files/tinyproxy.conf`: слушает только 10.60.0.2, пускает только 10.60.0.1, `ConnectPort 443`, `FilterDefaultDeny Yes`, allowlist — одна строка KGM), правило ufw для 3128 только на wg0.

## Шаг 4. Сторона DE (отдельное «го»; turkeybot пока НЕ перезапускается)
```bash
# /etc/wireguard/wg-tr.conf из /home/leadradar/ai-lead-radar/deploy/tr-vps/files/de-wg-tr.conf.template
# (подставить ключи и <TR_IP>), 0600
systemctl enable --now wg-quick@wg-tr
wg show wg-tr                                  # рукопожатие есть
ip route | grep 10.60.0                        # только 10.60.0.0/30 dev wg-tr — других маршрутов не добавилось
```
Существующий `wg0` (DE↔GE) и маршруты не меняются: `AllowedIPs` пира TR — только 10.60.0.2/32.

Проверка маршрута до переключения бота (тот же разбор окружения, что у бота):
```bash
install -m 600 /home/leadradar/ai-lead-radar/deploy/tr-vps/files/turkeybot-kgm-proxy.env.example /etc/ai-lead-radar/turkeybot-kgm-proxy.env
systemd-run --quiet --wait --pipe --collect -p User=leadradar -p Group=leadradar \
  -p WorkingDirectory=/home/leadradar/ai-lead-radar \
  -p EnvironmentFile=/etc/ai-lead-radar/turkeybot-kgm-proxy.env \
  /home/leadradar/.venv/bin/python -m reader.turkey_bot.kgm.route --through-proxy
```
Ожидается: `proxy TCP 10.60.0.2:3128: OK`, `CONNECT webihlaltakip.kgm.gov.tr:443: OK, TLS TLSv1.3, certificate verified (no HTTP request sent)`, `allowlist: CONNECT example.com:443 refused (HTTP 403): OK`, `OK`. Номер и CAPTCHA не отправляются.

## Шаг 5. Переключение KGM на TR (отдельное «го», вне 17:45–18:45 UTC)
Требует кода из этой ветки на проде (маршрут `proxy` в `reader/turkey_bot/kgm/route.py`), см. [docs/tr-restore-1228.md](../../docs/tr-restore-1228.md), раздел «Развёртывание».
```bash
mv /etc/systemd/system/ai-lead-radar-turkeybot.service.d/kgm-relay.conf /root/turkeybot-kgm-relay.conf.disabled-$(date -u +%Y%m%dT%H%M%SZ)
install -m 644 /home/leadradar/ai-lead-radar/deploy/tr-vps/files/turkeybot-kgm-proxy.conf /etc/systemd/system/ai-lead-radar-turkeybot.service.d/kgm-proxy.conf
systemctl daemon-reload && systemctl restart ai-lead-radar-turkeybot
journalctl -u ai-lead-radar-turkeybot -n 30 | grep 'KGM: маршрут'   # «маршрут proxy через http://10.60.0.2:3128»
```
Затем одна контрольная проверка KGM тестовым номером владельца (только с «го», как 12.11). Первый плановый проход — 18:00 UTC; после него — отчёт по KGM (полные / partial / transport_error, Otoyol).

**Откат (≈1 минута):** **удалить** `kgm-proxy.conf` (обязательно: значения из `turkeybot-kgm-proxy.env` перекрывают `Environment=` любого drop-in, и с оставленным файлом бот останется на proxy), вернуть `kgm-relay.conf` из `/root/…disabled-…`, `daemon-reload`, рестарт turkeybot вне 17:45–18:45 UTC, в журнале — «маршрут relay». Туннель и прокси можно оставить: без drop-in бот их не использует.

## Шаг 6. Мониторинг на TR (отдельное «го»)
По [deploy/infra-monitor/DEPLOY.md](../infra-monitor/DEPLOY.md): `infra-monitor` здесь, зонды на DE, GE и на этом сервере (через 127.0.0.1), сторож на DE с `INFRA_WATCHDOG_PEER=<TR_IP>:22`, внешний dead-man (healthchecks.io, бесплатно). Платёж Netlen: раскомментировать блок `netlen` в `monitor.toml` с датой «оплачено до» (напоминания за 7, 3 и 1 день).

Контроль ресурсов: зонд TR следит за диском (25 ГБ), памятью (2 ГБ), нагрузкой, упавшими юнитами и «нужна перезагрузка»; у tinyproxy `MemoryMax=128M`, `MaxClients 20`.

## Резервные копии
- Конфигурация — в этом каталоге репозитория: сервер пересобирается `bootstrap.sh` за ~10 минут.
- Состояние: `backup-configs.sh` (таймер `tr-config-backup.timer`, ежедневно 02:30 UTC) — конфиги прокси, ufw, SSH, DNS, мониторинга и база состояния мониторинга (даты оплат после `/paid`). Без приватного ключа WireGuard и без токена бота. Хранится 14 копий в `/var/backups/tr-config/`.
- По желанию (отдельное «го»): DE раз в сутки забирает `latest.tar.gz` по ключу с forced command `cat /var/backups/tr-config/latest.tar.gz`.

Установка (на TR, скрипт уже лежит в `/opt/tr-vps` после шага 1): `chmod 755 /opt/tr-vps/backup-configs.sh; cp /opt/tr-vps/files/tr-config-backup.{service,timer} /etc/systemd/system/; systemctl daemon-reload; systemctl enable --now tr-config-backup.timer`.

## Полный откат сервера
1. На DE: удалить `kgm-proxy.conf` и вернуть `kgm-relay.conf` (см. шаг 5, проверить «маршрут relay» в журнале), `systemctl disable --now wg-quick@wg-tr`, удалить `/etc/wireguard/wg-tr.*` и `/etc/ai-lead-radar/turkeybot-kgm-proxy.env`.
2. Мониторинг: выключить сторож на DE (`systemctl disable --now infra-watchdog.timer`), удалить `infraprobe` на DE/GE.
3. Заказ Netlen: отменить в панели (возврат только в первые 48 часов и только на баланс).
