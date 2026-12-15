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
        return SimpleNamespace(getRangeAddresses=lambda: [
            area(c, r, c, r) for c, r in self.values
        ])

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
        s = Sheet({(0, 0): "A", (2, 0): "B", (1, 1): "secret", (2, 2): "C"},
                  [area(x, y, x, y) for x in (0, 2) for y in (0, 2)])
        self.assertEqual(list(cells.sheet_rows(s, True)), [["A", "B"], ["", "C"]])
        self.assertNotIn((1, 1), s.reads)
        with self.assertRaises(core.FormatError):
            list(cells.sheet_rows(s, False))
