"""MATCH_ALL для кампании Армении (все авторы источника, без ключевых слов)
и автосбор пула лидов (reader/inviter/pool_refresher.py).

Всё — на временных SQLite-файлах и фейковых Telegram-клиентах: ни одного
реального подключения к Telegram, ни одного реального приглашения."""

import asyncio
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl.types import User

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from reader.inviter import manage  # noqa: E402
from reader.inviter.lead_pool import (  # noqa: E402
    LEAD_STATUS_BOT,
    LEAD_STATUS_DELETED,
    LEAD_STATUS_NEW,
    LEAD_STATUS_SERVICE,
    MATCH_ALL_KEYWORD,
    MATCH_RULE_ALL,
    MATCH_RULE_RU_INSURANCE,
    CampaignLeadRepository,
    import_scan,
    inviter_account_user_ids,
    known_campaign_user_ids,
    load_checkpoints,
    scan_campaign_sources,
    summarize_scan,
)
from reader.inviter.pool_refresher import (  # noqa: E402
    PRIMARY_IMPORT_MISSING,
    SESSION_NOT_AUTHORIZED,
    LeadPoolAutoRefresher,
)
from reader.inviter.repository import (  # noqa: E402
    InviteCampaignRepository,
    TelegramAccountRepository,
    UserCampaignInviteRepository,
)
from reader.inviter.runtime_state_repository import InviterRuntimeStateRepository  # noqa: E402
from reader.inviter.worker import InviterWorker  # noqa: E402
from reader.inviter_admin_bot import texts  # noqa: E402
from reader.inviter_admin_bot.models import CampaignStats  # noqa: E402
from reader.users.repository import UserRepository  # noqa: E402
from test_inviter_candidates import _seed_user, _setup_db  # noqa: E402
from test_inviter_multi_campaign import (  # noqa: E402
    _Bot,
    _FakeHistoryClient,
    _ScanClient,
    _create_campaigns,
    _msg,
    _user,
)

_NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
_OWN_ACCOUNT_TG_ID = 9001


def _service_msg(message_id, sender):
    """MessageService у Telethon — непустой .action (вступил/закрепил...)."""
    msg = _msg(message_id, "", sender)
    msg.action = SimpleNamespace(kind="chat_add_user")
    return msg


def _match_all_history():
    anna, hayk, media = _user(201), _user(202, username=None), _user(203)
    support = User(id=204, access_hash=2040, username="tg_support", first_name="Support", support=True)
    telegram = User(id=777000, access_hash=1, first_name="Telegram")
    own, joiner = _user(_OWN_ACCOUNT_TG_ID), _user(206)
    return [
        _msg(1, "Привет всем", anna),
        _msg(2, "Բարև ձեզ", hayk),  # армянский — тоже автор
        _msg(3, "", media),  # фото без подписи
        _msg(4, None, media),  # стикер: raw_text None
        _msg(5, "ещё одно сообщение", anna),
        _msg(6, "Страна красивая", _user(207, bot=True)),
        _msg(7, "...", _user(208, deleted=True)),
        _msg(8, "служба поддержки", support),
        _msg(9, "Login code", telegram),
        _msg(10, "реклама", own),
        _msg(11, "пост от имени канала", None),
        _service_msg(12, joiner),  # только вступил — не автор
    ]


def _armenia(db_path, *, rule=MATCH_RULE_ALL, enabled=True):
    repo = InviteCampaignRepository(db_path)
    try:
        am = repo.get_by_slug("am_insurance_sadakhlo")
        return repo.update(am.id, match_rule=rule, enabled=enabled)
    finally:
        repo.close()


def _georgia(db_path):
    repo = InviteCampaignRepository(db_path)
    try:
        return repo.get_by_slug("ge_insurance")
    finally:
        repo.close()


def _scan_import(db_path, campaign, client, *, excluded=frozenset(), now=_NOW):
    leads = CampaignLeadRepository(db_path)
    users = UserRepository(db_path)
    try:
        result = asyncio.run(scan_campaign_sources(client, campaign, load_checkpoints(leads, campaign)))
        outcome = import_scan(result, leads, users, now=now, excluded_user_ids=excluded)
        return result, outcome
    finally:
        leads.close()
        users.close()


def _statuses(db_path, campaign_id):
    leads = CampaignLeadRepository(db_path)
    try:
        return {lead.user_id: lead.status for lead in leads.list(campaign_id)}
    finally:
        leads.close()


def _candidate_ids(db_path, campaign_id):
    invites = UserCampaignInviteRepository(db_path)
    try:
        return {c.user_id for c in invites.select_candidates(campaign_id, limit=1000)}
    finally:
        invites.close()


def _invite_rows(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT id, user_id, campaign_id, status, error FROM user_campaign_invites ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


@pytest.fixture
def db(tmp_path):
    db_path = _setup_db(tmp_path)
    _create_campaigns(db_path, ge_enabled=True, am_enabled=True)
    return db_path


# ---- MATCH_ALL: кто становится лидом ----


def test_match_all_takes_every_author_once_regardless_of_text_and_language(db):
    am = _armenia(db)
    result, outcome = _scan_import(db, am, _FakeHistoryClient(_match_all_history()))

    # 201 (2 сообщения) — один лид; 202 — армянский; 203 — медиа без текста.
    assert set(result.observations) == {201, 202, 203, 204, 777000, _OWN_ACCOUNT_TG_ID, 207, 208}
    assert len(result.observations[201].message_ids) == 2
    assert len(result.observations[203].message_ids) == 2
    assert result.sources[0].non_user_matches == 1  # пост от имени канала
    assert result.service_messages == 1  # вступление 206 — не автор
    assert 206 not in result.observations
    # Новые пригодные (status='new'): 201, 202, 203 и 9001 (здесь не исключён
    # как свой аккаунт) — без ботов/удалённых/служебных.
    assert outcome.new_leads == 4
    leads = CampaignLeadRepository(db)
    try:
        assert {lead.matched_keyword for lead in leads.list(am.id)} == {MATCH_ALL_KEYWORD}
    finally:
        leads.close()


def test_match_all_excludes_bots_deleted_service_and_own_accounts(db):
    am = _armenia(db)
    _scan_import(db, am, _FakeHistoryClient(_match_all_history()), excluded=frozenset({_OWN_ACCOUNT_TG_ID}))

    statuses = _statuses(db, am.id)
    assert {uid for uid, s in statuses.items() if s == LEAD_STATUS_NEW} == {201, 202, 203}
    assert statuses[207] == LEAD_STATUS_BOT
    assert statuses[208] == LEAD_STATUS_DELETED
    assert statuses[204] == statuses[777000] == statuses[_OWN_ACCOUNT_TG_ID] == LEAD_STATUS_SERVICE
    # 202 без username — кандидат через своё сообщение в источнике.
    assert _candidate_ids(db, am.id) == {201, 202, 203}


def test_inviter_account_user_ids_reads_own_accounts(db):
    repo = TelegramAccountRepository(db)
    try:
        repo.create(name="@own", phone="+1", session_name="own", session_path="own",
                    telegram_user_id=_OWN_ACCOUNT_TG_ID)
        repo.create(name="tg_new", phone="+2", session_name="new", session_path="new")
    finally:
        repo.close()
    assert inviter_account_user_ids(db) == frozenset({_OWN_ACCOUNT_TG_ID})


def test_dry_run_summary_reports_service_and_does_not_write(db):
    am = _armenia(db)
    client = _FakeHistoryClient(_match_all_history())
    leads = CampaignLeadRepository(db)
    try:
        result = asyncio.run(scan_campaign_sources(client, am, load_checkpoints(leads, am)))
        summary = summarize_scan(
            result, known_user_ids=known_campaign_user_ids(db, am.id),
            excluded_user_ids=frozenset({_OWN_ACCOUNT_TG_ID}),
        )
        assert leads.list(am.id) == []
    finally:
        leads.close()
    assert (summary.eligible, summary.eligible_without_username) == (2, 1)
    assert (summary.bots, summary.deleted, summary.service_accounts, summary.service_messages) == (1, 1, 3, 1)


# ---- checkpoint: история один раз, дальше только новое ----


def test_switch_to_match_all_rescans_history_once_then_only_new_messages(db):
    am = _armenia(db, rule=MATCH_RULE_RU_INSURANCE)
    history = _match_all_history() + [_msg(13, "нужна страховка", _user(301))]
    _scan_import(db, am, _FakeHistoryClient(history))
    assert set(_statuses(db, am.id)) == {301}  # только совпавший по слову

    am = _armenia(db, rule=MATCH_RULE_ALL)
    leads = CampaignLeadRepository(db)
    try:
        assert load_checkpoints(leads, am) == {}  # checkpoint по словам не доверяем
    finally:
        leads.close()
    first = _FakeHistoryClient(history)
    _, outcome = _scan_import(db, am, first)
    assert first.iter_calls[0]["min_id"] == 0
    assert outcome.new_leads == 4 and 301 in _statuses(db, am.id)

    second = _FakeHistoryClient(history + [_msg(14, "👍", _user(302))])
    _, outcome = _scan_import(db, am, second)
    assert second.iter_calls[0]["min_id"] == 13
    assert outcome.new_leads == 1

    leads = CampaignLeadRepository(db)
    try:
        assert [cp.match_rule for cp in leads.list_checkpoints(am.id)] == [MATCH_RULE_ALL]
    finally:
        leads.close()


def test_keyword_rule_keeps_using_legacy_checkpoint(db):
    am = _armenia(db, rule=MATCH_RULE_RU_INSURANCE)
    leads = CampaignLeadRepository(db)
    try:
        # Checkpoint, записанный до появления колонки match_rule (NULL).
        leads.save_checkpoint(am.id, -1001555971043, source_ref="@sadahlo", last_message_id=5,
                              messages_scanned=5, at=_NOW)
        assert load_checkpoints(leads, am) == {"@sadahlo": 5}
    finally:
        leads.close()


def test_scan_state_table_migrates_additively(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE campaign_lead_scan_state (campaign_id INTEGER NOT NULL, source_chat_id INTEGER NOT NULL, "
        "source_ref TEXT, last_message_id INTEGER NOT NULL DEFAULT 0, messages_scanned INTEGER NOT NULL DEFAULT 0, "
        "last_scan_at TIMESTAMP, PRIMARY KEY (campaign_id, source_chat_id))"
    )
    conn.execute("INSERT INTO campaign_lead_scan_state VALUES (2, -100, '@sadahlo', 80232, 48426, NULL)")
    conn.commit()
    conn.close()

    leads = CampaignLeadRepository(db_path)
    try:
        [cp] = leads.list_checkpoints(2)
    finally:
        leads.close()
    assert (cp.last_message_id, cp.messages_scanned, cp.match_rule) == (80232, 48426, None)


# ---- история приглашений и Грузия не меняются ----


def test_existing_invite_results_are_kept_and_processed_users_not_reselected(db):
    am = _armenia(db, rule=MATCH_RULE_RU_INSURANCE)
    history = _match_all_history() + [_msg(13, "страховка?", _user(201))]
    _scan_import(db, am, _FakeHistoryClient(history))
    invites = UserCampaignInviteRepository(db)
    try:
        invites.create(user_id=201, campaign_id=am.id, status="pending")
    finally:
        invites.close()
    before = _invite_rows(db)

    am = _armenia(db, rule=MATCH_RULE_ALL)
    _scan_import(db, am, _FakeHistoryClient(history))

    assert _invite_rows(db) == before
    assert 201 not in _candidate_ids(db, am.id)
    assert {202, 203} <= _candidate_ids(db, am.id)


def test_georgia_candidates_and_users_rows_unchanged_by_armenia_match_all(db):
    ge = _georgia(db)
    _seed_user(db, 201, keywords=["страх"], access_hash=1, username="anna_old",
               last_seen_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    _seed_user(db, 900, keywords=["страх"], access_hash=2)
    conn = sqlite3.connect(db)
    users_before = conn.execute("SELECT * FROM users WHERE user_id IN (201, 900) ORDER BY user_id").fetchall()
    conn.close()
    ge_before = _candidate_ids(db, ge.id)

    _scan_import(db, _armenia(db), _FakeHistoryClient(_match_all_history()))

    conn = sqlite3.connect(db)
    users_after = conn.execute("SELECT * FROM users WHERE user_id IN (201, 900) ORDER BY user_id").fetchall()
    conn.close()
    assert users_after == users_before
    assert _candidate_ids(db, ge.id) == ge_before == {201, 900}
    assert ge.match_rule is None and ge.source_chats == ()


# ---- автосбор ----


class _Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class _CountingFactory:
    def __init__(self, client):
        self.client = client
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.client


class _UnauthorizedClient(_ScanClient):
    async def is_user_authorized(self):
        return False


class _FailingClient(_ScanClient):
    async def iter_messages(self, entity, *, min_id=0, reverse=False):
        raise ConnectionError("network down")
        yield  # pragma: no cover


def _refresher(db_path, factory, clock, *, interval=3600):
    campaigns = InviteCampaignRepository(db_path)
    return campaigns, LeadPoolAutoRefresher(
        campaigns, db_path=db_path, client_factory=factory, interval_seconds=interval, clock=clock,
    )


def _refresh_state(db_path, campaign_id):
    leads = CampaignLeadRepository(db_path)
    try:
        return leads.get_refresh_state(campaign_id)
    finally:
        leads.close()


def test_auto_refresh_adds_new_authors_and_respects_interval_across_restarts(db):
    am = _armenia(db)
    history = _match_all_history()
    _scan_import(db, am, _FakeHistoryClient(history))  # первичный импорт (явный)

    client = _ScanClient(history + [_msg(13, "Кто едет в Ереван?", _user(401))])
    factory, clock = _CountingFactory(client), _Clock(_NOW)
    campaigns, refresher = _refresher(db, factory, clock)
    try:
        assert asyncio.run(refresher.maybe_refresh()) == [am.id]  # Грузия (без пула) не трогается
        assert client.iter_calls[0]["min_id"] == 12
        clock.now = _NOW + timedelta(minutes=30)
        asyncio.run(refresher.maybe_refresh())
    finally:
        refresher.close()
        campaigns.close()
    assert factory.calls == 1  # в пределах интервала — не дочитывает

    state = _refresh_state(db, am.id)
    assert (state.last_new_leads, state.last_messages_scanned, state.last_error) == (1, 1, None)
    assert state.last_new_lead_at == _NOW
    assert 401 in _candidate_ids(db, am.id)
    assert _invite_rows(db) == []  # ни одного приглашения

    # "Перезапуск": новый экземпляр видит время попытки из БД.
    factory2 = _CountingFactory(_ScanClient(history))
    campaigns, refresher = _refresher(db, factory2, _Clock(_NOW + timedelta(minutes=40)))
    try:
        asyncio.run(refresher.maybe_refresh())
    finally:
        refresher.close()
        campaigns.close()
    assert factory2.calls == 0


def test_auto_refresh_without_new_messages_keeps_last_new_author_time(db):
    am = _armenia(db)
    history = _match_all_history()
    _scan_import(db, am, _FakeHistoryClient(history))
    clock = _Clock(_NOW)
    campaigns, refresher = _refresher(db, _CountingFactory(_ScanClient(history + [_msg(13, "?", _user(401))])), clock)
    try:
        asyncio.run(refresher.maybe_refresh())
    finally:
        refresher.close()
        campaigns.close()
    clock.now = _NOW + timedelta(hours=2)
    campaigns, refresher = _refresher(db, _CountingFactory(_ScanClient(history + [_msg(13, "?", _user(401))])), clock)
    try:
        asyncio.run(refresher.maybe_refresh())
    finally:
        refresher.close()
        campaigns.close()

    state = _refresh_state(db, am.id)
    assert (state.last_messages_scanned, state.last_new_leads) == (0, 0)
    assert state.last_new_lead_at == _NOW
    assert state.last_success_at == _NOW + timedelta(hours=2)


def test_auto_refresh_skips_disabled_and_non_pool_campaigns(db):
    _armenia(db, enabled=False)
    factory = _CountingFactory(_ScanClient(_match_all_history()))
    campaigns, refresher = _refresher(db, factory, _Clock(_NOW))
    try:
        assert asyncio.run(refresher.maybe_refresh()) == []
    finally:
        refresher.close()
        campaigns.close()
    assert factory.calls == 0


def test_auto_refresh_never_does_the_primary_import_itself(db):
    am = _armenia(db)
    factory = _CountingFactory(_ScanClient(_match_all_history()))
    campaigns, refresher = _refresher(db, factory, _Clock(_NOW))
    try:
        asyncio.run(refresher.maybe_refresh())
    finally:
        refresher.close()
        campaigns.close()
    assert factory.calls == 0
    assert _statuses(db, am.id) == {}
    assert _refresh_state(db, am.id).last_error == PRIMARY_IMPORT_MISSING


@pytest.mark.parametrize("client_cls, expected", [
    (_UnauthorizedClient, SESSION_NOT_AUTHORIZED),
    (_FailingClient, "ConnectionError: network down"),
])
def test_auto_refresh_failure_is_recorded_and_previous_success_kept(db, client_cls, expected):
    am = _armenia(db)
    history = _match_all_history()
    _scan_import(db, am, _FakeHistoryClient(history))
    leads = CampaignLeadRepository(db)
    try:
        leads.record_refresh_success(am.id, at=_NOW - timedelta(hours=5), messages_scanned=3, new_leads=2,
                                     source_message_at=None)
    finally:
        leads.close()

    campaigns, refresher = _refresher(db, _CountingFactory(client_cls(history)), _Clock(_NOW))
    try:
        asyncio.run(refresher.maybe_refresh())
    finally:
        refresher.close()
        campaigns.close()

    state = _refresh_state(db, am.id)
    assert state.last_error == expected
    assert state.last_success_at == _NOW - timedelta(hours=5)
    assert state.last_attempt_at == _NOW


class _RecordingService:
    def __init__(self):
        self.calls = []

    async def run_one_worker_attempt(self, campaign, account, *, hourly_limit):
        self.calls.append((campaign.id, account.id))


class _ExplodingRefresher:
    def __init__(self):
        self.calls = 0

    async def maybe_refresh(self):
        self.calls += 1
        raise RuntimeError("boom")


def _worker(db_path, service, refresher, runtime=None):
    campaigns = InviteCampaignRepository(db_path)
    accounts = TelegramAccountRepository(db_path)
    accounts.create(name="acc1", phone="+1", session_name="acc1", session_path="acc1",
                    can_invite_to_groups=True)
    worker = InviterWorker(
        service, campaigns, accounts, invitations_per_account_per_hour=2, poll_interval_seconds=600,
        shutdown_event=asyncio.Event(), runtime_state_repository=runtime, pool_refresher=refresher,
    )
    return worker, campaigns, accounts


def test_worker_refresh_failure_never_blocks_invite_tick(db):
    service, refresher = _RecordingService(), _ExplodingRefresher()
    worker, campaigns, accounts = _worker(db, service, refresher)
    try:
        asyncio.run(worker.run_one_tick())
    finally:
        campaigns.close()
        accounts.close()
    assert refresher.calls == 1
    assert len(service.calls) == 1


def test_worker_keeps_collecting_during_global_pause_without_inviting(db):
    runtime = InviterRuntimeStateRepository(db)
    runtime.set_enabled(False)
    service, refresher = _RecordingService(), _ExplodingRefresher()
    worker, campaigns, accounts = _worker(db, service, refresher, runtime=runtime)
    try:
        asyncio.run(worker.run_one_tick())
    finally:
        campaigns.close()
        accounts.close()
        runtime.close()
    assert refresher.calls == 1
    assert service.calls == []


# ---- админ-бот: причина в статистике ----


def _stats(**overrides):
    base = dict(
        campaign_id=2, label="🇦🇲 Армения — Садахло", enabled=True, keyword="страх", target_chat="@osagoarmen",
        source="@sadahlo", has_pool=True, leads_found=10, awaiting=0, sent_pending=0, joined=0, not_joined=0,
        invalid=0, failed=0, without_username=0, match_rule=MATCH_RULE_ALL, refresh_interval_seconds=3600,
        as_of=_NOW,
    )
    base.update(overrides)
    return CampaignStats(**base)


def _state(**overrides):
    from reader.inviter.lead_pool import RefreshState

    base = dict(campaign_id=2, last_attempt_at=_NOW, last_success_at=_NOW, last_error=None,
                last_messages_scanned=0, last_new_leads=0, last_new_lead_at=None, last_source_message_at=None)
    base.update(overrides)
    return RefreshState(**base)


@pytest.mark.parametrize("stats, fragment", [
    (_stats(refresh=_state(last_error="ConnectionError: x")), "автосбор не выполнен"),
    (_stats(has_primary_import=False, refresh=None), "первичный импорт пула не выполнен"),
    (_stats(refresh=None), "автосбор ещё не выполнялся"),
    (_stats(refresh=_state(last_success_at=_NOW - timedelta(hours=4))), "проверьте worker"),
    (_stats(refresh=_state(last_source_message_at=_NOW - timedelta(days=3))), "в источнике нет новых сообщений"),
    (_stats(refresh=_state(last_messages_scanned=5)), "все лиды пула уже обработаны"),
])
def test_pool_stall_reason(stats, fragment):
    assert fragment in texts.pool_stall_reason(stats)


def test_no_stall_reason_when_candidates_wait_and_refresh_is_fresh():
    assert texts.pool_stall_reason(_stats(awaiting=5, refresh=_state(last_new_leads=2))) is None
    assert texts.pool_stall_reason(_stats(has_pool=False, refresh=None)) is None


def test_campaign_stats_text_shows_match_all_and_auto_refresh(db):
    from reader.inviter_admin_bot.service import InviterAdminService

    am = _armenia(db)
    _scan_import(db, am, _FakeHistoryClient(_match_all_history()), excluded=frozenset({_OWN_ACCOUNT_TG_ID}))
    accounts, campaigns = TelegramAccountRepository(db), InviteCampaignRepository(db)
    invites, runtime = UserCampaignInviteRepository(db), InviterRuntimeStateRepository(db)
    leads = CampaignLeadRepository(db)
    service = InviterAdminService(accounts, campaigns, invites, runtime, db_path=db, lead_repository=leads,
                                  pool_refresh_interval_seconds=3600)
    try:
        stats = service.campaign_stats(am.id)
        ge_stats = service.campaign_stats(_georgia(db).id)
    finally:
        for repo in (accounts, campaigns, invites, runtime, leads):
            repo.close()

    text = texts.format_campaign_stats(stats)
    assert f"Фильтр: {texts.MATCH_ALL_FILTER_LABEL}" in text
    assert "Автосбор: каждые 60 мин" in text
    assert "Последний автосбор:" not in text  # import_scan сам по себе не пишет состояние
    assert stats.pool_service == 3 and "служебные аккаунты: 3" in text
    assert "Фильтр: страх" in texts.format_campaign_stats(ge_stats)
    assert "Автосбор" not in texts.format_campaign_stats(ge_stats)


def test_admin_manual_refresh_records_refresh_state(tmp_path):
    history = _match_all_history()
    scan_client = _ScanClient(history + [_msg(13, "Привет", _user(401))])
    bot = _Bot(tmp_path, scan_client=scan_client)
    try:
        am = _armenia(bot.db_path)
        _scan_import(bot.db_path, am, _FakeHistoryClient(history))
        outcome = asyncio.run(bot.service.refresh_campaign_leads(am.id))
    finally:
        bot.close()
    assert (outcome.ok, outcome.new_users, outcome.messages_scanned) == (True, 1, 1)
    state = _refresh_state(bot.db_path, am.id)
    assert (state.last_new_leads, state.last_error) == (1, None)


# ---- CLI / настройки ----


def test_cli_accepts_match_all_rule():
    args = manage._parse_args([
        "add-campaign", "--name", "Армения — Садахло", "--keyword", "страх",
        "--target-chat", "@osagoarmen", "--slug", "am_insurance_sadakhlo", "--match-rule", "match_all",
    ])
    assert args.match_rule == MATCH_RULE_ALL
    assert args.enabled is None  # правило меняется без включения/выключения кампании


def test_ensure_campaign_switches_rule_without_touching_other_fields(db):
    before = _georgia(db)
    am = manage.ensure_campaign(
        db, name="Армения — Садахло", keyword="страх", target_chat="@osagoarmen",
        slug="am_insurance_sadakhlo", match_rule=MATCH_RULE_ALL,
    )
    assert (am.match_rule, am.enabled, am.source_chats) == (MATCH_RULE_ALL, True, ("@sadahlo",))
    assert _georgia(db) == before


def test_worker_settings_default_refresh_interval():
    from reader.settings import InviterWorkerSettings

    assert InviterWorkerSettings().lead_pool_refresh_interval_seconds == 3600


# ---- по итогам review ----


def _set_lead_status(db_path, campaign_id, user_id, status):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE campaign_leads SET status = ? WHERE campaign_id = ? AND user_id = ?",
                     (status, campaign_id, user_id))
        conn.commit()
    finally:
        conn.close()


def test_already_member_is_not_reset_when_member_list_is_unavailable(db):
    am = _armenia(db)
    history = _match_all_history()
    _scan_import(db, am, _FakeHistoryClient(history))
    _set_lead_status(db, am.id, 201, "already_member")

    # Повторный проход (тот же автор пишет снова), список участников скрыт.
    _scan_import(db, am, _FakeHistoryClient(history + [_msg(13, "снова я", _user(201))],
                                            members_error=PermissionError("admin required")))
    assert _statuses(db, am.id)[201] == "already_member"
    assert 201 not in _candidate_ids(db, am.id)

    # Список участников получен, и 201 в группе уже нет — снова кандидат.
    _scan_import(db, am, _FakeHistoryClient(history + [_msg(13, "снова я", _user(201)), _msg(14, "и опять", _user(201))],
                                            members=[_user(999)]))
    assert _statuses(db, am.id)[201] == LEAD_STATUS_NEW


def test_scam_and_fake_users_are_excluded(db):
    am = _armenia(db)
    scam = User(id=501, access_hash=5010, username="scam501", first_name="S", scam=True)
    fake = User(id=502, access_hash=5020, username="fake502", first_name="F", fake=True)
    _, outcome = _scan_import(db, am, _FakeHistoryClient([_msg(1, "x", scam), _msg(2, "y", fake), _msg(3, "z", _user(503))]))
    statuses = _statuses(db, am.id)
    assert (statuses[501], statuses[502], statuses[503]) == (LEAD_STATUS_SERVICE, LEAD_STATUS_SERVICE, LEAD_STATUS_NEW)
    assert outcome.new_leads == 1


def test_service_status_is_sticky(db):
    am = _armenia(db)
    history = _match_all_history()
    _scan_import(db, am, _FakeHistoryClient(history), excluded=frozenset({_OWN_ACCOUNT_TG_ID}))
    # Свой аккаунт потом удалили из инвайтера — его лид не становится кандидатом.
    _scan_import(db, am, _FakeHistoryClient(history + [_msg(13, "ещё", _user(_OWN_ACCOUNT_TG_ID))]))
    assert _statuses(db, am.id)[_OWN_ACCOUNT_TG_ID] == LEAD_STATUS_SERVICE


def test_history_session_lock_is_exclusive(tmp_path):
    from reader.inviter.pool_refresher import history_session_lock

    session = tmp_path / "reader_sync"
    with history_session_lock(session) as first:
        with history_session_lock(session) as second:
            assert (first, second) == (True, False)
    with history_session_lock(session) as again:
        assert again is True
    with history_session_lock(None) as unlocked:
        assert unlocked is True


def test_auto_refresh_skips_when_session_is_busy(db, tmp_path):
    from reader.inviter.pool_refresher import SESSION_BUSY, history_session_lock

    am = _armenia(db)
    _scan_import(db, am, _FakeHistoryClient(_match_all_history()))
    session = tmp_path / "reader_sync"
    factory = _CountingFactory(_ScanClient(_match_all_history()))
    campaigns = InviteCampaignRepository(db)
    refresher = LeadPoolAutoRefresher(campaigns, db_path=db, client_factory=factory, interval_seconds=3600,
                                      clock=_Clock(_NOW), session_lock_path=session)
    try:
        with history_session_lock(session):  # CLI/админ-бот держит сессию
            asyncio.run(refresher.maybe_refresh())
    finally:
        refresher.close()
        campaigns.close()
    assert factory.calls == 0
    assert _refresh_state(db, am.id).last_error == SESSION_BUSY


def test_admin_refresh_and_cli_refuse_while_session_is_busy(tmp_path):
    from reader.inviter.pool_refresher import history_session_lock
    from reader.settings import ConfigError

    session = tmp_path / "reader_sync"
    history = _match_all_history()
    bot = _Bot(tmp_path, scan_client=_ScanClient(history))
    bot.service._lead_scan_lock_path = session
    try:
        am = _armenia(bot.db_path)
        _scan_import(bot.db_path, am, _FakeHistoryClient(history))
        with history_session_lock(session):
            outcome = asyncio.run(bot.service.refresh_campaign_leads(am.id))
            settings = SimpleNamespace(telegram=SimpleNamespace(session_path_sync=session))
            with pytest.raises(ConfigError, match="занята"):
                asyncio.run(manage._run_build_lead_pool(settings, SimpleNamespace()))
    finally:
        bot.close()
    assert outcome.ok is False and "занята" in outcome.reason


class _SlowClient(_ScanClient):
    async def iter_messages(self, entity, *, min_id=0, reverse=False):
        await asyncio.sleep(5)
        yield  # pragma: no cover


def test_auto_refresh_times_out_without_partial_import(db):
    am = _armenia(db)
    _scan_import(db, am, _FakeHistoryClient(_match_all_history()))
    before = _statuses(db, am.id)
    campaigns = InviteCampaignRepository(db)
    refresher = LeadPoolAutoRefresher(campaigns, db_path=db, client_factory=_CountingFactory(_SlowClient([])),
                                      interval_seconds=3600, clock=_Clock(_NOW), timeout_seconds=0.05)
    try:
        asyncio.run(refresher.maybe_refresh())
    finally:
        refresher.close()
        campaigns.close()
    assert _refresh_state(db, am.id).last_error.startswith("таймаут")
    assert _statuses(db, am.id) == before


class _StoppingRefresher:
    def __init__(self, event):
        self.event = event

    async def maybe_refresh(self):
        self.event.set()  # SIGTERM во время автосбора


def test_worker_does_not_start_invite_after_shutdown_during_refresh(db):
    service = _RecordingService()
    worker, campaigns, accounts = _worker(db, service, None)
    worker._pool_refresher = _StoppingRefresher(worker._shutdown_event)
    try:
        asyncio.run(worker.run_one_tick())
    finally:
        campaigns.close()
        accounts.close()
    assert service.calls == []
