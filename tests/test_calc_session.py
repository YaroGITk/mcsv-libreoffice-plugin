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


@unittest.skipUnless(SOFFICE, "set MCSV_SOFFICE and run with LibreOffice's Python UNO bindings")
class CalcSessionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name).resolve()
        profile = "-env:UserInstallation=" + (self.folder / "profile").as_uri()
        office = Path(SOFFICE)
        subprocess.run([office.with_name("unopkg"), "add", profile, PACKAGE], check=True, timeout=90)
        pipe = "pipe,name=mcsv_" + uuid.uuid4().hex
        process = subprocess.Popen([
            office, profile, "--headless", "--norestore", "--nodefault",
            "--accept=" + pipe + ";urp;StarOffice.ComponentContext",
        ])
        self.addCleanup(process.wait, timeout=15)
        self.addCleanup(process.terminate)
        self.desktop = connect(pipe, process)
        self.addCleanup(self.desktop.terminate)
        self.hidden = (property_value("Hidden", True),)
        self.options = self.hidden + (property_value("FilterName", "MCSV Workspace"),)

    def new_book(self, value):
        doc = self.desktop.loadComponentFromURL("private:factory/scalc", "_blank", 0, self.hidden)
        sheet = doc.Sheets.getByIndex(0)
        sheet.Name = "Shared"
        sheet.getCellByPosition(0, 0).String = value
        return doc

    def assert_export(self, manifest, expected):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual([item["name"] for item in data["sheets"]], list(expected))
        root = manifest.parent / ".mcsv" / manifest.name
        self.assertEqual(data["data_directory"], manifest.name)
        self.assertEqual(set(root.iterdir()), {root / (name + ".csv") for name in expected})
        for item in data["sheets"]:
            with (root / item["file"]).open(encoding="utf-8", newline="") as stream:
                self.assertEqual(list(csv.reader(stream, delimiter=item["delimiter"])), expected[item["name"]])
        for path in manifest.parent.rglob("*"):
            self.assertNotEqual(path.name, ".backups")
            if path.is_file() and not path.name.startswith(".~lock"):
                self.assertNotIn(b"SECRET", path.read_bytes())

    def test_two_open_documents_in_one_process(self):
        import uno

        private = self.new_book("Private value")
        public = self.new_book("Public value")
        private.Sheets.insertNewByName("Other", 1)
        private.Sheets.getByName("Other").getCellByPosition(0, 0).String = "Private only"
        public.Sheets.insertNewByName("SECRET_TAB", 0)
        hidden = public.Sheets.getByName("SECRET_TAB")
        hidden.getCellByPosition(0, 0).String = "SECRET"
        hidden.IsVisible = False
        public.Sheets.insertNewByName("Table", 2)
        table = public.Sheets.getByName("Table")
        cells = table.getCellRangeByPosition(0, 0, 4, 4)
        cells.setDataArray((
            ("SECRET", "SECRET", "Group", "SECRET", "Value"),
            ("SECRET", "SECRET", "Keep", "SECRET", "First"),
            ("SECRET", "SECRET", "Filter", "SECRET", "SECRET"),
            ("SECRET", "SECRET", "Manual", "SECRET", "SECRET"),
            ("SECRET", "SECRET", "Keep", "SECRET", "Last"),
        ))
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

        private_rows = {"Shared": [["Private value"]], "Other": [["Private only"]]}
        public_rows = {
            "Shared": [["Public value"]],
            "Table": [["Group", "Value"], ["Keep", "First"], ["Keep", "Last"]],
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
            self.assert_export(manifest, expected)

        target = self.folder / "export.mcsv"
        public.storeAsURL(target.as_uri(), self.options)
        moved = self.folder / "export" / target.name
        for attempt in range(100):
            if moved.is_file() and not target.exists():
                break
            time.sleep(0.1)
        self.assert_export(moved, public_rows)
        self.assertFalse(target.exists())
        self.assertFalse((self.folder / ".mcsv").exists())
        private.close(True)
