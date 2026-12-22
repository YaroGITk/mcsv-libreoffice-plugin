import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python/pythonpath"))
from mcsv import cells, core


def area(c1, r1, c2, r2):
    return SimpleNamespace(StartColumn=c1, StartRow=r1, EndColumn=c2, EndRow=r2)


class Sheet:
    def __init__(self, values, visible, merged=None):
        self.values = values
        self.visible = visible
        self.merged = merged or {}
        self.reads = []
        self.Rows = SimpleNamespace(Count=100000)
        self.Columns = SimpleNamespace(Count=16000)

    def queryContentCells(self, mask):
        return SimpleNamespace(getRangeAddresses=lambda: [area(c, r, c, r) for c, r in self.values])

    def getCellRangeByPosition(self, left, top, right, bottom):
        return self

    def setDataArray(self, data):
        self.written = data

    def queryVisibleCells(self):
        return SimpleNamespace(getRangeAddresses=lambda: self.visible)

    def getCellByPosition(self, c, r):
        self.reads.append((c, r))
        return SimpleNamespace(pos=(c, r), String=self.values.get((c, r), ""))

    def createCursorByRange(self, cell):
        c, r = cell.pos
        return SimpleNamespace(
            collapseToMergedArea=lambda: None,
            RangeAddress=self.merged.get(cell.pos, area(c, r, c, r)),
        )


class DecimalExportTests(unittest.TestCase):
    def setUp(self):
        self.formats = Mock()
        self.formats.getByKey.return_value = SimpleNamespace(
            Type=16, StandardFormat=True, Decimals=0, Locale="en-US"
        )
        self.locales = Mock()
        self.locales.getLocaleItem.return_value.decimalSeparator = "."
        self.render = cells.decimal_comma_formatter(self.formats, self.locales)

    def convert(self, text, kind="VALUE", result="VALUE"):
        cell = SimpleNamespace(
            String=text,
            Type=SimpleNamespace(value=kind),
            FormulaResultType=SimpleNamespace(value=result),
            NumberFormat=5,
        )
        return self.render(cell)

    def test_numeric_display_preserves_sign_precision_and_exponent(self):
        for shown, expected in (
            ("0.1", "0,1"),
            ("-0.2500", "-0,2500"),
            ("1,234,567.80", "1234567,80"),
            ("1.20E-05", "1,20E-05"),
            ("1,25", "1,25"),
            ("42", "42"),
        ):
            with self.subTest(shown=shown):
                self.assertEqual(self.convert(shown), expected)
        self.formats.getByKey.assert_called_once_with(5)

    def test_numeric_and_text_formulas_are_distinct(self):
        self.assertEqual(self.convert("0.1250", "FORMULA"), "0,1250")
        self.assertEqual(self.convert("0.1250", "FORMULA", "TEXT"), "0.1250")
        self.assertEqual(self.convert("#DIV/0!", "FORMULA"), "#DIV/0!")

    def test_text_identifiers_and_non_decimal_formats_are_unchanged(self):
        for text in ("001.25", "v2.2.4", "1.25", "12.03.2026", "user@example.org"):
            self.assertEqual(self.convert(text, "TEXT"), text)
        self.formats.getByKey.assert_not_called()
        for code, text in ((3, "23.01"), (4, "12.30"), (8, "1.25"), (128, "1.25%")):
            with self.subTest(code=code):
                self.formats.getByKey.return_value.Type = code
                self.render = cells.decimal_comma_formatter(self.formats, self.locales)
                self.assertEqual(self.convert(text), text)

    def test_format_keys_do_not_leak_between_documents(self):
        self.assertEqual(self.convert("1.234"), "1,234")
        self.locales.getLocaleItem.return_value.decimalSeparator = ","
        self.render = cells.decimal_comma_formatter(self.formats, self.locales)
        self.assertEqual(self.convert("1.234"), "1.234")

    def test_custom_literal_dot_is_not_a_decimal_separator(self):
        self.formats.getByKey.return_value = SimpleNamespace(
            Type=17, StandardFormat=False, Decimals=0
        )
        self.assertEqual(self.convert("123.45"), "123.45")
        self.locales.getLocaleItem.assert_not_called()


class CellTests(unittest.TestCase):
    def test_covered_values_never_exported(self):
        values = {(0, 0): "PUBLIC", (1, 0): "PRIVATE", (0, 1): "PRIVATE", (1, 1): "PRIVATE"}
        merged = area(0, 0, 1, 1)
        s = Sheet(values, [merged], {pos: merged for pos in values})
        self.assertEqual(list(cells.sheet_rows(s, True)), [["PUBLIC", ""], ["", ""]])
        with self.assertRaises(core.FormatError):
            list(cells.sheet_rows(s, False))
        s.visible = [area(1, 1, 1, 1)]
        self.assertEqual(list(cells.sheet_rows(s, True)), [[""]])

    def test_sparse_visible_bounds(self):
        s = Sheet({(0, 0): "A", (29, 999): "B"}, [area(0, 0, 29, 999)])
        rows = list(cells.sheet_rows(s, True))
        self.assertEqual((len(rows), len(rows[0]), rows[-1][-1]), (1000, 30, "B"))
        self.assertEqual(len(s.reads), 2)
        s.visible = [area(0, 0, 29, 998)]
        self.assertEqual(list(cells.sheet_rows(s, True)), [["A"]])
        s.visible = []
        self.assertEqual(list(cells.sheet_rows(s, True)), [])

    def test_mixed_empty_csv_shape(self):
        rows = [["id", "price", ""], ["001"], ["", "", ""], [], [""]]
        s = Sheet({(0, 0): "id", (1, 0): "price", (0, 1): "001"}, [area(0, 0, 2, 4)])
        widths = cells.fill_sheet(s, rows)
        self.assertEqual(list(cells.sheet_rows(s, False, widths)), rows)
        s.values[2, 1] = "new"
        self.assertEqual(list(cells.sheet_rows(s, True, widths))[1], ["001", "", "new"])

    def test_cancel_import_and_export(self):
        s = Sheet({(0, 0): "A"}, [area(0, 0, 0, 0)])
        with self.assertRaises(cells.Cancelled):
            cells.fill_sheet(s, [["x"]], lambda: True)
        with self.assertRaises(cells.Cancelled):
            list(cells.sheet_rows(s, True, cancelled=lambda: True))

    def test_disjoint_visible_columns_and_rows(self):
        s = Sheet(
            {(0, 0): "A", (2, 0): "B", (1, 1): "secret", (2, 2): "C"},
            [area(x, y, x, y) for x in (0, 2) for y in (0, 2)],
        )
        self.assertEqual(list(cells.sheet_rows(s, True)), [["A", "B"], ["", "C"]])
        self.assertNotIn((1, 1), s.reads)
        with self.assertRaises(core.FormatError):
            list(cells.sheet_rows(s, False))
