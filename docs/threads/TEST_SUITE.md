# Почему «зависает» общий прогон тестов

Проверено 28.12.2026 на ветке `feat/threads-medicine-tbilisi`, Windows 11,
Python из `ai-lead-radar/.venv` (pytest 8.4.2, pytest-asyncio 0.24.0).

## Короткий ответ

Прогон не зависает, а сильно замедляется под нагрузкой. Бесконечного
цикла или deadlock в тестах нет.

| Условия | Результат |
|---|---|
| Машина свободна (после перезагрузки) | 7598 тестов за **881 с (14 мин 41 с)**: 7570 passed, 27 failed, 1 skipped |
| Машина под нагрузкой (антивирус ESET `ekrn` ≈136 % CPU, Edge, pytest других сессий Claude) | Примерно в 15 раз медленнее. Тесты ФармМост админки: 131 с вместо 4 с. Первый тест с rapidocr не успел за 120 с |

## Что именно тормозит

1. **OCR-тесты (rapidocr + onnxruntime).** Это самые медленные тесты и на
   свободной машине:

   | Время | Тест |
   |---|---|
   | 17,8 с | `test_captcha_solver_engine_selection.py::test_solve_captcha_with_rapidocr_recognizes_real_synthetic_image` |
   | 17,3 с | `test_rapid_ocr_service.py::test_engine_is_lazily_initialized_and_reused` |
   | 15,5 с | `test_kgm_relay_server.py::test_create_delete_cycles_leave_no_sessions_clients_or_memory_behind` |
   | 11,7 с | `test_captcha_solver_kgm.py::test_solve_kgm_captcha_end_to_end_with_rapidocr` |
   | 9,6 с | `test_turkey_rapid_ocr_memory_config.py::test_engine_still_recognizes_text_correctly_with_arena_disabled` |

   Под нагрузкой `faulthandler_timeout=120` сработал внутри
   `onnxruntime ... _create_inference_session`: создание ONNX-сессии
   (чтение модели и проверка антивирусом) шло дольше 2 минут.

2. **SQLite и временные файлы.** Тысячи тестов создают и удаляют БД во
   временных каталогах. Каждое открытие файла проверяет антивирус. Отсюда
   замедление в 15 раз на «лёгких» тестах.

3. **Параллельные прогоны других сессий.** Два-три pytest одновременно
   делят CPU и диск с антивирусом.

## Совместимость с другими ботами

На свободной машине упали 27 тестов. Все падения уже были до этой ветки
и не связаны с Threads или ФармМост (базовая линия на `136cb99`: 26 + 1):

- 22 в `tests/test_client_delivery_service.py`;
- `test_public_bot_keyboards.py` и `test_turkey_bot_keyboards.py`:
  `test_plate_bolding_never_reaches_button_labels_or_callback_data`;
- `test_turkey_bot_test_clone.py::test_test_clone_db_path_differs_from_production_db_path`;
- `test_turkey_orphan_links_review.py::test_captcha_retry_is_queued_even_if_the_owner_send_fails`.
  Этот тест зависит от текущей даты: он сломался со временем, код не менялся.

Админ-бот без ФармМост ведёт себя как раньше. Это проверяет
`test_default_config_keeps_admin_bot_unchanged`.

## Как запускать

Запускайте группами и по одному прогону за раз. Перед запуском проверьте,
что нет чужого pytest:

```powershell
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object CommandLine -match 'pytest' | Select ProcessId, CommandLine
```

Группы (из корня worktree):

```bash
PY=/c/Users/vmikhailov/ai-lead-radar/.venv/Scripts/python.exe
ARGS="-X utf8 -m pytest -q --no-header -p no:cacheprovider -p no:warnings"
$PY $ARGS tests/test_threads_*.py tests/test_meta_callbacks.py      # Threads
$PY $ARGS tests/test_pharmbridge.py tests/test_pharmbridge_admin.py  # ФармМост
$PY $ARGS tests/test_inviter_admin_*.py                              # админ-бот
```

Чтобы поймать настоящее зависание, а не медленный тест, добавьте
`-o faulthandler_timeout=300`: pytest напечатает стек потока, который
висит дольше 5 минут.

Медленные OCR-тесты можно исключить при быстрой проверке:
`-k "not rapidocr and not rapid_ocr"`.

## Что требует решения владельца (не сделано)

- **Исключение каталогов из проверки ESET** (`.venv`, временные каталоги
  pytest). Это ускорит прогон в разы, но меняет настройки безопасности
  рабочей машины. Нужно отдельное согласие владельца или администратора.
- **Маркер `slow` для OCR-тестов** в `pytest.ini`. Меняет общий конфиг
  репозитория для всех направлений, поэтому сделаю только по согласованию.
- **pytest-xdist** (параллельный запуск). Новая зависимость, и под
  антивирусом выигрыш не гарантирован.
