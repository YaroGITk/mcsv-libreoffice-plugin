import sys
import tempfile
import unittest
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

    def test_repeated_save_keeps_only_current_csv(self):
        saved = core.save_workspace(self.path, self.config, [[["old"]], [["draft"]]])
        saved["sheets"].pop()
        for value in ("edited", "final", "final"):
            saved = core.save_workspace(self.path, saved, [[[value]]])
        self.assertEqual(core.read_workspace(self.path)[1], [[["final"]]])
        self.assertEqual(
            set(self.path.parent.rglob("*")),
            {
                self.path,
                self.path.parent / ".mcsv",
                core.data_root(self.path),
                core.data_root(self.path) / "Public.csv",
            },
        )

    def test_unlisted_files_block_save_without_removing_them(self):
        rows = [[["old"]], [["draft"]]]
        saved = core.save_workspace(self.path, self.config, rows)
        foreign = core.data_root(self.path) / "unrelated.csv"
        foreign.write_bytes(b"private")
        with self.assertRaises(core.ConflictError):
            core.save_workspace(self.path, saved, [[["new"]], []])
        self.assertEqual(foreign.read_bytes(), b"private")
        self.assertEqual(core.read_workspace(self.path), (saved, rows))

    def test_orphan_files_block_new_export(self):
        root = core.data_root(self.path)
        root.mkdir(parents=True)
        foreign = root / "other.csv"
        foreign.write_bytes(b"private")
        with self.assertRaises(core.ConflictError):
            core.save_workspace(self.path, self.config, [[], []])
        self.assertFalse(self.path.exists())
        self.assertEqual(list(root.iterdir()), [foreign])
        self.assertEqual(foreign.read_bytes(), b"private")

    def test_preparing_a_save_never_creates_archives_or_replaces_csv(self):
        rows = [[["original"]], []]
        saved = core.save_workspace(self.path, self.config, rows)
        before = set(self.path.parent.rglob("*"))
        plan = core.prepare_save(self.path, saved, [[["changed"]], []])
        try:
            self.assertEqual(core.read_workspace(self.path), (saved, rows))
            self.assertEqual(set(plan.files), {"Public.csv"})
            extra = set(self.path.parent.rglob("*")) - before
            locks = self.path.parent / ".mcsv" / ".locks"
            self.assertEqual(extra, {locks, locks / "example.mcsv.lock"})
        finally:
            plan.close()
        self.assertEqual(core.read_workspace(self.path), (saved, rows))
        self.assertEqual(set(self.path.parent.rglob("*")), before)

    def test_older_manifest_with_hidden_sheets_can_still_be_read(self):
        saved = core.save_workspace(self.path, self.config, [[["old"]], [["draft"]]])
        saved["sheets"][1]["visible"] = False
        self.path.write_bytes(core.encode(saved))
        self.assertEqual(core.read_manifest(self.path), saved)

    def test_toggle_visibility_preserves_csv_and_clears_stale_flag(self):
        rows = [[["visible"]], [["hidden"]]]
        config = core.save_workspace(self.path, self.config, rows)
        draft = core.data_root(self.path) / "Draft.csv"
        before = (draft.read_bytes(), draft.stat().st_mtime_ns)
        for visible in (False, True, False):
            cfg = core.new_config()
            cfg["sheets"] = [core.new_sheet("Public"), core.new_sheet("Draft")]
            if not visible:
                cfg["sheets"][1]["visible"] = False
            config = core.save_workspace(self.path, cfg, rows, core.fingerprint(self.path))
            self.assertEqual(config["sheets"][1].get("visible", True), visible)
            self.assertEqual(core.read_workspace(self.path), (config, rows))
            self.assertEqual((draft.read_bytes(), draft.stat().st_mtime_ns), before)

    def test_invalid_visibility(self):
        for flags in ((False, False), (True, "false"), (True, 0)):
            with self.subTest(flags=flags):
                for item, flag in zip(self.config["sheets"], flags):
                    item["visible"] = flag
                with self.assertRaises(core.FormatError):
                    core.validate(self.config)
