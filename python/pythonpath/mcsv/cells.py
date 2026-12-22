"""Чтение и заполнение ячеек Calc с учётом видимости."""

import re
from array import array
from bisect import bisect_left, bisect_right
from functools import lru_cache

from .errors import Cancelled, FormatError


def _require_copy(is_copy):
    if not is_copy:
        raise FormatError(
            "В документе есть скрытые строки, столбцы или значения под объединёнными ячейками. "
            "Покажите данные или сохраните копию под новым именем. Скрытые листы войдут в копию."
        )


def _intervals(pairs):
    merged = []
    for start, end in sorted(set(pairs)):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _last(intervals, start, end):
    index = bisect_right(intervals, (end, float("inf"))) - 1
    if index < 0 or intervals[index][1] < start:
        return -1
    return min(end, intervals[index][1])


def _layout(sheet, addresses, widths, is_copy):
    right = max(max((a.EndColumn for a in addresses), default=0), max(widths, default=0) - 1)
    bottom = max(max((a.EndRow for a in addresses), default=-1), len(widths) - 1)
    used = sheet.getCellRangeByPosition(0, 0, right, bottom)
    bands = used.queryVisibleCells().getRangeAddresses()
    rows = _intervals((a.StartRow, a.EndRow) for a in bands)
    cols = _intervals((a.StartColumn, a.EndColumn) for a in bands)
    if rows != [(0, bottom)] or cols != [(0, right)]:
        _require_copy(is_copy)
    last_row = _last(rows, 0, len(widths) - 1)
    last_col = _last(cols, 0, max(widths, default=0) - 1)
    for area in addresses:
        end_row = _last(rows, area.StartRow, area.EndRow)
        end_col = _last(cols, area.StartColumn, area.EndColumn)
        if end_row >= 0 and end_col >= 0:
            last_row, last_col = max(last_row, end_row), max(last_col, end_col)
    if last_col < 0 and widths and not any(widths) and cols:
        last_col = 0
    columns = [i for first, last in cols for i in range(first, min(last, last_col) + 1)]
    return rows, columns, last_row


# Флаги NUMBER и SCIENTIFIC из com.sun.star.util.NumberFormat.
_DECIMAL_FORMATS = 16 | 32
_DECIMAL = re.compile(r"[+\-−]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)\.[0-9]+(?:[Ee][+-]?[0-9]+)?")


def decimal_comma_formatter(formats, locale_data):
    """Форматы и их ключи принадлежат только экспортируемому документу."""

    @lru_cache(maxsize=128)
    def uses_decimal_point(key):
        fmt = formats.getByKey(key)
        if not (fmt.Type & _DECIMAL_FORMATS) or not (fmt.StandardFormat or fmt.Decimals):
            return False
        return locale_data.getLocaleItem(fmt.Locale).decimalSeparator == "."

    def render(cell) -> str:
        text = cell.String
        if "." not in text or not _DECIMAL.fullmatch(text):
            return text
        kind = cell.Type.value
        if kind == "FORMULA":
            kind = cell.FormulaResultType.value
        if kind != "VALUE" or not uses_decimal_point(cell.NumberFormat):
            return text
        # Сохраняем точность отображения Calc, не переводя число повторно в float.
        return text.replace(",", "").replace(".", ",")

    return render


def _display(sheet, col, row, is_copy, render):
    cell = sheet.getCellByPosition(col, row)
    # Только верхняя левая ячейка объединения хранит отображаемое значение.
    cursor = sheet.createCursorByRange(cell)
    cursor.collapseToMergedArea()
    bounds = cursor.RangeAddress
    if (bounds.StartColumn, bounds.StartRow) != (col, row):
        _require_copy(is_copy)
        return ""
    return render(cell) if render else cell.String


def sheet_rows(sheet, is_copy, widths=(), cancelled=None, *, render=None):
    addresses = sheet.queryContentCells(1 | 2 | 4 | 16).getRangeAddresses()
    if not addresses and not widths:
        return
    rows, columns, bottom = _layout(sheet, addresses, widths, is_copy)
    if not columns:
        return
    # Не обращаемся к UNO для каждой пустой ячейки.
    pending = sorted(addresses, key=lambda area: area.StartRow, reverse=True)
    active = {}
    for start, end in rows:
        for row in range(start, min(end, bottom) + 1):
            if cancelled and cancelled():
                raise Cancelled()
            while pending and pending[-1].StartRow <= row:
                a = pending.pop()
                active[len(pending)] = a
            values = [""] * len(columns)
            size = bisect_left(columns, widths[row]) if row < len(widths) else len(columns)
            for key, a in list(active.items()):
                if a.EndRow < row:
                    del active[key]
                    continue
                left = bisect_left(columns, a.StartColumn)
                right = bisect_right(columns, a.EndColumn)
                for index in range(left, right):
                    if index % 128 == 0 and cancelled and cancelled():
                        raise Cancelled()
                    values[index] = _display(sheet, columns[index], row, is_copy, render)
                    if values[index]:
                        size = max(size, index + 1)
            yield values[:size]


def fill_sheet(sheet, rows, cancelled=None):
    """Сохраняет длину каждой строки для повторной записи пустых полей."""
    widths = array("I")
    max_rows, max_cols = sheet.Rows.Count, sheet.Columns.Count
    chunk = []
    width = 0

    def flush(start):
        if width:
            data = tuple(tuple(row) + ("",) * (width - len(row)) for row in chunk)
            sheet.getCellRangeByPosition(0, start, width - 1, start + len(chunk) - 1).setDataArray(
                data
            )

    for row in rows:
        if cancelled and cancelled():
            raise Cancelled()
        if len(widths) >= max_rows or len(row) > max_cols:
            raise FormatError("CSV превышает допустимое число строк или столбцов Calc.")
        if chunk and (len(chunk) >= 1000 or (len(chunk) + 1) * max(width, len(row)) > 65536):
            flush(len(widths) - len(chunk))
            chunk.clear()
            width = 0
        widths.append(len(row))
        width = max(width, len(row))
        chunk.append(row)
    flush(len(widths) - len(chunk))
    return widths
