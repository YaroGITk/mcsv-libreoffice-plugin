import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python/pythonpath"))
from mcsv import core, save, storage, validation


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

    def tree(self):
        return {
            p.relative_to(self.folder): p.read_bytes() if p.is_file() else None
            for p in self.folder.rglob("*")
        }

    def test_legacy_journal_never_replayed_or_deleted(self):
        hidden = self.csv.parent.parent
        old = hidden / ".book.mcsv-old-a"
        old.mkdir()
        (old / self.csv.name).write_bytes(b"only good copy")
        self.csv.write_bytes(b"")
        journal = hidden / ".txn-book.mcsv.json"
        for contents in (b"{", b'{"stage":".book.mcsv-new-a","old":".book.mcsv-old-a"}'):
            journal.write_bytes(contents)
            before = self.tree()
            for read in (core.read_manifest, core.read_state, core.read_workspace):
                with self.assertRaises(core.ConflictError):
                    read(self.p)
            with self.assertRaises(core.ConflictError):
                core.save_workspace(self.p, self.d, [[["mine"]]])
            self.assertEqual(before, self.tree())

    def test_unrelated_legacy_artifacts_are_left_alone(self):
        unrelated = self.csv.parent.parent / ".txn-other.mcsv.json"
        unrelated.write_bytes(b"foreign")
        core.save_workspace(self.p, self.d, [[["mine"]]])
        self.assertEqual(unrelated.read_bytes(), b"foreign")
        self.assertEqual(core.read_workspace(self.p)[1], [[["mine"]]])

    def test_unchanged_save_skips_all_replacements(self):
        with patch.object(save, "staged_write", side_effect=AssertionError("unexpected write")):
            core.save_workspace(self.p, *core.read_workspace(self.p))

    def test_one_edit_keeps_manifest_bytes_custom_names_and_other_csv(self):
        self.d["sheets"].append(core.new_sheet("Two"))
        data = core.save_workspace(self.p, self.d, [[["original"]], [["two"]]])
        data["sheets"][0]["file"] = "custom.csv"
        data["saved_at"] = "2025-01-01"
        custom = self.csv.with_name("custom.csv")
        self.csv.rename(custom)
        self.p.write_text(json.dumps(data), encoding="utf-8")
        before = self.tree()
        with patch.object(save, "staged_write", wraps=save.staged_write) as write:
            core.save_workspace(self.p, self.d, [[["edit"]], [["two"]]], core.fingerprint(self.p))
        self.assertEqual([c.args[0] for c in write.call_args_list], [custom])
        before[custom.relative_to(self.folder)] = b"edit\r\n"
        self.assertEqual(self.tree(), before)

    def test_export_never_inherits_previous_documents_private_metadata(self):
        self.d["note"] = "PRIVATE"
        self.d["sheets"][0]["comment"] = "PRIVATE"
        self.p.write_bytes(core.encode(self.d))
        core.save_workspace(self.p, self.cfg, [[["public"]]])
        self.assertNotIn(b"PRIVATE", self.p.read_bytes())
        self.assertEqual(core.read_workspace(self.p)[1], [[["public"]]])

    def test_untouched_csv_keeps_quoting_and_lf_when_other_sheet_changes(self):
        self.d["sheets"].append(core.new_sheet("B"))
        core.save_workspace(self.p, self.d, [[["one"]], [["two"]]])
        original = b'"one";"001"\n"two";"a;b"\n'
        self.csv.write_bytes(original)
        data, before = core.read_state(self.p)
        _, rows = core.read_workspace(self.p, data)
        rows[1][0][0] = "edit"
        core.save_workspace(self.p, data, rows, before)
        self.assertEqual(self.csv.read_bytes(), original)
        self.assertEqual(core.read_workspace(self.p)[1], rows)
        data["sheets"][0]["delimiter"] = ","
        core.save_workspace(self.p, data, rows, core.fingerprint(self.p))
        self.assertIn(b"one,001", self.csv.read_bytes())
        self.assertEqual(core.read_workspace(self.p)[1], rows)

    def test_multiline_unicode_and_bom_written_once(self):
        rows = [["ёж", "a;b"], ["текст\nв кавычках", "001"]]
        for encoding in ("utf-8-sig", "utf-16", "cp1251"):
            with self.subTest(encoding=encoding):
                self.cfg["sheets"][0]["encoding"] = encoding
                core.save_workspace(self.p, self.cfg, [rows])
                self.assertEqual(
                    self.csv.read_bytes(),
                    'ёж;"a;b"\r\n"текст\nв кавычках";001\r\n'.encode(encoding),
                )
                self.assertEqual(core.read_workspace(self.p)[1], [rows])

    def test_sheet_rename_and_removal_do_not_leave_old_data(self):
        self.d["sheets"][0]["name"] = "New"
        data = core.save_workspace(self.p, self.d, [[["replacement"]]])
        self.assertEqual(data["sheets"][0]["file"], "New.csv")
        self.assertEqual(list(self.csv.parent.iterdir()), [self.csv.parent / "New.csv"])
        self.assertEqual(core.read_workspace(self.p)[1], [[["replacement"]]])

    def test_csv_replace_failure_leaves_original_and_cleans_only_own_temp(self):
        before = self.tree()
        with (
            patch.object(os, "replace", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            core.save_workspace(self.p, self.d, [[["edit"]]])
        self.assertEqual(before, self.tree())
        core.save_workspace(self.p, self.d, [[["next"]]])

    def test_manifest_staging_failure_does_not_publish_any_csv(self):
        before = self.tree()
        self.d["sheets"].append(core.new_sheet("Added"))
        stage = save.staged_write

        def fail_manifest(path, *args, **kwargs):
            if path == self.p:
                raise PermissionError("denied")
            return stage(path, *args, **kwargs)

        with patch.object(save, "staged_write", fail_manifest), self.assertRaises(PermissionError):
            core.save_workspace(self.p, self.d, [[["edit"]], [["new"]]])
        self.assertEqual(before, self.tree())

    def test_late_external_changes_are_preserved_and_prevent_confirmation(self):
        for path in (self.p, self.csv):
            with self.subTest(path=path):
                old = path.read_bytes()
                plan = core.prepare_save(self.p, self.d, [[["edit"]]])
                plan.write_manifest()
                path.write_bytes(b"external")
                with self.assertRaises(core.ConflictError):
                    plan.finish()
                self.assertIsNone(plan.lease)
                self.assertEqual(path.read_bytes(), b"external")
                path.write_bytes(old)

    def test_extra_file_before_confirmation_blocks_cleanup(self):
        new = dict(self.d, sheets=[core.new_sheet("Renamed")])
        plan = core.prepare_save(self.p, new, [[["renamed"]]], core.fingerprint(self.p))
        plan.write_manifest()
        foreign = self.csv.parent / "notes.txt"
        foreign.write_bytes(b"external")
        with self.assertRaisesRegex(core.ConflictError, "notes.txt"):
            plan.finish()
        self.assertEqual(foreign.read_bytes(), b"external")
        self.assertTrue(self.csv.exists())
        self.assertEqual(core.read_workspace(self.p)[1], [[["renamed"]]])

    def test_edit_during_temp_write_stops_replace(self):
        def edit_during_write(fd):
            self.csv.write_bytes(b"external")

        with (
            patch.object(os, "fsync", side_effect=edit_during_write),
            self.assertRaises(core.ConflictError),
        ):
            core.save_workspace(self.p, self.d, [[["mine"]]])
        self.assertEqual(self.csv.read_bytes(), b"external")
        self.assertEqual(list(self.csv.parent.iterdir()), [self.csv])

    def test_two_csv_failure_is_reported_and_obsolete_files_are_kept(self):
        self.d["sheets"].extend([core.new_sheet("B"), core.new_sheet("C")])
        data = core.save_workspace(self.p, self.d, [[["a"]], [["b"]], [["c"]]])
        data["sheets"].pop()
        write = save.staged_write

        def fail_second(path, *args, **kwargs):
            if path.name == "B.csv":
                raise OSError("disk full")
            return write(path, *args, **kwargs)

        with patch.object(save, "staged_write", fail_second), self.assertRaises(OSError):
            core.save_workspace(self.p, data, [[["A"]], [["B"]]])
        self.assertEqual(self.csv.read_bytes(), b"a\r\n")
        self.assertEqual(len(core.read_manifest(self.p)["sheets"]), 3)
        self.assertEqual(self.csv.with_name("B.csv").read_bytes(), b"b\r\n")
        self.assertEqual(self.csv.with_name("C.csv").read_bytes(), b"c\r\n")
        after = self.tree()
        core.read_state(self.p)
        self.assertEqual(after, self.tree())

    def test_rename_write_failure_keeps_previous_workspace_readable_and_retryable(self):
        self.d["sheets"].append(core.new_sheet("B"))
        old = core.save_workspace(self.p, self.d, [[["one"]], [["two"]]])
        new = dict(old, sheets=[old["sheets"][0], core.new_sheet("Renamed")])
        before, baseline = self.tree(), core.fingerprint(self.p)
        rows = [[["edit"]], [["two"]]]
        replace = os.replace

        def fail_rename(source, target):
            if Path(target).name == "Renamed.csv":
                raise OSError("locked")
            return replace(source, target)

        with patch.object(os, "replace", fail_rename), self.assertRaises(OSError):
            core.save_workspace(self.p, new, rows, baseline)
        self.assertEqual(self.tree(), before)
        self.assertEqual(core.read_workspace(self.p)[0], old)
        core.save_workspace(self.p, new, rows, baseline)
        self.assertEqual(core.read_workspace(self.p)[1], rows)
        self.assertFalse((self.csv.parent / "B.csv").exists())

    def test_new_export_failure_does_not_leave_manifest_or_orphan_csv(self):
        path = self.folder / "out.mcsv"
        self.cfg["sheets"].append(core.new_sheet("B"))
        rows = [[["first"]], [["second"]]]
        replace = os.replace
        for fail in ("Лист.csv", "B.csv", path.name):

            def refuse(source, target, failed=fail):
                if Path(target).name == failed:
                    raise PermissionError("locked")
                return replace(source, target)

            with self.subTest(fail=fail), patch.object(os, "replace", refuse):
                before = self.tree()
                with self.assertRaises(PermissionError):
                    core.save_workspace(path, self.cfg, rows)
                self.assertEqual(self.tree(), before)
        core.save_workspace(path, self.cfg, rows)
        self.assertEqual(core.read_workspace(path)[1], rows)

    def test_finder_metadata_ignored_but_unknown_files_still_block(self):
        before = core.fingerprint(self.p)
        metadata = self.csv.parent / ".DS_Store"
        metadata.write_bytes(b"finder")
        core.save_workspace(self.p, self.d, [[["updated"]]], before)
        self.assertEqual(metadata.read_bytes(), b"finder")
        self.assertEqual(core.read_workspace(self.p)[1], [[["updated"]]])
        before = core.fingerprint(self.p)
        other = self.csv.parent / "notes.txt"
        other.write_bytes(b"unrelated")
        with self.assertRaisesRegex(core.ConflictError, "notes.txt"):
            core.save_workspace(self.p, self.d, [[["blocked"]]], before)
        self.assertEqual(other.read_bytes(), b"unrelated")

    def test_directory_named_like_finder_metadata_is_not_ignored(self):
        metadata = self.csv.parent / ".DS_Store"
        metadata.mkdir()
        with self.assertRaisesRegex(core.ConflictError, "DS_Store"):
            core.save_workspace(self.p, self.d, [[["blocked"]]])
        self.assertTrue(metadata.is_dir())

    def test_discard_never_deletes_externally_modified_csv(self):
        path = self.folder / "export.mcsv"
        plan = core.prepare_save(path, self.cfg, [[["new"]]])
        try:
            plan.write_manifest(lambda raw: None)
            csv = plan.root / "Лист.csv"
            csv.write_bytes(b"external")
        finally:
            plan.close()
        self.assertEqual(csv.read_bytes(), b"external")
        self.assertFalse(path.exists())

    def test_missing_csv_is_not_recreated(self):
        self.csv.unlink()
        before = self.tree()
        with self.assertRaises(core.ConflictError):
            core.save_workspace(self.p, self.d, [[["mine"]]])
        self.assertEqual(self.tree(), before)

    def test_empty_manifest_read_only_then_explicit_save(self):
        path = self.folder / "empty.mcsv"
        path.write_bytes(b"  ")
        before = self.tree()
        data, baseline = core.read_state(path)
        self.assertIsNone(data)
        self.assertEqual(core.read_workspace(path), (None, []))
        self.assertEqual(before, self.tree())
        core.save_workspace(path, self.cfg, [[["first"]]], baseline)
        self.assertEqual(core.read_workspace(path)[1], [[["first"]]])

    def test_big_stream_released_when_discarded(self):
        plan = core.prepare_save(self.p, self.d, [[["a" * 300000]]])
        stream = plan.files[self.csv.name]
        plan.close()
        self.assertTrue(stream.closed)
        self.assertEqual(core.read_workspace(self.p)[1], [[["original"]]])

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

        with patch.object(save, "check_unchanged", edit), self.assertRaises(core.ConflictError):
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
        core.save_workspace(p, d, [[]])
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
        with patch.object(validation, "MAX_MANIFEST_BYTES", 400):
            with self.assertRaises(core.FormatError):
                core.encode(dict(self.d, note="x" * 500))
        with patch.object(validation, "MAX_FIELD_CHARS", 10):
            with self.assertRaises(core.FormatError):
                core.save_workspace(self.p, self.d, [[["x" * 11]]])
        self.assertEqual(self.csv.read_text(encoding="utf-8").strip(), "original")

    def test_linear_validation(self):
        cfg = core.new_config()
        cfg["sheets"] = [core.new_sheet("Sheet" + str(i)) for i in range(50)]
        data = core.save_workspace(self.p, cfg, [[] for _ in cfg["sheets"]])
        with patch.object(validation, "validate_name", wraps=validation.validate_name) as check:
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
            if len(calls) == 1:
                self.p.write_bytes(core.encode(changed))
            return state

        with patch.object(storage, "decode", external_edit):
            config, baseline = core.read_state(self.p)
        self.assertEqual(config, self.d)
        self.assertEqual(core.read_manifest(self.p), changed)
        with self.assertRaises(core.ConflictError):
            core.check_unchanged(self.p, baseline, config)

    def test_legacy_unshared_upgrade_cleans_only_owned_csv(self):
        path, old = self.legacy()
        config, rows = core.read_workspace(path)
        core.save_workspace(path, config, rows)
        self.assertFalse(old.exists())
        self.assertEqual(core.read_workspace(path)[1], rows)

    def test_cancel_during_prepare_releases_lock_without_writing(self):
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
        for change in (
            {"file": "../A.csv"},
            {"file": "x/y.csv"},
            {"name": ""},
            {"delimiter": '"'},
            {"encoding": None},
            {"encoding": "unknown"},
            {"visible": 0},
        ):
            item = dict(self.d["sheets"][0], **change)
            with self.subTest(change=change), self.assertRaises(core.FormatError):
                core.validate(dict(self.d, sheets=[item]))
        for version in (True, 1.0, 3, "2"):
            with self.assertRaises(core.FormatError):
                core.validate(dict(self.d, version=version))
