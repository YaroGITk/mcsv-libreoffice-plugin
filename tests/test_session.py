"""Проверки событий Calc без установленного Python UNO."""

import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python/pythonpath"))
from mcsv import core, save


def interfaces(*names):
    return SimpleNamespace(**{name: type(name, (), {}) for name in names})


# Подмена UNO действует только при импорте фильтра.
with patch.dict(
    sys.modules,
    {
        "uno": SimpleNamespace(
            fileUrlToSystemPath=lambda url: url[5:],
            systemPathToFileUrl=lambda path: "file:" + path,
            createUnoStruct=lambda name: SimpleNamespace(),
            ByteSequence=bytes,
        ),
        "unohelper": SimpleNamespace(Base=type("Base", (), {}), ImplementationHelper=Mock),
        "com": ModuleType("com"),
        "com.sun": ModuleType("com.sun"),
        "com.sun.star": ModuleType("com.sun.star"),
        "com.sun.star.awt": interfaces("XCallback", "XTopWindowListener"),
        "com.sun.star.document": interfaces(
            "XFilter",
            "XExporter",
            "XImporter",
            "XExtendedFilterDetection",
            "XDocumentEventListener",
        ),
        "com.sun.star.lang": interfaces("XServiceInfo"),
        "com.sun.star.util": interfaces("XModifyListener"),
    },
):
    from mcsv import session as sessions
    from mcsv_component import MCSVFilter, runtime, ui


class SessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.path = self.folder / "book.mcsv"
        self.ctx = Mock()
        self.doc = Mock()
        self.doc.URL = "file:" + str(self.path)
        self.doc.getArgs.return_value = [SimpleNamespace(Name="Hidden", Value=True)]
        self.doc.isModified.return_value = False
        self.config = core.new_config()
        self.config["sheets"] = [core.new_sheet("Sheet")]
        self.config = core.save_workspace(self.path, self.config, [[["old"]]])
        self.baseline = core.fingerprint(self.path)
        self.start = len(sessions.SESSIONS)
        self.addCleanup(self.dispose_all)

    def dispose_all(self):
        for s in sessions.SESSIONS[self.start :]:
            s.disposing(None)

    def session(self):
        return sessions.Session(self.ctx, self.doc, str(self.path), self.config, {}, self.baseline)

    def event(self, session, name):
        session.documentEventOccured(SimpleNamespace(EventName=name, Source=self.doc))

    def _export_sheets(self, flags, is_copy):
        sheets = [
            SimpleNamespace(Name=f"Лист{i}", CodeName=f"sheet{i}", IsVisible=visible)
            for i, visible in enumerate(flags)
        ]
        self.doc.Sheets.Count = len(sheets)
        self.doc.Sheets.getByIndex.side_effect = sheets.__getitem__
        exporter = MCSVFilter(self.ctx)
        exporter.setSourceDocument(self.doc)
        return exporter._collect(None, is_copy, ";")

    def test_hidden_tabs_keep_order_in_export_and_save(self):
        for copy in (False, True):
            with self.subTest(copy=copy):
                data, mapping, layouts, rows = self._export_sheets([False, True, False], copy)
                self.assertEqual(list(mapping), ["sheet0", "sheet1", "sheet2"])
                self.assertEqual(len(layouts), len(rows))
                self.assertEqual(
                    [item.get("visible", True) for item in data["sheets"]], [False, True, False]
                )
                self.assertNotIn("visible", data["sheets"][1])

    def test_decimal_display_survives_new_export_copy_and_in_place_save(self):
        sheet = Mock(Name="Лист", CodeName="id", IsVisible=True)
        bounds = SimpleNamespace(StartColumn=0, EndColumn=0, StartRow=0, EndRow=0)
        sheet.queryContentCells.return_value.getRangeAddresses.return_value = [bounds]
        used = sheet.getCellRangeByPosition.return_value
        used.queryVisibleCells.return_value.getRangeAddresses.return_value = [bounds]
        sheet.createCursorByRange.return_value.RangeAddress = bounds
        cell = sheet.getCellByPosition.return_value
        cell.Type.value, cell.Value = "VALUE", 1.2
        self.doc.Sheets.Count = 1
        self.doc.Sheets.getByIndex.return_value = sheet
        exporter = MCSVFilter(self.ctx)
        exporter.setSourceDocument(self.doc)
        session = self.session()
        pending = SimpleNamespace(path=None, mapping={}, layouts={})
        for source, is_copy in ((None, True), (pending, True), (session, False), (session, True)):
            for shown in ("1.20", "1,20"):
                with self.subTest(source=source, is_copy=is_copy, shown=shown):
                    cell.String = shown
                    _, _, _, rows = exporter._collect(source, is_copy, ";")
                    self.assertEqual(list(rows[0]), [[shown]])

    def test_no_visible_sheet_rejected(self):
        with self.assertRaises(core.FormatError):
            self._export_sheets([False, False], True)

    def test_registration_failure_does_not_retain_document(self):
        for first in (True, False):
            self.doc.addModifyListener.side_effect = RuntimeError if first else None
            self.doc.addDocumentEventListener.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                self.session()
            self.assertEqual(len(sessions.SESSIONS), self.start)
        self.doc.removeModifyListener.assert_called_once()

    def test_ignore_wrong_operation_and_finalize_once(self):
        session = self.session()
        self.event(session, "OnSave")
        plan = Mock()
        plan.path = self.path
        plan.data = self.config
        session.pending = sessions.PendingSave(plan, {}, {}, None, False, session.save_event)
        self.event(session, "OnSaveToDone")
        plan.finish.assert_not_called()
        with self.assertRaises(core.ConflictError):
            f = MCSVFilter(self.ctx)
            f.setSourceDocument(self.doc)
            f.save(str(self.path), {})
        with patch.object(runtime, "sync_properties"):
            self.event(session, "OnSaveDone")
            self.event(session, "OnSaveDone")
        plan.finish.assert_called_once()
        self.assertIsNone(session.pending)

    def test_failure_releases_pending_and_does_not_prompt_in_background(self):
        session = self.session()
        for event, method in (("OnSaveFailed", "close"), ("OnSaveDone", "finish")):
            plan = Mock()
            getattr(plan, method).side_effect = OSError("failed")
            session.pending = sessions.PendingSave(plan, {}, {}, None, False, "OnSave")
            with patch.object(ui, "message") as message, self.assertLogs("mcsv", "ERROR"):
                self.event(session, event)
                message.assert_not_called()
            self.assertIsNone(session.pending)

    def test_copy_to_event_releases_each_export_immediately(self):
        self.doc.URL = ""
        session = self.session()
        for event in ("OnCopyTo", "OnSaveTo", "OnCopyTo"):
            self.event(session, event)
            plan = core.prepare_save(self.path, self.config, [[[event]]])
            plan.write_manifest()
            session.pending = sessions.PendingSave(plan, {}, {}, None, True, session.save_event)
            self.event(session, event + "Done")
            self.assertIsNone(session.pending)
            self.assertIsNone(plan.lease)
            self.assertFalse(plan.files)

    def test_next_save_never_publishes_an_unconfirmed_export(self):
        self.doc.URL = ""
        session = self.session()
        plan = core.prepare_save(self.path, self.config, [[["updated"]]])
        session.pending = sessions.PendingSave(plan, {}, {}, None, True, None)
        self.event(session, "OnSaveTo")
        exporter = MCSVFilter(self.ctx)
        exporter.setSourceDocument(self.doc)
        with self.assertRaises(core.ConflictError):
            exporter.save(str(self.path), {"Hidden": True})
        self.assertIs(session.pending.plan, plan)
        self.assertEqual(core.read_workspace(self.path)[1], [[["old"]]])

    def test_change_after_filter_marks_document_modified_without_overwriting_external_data(self):
        session = self.session()
        plan = core.prepare_save(self.path, self.config, [[["updated"]]])
        plan.write_manifest(lambda raw: None)
        session.pending = sessions.PendingSave(plan, {}, {}, None, False, "OnSave")
        (plan.root / "Sheet.csv").write_bytes(b"external\n")
        with self.assertLogs("mcsv", "ERROR"):
            self.event(session, "OnSaveDone")
        self.doc.setModified.assert_called_with(True)
        self.assertIsNone(session.pending)
        self.assertIsNone(plan.lease)
        self.assertEqual(core.read_workspace(self.path)[1], [[["external"]]])

    def test_retry_after_second_replace_failure_keeps_external_change_protection(self):
        self.config["sheets"].append(core.new_sheet("Second"))
        original = [[["old"]], [["old2"]]]
        self.config = core.save_workspace(self.path, self.config, original)
        self.baseline = core.fingerprint(self.path)
        session = self.session()
        exporter = MCSVFilter(self.ctx)
        exporter.setSourceDocument(self.doc)
        rows = [[["new"]], [["new2"]]]
        plan = core.prepare_save(self.path, self.config, rows, session.baseline)
        operation = sessions.PendingSave(plan, {}, {}, None, False, "OnSave")
        replace = os.replace

        def fail_second(source, target):
            if target.name == "Second.csv":
                raise PermissionError("locked")
            return replace(source, target)

        with (
            patch.object(exporter, "_prepare", return_value=operation),
            patch.object(os, "replace", fail_second),
            self.assertRaises(PermissionError),
        ):
            exporter.save(str(self.path), {"OutputStream": Mock()})
        self.assertEqual(core.read_workspace(self.path)[1], [rows[0], original[1]])
        first = plan.root / "Sheet.csv"
        ours = first.read_bytes()
        first.write_bytes(b"external")
        with self.assertRaises(core.ConflictError):
            core.prepare_save(self.path, self.config, rows, session.baseline)
        first.write_bytes(ours)
        core.save_workspace(self.path, self.config, rows, session.baseline)
        self.assertEqual(core.read_workspace(self.path)[1], rows)

    def test_second_csv_failure_reaches_filter_before_calc_reports_success(self):
        session = self.session()
        before = self.path.read_bytes()
        self.config["sheets"].append(core.new_sheet("Extra"))
        output = Mock()
        exporter = MCSVFilter(self.ctx)
        exporter.setSourceDocument(self.doc)
        plan = core.prepare_save(self.path, self.config, [[["edit"]], [["added"]]])
        operation = sessions.PendingSave(plan, {}, {}, None, False, "OnSave")

        write = save.staged_write

        def fail_second(path, *args, **kwargs):
            if path.name == "Extra.csv":
                raise OSError("disk full")
            return write(path, *args, **kwargs)

        with (
            patch.object(exporter, "_prepare", return_value=operation),
            patch.object(save, "staged_write", fail_second),
            self.assertRaises(OSError),
        ):
            exporter.save(str(self.path), {"OutputStream": output})
        output.writeBytes.assert_not_called()
        self.assertIsNone(session.pending)
        self.assertIsNone(plan.lease)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(core.read_workspace(self.path)[1], [[["old"]]])

    def test_calc_output_failure_keeps_old_csv_and_releases_lock(self):
        session = self.session()
        exporter = MCSVFilter(self.ctx)
        exporter.setSourceDocument(self.doc)
        output = Mock()
        output.flush.side_effect = OSError("cancelled")
        plan = core.prepare_save(self.path, self.config, [[["changed"]]])
        operation = sessions.PendingSave(plan, {}, {}, None, False, "OnSave")
        with patch.object(exporter, "_prepare", return_value=operation), self.assertRaises(OSError):
            exporter.save(str(self.path), {"OutputStream": output})
        output.writeBytes.assert_called_once()
        self.assertIsNone(session.pending)
        self.assertFalse(session.busy)
        self.assertIsNone(plan.lease)
        self.assertEqual(core.read_workspace(self.path)[1], [[["old"]]])

    def test_open_empty_has_no_side_effects(self):
        path = self.folder / "empty" / "empty.mcsv"
        path.parent.mkdir()
        path.touch()
        self.doc.URL = "file:" + str(path)
        self.doc.Sheets.getElementNames.return_value = ("Default",)
        loader = MCSVFilter(self.ctx)
        loader.setTargetDocument(self.doc)
        with (
            patch.object(runtime, "sync_properties"),
            patch.object(runtime, "code_name", return_value="id"),
        ):
            self.assertTrue(loader.load(str(path), {"ReadOnly": True}))
        session = sessions.get_session(self.doc)
        self.assertIsNone(session.relocate_to)
        self.assertEqual(path.read_bytes(), b"")
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(session.config["sheets"], [core.new_sheet()])

    def test_dispose_before_done(self):
        session = self.session()
        plan = core.prepare_save(self.path, self.config, [[["edited"]]])
        session.pending = sessions.PendingSave(plan, {}, {}, None, False, "OnSave")
        session.disposing(None)
        session.disposing(None)
        self.assertEqual(core.read_workspace(self.path)[1], [[["old"]]])
        self.assertIsNone(plan.lease)
        self.assertFalse(plan.files)
        self.assertIsNone(sessions.get_session(self.doc))

    def test_relocation_uses_committed_bytes(self):
        session = self.session()
        target = core.bundle_path(self.path)
        session.relocate_to = target

        def store(url, options):
            exporter = MCSVFilter(self.ctx)
            exporter.setSourceDocument(self.doc)
            with patch.object(exporter, "_collect", side_effect=AssertionError("read live data")):
                self.assertTrue(exporter.save(str(target), {"Hidden": True}))
            self.doc.URL = url
            self.event(session, "OnSaveAsDone")

        self.doc.storeAsURL.side_effect = store
        with patch.object(runtime, "sync_properties"):
            session.relocate_bundle()
        self.assertFalse(self.path.exists())
        self.assertFalse((self.folder / ".mcsv").exists())
        self.assertEqual(core.read_workspace(target)[1], [[["old"]]])

    def test_relocation_keeps_finder_metadata(self):
        target = core.bundle_path(self.path)
        root = core.data_root(self.path)
        metadata = root / ".DS_Store"
        metadata.write_bytes(b"finder")
        core.save_workspace(target, self.config, [[["old"]]])
        core.complete_relocation(
            self.path, self.config, self.baseline, target, core.fingerprint(target)
        )
        self.assertEqual(list(root.iterdir()), [metadata])
        self.assertEqual(metadata.read_bytes(), b"finder")
        self.assertFalse(self.path.exists())
        self.assertEqual(core.read_workspace(target)[1], [[["old"]]])

    def test_differing_destination_never_removes_source(self):
        target = core.bundle_path(self.path)
        core.save_workspace(target, self.config, [[["other"]]])
        with self.assertRaises(core.ConflictError):
            core.complete_relocation(
                self.path, self.config, self.baseline, target, core.fingerprint(target)
            )
        self.assertEqual(core.read_workspace(self.path)[1], [[["old"]]])

    def test_modified_doc_delays_transfer(self):
        session = self.session()
        session.relocate_to = core.bundle_path(self.path)
        self.doc.isModified.return_value = True
        session.notify(None)
        self.doc.storeAsURL.assert_not_called()
        self.assertTrue(self.path.exists())
        self.assertIsNotNone(session.relocate_to)

    def test_cancellation_resets_on_reassignment(self):
        f = MCSVFilter(self.ctx)
        for assign in (f.setSourceDocument, f.setTargetDocument):
            f.cancel()
            self.assertFalse(f.filter(()))
            assign(self.doc)
            self.assertFalse(f.cancelled)

    def test_bounded_diagnostics_and_delimiter(self):
        self.assertTrue(
            any(
                isinstance(h, logging.handlers.RotatingFileHandler) and h.maxBytes > 0
                for h in runtime.LOG.handlers
            )
        )
        self.assertEqual(core.delimiter_value("TAB"), "\t")
        self.assertEqual(core.delimiter_value("\\t"), "\t")
        self.assertEqual(core.delimiter_value(","), ",")

    def test_settings_retry_invalid_delimiter_and_dispose_dialog(self):
        model, dialog, toolkit, field = Mock(), Mock(), Mock(), Mock()
        dialog.execute.side_effect = [1, 1]
        dialog.getControl.return_value = field
        field.getText.side_effect = ['"', "Табуляция"]
        with (
            patch.object(ui, "service", side_effect=[model, dialog, toolkit]),
            patch.object(ui, "message") as alert,
            patch.object(ui, "center_dialog"),
        ):
            self.assertEqual(ui.workspace_settings(self.ctx), "\t")
        alert.assert_called_once()
        dialog.dispose.assert_called_once()
        dialog.removeTopWindowListener.assert_called_once()

    def test_dialog_cancel_does_not_create_files(self):
        f = MCSVFilter(self.ctx)
        self.doc.getArgs.return_value = ()
        f.setSourceDocument(self.doc)
        target = self.folder / "cancel.mcsv"
        with (
            patch.object(runtime, "document_default", return_value=";"),
            patch.object(ui, "workspace_settings", return_value=None),
        ):
            self.assertFalse(f.filter([SimpleNamespace(Name="URL", Value="file:" + str(target))]))
        self.assertFalse(target.exists())
        self.assertIsNone(sessions.get_session(self.doc))

    def test_dialog_cancel_and_confirm_focus(self):
        model, dialog, toolkit = Mock(), Mock(), Mock()
        dialog.execute.return_value = 0
        with (
            patch.object(ui, "service", side_effect=[model, dialog, toolkit]),
            patch.object(ui, "center_dialog"),
        ):
            self.assertIsNone(ui.workspace_settings(self.ctx))
        dialog.dispose.assert_called_once()
        focus = ui.InitialFocus(dialog)
        dialog.getControl.return_value.getText.return_value = "TAB"
        focus.windowActivated(None)
        focus.windowActivated(None)
        dialog.getControl.return_value.setFocus.assert_called_once()
        focus.disposing(None)
        self.assertIsNone(focus.dialog)

    def test_failed_copy_event_discards_pending_bytes(self):
        session = self.session()
        self.event(session, "OnCopyTo")
        target = self.folder / "failed.mcsv"
        plan = core.prepare_save(target, self.config, [[["discard"]]])
        plan.write_manifest(lambda raw: None)
        self.assertTrue(plan.root.is_dir())
        session.pending = sessions.PendingSave(plan, {}, {}, None, True, session.save_event)
        self.event(session, "OnCopyToFailed")
        self.assertFalse(plan.root.exists())
        self.assertIsNone(session.pending)
        self.assertEqual(core.read_workspace(self.path)[1], [[["old"]]])

    def test_failed_reload_restores_flag(self):
        session = self.session()
        session.reload_required = True
        dispatcher = Mock()
        dispatcher.executeDispatch.return_value = False
        with (
            patch.object(ui, "service", return_value=dispatcher),
            self.assertRaises(core.FormatError),
        ):
            session.reload_saved_document()
        self.assertTrue(session.reload_required)

    def test_user_properties_removed_or_updated_without_modifying_content(self):
        props = self.doc.DocumentProperties.UserDefinedProperties
        info = props.getPropertySetInfo.return_value
        old_name = runtime.SHEET_PROPERTY + "Removed"
        info.getProperties.return_value = [SimpleNamespace(Name=old_name)]
        info.hasPropertyByName.return_value = False
        self.config["default_delimiter"] = "\t"
        runtime.sync_properties(self.doc, self.config)
        props.removeProperty.assert_called_once_with(old_name)
        props.addProperty.assert_any_call(runtime.DEFAULT_PROPERTY, 128, "TAB")
        self.doc.setModified.assert_called_once_with(False)

    def test_filter_dialog_does_not_leak_system_error(self):
        exporter = MCSVFilter(self.ctx)
        exporter.setSourceDocument(self.doc)
        self.doc.getArgs.return_value = []
        args = [SimpleNamespace(Name="URL", Value=self.doc.URL)]
        with (
            patch.object(exporter, "save", side_effect=PermissionError("Access denied")),
            patch.object(ui, "message") as alert,
            self.assertLogs("mcsv", "ERROR"),
        ):
            self.assertFalse(exporter.filter(args))
        message = alert.call_args.args[1]
        self.assertIn("Нет доступа", message)
        self.assertNotIn("Access denied", message)

    def test_log_truncation_excludes_exception_contents(self):
        path = self.folder / "test.log"
        handler = runtime._LimitedLog(path, maxBytes=64, backupCount=0, encoding="utf-8")
        try:
            for i in range(30):
                handler.emit(logging.makeLogRecord({"msg": f"Запись {i}"}))
            try:
                raise ValueError("private.csv")
            except ValueError:
                handler.emit(logging.makeLogRecord({"msg": "failed", "exc_info": sys.exc_info()}))
        finally:
            handler.close()
        self.assertLessEqual(path.stat().st_size, 64)
        self.assertNotIn(b"private.csv", path.read_bytes())
        self.assertFalse(path.with_name("test.log.1").exists())
