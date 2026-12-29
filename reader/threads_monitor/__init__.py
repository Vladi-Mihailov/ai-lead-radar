"""Threads (Meta) — универсальный источник мониторинга публичного спроса.

Отдельный контур внутри ai-lead-radar: НЕ использует reader/core/pipeline.py
(тот привязан к автору сообщения: sender_id, users.keywords, пересылка лида
менеджеру). Здесь — режим demand_analytics: публикация классифицируется в
памяти, в БД попадают только обезличенные агрегируемые признаки.

Переиспользуется: reader/jobs/scheduler.py (Scheduler/Job), подход
reader/lead_ai (OpenAI Structured Outputs), admin-бот reader/inviter_admin_bot
(новый раздел), стиль SQLite-репозиториев (WAL, additive schema).

Карта модулей — docs/threads/ARCHITECTURE.md.
"""
