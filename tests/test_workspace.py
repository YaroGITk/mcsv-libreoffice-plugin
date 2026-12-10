import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python/pythonpath"))
from mcsv import core


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "example.mcsv"
        self.config = core.new_config()
        self.config["sheets"] = [core.new_sheet("Public"), core.new_sheet("Draft")]

    def test_cr_in_csv_cell_roundtrips(self):
        rows = [[["left\rright", "next"], ["\r\n", "\n"]], []]
        core.save_workspace(self.path, self.config, rows)
        self.assertEqual(core.read_workspace(self.path)[1], rows)

    def test_hidden_sheet_survives_save_and_backup(self):
        self.config["sheets"][1]["visible"] = False
        original = core.save_workspace(self.path, self.config, [[["old"]], [["draft"]]])
        self.assertIs(original["sheets"][1]["visible"], False)
        core.save_workspace(self.path, original, [[["edited"]], [["draft"]]])
        backup, = core.backup_root(self.path).glob("*.zip")
        with zipfile.ZipFile(backup) as archive:
            saved = core.decode(archive.read(self.path.name))
            self.assertIs(saved["sheets"][1]["visible"], False)

    def test_invalid_visibility(self):
        for flags in ((False, False), (True, "false"), (True, 0)):
            with self.subTest(flags=flags):
                for item, flag in zip(self.config["sheets"], flags):
                    item["visible"] = flag
                with self.assertRaises(core.FormatError):
                    core.validate(self.config)
