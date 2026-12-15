"""Exercise filter and event logic without requiring Python UNO on the host."""
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python/pythonpath"))
from mcsv import core


def interfaces(*names):
    return SimpleNamespace(**{name: type(name, (), {}) for name in names})


# Only replace the transport during import. The real integration tests use python3-uno.
with patch.dict(sys.modules, {
    "uno": SimpleNamespace(fileUrlToSystemPath=lambda url: url[5:],
                           systemPathToFileUrl=lambda path: "file:" + path,
                           createUnoStruct=lambda name: SimpleNamespace(), ByteSequence=bytes),
    "unohelper": SimpleNamespace(Base=type("Base", (), {}), ImplementationHelper=Mock),
    "com": ModuleType("com"), "com.sun": ModuleType("com.sun"),
    "com.sun.star": ModuleType("com.sun.star"),
    "com.sun.star.awt": interfaces("XCallback", "XTopWindowListener"),
    "com.sun.star.document": interfaces("XFilter", "XExporter", "XImporter",
                                        "XExtendedFilterDetection", "XDocumentEventListener"),
    "com.sun.star.lang": interfaces("XServiceInfo"),
    "com.sun.star.util": interfaces("XModifyListener"),
}):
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
        self.start = len(runtime.SESSIONS)
        self.addCleanup(self.dispose_all)

    def dispose_all(self):
        for s in runtime.SESSIONS[self.start:]:
            s.disposing(None)

    def session(self):
        return runtime.Session(self.ctx, self.doc, str(self.path), self.config, {}, self.baseline)

    def event(self, session, name):
        session.documentEventOccured(SimpleNamespace(EventName=name, Source=self.doc))

    def test_registration_failure_does_not_retain_document(self):
        for first in (True, False):
            self.doc.addModifyListener.side_effect = RuntimeError if first else None
            self.doc.addDocumentEventListener.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                self.session()
            self.assertEqual(len(runtime.SESSIONS), self.start)
        self.doc.removeModifyListener.assert_called_once()

    def test_ignore_wrong_operation_and_finalize_once(self):
        session = self.session()
        self.event(session, "OnSave")
        snapshot = Mock()
        snapshot.path = self.path
        snapshot.data = self.config
        session.pending = runtime.PendingSave(snapshot, {}, {}, None, False, session.save_event)
        self.event(session, "OnSaveToDone")
        snapshot.finish.assert_not_called()
        with self.assertRaises(core.ConflictError):
            f = MCSVFilter(self.ctx)
            f.setSourceDocument(self.doc)
            f.save(str(self.path), {})
        with patch.object(runtime, "sync_properties"):
            self.event(session, "OnSaveDone")
            self.event(session, "OnSaveDone")
        snapshot.finish.assert_called_once()
        self.assertIsNone(session.pending)

    def test_failure_releases_pending_and_does_not_prompt_in_background(self):
        session = self.session()
        for event, method in (("OnSaveFailed", "abort"), ("OnSaveDone", "finish")):
            snapshot = Mock()
            getattr(snapshot, method).side_effect = OSError("failed")
            session.pending = runtime.PendingSave(snapshot, {}, {}, None, False, "OnSave")
            with patch.object(ui, "message") as message, self.assertLogs("mcsv", "ERROR"):
                self.event(session, event)
                message.assert_not_called()
            self.assertIsNone(session.pending)

    def test_confirm_untitled_export_before_next_operation(self):
        self.doc.URL = ""
        session = self.session()
        snapshot = core.stage_snapshot(self.path, self.config, [[["updated"]]])
        snapshot.install()
        session.pending = runtime.PendingSave(snapshot, {}, {}, None, True, None)
        session.confirm_previous_export()
        self.assertIsNotNone(session.pending)
        core.atomic_write(self.path, core.encode(snapshot.data))
        self.event(session, "OnSaveTo")
        self.assertIsNone(session.pending)
        self.assertFalse(snapshot.journal.exists())
        self.assertEqual(core.read_workspace(self.path)[1], [[["updated"]]])

    def test_dispose_before_done(self):
        session = self.session()
        snapshot = core.stage_snapshot(self.path, self.config, [[["edited"]]])
        snapshot.install()
        session.pending = runtime.PendingSave(snapshot, {}, {}, None, False, "OnSave")
        session.disposing(None)
        session.disposing(None)
        self.assertEqual(core.read_workspace(self.path)[1], [[["old"]]])
        self.assertFalse(snapshot.stage.exists())
        self.assertFalse(snapshot.journal.exists())
        self.assertIsNone(runtime.get_session(self.doc))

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

    def test_differing_destination_never_removes_source(self):
        target = core.bundle_path(self.path)
        core.save_workspace(target, self.config, [[["other"]]])
        with self.assertRaises(core.ConflictError):
            core.complete_relocation(self.path, self.config, self.baseline, target, core.fingerprint(target))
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
        self.assertTrue(any(isinstance(h, logging.handlers.RotatingFileHandler)
                            and h.maxBytes > 0 for h in runtime.LOG.handlers))
        self.assertEqual(core.delimiter_value("TAB"), "\t")
        self.assertEqual(core.delimiter_value("\\t"), "\t")
        self.assertEqual(core.delimiter_value(","), ",")
