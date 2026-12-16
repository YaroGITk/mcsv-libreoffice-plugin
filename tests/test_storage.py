import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python/pythonpath"))
from mcsv import core


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.p = self.folder / "book.mcsv"
        self.cfg = core.new_config()
        self.cfg["sheets"] = [core.new_sheet("Лист")]
        self.d = core.save_workspace(self.p, self.cfg, [[["original"]]])
        self.csv = core.data_root(self.p) / "Лист.csv"

    def prepare(self):
        snapshot = core.stage_snapshot(self.p, self.d, [[["edited"]]])
        self.addCleanup(snapshot.release)
        return snapshot

    def test_repeat_interrupted_rollback(self):
        s = self.prepare()
        s.install()
        unlink = Path.unlink

        def interrupt(path, *args, **kwargs):
            if path == s.journal:
                raise OSError("interrupted")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", interrupt), self.assertRaises(OSError):
            s.abort()
        self.assertTrue(s.journal.exists())
        self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "original")
        core.recover(self.p)
        core.recover(self.p)
        self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "original")
        self.assertFalse(s.journal.exists())

    def test_missing_or_corrupt_new_csv_keeps_last_complete_version(self):
        s = self.prepare()
        s.install()
        self.p.write_bytes(core.encode(s.data))
        s.release()
        for content in (None, b"truncated"):
            if content is None:
                self.csv.unlink()
            else:
                self.csv.write_bytes(content)
            with self.assertRaises(core.ConflictError):
                core.recover(self.p)
            self.assertEqual((s.old / self.csv.name).read_text(encoding="utf-8").strip(), "original")
            self.assertTrue(s.journal.exists())

    def test_interrupted_prepare_and_noop(self):
        for value in ("edited", "original"):
            s = core.stage_snapshot(self.p, self.d, [[[value]]])
            s.release()
            core.recover(self.p)
            self.assertFalse(s.stage.exists())
            self.assertFalse(s.journal.exists())
            self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "original")

    def test_read_only_will_not_recover_or_initialize(self):
        s = self.prepare()
        s.install()
        s.release()
        with self.assertRaises(core.ConflictError):
            core.read_manifest(self.p, read_only=True)
        self.assertTrue(s.journal.exists())
        self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "edited")
        self.assertEqual(core.read_manifest(self.p), self.d)
        self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "original")

    def test_recovery_at_each_rename(self):
        replace = os.replace
        for n in (1, 2):
            s = self.prepare()
            count = 0

            def cut(a, b):
                nonlocal count
                replace(a, b)
                if Path(b) in (s.old, s.root):
                    count += 1
                    if count == n:
                        raise KeyboardInterrupt()

            with patch("os.replace", side_effect=cut), self.assertRaises(KeyboardInterrupt):
                s.install()
            s.release()
            core.recover(self.p)
            core.recover(self.p)
            self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "original")
            self.assertFalse(s.old.exists())
            self.assertFalse(s.stage.exists())

    def test_legacy_journal_without_digests(self):
        s = self.prepare()
        s.install()
        s.release()
        info = json.loads(s.journal.read_text(encoding="utf-8"))
        s.journal.write_text(json.dumps({key: info[key] for key in ("stage", "old", "data", "previous")}), encoding="utf-8")
        core.recover(self.p)
        self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "original")

    def test_foreign_file_in_staged_directory_never_deleted(self):
        s = self.prepare()
        s.release()
        other = s.stage / "foreign.txt"
        other.write_text("keep")
        with self.assertRaises(core.ConflictError):
            core.recover(self.p)
        self.assertEqual(other.read_text(encoding="utf-8"), "keep")

    def test_external_edit_after_expected_check_not_adopted(self):
        expected = core.fingerprint(self.p)
        check = core.check_unchanged
        changed = []

        def edit(*args, **kwargs):
            result = check(*args, **kwargs)
            if not changed:
                self.csv.write_text("external")
                changed.append(True)
            return result

        with patch.object(core, "check_unchanged", edit), self.assertRaises(core.ConflictError):
            core.save_workspace(self.p, self.d, [[["mine"]]], expected)
        self.assertEqual(self.csv.read_text(encoding="utf-8"), "external")

    def test_lock_is_shared_across_temporary_directories(self):
        lock = self.folder / ".mcsv" / ".locks" / "book.lock"
        first = core.SaveLock(lock)
        try:
            with patch("tempfile.gettempdir", return_value=str(self.folder)):
                with self.assertRaises(core.ConflictError):
                    second = core.SaveLock(lock)
                    second.release()
        finally:
            first.release()
        core.SaveLock(lock).release()

    def test_empty_and_failed_bundle(self):
        p = self.folder / "b" / "b.mcsv"
        d = core.new_config()
        d["sheets"] = [core.new_sheet()]
        d["sheets"][0]["encoding"] = "ascii"
        with self.assertRaises((UnicodeError, core.FormatError)):
            core.save_workspace(p, d, [[["й"]]])
        self.assertFalse((p.parent / ".mcsv" / ".bundle").exists())
        p.touch()
        core.initialize_empty(p)
        self.assertEqual(core.bundle_path(p.with_name("other.mcsv")), p.with_name("other.mcsv"))
        self.assertEqual(core.read_workspace(p)[1], [[]])

    def test_alias_and_unreadable_neighbor(self):
        alias = self.folder / "copy.MCSV"
        shutil.copyfile(self.p, alias)
        for damaged in (False, True):
            if damaged:
                alias.write_text("{")
            with self.assertRaises(core.ConflictError):
                core.save_workspace(self.p, self.d, [[["mine"]]])
            self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "original")

    def legacy(self):
        path = self.folder / "v1.mcsv"
        uid, sid = "a" * 32, "b" * 32
        rel = ".mcsv/{}/{}/{}.csv".format(uid, "c" * 32, sid)
        sheet = dict(id=sid, name="Лист", encoding="cp1251", delimiter=",", file=rel)
        data = dict(id=uid, version=1, format="mcsv", sheets=[sheet])
        path.write_bytes(core.encode(data))
        csv_path = self.folder / rel
        csv_path.parent.mkdir(parents=True)
        csv_path.write_bytes("ёж,01\r\n".encode("cp1251"))
        return path, csv_path

    def test_v1_upgrade_foreign_files(self):
        path, old = self.legacy()
        extra = old.parents[1] / "notes.txt"
        extra.write_text("keep")
        config, rows = core.read_workspace(path)
        self.assertEqual(rows, [[["ёж", "01"]]])
        upgraded = core.save_workspace(path, config, rows)
        self.assertEqual(upgraded["version"], 2)
        self.assertEqual(core.read_workspace(path)[1], rows)
        self.assertEqual(extra.read_text(encoding="utf-8"), "keep")

    def test_shared_v1_uppercase(self):
        path, old = self.legacy()
        other = self.folder / "other.MCSV"
        shutil.copyfile(path, other)
        config, rows = core.read_workspace(path)
        core.save_workspace(path, config, rows)
        self.assertTrue(old.is_file())
        self.assertEqual(core.read_workspace(other)[1], rows)

    def test_large_field_unicode_names_and_encoding(self):
        self.cfg["sheets"][0]["name"] = "Д" * 150
        rows = [[["а" * 131073]]]
        core.save_workspace(self.p, self.cfg, rows)
        self.assertEqual(core.read_workspace(self.p)[1], rows)
        self.d["sheets"][0]["encoding"] = "base64_codec"
        with self.assertRaises(core.FormatError):
            core.validate(self.d)

    def test_oversize_json_and_csv_rejected_before_replace(self):
        with patch.object(core, "MAX_MANIFEST_BYTES", 400):
            with self.assertRaises(core.FormatError):
                core.encode(dict(self.d, note="x" * 500))
        with patch.object(core, "MAX_FIELD_CHARS", 10):
            with self.assertRaises(core.FormatError):
                core.save_workspace(self.p, self.d, [[["x" * 11]]])
        self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "original")

    def test_linear_validation(self):
        cfg = core.new_config()
        cfg["sheets"] = [core.new_sheet("Sheet" + str(i)) for i in range(50)]
        data = core.save_workspace(self.p, cfg, [[] for _ in cfg["sheets"]])
        with patch.object(core.legacy, "validate_name", wraps=core.legacy.validate_name) as check:
            core.fingerprint(self.p, data)
            self.assertEqual(check.call_count, 50)


    def test_old_v2_without_directory_and_default_delimiter(self):
        config = dict(self.d)
        config.pop("data_directory")
        config.pop("default_delimiter")
        self.p.write_bytes(core.encode(config))
        original = core.read_workspace(self.p)
        self.assertEqual(original[0], config)
        updated = core.save_workspace(self.p, *original)
        self.assertEqual(updated["default_delimiter"], ";")
        self.assertEqual(core.read_workspace(self.p)[1], [[["original"]]])

    def test_renaming_manifest_does_not_rename_csv_directory(self):
        renamed = self.p.with_name("renamed.mcsv")
        self.p.rename(renamed)
        saved = core.save_workspace(renamed, self.d, [[["edited"]]])
        self.assertEqual(saved["data_directory"], self.p.name)
        self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "edited")

    def test_state_digest_uses_the_parsed_manifest_bytes(self):
        decode = core.decode
        changed = dict(self.d, default_delimiter=",")
        calls = []

        def external_edit(raw):
            state = decode(raw)
            calls.append(1)
            if len(calls) == 2:
                self.p.write_bytes(core.encode(changed))
            return state

        with patch.object(core, "decode", external_edit):
            config, baseline = core.read_state(self.p)
        self.assertEqual(config, self.d)
        self.assertEqual(core.read_manifest(self.p), changed)
        with self.assertRaises(core.ConflictError):
            core.check_unchanged(self.p, baseline, config)

    def test_partial_first_install_is_cleaned(self):
        new = self.folder / "new.mcsv"
        snapshot = core.stage_snapshot(new, self.cfg, [[["test"]]])
        snapshot.install()
        snapshot.release()
        core.recover(new)
        core.recover(new)
        self.assertFalse(snapshot.root.exists())
        self.assertFalse(snapshot.journal.exists())

    def test_new_manifest_recovery_can_repeat_after_cleanup(self):
        s = self.prepare()
        s.install()
        core.atomic_write(self.p, core.encode(s.data))
        s.release()
        (s.old / self.csv.name).unlink()
        core.recover(self.p)
        core.recover(self.p)
        self.assertFalse(s.old.exists())
        self.assertFalse(s.journal.exists())
        self.assertEqual(core.read_workspace(self.p)[1], [[["edited"]]])

    def test_broken_or_inconsistent_journal_retains_both_versions(self):
        s = self.prepare()
        s.install()
        s.release()
        info = json.loads(s.journal.read_bytes())
        for invalid in (b"{", b"{}", json.dumps(dict(info, old="unknown")).encode()):
            s.journal.write_bytes(invalid)
            with self.assertRaises(core.FormatError):
                core.recover(self.p)
            self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "edited")
            self.assertTrue((s.old / self.csv.name).exists())

    def test_legacy_unshared_upgrade_cleans_only_owned_csv(self):
        path, old = self.legacy()
        config, rows = core.read_workspace(path)
        core.save_workspace(path, config, rows)
        self.assertFalse(old.exists())
        self.assertEqual(core.read_workspace(path)[1], rows)

    def test_cancel_during_stage_releases_lock_and_removes_only_stage(self):
        from mcsv.cells import Cancelled

        def interrupted():
            yield ["part"]
            raise Cancelled()

        with self.assertRaises(Cancelled):
            core.save_workspace(self.p, self.d, [interrupted()])
        self.assertEqual(list(self.csv.parent.parent.iterdir()), [self.csv.parent])
        self.assertEqual(core.read_workspace(self.p)[1], [[["original"]]])
        core.save_workspace(self.p, self.d, [[["after"]]])

    def test_csv_reader_restores_process_field_limit(self):
        import csv

        old = csv.field_size_limit()
        reader = core.iter_sheet(self.csv, self.d["sheets"][0])
        try:
            self.assertEqual(next(reader), ["original"])
            self.assertEqual(csv.field_size_limit(), old)
        finally:
            reader.close()

    def test_invalid_manifest_entries(self):
        for change in ({"file": "../A.csv"}, {"file": "x/y.csv"}, {"name": ""},
                       {"delimiter": '"'}, {"encoding": None}, {"encoding": "unknown"},
                       {"visible": 0}):
            item = dict(self.d["sheets"][0], **change)
            with self.subTest(change=change), self.assertRaises(core.FormatError):
                core.validate(dict(self.d, sheets=[item]))
        for version in (True, 1.0, 3, "2"):
            with self.assertRaises(core.FormatError):
                core.validate(dict(self.d, version=version))
