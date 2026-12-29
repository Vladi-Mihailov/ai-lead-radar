"""Демо «ФармМост | Тбилиси»: все экраны клиентского бота (RU / KA / EN) и
раздела админки — через настоящие PharmBridgeSurvey и PharmBridgeController.

Отдельная папка data/pharmbridge_demo/ (БД опроса и демо-БД Threads), только
СИНТЕТИЧЕСКИЕ данные, без Telegram, токенов, сети и AI. Повторный запуск
даёт те же экраны (данные наполняются один раз, «сейчас» фиксировано).

    python scripts/pharmbridge_demo.py                 # экраны → docs/threads/demo/
    python scripts/pharmbridge_demo.py --interactive   # клиентский сценарий в консоли
"""

import argparse
import asyncio
import importlib.util
import logging
import random
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.inviter_admin_bot import pharmbridge_callbacks as cb
from reader.inviter_admin_bot.conversation_state_repository import AdminBotConversationStateRepository
from reader.inviter_admin_bot.pharmbridge_controller import PharmBridgeController
from reader.pharmbridge import i18n
from reader.pharmbridge import storage as st
from reader.pharmbridge.config import Manager, load_pharmbridge_config
from reader.pharmbridge.factory import build_panel, build_survey
from reader.pharmbridge.notifier import PharmBridgeNotifier
from reader.pharmbridge.storage import PharmBridgeStore

DEMO_DIR = PROJECT_ROOT / "data" / "pharmbridge_demo"
OUT_DIR = PROJECT_ROOT / "docs" / "threads" / "demo"
NOW = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)       # 12:00 Тбилиси
MANAGER_A, MANAGER_B = 1001, 1002                              # не Telegram id: только в демо
STATE_SEEDED = "demo_seeded_v2"
DAYS = 30


def load_threads_demo():
    spec = importlib.util.spec_from_file_location("threads_demo", PROJECT_ROOT / "scripts" / "threads_demo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def demo_config(db: Path):
    cfg = load_pharmbridge_config(PROJECT_ROOT / "config" / "pharmbridge.yaml", root=PROJECT_ROOT)
    prod = cfg.resolve(cfg.db_file).resolve()
    if db.resolve() == prod:
        raise SystemExit("Отказ: это боевая БД «ФармМост». Демо пишет только в data/pharmbridge_demo/.")
    return replace(cfg, db_file=db, admin_panel_enabled=True, test_mode=True,
                   managers=(Manager(MANAGER_A, "Менеджер А"), Manager(MANAGER_B, "Менеджер Б")))


# ---------------- наполнение ----------------

DRUG_WEIGHTS = [("mounjaro", 6), ("ozempic", 5), ("saxenda", 3), ("keppra", 2), ("wegovy", 2), ("sedzharo", 1),
                ("tirzetta", 1), ("other", 1)]
QUESTION_WEIGHTS = [("availability", 4), ("delivery", 3), ("price", 2)]
LANG_WEIGHTS = [("ru", 6), ("ka", 3), ("en", 1)]


def _pick(rng, weighted):
    items, weights = zip(*weighted)
    return rng.choices(items, weights=weights, k=1)[0]


def seed_pharmbridge(store: PharmBridgeStore) -> bool:
    if store.get_state(STATE_SEEDED):
        return False
    rng = random.Random("pharmbridge-demo")
    tz = store.tz
    today = NOW.astimezone(tz).date()
    for offset in range(DAYS - 1, -1, -1):
        day = today - timedelta(days=offset)
        for _ in range(rng.randint(1, 6) + (2 if offset < 10 else 0)):
            at = datetime.combine(day, time(rng.randint(8, 22), rng.randint(0, 59)), tzinfo=tz)
            if at > NOW:
                continue
            store.add_survey(city="tbilisi", drug=_pick(rng, DRUG_WEIGHTS), question=_pick(rng, QUESTION_WEIGHTS),
                             at=at, lang=_pick(rng, LANG_WEIGHTS))
        if rng.random() < 0.3:
            store.add_survey(city="other", drug=None, question=None,
                             at=datetime.combine(day, time(10, 0), tzinfo=tz), lang="ru")
        if offset % 3 == 0 and offset:
            store.add_observation(day=day, drug=_pick(rng, DRUG_WEIGHTS[:5]),
                                  demand_type=rng.choice(st.DEMAND_TYPES), count=rng.choice((1, 2, 3, 5)),
                                  channel=rng.choice(st.CHANNELS), entered_by=rng.choice((MANAGER_A, MANAGER_B)),
                                  at=datetime.combine(day, time(19, 30), tzinfo=tz))
    # Обращения с разными статусами (контакты — заведомо тестовые).
    plan = [
        (9, "mounjaro", "delivery", "ru", [("take", MANAGER_A), ("status", st.ANSWERED), ("status", st.CLOSED)]),
        (8, "ozempic", "availability", "ka", [("take", MANAGER_B), ("status", st.ANSWERED), ("status", st.CLOSED)]),
        (7, "saxenda", "price", "ru", [("withdraw", None)]),
        (6, "keppra", "availability", "en", [("status", st.DECLINED)]),
        (4, "mounjaro", "availability", "ru", [("take", MANAGER_B), ("status", st.ANSWERED)]),
        (3, "wegovy", "delivery", "ka", [("take", MANAGER_A)]),
        (2, "ozempic", "price", "ru", [("take", MANAGER_B)]),
        (1, "mounjaro", "delivery", "en", []),
        (0, "sedzharo", "availability", "ru", []),
        (0, "ozempic", "delivery", "ka", []),
    ]
    for i, (days_ago, drug, question, lang, actions) in enumerate(plan, 1):
        at = NOW - timedelta(days=days_ago, hours=2 + i % 5)
        contact = f"@demo_client{i:02d}" if i % 2 else f"+995 555 000 0{i:02d}"
        cid = store.add_contact(drug=drug, question=question, contact=contact, consent_version="fm-draft-2026-12-28",
                                at=at, retention_days=30, lang=lang, cancel_hash="0" * 64)
        step_at = at
        for kind, value in actions:
            step_at += timedelta(hours=1)
            if kind == "take":
                store.assign(cid, value, by=value, at=step_at)
            elif kind == "status":
                manager = store.get_contact(cid).manager_id or MANAGER_A
                store.set_status(cid, value, by=manager, at=step_at)
            elif kind == "withdraw":
                store.withdraw(cid, "0" * 64, at=step_at)
    store.set_state(STATE_SEEDED, NOW.isoformat())
    return True


# ---------------- рендер ----------------

def render_client(reply) -> str:
    out = [reply.text]
    if reply.rows:
        out.append("")
        for row in reply.rows:
            out.append("  ".join(f"[{label}]" for label, _ in row))
    if reply.ignored:
        out.append("(всплывающая подсказка; сообщение не меняется)")
    return "\n".join(out)


def render_admin(reply) -> str:
    out = [reply.text]
    if reply.inline_rows:
        out.append("")
        for row in reply.inline_rows:
            out.append("  ".join(f"[{label}]" for label, _ in row))
    if reply.show_cancel_button:
        out.append("\n[Отмена]  (кнопка клавиатуры)")
    if reply.document:
        filename, content = reply.document
        out.append(f"\n📎 {filename} ({len(content)} байт)")
    return "\n".join(out)


def _data(reply, label):
    rows = getattr(reply, "rows", None) or getattr(reply, "inline_rows", None) or []
    for row in rows:
        for text, data in row:
            if text == label:
                return data
    raise SystemExit(f"нет кнопки {label!r}: {[t for r in rows for t, _ in r]}")


def client_screens(cfg) -> list[tuple[str, str]]:
    """Клиентский бот: полный путь на каждом языке + особые случаи. Своя
    временная БД — экраны не зависят от наполнения админки."""
    shots: list[tuple[str, str]] = []
    store = PharmBridgeStore(":memory:")
    flow = build_survey(cfg, store, clock=lambda: NOW)
    t = i18n.t

    def add(name, reply):
        shots.append((name, render_client(reply)))
        return reply

    chat = 1
    add("Старт (/start): выбор языка", flow.start(chat, username="demo_user"))
    for lang, flag in (("ru", "🇷🇺 Русский"), ("ka", "🇬🇪 ქართული"), ("en", "🇬🇧 English")):
        chat += 1
        label = {"ru": "RU", "ka": "KA", "en": "EN"}[lang]
        r = flow.start(chat, username="demo_user")
        r = add(f"{label} · 1. Приветствие и правила", flow.press(chat, _data(r, flag)))
        r = add(f"{label} · 2. Шаг 1 — город", flow.press(chat, _data(r, t("btn_start", lang))))
        r = add(f"{label} · 3. Шаг 2 — препарат", flow.press(chat, _data(r, t("btn_tbilisi", lang))))
        drug = i18n.drug_label("mounjaro", lang)
        r = add(f"{label} · 4. Шаг 3 — интерес", flow.press(chat, _data(r, drug)))
        r = add(f"{label} · 5. Ответ записан анонимно", flow.press(chat, _data(r, i18n.question_label("delivery", lang))))
        r = add(f"{label} · 6. Условия связи с оператором (отдельное согласие)",
                flow.press(chat, _data(r, t("btn_operator", lang))))
        r = add(f"{label} · 7. Контакт", flow.press(chat, _data(r, t("btn_agree", lang))))
        r = add(f"{label} · 8. Подтверждение", flow.press(chat, _data(r, t("btn_use_me", lang, username="@demo_user"))))
        r = add(f"{label} · 9. Заявка передана", flow.press(chat, _data(r, t("btn_send", lang))))
        if lang == "ru":
            add("RU · 10. «↩️ Отозвать заявку» — контакт стёрт", flow.press(chat, _data(r, t("btn_withdraw", lang))))
            add("RU · 11. Повторное нажатие «Отозвать»", flow.press(chat, _data(r, t("btn_withdraw", lang))))
    # Особые случаи (RU).
    chat += 1
    r = flow.start(chat, lang="ru")
    r = flow.press(chat, _data(r, t("btn_start", "ru")))
    add("Другой город — учтён только факт", flow.press(chat, _data(r, t("btn_other_city", "ru"))))
    chat += 1
    r = flow.start(chat, lang="ru")
    r = flow.press(chat, _data(r, t("btn_start", "ru")))
    old = _data(r, t("btn_tbilisi", "ru"))
    add("Текст вместо кнопки — не сохраняется", flow.text(chat, "у меня диабет, что посоветуете?"))
    add("Фото — не принимается", flow.media(chat))
    r = flow.press(chat, old)
    add("Повторное нажатие старой кнопки", flow.press(chat, old))
    r = flow.press(chat, _data(r, "Кеппра"))
    r = flow.press(chat, _data(r, i18n.question_label("price", "ru")))
    r = flow.press(chat, _data(r, t("btn_operator", "ru")))
    r = flow.press(chat, _data(r, t("btn_agree", "ru")))
    add("Контакт без @username в профиле", r)
    add("Неверный контакт — текст не сохраняется", flow.text(chat, "диабет, звоните вечером"))
    add("✖️ Отмена на шаге контакта", flow.text(chat, "отмена"))
    chat += 1
    r = flow.start(chat, lang="ru")
    r = flow.press(chat, _data(r, t("btn_start", "ru")))
    r = flow.press(chat, _data(r, t("btn_tbilisi", "ru")))
    add("✖️ Отмена до ответа — ничего не сохранено", flow.press(chat, _data(r, t("btn_cancel", "ru"))))
    chat += 1
    r = flow.start(chat, lang="en")
    r = flow.press(chat, _data(r, t("btn_start", "en")))
    r = flow.press(chat, _data(r, t("btn_tbilisi", "en")))
    r = flow.press(chat, _data(r, "Ozempic"))
    r = flow.press(chat, _data(r, i18n.question_label("availability", "en")))
    r = flow.press(chat, _data(r, t("btn_operator", "en")))
    add("EN · «No, thanks» — only the anonymous answer is kept", flow.press(chat, _data(r, t("btn_decline", "en"))))
    add("/help (RU)", flow.help(999))
    limited = build_survey(replace(cfg, max_surveys_per_chat_per_day=1), store, clock=lambda: NOW)
    r = limited.start(chat + 1, lang="ru")
    r = limited.press(chat + 1, _data(r, t("btn_start", "ru")))
    limited.press(chat + 1, _data(r, t("btn_other_city", "ru")))
    add("Дневной лимит ответов из одного чата", limited.start(chat + 1))
    store.close()
    return shots


def admin_screens(cfg, store, closables_out, threads_cfg, no_access_cfg) -> list[tuple[str, str]]:
    shots: list[tuple[str, str]] = []
    panel, closables = build_panel(cfg, store=store, clock=lambda: NOW, threads_cfg=threads_cfg)
    closables_out.extend(closables)
    states = AdminBotConversationStateRepository(":memory:")
    trusted = {MANAGER_A, MANAGER_B}
    ctl = PharmBridgeController(panel, states, is_trusted=lambda u: u in trusted)

    def press(data, user=MANAGER_A):
        return ctl.handle_callback(data, chat_id=user, telegram_user_id=user)

    def add(name, reply):
        shots.append((name, render_admin(reply)))
        return reply

    from reader.inviter_admin_bot import texts as admin_texts
    from reader.inviter_admin_bot.dm_campaign_texts import DM_CAMPAIGNS_LABEL
    menu = [
        [admin_texts.CAMPAIGNS_LABEL, DM_CAMPAIGNS_LABEL], [admin_texts.ACCOUNTS_LABEL, admin_texts.ADD_ACCOUNT_LABEL],
        [admin_texts.STATUS_LABEL, admin_texts.SYNC_LABEL], ["💊 Медицина | Тбилиси"], [panel.title],
        [admin_texts.HELP_LABEL],
    ]
    shots.append(("Главное меню админ-бота (кнопка раздела — внизу)",
                  "\n".join("  ".join(f"[{x}]" for x in row) for row in menu)))
    add("Раздел «ФармМост»", ctl.handle_text(panel.title, chat_id=MANAGER_A, telegram_user_id=MANAGER_A))
    add("📊 Спрос по источникам — день", press(cb.view(cb.VIEW_SUMMARY, "d")))
    add("📊 Спрос по источникам — неделя", press(cb.view(cb.VIEW_SUMMARY, "w")))
    add("📊 Спрос по источникам — месяц", press(cb.view(cb.VIEW_SUMMARY, "m")))
    add("📅 Свой период — запрос дат", press(cb.view(cb.VIEW_SUMMARY, "c")))
    state = states.get(MANAGER_A)
    add("📅 Свой период — 01.12–15.12.2026",
        ctl.handle_state_input(state, "01.12.2026-15.12.2026", chat_id=MANAGER_A, telegram_user_id=MANAGER_A))
    add("🏆 Рейтинг препаратов — неделя", press(cb.view(cb.VIEW_RATING, "w")))
    add("🏆 Рейтинг препаратов — месяц", press(cb.view(cb.VIEW_RATING, "m")))
    add("📈 Динамика — день", press(cb.view(cb.VIEW_DYNAMICS, "d")))
    add("📈 Динамика — неделя", press(cb.view(cb.VIEW_DYNAMICS, "w")))
    add("📈 Динамика — месяц", press(cb.view(cb.VIEW_DYNAMICS, "m")))
    add("📥 Очередь — новые", press(cb.queue("n")))
    add("📥 Очередь — активные", press(cb.queue("a")))
    add("📥 Очередь — мои (Менеджер А)", press(cb.queue("m")))
    add("📥 Очередь — все", press(cb.queue("x")))
    newest = store.contacts(limit=1, statuses=(st.NEW,))[0].id
    add("📇 Карточка новой заявки (контакт скрыт)", press(cb.card(newest)))
    add("📇 «🙋 Взять себе» — контакт виден ответственному", press(cb.take(newest)))
    add("📇 Та же заявка глазами другого менеджера", press(cb.card(newest), MANAGER_B))
    add("👤 Назначить ответственного", press(cb.assign_menu(newest)))
    add("👤 Назначен Менеджер Б", press(cb.assign(newest, MANAGER_B)))
    add("💬 Статус «Ответили» (действует Менеджер Б)", press(cb.status(newest, st.ANSWERED), MANAGER_B))
    add("🗂 Закрыта — контакт стёрт", press(cb.status(newest, st.CLOSED), MANAGER_B))
    withdrawn = next(c.id for c in store.contacts(limit=50) if c.status == st.WITHDRAWN)
    add("📇 Заявка, отозванная клиентом", press(cb.card(withdrawn)))
    r = add("✍️ Ручное наблюдение — шаг 1 (препарат)", press(cb.manual()))
    r = add("✍️ Шаг 2 — тип спроса", press(_data(r, "Оземпик")))
    r = add("✍️ Шаг 3 — сколько", press(_data(r, "Доставка")))
    r = add("✍️ Шаг 4 — где замечено", press(_data(r, "2")))
    r = add("✍️ Шаг 5 — дата", press(_data(r, "Threads вручную")))
    r = add("✍️ Подтверждение", press(_data(r, "Сегодня")))
    save = _data(r, "💾 Сохранить")
    add("✍️ Сохранено", press(save))
    add("✍️ Повторное нажатие «Сохранить»", press(save))
    add("✍️ «✏️ Другое число»", press(cb.manual_count("keppra", "price")))
    states.clear(MANAGER_A)
    add("📋 Мои записи", press(cb.manual_list()))
    add("📡 Источники данных", press(cb.view(cb.VIEW_SOURCES)))
    add("⚙️ Настройки", press(cb.view(cb.VIEW_SETTINGS)))
    excel = add("📤 Выгрузить Excel — месяц", press(cb.view(cb.VIEW_EXCEL, "m")))
    (DEMO_DIR / "pharmbridge_30d.xlsx").write_bytes(excel.document[1])
    add("Посторонний пользователь", ctl.handle_callback(cb.home(), chat_id=5, telegram_user_id=5))

    # Уведомление менеджеру о новом обращении (без контакта) — во временной
    # копии, чтобы не менять демо-БД.
    with tempfile.TemporaryDirectory() as tmp:
        side = PharmBridgeStore(Path(tmp) / "n.db", timezone_name=cfg.timezone)
        sent = []

        async def send(recipient, reply):
            sent.append(reply)

        notifier = PharmBridgeNotifier(side, send, [MANAGER_A], title=panel.title, drug_name=panel.drug_name,
                                       card_callback=cb.card, clock=lambda: NOW)
        asyncio.run(notifier.check_once())
        side.add_contact(drug="saxenda", question="delivery", contact="@demo_client99", consent_version="v",
                         at=NOW, retention_days=30, lang="ka")
        asyncio.run(notifier.check_once())
        side.close()
    shots.append(("🔔 Уведомление менеджеру о новом обращении", render_admin(sent[-1])))

    # Threads без доступа (временная БД, не демо): источник скрыт.
    with tempfile.TemporaryDirectory() as tmp:
        tcfg = replace(no_access_cfg, storage=replace(no_access_cfg.storage, db_file=Path(tmp) / "t.db"))
        p2, c2 = build_panel(cfg, store=store, clock=lambda: NOW, threads_cfg=tcfg)
        ctl2 = PharmBridgeController(p2, AdminBotConversationStateRepository(":memory:"), is_trusted=lambda u: True)
        shots.append(("📊 Сводка, когда у Threads нет доступа (⛔)", render_admin(
            ctl2.handle_callback(cb.view(cb.VIEW_SUMMARY, "w"), chat_id=1, telegram_user_id=1))))
        shots.append(("🏆 Рейтинг, когда у Threads нет доступа (⛔)", render_admin(
            ctl2.handle_callback(cb.view(cb.VIEW_RATING, "w"), chat_id=1, telegram_user_id=1))))
        for c in c2:
            c.close()
    return shots


def write_md(path: Path, title: str, intro: list[str], shots: list[tuple[str, str]]) -> None:
    body = [f"# {title}", ""] + intro + [""]
    for name, text in shots:
        body += [f"## {name}", "", "```", text, "```", ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(body), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--interactive", action="store_true", help="клиентский сценарий в консоли")
    parser.add_argument("--reset", action="store_true", help="пересоздать демо-БД")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    cfg = demo_config(DEMO_DIR / "pharmbridge.db")
    if args.interactive:
        from reader.pharmbridge_bot.main import run_console
        run_console(cfg, DEMO_DIR / "console.db")
        return
    if args.reset:
        for name in ("pharmbridge.db", "threads_demo.db"):
            for suffix in ("", "-wal", "-shm"):
                Path(str(DEMO_DIR / name) + suffix).unlink(missing_ok=True)

    td = load_threads_demo()
    threads_db = DEMO_DIR / "threads_demo.db"
    tcfg = td.demo_config(threads_db)
    # Своя демо-БД Threads (не data/threads_monitor.db и не data/threads_demo/).
    tcfg = replace(tcfg, storage=replace(tcfg.storage, db_file=threads_db))
    repo = td.open_demo_repo(tcfg, threads_db, reset=False)
    try:
        asyncio.run(td.seed(tcfg, repo, NOW))
    finally:
        repo.close()

    store = PharmBridgeStore(cfg.db_file, timezone_name=cfg.timezone)
    closables: list = []
    try:
        seed_pharmbridge(store)
        client = client_screens(cfg)
        admin = admin_screens(cfg, store, closables, tcfg, tcfg)
    finally:
        for c in closables:
            c.close()
        store.close()

    local = NOW.astimezone(store.tz)
    common = [
        "Сгенерировано `scripts/pharmbridge_demo.py` через настоящие классы бота и админки.",
        "Данные СИНТЕТИЧЕСКИЕ, без Telegram, токенов, сети и AI; контакты заведомо тестовые.",
        f"«Сейчас» в демо: {local:%d.%m.%Y %H:%M} (Тбилиси). Кнопки показаны в квадратных скобках.",
    ]
    write_md(OUT_DIR / "pharmbridge_bot.md", "Демо: клиентский бот «ФармМост | Тбилиси» (RU / KA / EN)",
             common + ["", "Грузинский и английский — перевод разработчика, до запуска нужна вычитка носителем; "
                       "условия и согласие — черновик для юриста."], client)
    write_md(OUT_DIR / "pharmbridge_admin.md", "Демо: раздел «🌉 ФармМост | Тбилиси» в админ-боте",
             common + ["", "Источник «Threads API» — отдельная демо-БД мониторинга с синтетическими публикациями "
                       "(режим «🧪 демо»); в конце — как раздел выглядит без доступа к Threads.",
                       "Менеджеры «А» и «Б» — демо-пользователи, не Telegram id."], admin)
    print(f"Клиентских экранов: {len(client)}, экранов админки: {len(admin)}")
    print(f"{OUT_DIR / 'pharmbridge_bot.md'}\n{OUT_DIR / 'pharmbridge_admin.md'}\n{DEMO_DIR / 'pharmbridge_30d.xlsx'}")


if __name__ == "__main__":
    main()
