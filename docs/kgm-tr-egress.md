# KGM через турецкий сервер (маршрут `proxy`)

## Зачем
KGM (webihlaltakip.kgm.gov.tr, включая раздел Otoyol) не принимает соединения с Hetzner (DE) с 11.11.2026. С 12.11 KGM шёл через relay на грузинском сервере (docs/kgm-relay.md). С 21.12 relay не работает: резолвер GE (Cloudflare 1.1.1.1) отвечает SERVFAIL «EDE 22» на kgm.gov.tr, а 25–27.12 сервер GE был выключен за неуплату. Маршрут `proxy` выводит KGM через Netlen в Стамбуле (deploy/tr-vps/SETUP.md).

## Как работает
```
TURKEY_KGM_ROUTE=proxy
TURKEY_KGM_PROXY_URL=http://10.60.0.2:3128          # tinyproxy на TR, адрес WireGuard
TURKEY_KGM_PROXY_ALLOWED_NETWORK=10.60.0.0/30        # по умолчанию 10.60.0.0/24, только частная сеть
```
- `KgmSession`, OCR и парсер работают на DE, как при `direct`. У httpx-клиента задан `proxy=` и `trust_env=False`: переменные `HTTP(S)_PROXY`/`NO_PROXY` не могут ни подменить прокси, ни увести KGM мимо него.
- Через прокси идёт только `CONNECT webihlaltakip.kgm.gov.tr:443`. TLS — от DE до KGM, сертификат и имя проверяет DE. Имя KGM резолвит прокси (Quad9 + Google на TR).
- Прокси не видит номер, CAPTCHA и cookies. На TR нет кода бота и секретов, а `kgm_code` не нужно синхронизировать: `session.py`, `parser.py` и `models.py` не менялись, отпечаток остаётся `cb41d3f22a2e`, и relay на GE пригоден как резерв без обновления.
- Ошибка конфигурации (нет URL, имя вместо IP, https, адрес вне сети, публичная сеть) даёт одну ERROR-строку при старте. Дальше каждая проверка KGM завершается `transport_error`, GİB работает как обычно. Автоматического перехода на `direct` или `relay` нет, как и раньше: смена маршрута — решение человека.
- Недоступный прокси = `transport_error`: клиент видит «⚠️ KGM: последняя известная задолженность …, проверка ДД.ММ.ГГГГ» (или «задолженности не было»), итог «не определена / может быть неполной». Мониторинг (`tr-kgm`, `tr-kgm-transport`, `kgm-proxy-tr`) сообщает администратору.
- Лимиты не менялись: KGM по-прежнему 1.5 с между запросами сессии; GİB — 100 попыток в сутки и 10 с; Avrasya выключена (`TURKEY_AVRASYA_CHECKS` не задан), и в allowlist прокси её нет.

## Проверка без обращения к KGM
```bash
python -m reader.turkey_bot.kgm.route                 # маршрут + TCP до прокси
python -m reader.turkey_bot.kgm.route --through-proxy # + CONNECT до KGM:443 и TLS-рукопожатие с проверкой
                                                      #   сертификата (HTTP-запроса нет), + example.com:443
                                                      #   должен быть отклонён прокси (allowlist)
```
На проде — через `systemd-run` с `EnvironmentFile=/etc/ai-lead-radar/turkeybot-kgm-proxy.env` (deploy/tr-vps/SETUP.md, шаг 4).

## Переключение и откат
deploy/tr-vps/SETUP.md, шаг 5: drop-in `kgm-proxy.conf` вместо `kgm-relay.conf`, перезапуск только turkeybot вне 17:45–18:45 UTC. Drop-in сам задаёт `TURKEY_KGM_ROUTE=proxy`: если env-файла нет или он испорчен, бот пишет «маршрут proxy не настроен» и KGM отказывает закрыто, а не уходит на `direct`.

Откат — обратная замена drop-in, причём `kgm-proxy.conf` нужно **удалить**: значения из `EnvironmentFile=` перекрывают `Environment=` любого drop-in, и с оставленным файлом бот останется на proxy. Проверка — строка «KGM: маршрут relay …» в журнале.

## Avrasya (не сейчас)
Только после письменного разрешения ATAŞ и отдельного «го»: строка `^www\.avrasyatuneli\.com$` в allowlist прокси и такой же маршрут для клиента Avrasya (отдельный PR с тестами). Обходов CAPTCHA и ограничений нет.
