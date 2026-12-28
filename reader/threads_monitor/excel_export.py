"""Выгрузка обезличенной статистики в Excel (.xlsx) без новых зависимостей.

XLSX — это ZIP с XML; минимальный корректный набор частей пишется
стандартной библиотекой (zipfile + xml.sax.saxutils.escape). Строки — inline
strings, числа — числа, первая строка листа — жирная, ширина колонок по
содержимому. Открывается в Excel, LibreOffice и Google Sheets.

В выгрузку попадают только агрегаты (по дням, препаратам, категориям,
языкам, расходам) и список новых терминов; ни текстов, ни авторов, ни
ссылок в базе нет — выгружать их неоткуда.
"""

import io
import zipfile
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from reader.threads_monitor.stats import (
    DEMAND_TYPE_LABELS,
    DEMAND_TYPES,
    PeriodSummary,
)

Cell = str | int | float | None


def _col(index: int) -> str:
    name = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        name = chr(65 + rem) + name
    return name


def _sheet_xml(rows: list[list[Cell]]) -> str:
    widths: dict[int, int] = {}
    out_rows = []
    for r_index, row in enumerate(rows, start=1):
        cells = []
        for c_index, value in enumerate(row):
            ref = f"{_col(c_index)}{r_index}"
            style = ' s="1"' if r_index == 1 else ""
            if value is None:
                continue
            if isinstance(value, bool):
                value = int(value)
            if isinstance(value, (int, float)):
                cells.append(f'<c r="{ref}"{style}><v>{value}</v></c>')
                width = len(f"{value}")
            else:
                text = escape(str(value)).replace("\n", "&#10;")
                cells.append(f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{text}</t></is></c>')
                width = max((len(line) for line in str(value).splitlines()), default=0)
            widths[c_index] = max(widths.get(c_index, 0), min(60, width))
        out_rows.append(f'<row r="{r_index}">{"".join(cells)}</row>')
    cols = "".join(
        f'<col min="{i + 1}" max="{i + 1}" width="{max(8, w + 2)}" customWidth="1"/>'
        for i, w in sorted(widths.items())
    )
    cols_xml = f"<cols>{cols}</cols>" if cols else ""
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'{cols_xml}<sheetData>{"".join(out_rows)}</sheetData></worksheet>'
    )


def build_xlsx(sheets: list[tuple[str, list[list[Cell]]]]) -> bytes:
    if not sheets:
        raise ValueError("нужен хотя бы один лист")
    buffer = io.BytesIO()
    names = []
    for name, _ in sheets:
        clean = "".join(ch for ch in name if ch not in '[]:*?/\\')[:31] or "Sheet"
        names.append(clean)
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            + "".join(
                f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                for i in range(len(sheets))
            )
            + "</Types>"
        ))
        z.writestr("_rels/.rels", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ))
        z.writestr("xl/workbook.xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
            + "".join(
                f'<sheet name="{escape(n)}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, n in enumerate(names)
            )
            + "</sheets></workbook>"
        ))
        z.writestr("xl/_rels/workbook.xml.rels", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(
                f'<Relationship Id="rId{i + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i + 1}.xml"/>'
                for i in range(len(sheets))
            )
            + f'<Relationship Id="rId{len(sheets) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>"
        ))
        z.writestr("xl/styles.xml", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
            "</styleSheet>"
        ))
        for i, (_, rows) in enumerate(sheets):
            z.writestr(f"xl/worksheets/sheet{i + 1}.xml", _sheet_xml(rows))
    return buffer.getvalue()


def build_demand_workbook(
    title: str, summary: PeriodSummary, previous: PeriodSummary, trend_rows: list[dict],
    *, generated_at: datetime | None = None, source_rows: list[list[Cell]] | None = None,
    compare_note: str | None = None, extra_sheets: list[tuple[str, list[list[Cell]]]] | None = None,
) -> bytes:
    """compare_note — периоды несопоставимы по полноте наблюдения: колонки
    «Предыдущий период» не выводятся, вместо них — строка с причиной."""
    generated_at = generated_at or datetime.now(timezone.utc)
    s, p = summary, previous
    overview: list[list[Cell]] = [
        ["Показатель", "Значение", "Предыдущий период"],
        ["Направление", title, ""],
        ["Период", f"{s.period.start.isoformat()} — {s.period.end.isoformat()}", f"{p.period.start.isoformat()} — {p.period.end.isoformat()}"],
        ["Обработано публикаций", s.processed, p.processed],
        ["Релевантных запросов (Тбилиси, основная статистика)", s.demand_total, p.demand_total],
    ]
    for t in DEMAND_TYPES:
        overview.append([f"  {DEMAND_TYPE_LABELS[t]}", s.by_type[t], p.by_type[t]])
    overview += [
        ["Спрос: возможно Тбилиси (не в основной статистике)", s.demand_possible_geo, p.demand_possible_geo],
        ["Спрос: география неизвестна", s.demand_unknown_geo, p.demand_unknown_geo],
        ["Спрос: другой город", s.demand_other_city, p.demand_other_city],
        ["Реклама продавцов", s.seller_ads, p.seller_ads],
        ["Новых названий препаратов", len(s.new_terms), len(p.new_terms)],
        ["API-запросов", s.api_requests, p.api_requests],
        ["  из них непустых", s.api_nonempty, p.api_nonempty],
        ["  ошибок / 429", f"{s.api_errors} / {s.api_rate_limited}", f"{p.api_errors} / {p.api_rate_limited}"],
        ["Исключено дубликатов", s.duplicates, p.duplicates],
        ["AI-классификаций", s.ai_calls, p.ai_calls],
        ["Стоимость AI, USD", round(s.ai_cost_usd, 4), round(p.ai_cost_usd, 4)],
        ["Сформировано (UTC)", generated_at.strftime("%Y-%m-%d %H:%M"), ""],
    ]
    if compare_note:
        overview = [row[:2] for row in overview]
        overview.append(["Сравнение с предыдущим периодом", f"не выводится: {compare_note}"])
    with_checks = any("checks_planned" in r for r in trend_rows)
    by_day: list[list[Cell]] = [["Дата", "Всего"] + [DEMAND_TYPE_LABELS[t] for t in DEMAND_TYPES]
                                + (["Проверок выполнено", "Плановых", "Полнота"] if with_checks else [])]
    for row in trend_rows:
        line: list[Cell] = [row["day"], row["total"]] + [row[t] for t in DEMAND_TYPES]
        if with_checks:
            ok, planned = row.get("checks_ok", 0), row.get("checks_planned", 0)
            line += [ok, planned, round(min(1.0, ok / planned), 4) if planned else ""]
        by_day.append(line)
    products: list[list[Cell]] = [["Препарат", "Упоминаний", "Доля запросов"] + ([] if compare_note else ["Предыдущий период"])]
    for name, count in s.products.most_common():
        products.append([name, count, round(s.product_share(name), 4)] + ([] if compare_note else [p.products[name]]))
    categories: list[list[Cell]] = [["Категория", "Публикаций"]]
    for name, count in s.categories.most_common():
        categories.append([name, count])
    geo: list[list[Cell]] = [["География", "Публикаций"]]
    for name, count in s.geo.most_common():
        geo.append([name, count])
    langs: list[list[Cell]] = [["Язык (запросы спроса)", "Количество"]]
    for name, count in s.languages.most_common():
        langs.append([name, count])
    terms: list[list[Cell]] = [["Термин", "Публикаций", "Впервые", "Последний раз", "Статус"]]
    for t in s.new_terms:
        terms.append([t.term, t.occurrences, t.first_day, t.last_day, t.status])
    method: list[list[Cell]] = [
        ["Методика"],
        ["Источник — официальный Threads API (keyword search, публичные публикации)."],
        ["Это обнаруженный через поиск спрос, а не оценка всего рынка."],
        ["Основная статистика — только запросы спроса с подтверждённой географией Тбилиси."],
        ["Одна публикация = один запрос; упоминание каждого препарата считается отдельно."],
        ["Данные обезличены: тексты, авторы, ссылки и контакты не хранятся."],
        ["Названия из листа «Новые термины» не проверены и не сопоставлены с веществами."],
    ]
    sheets = [
        ("Сводка", overview), ("По дням", by_day), ("Препараты", products), ("Категории", categories),
        ("География", geo), ("Языки", langs), ("Новые термины", terms),
    ] + list(extra_sheets or []) + [("Методика", method)]
    if source_rows:
        sheets.insert(1, ("Источник", source_rows))
    return build_xlsx(sheets)
