import csv
import json
import os
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path

SOFFICE = os.environ.get("MCSV_SOFFICE")
PACKAGE = Path(__file__).resolve().parents[1] / "dist/csvworkspace-mcsv.oxt"


def property_value(name, value):
    import uno

    prop = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
    prop.Name, prop.Value = name, value
    return prop


def connect(pipe, process):
    import uno
    from com.sun.star.connection import NoConnectException

    local = uno.getComponentContext()
    resolver = local.ServiceManager.createInstanceWithContext(
        "com.sun.star.bridge.UnoUrlResolver", local
    )
    for attempt in range(100):
        try:
            context = resolver.resolve("uno:" + pipe + ";urp;StarOffice.ComponentContext")
            return context.ServiceManager.createInstanceWithContext(
                "com.sun.star.frame.Desktop", context
            )
        except NoConnectException:
            if process.poll() is not None or attempt == 99:
                raise
            time.sleep(0.1)


class SessionCases:
    def configure(self):
        self.hidden = (property_value("Hidden", True),)
        self.options = self.hidden + (property_value("FilterName", "MCSV Workspace"),)

    def wait_for_events(self):
        time.sleep(0.1)

    def new_book(self, value):
        doc = self.desktop.loadComponentFromURL("private:factory/scalc", "_blank", 0, self.hidden)
        sheet = doc.Sheets.getByIndex(0)
        sheet.Name = "Shared"
        sheet.getCellByPosition(0, 0).String = value
        return doc

    def assert_export(self, manifest, expected, hidden=()):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual([item["name"] for item in data["sheets"]], list(expected))
        self.assertEqual(
            [s["name"] for s in data["sheets"] if not s.get("visible", True)], list(hidden)
        )
        root = manifest.parent / ".mcsv" / manifest.name
        self.assertEqual(data["data_directory"], manifest.name)
        self.assertEqual(set(root.iterdir()), {root / (name + ".csv") for name in expected})
        for item in data["sheets"]:
            with (root / item["file"]).open(encoding="utf-8", newline="") as stream:
                self.assertEqual(
                    list(csv.reader(stream, delimiter=item["delimiter"])), expected[item["name"]]
                )
        for path in manifest.parent.rglob("*"):
            self.assertNotEqual(path.name, ".backups")
            if path.is_file() and not path.name.startswith(".~lock"):
                self.assertNotIn(b"SECRET", path.read_bytes())

    def test_ods_export_preserves_cell_locale_and_precision(self):
        import uno

        source = self.folder / "numbers.ods"
        doc = self.new_book("001.25")
        sheet = doc.Sheets.getByIndex(0)
        formats = doc.NumberFormats

        def number(column, value, code, language="en", country="US"):
            locale = uno.createUnoStruct("com.sun.star.lang.Locale")
            locale.Language, locale.Country = language, country
            key = formats.queryKey(code, locale, True)
            if key == -1:
                key = formats.addNew(code, locale)
            cell = sheet.getCellByPosition(column, 0)
            cell.NumberFormat = key
            if isinstance(value, str):
                cell.Formula = value
            else:
                cell.Value = value

        number(1, 0.1, "0.00")
        number(2, -1.25, "0,00", "ru", "RU")
        number(3, "=1/8", "0.0000")
        number(4, '="1.25"', "0.00")
        number(5, 45680, "DD.MM")
        number(6, 1234, "#.##0", "de", "DE")
        number(7, 1234.5, "#,##0.00")
        sheet.getCellByPosition(8, 0).Value = 0.1
        number(9, 1, "0,00", "ru", "RU")
        number(10, "=1/8", "0,0000", "ru", "RU")
        doc.storeAsURL(source.as_uri(), (property_value("FilterName", "calc8"),))
        doc.close(True)

        original = source.read_bytes()
        doc = self.desktop.loadComponentFromURL(source.as_uri(), "_blank", 0, self.hidden)
        try:
            sheet = doc.Sheets.getByIndex(0)
            system_decimal = sheet.getCellByPosition(8, 0).String
            expected = [
                "001.25",
                "0.10",
                "-1,25",
                "0.1250",
                "1.25",
                "23.01",
                "1.234",
                "1,234.50",
                system_decimal,
                "1,00",
                "0,1250",
            ]
            for delimiter, name in ((";", "semicolon"), (",", "comma")):
                options = (property_value("DefaultDelimiter", delimiter),)
                path = self.folder / (name + ".mcsv")
                doc.storeToURL(
                    path.as_uri(), self.options + (property_value("FilterData", options),)
                )
                self.assert_export(path, {"Shared": [expected]})
                csv_path = self.folder / ".mcsv" / path.name / "Shared.csv"
                raw = csv_path.read_text(encoding="utf-8")
                if delimiter == ",":
                    self.assertIn('"-1,25"', raw)
                    self.assertIn('"1,234.50"', raw)
                else:
                    self.assertIn(";0.10;-1,25;0.1250;", raw)
                self.assertEqual(
                    [sheet.getCellByPosition(i, 0).String for i in range(len(expected))], expected
                )
        finally:
            doc.close(True)
        self.assertEqual(source.read_bytes(), original)

    def test_hidden_sheet_round_trip_and_column_protection(self):
        from com.sun.star.io import IOException

        original = self.new_book("Keep")
        original.Sheets.getByIndex(0).getCellByPosition(1, 0).String = "Hidden column"
        original.Sheets.insertNewByName("Draft", 1)
        original.Sheets.getByName("Draft").getCellByPosition(0, 0).String = "Hidden sheet"
        folder = self.folder / "original"
        folder.mkdir()
        manifest = folder / "original.mcsv"
        original.storeToURL(manifest.as_uri(), self.options)
        original.close(True)
        saved = json.loads(manifest.read_text(encoding="utf-8"))
        saved["sheets"][1]["visible"] = False
        manifest.write_text(json.dumps(saved), encoding="utf-8")
        doc = self.desktop.loadComponentFromURL(manifest.as_uri(), "_blank", 0, self.hidden)
        self.assertFalse(doc.Sheets.getByName("Draft").IsVisible)
        sheet = doc.Sheets.getByName("Shared")
        sheet.getCellByPosition(0, 0).String = "Changed"
        doc.store()
        self.assert_export(
            manifest,
            {"Shared": [["Changed", "Hidden column"]], "Draft": [["Hidden sheet"]]},
            ["Draft"],
        )
        sheet.Columns.getByIndex(1).IsVisible = False
        with self.assertRaises(IOException):
            doc.store()
        copy_folder = self.folder / "visible"
        copy_folder.mkdir()
        copy = copy_folder / "visible.mcsv"
        doc.storeToURL(copy.as_uri(), self.options)
        self.assert_export(copy, {"Shared": [["Changed"]], "Draft": [["Hidden sheet"]]}, ["Draft"])
        doc.close(True)
        self.assert_export(
            manifest,
            {"Shared": [["Changed", "Hidden column"]], "Draft": [["Hidden sheet"]]},
            ["Draft"],
        )
        self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), saved)

    def test_toggle_first_and_last_tab_without_rewriting_csv(self):
        doc = self.new_book("001")
        doc.Sheets.insertNewByName("Middle", 1)
        doc.Sheets.insertNewByName("Last", 2)
        doc.Sheets.getByName("Last").getCellByPosition(0, 0).String = "Last value"
        doc.Sheets.getByName("Shared").IsVisible = False
        path = self.folder / "tabs.mcsv"
        doc.storeToURL(path.as_uri(), self.options)
        doc.close(True)
        rows = {"Shared": [["001"]], "Middle": [], "Last": [["Last value"]]}
        self.assert_export(path, rows, ["Shared"])
        root = self.folder / ".mcsv" / path.name
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()}

        book = self.desktop.loadComponentFromURL(path.as_uri(), "_blank", 0, self.hidden)
        self.assertFalse(book.Sheets.getByName("Shared").IsVisible)
        self.assertTrue(book.getCurrentController().getActiveSheet().IsVisible)
        book.Sheets.getByName("Shared").IsVisible = True
        book.Sheets.getByName("Last").IsVisible = False
        book.store()
        book.close(True)
        self.assert_export(path, rows, ["Last"])
        self.assertEqual(
            before, {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()}
        )
        reopened = self.desktop.loadComponentFromURL(path.as_uri(), "_blank", 0, self.hidden)
        self.assertTrue(reopened.Sheets.getByName("Shared").IsVisible)
        self.assertFalse(reopened.Sheets.getByName("Last").IsVisible)
        self.assertEqual(
            reopened.Sheets.getByName("Last").getCellByPosition(0, 0).String, "Last value"
        )
        reopened.close(True)

    def test_two_open_documents_in_one_process(self):
        import uno

        private = self.new_book("Private value")
        public = self.new_book("Public value")
        private.Sheets.insertNewByName("Other", 1)
        private.Sheets.getByName("Other").getCellByPosition(0, 0).String = "Private only"
        public.Sheets.insertNewByName("HiddenTab", 0)
        hidden = public.Sheets.getByName("HiddenTab")
        hidden.getCellByPosition(0, 0).String = "Own hidden tab"
        hidden.getCellByPosition(1, 0).String = "SECRET"
        hidden.getCellByPosition(0, 1).String = "SECRET"
        hidden.Columns.getByIndex(1).IsVisible = False
        hidden.Rows.getByIndex(1).IsVisible = False
        hidden.IsVisible = False
        public.Sheets.insertNewByName("Table", 2)
        table = public.Sheets.getByName("Table")
        cells = table.getCellRangeByPosition(0, 0, 4, 4)
        cells.setDataArray(
            (
                ("SECRET", "SECRET", "Group", "SECRET", "Value"),
                ("SECRET", "SECRET", "Keep", "SECRET", "First"),
                ("SECRET", "SECRET", "Filter", "SECRET", "SECRET"),
                ("SECRET", "SECRET", "Manual", "SECRET", "SECRET"),
                ("SECRET", "SECRET", "Keep", "SECRET", "Last"),
            )
        )
        descriptor = cells.createFilterDescriptor(True)
        descriptor.ContainsHeader = True
        field = uno.createUnoStruct("com.sun.star.sheet.TableFilterField")
        field.Field = 2
        field.Operator = uno.Enum("com.sun.star.sheet.FilterOperator", "NOT_EQUAL")
        field.StringValue = "Filter"
        descriptor.setFilterFields((field,))
        cells.filter(descriptor)
        self.assertFalse(table.Rows.getByIndex(2).IsVisible)
        table.Rows.getByIndex(3).IsVisible = False
        for column in (0, 1, 3):
            table.Columns.getByIndex(column).IsVisible = False
        public.Sheets.insertNewByName("Empty", 3)
        empty = public.Sheets.getByName("Empty")
        empty.getCellByPosition(0, 0).String = "SECRET"
        empty.Rows.getByIndex(0).IsVisible = False

        private_rows = {"Shared": [["Private value"]], "Other": [["Private only"]]}
        public_rows = {
            "HiddenTab": [["Own hidden tab"]],
            "Shared": [["Public value"]],
            "Table": [["Group", "Value"], ["Keep", "First"], ["Keep", "Last"]],
            "Empty": [],
        }
        for name, doc, expected in (
            ("private", private, private_rows),
            ("public", public, public_rows),
            ("another", private, private_rows),
        ):
            folder = self.folder / name
            folder.mkdir()
            manifest = folder / (name + ".mcsv")
            doc.storeToURL(manifest.as_uri(), self.options)
            self.assert_export(manifest, expected, ["HiddenTab"] if doc is public else [])

        target = self.folder / "export.mcsv"
        public.storeAsURL(target.as_uri(), self.options)
        moved = self.folder / "export" / target.name
        for _ in range(100):
            if moved.is_file() and not target.exists():
                break
            self.wait_for_events()
        self.assert_export(moved, public_rows, ["HiddenTab"])
        self.assertFalse(target.exists())
        self.assertFalse((self.folder / ".mcsv").exists())
        private.close(True)

    def test_merged_values_not_disclosed_even_with_hidden_anchor(self):
        doc = self.new_book("PUBLIC")
        sheet = doc.Sheets.getByIndex(0)
        cells = sheet.getCellRangeByPosition(0, 0, 1, 1)
        cells.setDataArray((("PUBLIC", "SECRET"), ("SECRET", "SECRET")))
        cells.merge(True)
        folder = self.folder / "merged"
        folder.mkdir()
        manifest = folder / "merged.mcsv"
        doc.storeToURL(manifest.as_uri(), self.options)
        self.assert_export(manifest, {"Shared": [["PUBLIC", ""], ["", ""]]})
        sheet.Columns.getByIndex(0).IsVisible = False
        other = folder / "partial.mcsv"
        doc.storeToURL(other.as_uri(), self.options)
        self.assert_export(other, {"Shared": [[""], [""]]})
        doc.close(True)

    def test_open_and_edit_only_the_changed_csv(self):
        path, root = self.make_workspace(
            "book",
            {"First": b"original;001\r\n", "Second": b'"unchanged";"001"\n'},
            saved_at="2025-12-01",
        )

        def contents():
            return {
                p: p.read_bytes()
                for p in path.parent.rglob("*")
                if p.is_file() and not p.name.startswith(".~lock")
            }

        expected = contents()
        for value in (None, "first edit", "second edit"):
            doc = self.open_workspace(path)
            self.assertEqual(contents(), expected)
            if value:
                doc.Sheets.getByIndex(0).getCellByPosition(0, 0).String = value
                doc.store()
                expected[root / "First.csv"] = (value + ";001\r\n").encode("utf-8")
            doc.close(True)
            self.assertEqual(contents(), expected)
            self.assertEqual(set(root.parent.iterdir()), {root})

    def make_workspace(self, name, files, **metadata):
        folder = self.folder / name
        path = folder / (name + ".mcsv")
        root = folder / ".mcsv" / path.name
        root.mkdir(parents=True)
        entries = []
        for label, raw in files.items():
            entry = dict(name=label, file=label + ".csv", delimiter=";", encoding="utf-8")
            entries.append(entry)
            (root / entry["file"]).write_bytes(raw)
        data = dict(
            format="mcsv",
            version=2,
            default_delimiter=";",
            sheets=entries,
            data_directory=path.name,
            **metadata,
        )
        path.write_text(json.dumps(data), encoding="utf-8")
        return path, root

    def open_workspace(self, path):
        doc = self.desktop.loadComponentFromURL(path.as_uri(), "_blank", 0, self.hidden)
        self.assertIsNotNone(doc)
        return doc

    def test_embedded_newlines_in_hidden_and_edited_sheets(self):
        raw = b'"a\r\nb";"c\rd";"e\nf";"old"\n'
        path, root = self.make_workspace("lines", {"First": raw, "Hidden": raw})
        data = json.loads(path.read_text(encoding="utf-8"))
        data["sheets"][1]["visible"] = False
        path.write_text(json.dumps(data), encoding="utf-8")
        doc = self.open_workspace(path)
        try:
            sheet = doc.Sheets.getByIndex(0)
            sheet.getCellByPosition(3, 0).String = "new"
            doc.store()
            self.assertEqual((root / "Hidden.csv").read_bytes(), raw)
            self.assertEqual((root / "First.csv").read_bytes(), b'"a\r\nb";"c\rd";"e\nf";new\r\n')
            sheet.getCellByPosition(0, 0).String = "a\nedited"
            doc.store()
            self.assertEqual(
                (root / "First.csv").read_bytes(), b'"a\nedited";"c\rd";"e\nf";new\r\n'
            )
        finally:
            doc.close(True)

    def test_row_width_updates_only_on_successful_in_place_save(self):
        path, root = self.make_workspace("width", {"A": b"id;number\r\n11\r\n"})
        doc = self.open_workspace(path)
        try:
            sheet = doc.Sheets.getByIndex(0)
            sheet.getCellByPosition(1, 1).String = "3"
            sheet.getCellByPosition(2, 1).String = "4"
            doc.store()
            sheet.getCellByPosition(2, 1).String = ""
            doc.store()
            self.assertEqual((root / "A.csv").read_bytes(), b"id;number\r\n11;3;\r\n")
            sheet.getCellByPosition(3, 1).String = "copy"
            doc.storeToURL((self.folder / "copy.mcsv").as_uri(), self.options)
            sheet.getCellByPosition(3, 1).String = ""
            doc.store()
            self.assertEqual((root / "A.csv").read_bytes(), b"id;number\r\n11;3;\r\n")
        finally:
            doc.close(True)

    def test_metadata_follows_sheet_identity_after_rename_and_reuse(self):
        path, root = self.make_workspace("meta", {"A": b"a\n", "B": b"b\n"})
        data = json.loads(path.read_text(encoding="utf-8"))
        for item in data["sheets"]:
            item["custom"] = {"original": item["name"]}
        path.write_text(json.dumps(data), encoding="utf-8")
        doc = self.open_workspace(path)
        try:
            doc.Sheets.getByName("A").Name = "Temp"
            doc.Sheets.getByName("B").Name = "A"
            doc.Sheets.getByName("Temp").Name = "B"
            doc.store()
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual([s["custom"]["original"] for s in saved["sheets"]], ["A", "B"])
            self.assertEqual((root / "B.csv").read_bytes(), b"a\r\n")
            self.assertEqual((root / "A.csv").read_bytes(), b"b\r\n")
            doc.Sheets.getByName("B").Name = "Renamed"
            doc.store()
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["sheets"][0]["custom"], {"original": "A"})
            doc.Sheets.removeByName("A")
            doc.Sheets.insertNewByName("A", 1)
            doc.Sheets.getByName("A").getCellByPosition(0, 0).String = "fresh"
            doc.store()
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("custom", saved["sheets"][1])
            self.assertEqual((root / "A.csv").read_bytes(), b"fresh\r\n")
        finally:
            doc.close(True)

    def test_old_cp1251_and_ragged_rows_survive_in_place_save(self):
        uid, sid = uuid.uuid4().hex, uuid.uuid4().hex
        folder = self.folder / "legacy"
        folder.mkdir()
        path = folder / "legacy.mcsv"
        original = folder / ".mcsv" / uid / uuid.uuid4().hex / (sid + ".csv")
        original.parent.mkdir(parents=True)
        original.write_bytes("Иван,001,\r\nстрока\r\n,,\r\n".encode("cp1251"))
        entry = dict(
            id=sid,
            name="Оценки",
            encoding="cp1251",
            delimiter=",",
            file=original.relative_to(folder).as_posix(),
        )
        path.write_text(
            json.dumps(dict(id=uid, version=1, format="mcsv", sheets=[entry])), encoding="utf-8"
        )
        doc = self.desktop.loadComponentFromURL(path.as_uri(), "_blank", 0, self.hidden)
        self.assertIsNotNone(doc)
        sheet = doc.Sheets.getByName("Оценки")
        self.assertEqual(sheet.getCellByPosition(1, 0).String, "001")
        sheet.getCellByPosition(0, 0).String = "Пётр"
        doc.store()
        doc.close(True)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 2)
        updated = folder / ".mcsv" / data["data_directory"] / data["sheets"][0]["file"]
        self.assertEqual(updated.read_bytes(), "Пётр,001,\r\nстрока\r\n,,\r\n".encode("cp1251"))
        reopened = self.desktop.loadComponentFromURL(path.as_uri(), "_blank", 0, self.hidden)
        self.assertEqual(reopened.Sheets.getByName("Оценки").getCellByPosition(0, 0).String, "Пётр")
        reopened.close(True)


@unittest.skipUnless(SOFFICE, "Укажите MCSV_SOFFICE и запустите тест с Python UNO из LibreOffice.")
class CalcSessionTests(SessionCases, unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name).resolve()
        profile = "-env:UserInstallation=" + (self.folder / "profile").as_uri()
        office = Path(SOFFICE)
        subprocess.run(
            [office.with_name("unopkg"), "add", profile, PACKAGE], check=True, timeout=90
        )
        pipe = "pipe,name=mcsv_" + uuid.uuid4().hex
        process = subprocess.Popen(
            [
                office,
                profile,
                "--headless",
                "--norestore",
                "--nodefault",
                "--accept=" + pipe + ";urp;StarOffice.ComponentContext",
            ]
        )
        self.addCleanup(process.wait, timeout=15)
        self.addCleanup(process.terminate)
        self.desktop = connect(pipe, process)
        self.addCleanup(self.desktop.terminate)
        self.configure()
