import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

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
    def assert_display_preserved(self, *shown):
        values = {(column, 0): text for column, text in enumerate(shown)}
        sheet = Sheet(values, [area(0, 0, len(shown) - 1, 0)])
        for is_copy in (True, False):
            with self.subTest(is_copy=is_copy):
                self.assertEqual(list(cells.sheet_rows(sheet, is_copy)), [list(shown)])

    def test_numeric_display_preserves_sign_precision_and_exponent(self):
        self.assert_display_preserved("0,01", "1,20", "1,00", "-0,2500", "1,20E-05", "42")
        self.assert_display_preserved("0.01", "1.20", "1.00", "-0.2500", "1.20E-05", "42")

    def test_mixed_decimal_and_thousands_separators(self):
        self.assert_display_preserved("1,234,567.80", "1.234.567,80", "1\u00a0234,50", "1.234")

    def test_formula_results_and_errors_keep_their_display(self):
        self.assert_display_preserved("0.1250", "0,1250", "1.25", "#DIV/0!")

    def test_text_identifiers_and_non_decimal_formats_are_unchanged(self):
        self.assert_display_preserved("001.25", "v2.2.4", "user@example.org", "12.03.2026")
        self.assert_display_preserved("23.01", "12.30", "1.25%", "123.45")

    def test_decimal_display_does_not_leak_between_documents(self):
        english = Sheet({(0, 0): "1.20"}, [area(0, 0, 0, 0)])
        russian = Sheet({(0, 0): "1,20"}, [area(0, 0, 0, 0)])
        pending = cells.sheet_rows(english, True)
        self.assertEqual(list(cells.sheet_rows(russian, True)), [["1,20"]])
        self.assertEqual(list(pending), [["1.20"]])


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
        layout = cells.fill_sheet(s, rows)
        self.assertEqual(list(cells.sheet_rows(s, False, layout)), rows)
        s.values[2, 1] = "new"
        self.assertEqual(list(cells.sheet_rows(s, True, layout))[1], ["001", "", "new"])

    def test_mixed_embedded_line_endings_follow_unchanged_fields_only(self):
        rows = [["A\rB\r\nC\nD", "2"], ["\r\n", "a\rb"]]
        values = {
            (c, r): v.replace("\r\n", "\n").replace("\r", "\n")
            for r, row in enumerate(rows)
            for c, v in enumerate(row)
        }
        sheet = Sheet(values, [area(0, 0, 1, 1)])
        layout = cells.fill_sheet(sheet, rows)
        self.assertEqual(list(cells.sheet_rows(sheet, False, layout)), rows)
        sheet.values[0, 0] = "A\nB\nC\nedited"
        self.assertEqual(
            list(cells.sheet_rows(sheet, False, layout)), [["A\nB\nC\nedited", "2"], rows[1]]
        )
        sheet.visible = [area(1, 0, 1, 1)]
        self.assertEqual(list(cells.sheet_rows(sheet, True, layout)), [["2"], ["a\rb"]])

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
