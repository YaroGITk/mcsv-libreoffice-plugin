import json
import os
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOFFICE = os.environ.get("MCSV_SOFFICE")


def write_spreadsheet(path, names, hidden):
    tables = "".join(
        f'<table:table table:name="{name}" table:style-name="{("hidden" if name in hidden else "shown")}">'
        f'<table:table-row><table:table-cell office:value-type="string"><text:p>{name}</text:p>'
        "</table:table-cell></table:table-row></table:table>"
        for name in names
    )
    path.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
 office:mimetype="application/vnd.oasis.opendocument.spreadsheet" office:version="1.3">
 <office:automatic-styles>
 <style:style style:name="shown" style:family="table"><style:table-properties table:display="true"/></style:style>
 <style:style style:name="hidden" style:family="table"><style:table-properties table:display="false"/></style:style>
 </office:automatic-styles><office:body><office:spreadsheet>{tables}</office:spreadsheet></office:body>
</office:document>""",
        encoding="utf-8",
    )


@unittest.skipUnless(SOFFICE, "Соберите OXT и укажите путь к soffice в MCSV_SOFFICE.")
class CalcTests(unittest.TestCase):
    def test_ods_round_trip_preserves_sheet_visibility(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary).resolve()
            profile = "-env:UserInstallation=" + (folder / "profile").as_uri()
            office = Path(SOFFICE)
            package = ROOT / "dist/csvworkspace-mcsv.oxt"
            subprocess.run(
                [office.with_name("unopkg"), "add", profile, package], check=True, timeout=90
            )

            def convert(source, output, file_format, target):
                subprocess.run(
                    [
                        office,
                        profile,
                        "--headless",
                        "--convert-to",
                        file_format,
                        "--outdir",
                        output,
                        source,
                    ],
                    check=True,
                    timeout=90,
                )
                self.assertTrue(target.is_file(), target)

            names = [f"Sheet{index}" for index in range(1, 9)]
            visible = ["Sheet2", "Sheet5", "Sheet8"]
            hidden = set(names) - set(visible)
            source = folder / "book.ods"
            neighbor = folder / "neighbor.ods"
            for target, tab_names, hidden_names in (
                (source, names, hidden),
                (neighbor, ["Other"], set()),
            ):
                fixture = target.with_suffix(".fods")
                write_spreadsheet(fixture, tab_names, hidden_names)
                convert(fixture, folder, "ods", target)
            before = neighbor.read_bytes()
            bundle = folder / "book"
            bundle.mkdir()
            manifest = bundle / "book.mcsv"
            convert(source, bundle, "mcsv:MCSV Workspace", manifest)
            entries = json.loads(manifest.read_text(encoding="utf-8"))["sheets"]
            self.assertEqual([entry["name"] for entry in entries], names)
            self.assertEqual([e["name"] for e in entries if e.get("visible", True)], visible)
            csv_root = bundle / ".mcsv" / manifest.name
            self.assertEqual(
                set(csv_root.iterdir()), {csv_root / (name + ".csv") for name in names}
            )
            for entry in entries:
                csv_path = bundle / ".mcsv" / manifest.name / entry["file"]
                self.assertEqual(csv_path.read_text(encoding="utf-8").strip(), entry["name"])
            workbook = folder / "book.xlsx"
            convert(manifest, folder, "xlsx:Calc MS Excel 2007 XML", workbook)
            with zipfile.ZipFile(workbook) as archive:
                sheets = ET.fromstring(archive.read("xl/workbook.xml")).findall(".//{*}sheet")
            self.assertEqual([sheet.get("name") for sheet in sheets], names)
            self.assertEqual(
                [
                    sheet.get("name")
                    for sheet in sheets
                    if sheet.get("state", "visible") == "visible"
                ],
                visible,
            )
            self.assertEqual(neighbor.read_bytes(), before)
