import copy
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
import logging
import os
import tempfile
from pathlib import Path

import uno
import unohelper
from com.sun.star.awt import XCallback
from com.sun.star.document import XDocumentEventListener
from com.sun.star.util import XModifyListener

from . import cells, core, ui

FILTER = "MCSV Workspace"


class _LimitedLog(RotatingFileHandler):
    """Cap diagnostics in place without archives or user data in tracebacks."""
    def doRollover(self):
        self.stream.seek(0)
        self.stream.truncate(0)

    def format(self, record):
        safe = copy.copy(record)
        if safe.exc_info:
            safe.msg = safe.getMessage() + " (%s)" % safe.exc_info[0].__name__
            safe.args = ()
            safe.exc_info = safe.exc_text = None
        return super().format(safe)


LOG = logging.getLogger("mcsv")
if not LOG.handlers:
    try:
        suffix = str(os.getuid()) if hasattr(os, "getuid") else "user"
        handler = _LimitedLog(
            str(Path(tempfile.gettempdir()) / ("mcsv-" + suffix + ".log")),
            encoding="utf-8", maxBytes=256 * 1024, backupCount=0, delay=True,
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    except OSError:
        handler = logging.NullHandler()
    LOG.addHandler(handler)

LOG.setLevel(logging.INFO)
SESSIONS = []


def properties(values):
    return {p.Name: p.Value for p in values}


def local_path(url):
    if not str(url).startswith("file:"):
        raise core.FormatError(
            "MCSV поддерживает локальные файлы. Выберите папку на компьютере."
        )
    return str(Path(uno.fileUrlToSystemPath(url)).absolute())


def visible_sheets(doc, is_copy):
    for index in range(doc.Sheets.Count):
        sheet = doc.Sheets.getByIndex(index)
        if sheet.IsVisible:
            yield sheet
        else:
            cells.require_copy(is_copy)


def code_name(sheet):
    value = sheet.CodeName
    if not value:
        value = "mcsv_" + core.new_id()
        sheet.CodeName = value
    return value


DEFAULT_PROPERTY = "MCSV: разделитель новых листов"
SHEET_PROPERTY = "MCSV: разделитель листа "


def read_property(doc, name, default):
    try:
        properties = doc.DocumentProperties.UserDefinedProperties
    except AttributeError:
        return default
    if properties.getPropertySetInfo().hasPropertyByName(name):
        return properties.getPropertyValue(name)
    return default


def document_default(doc, config):
    return core.delimiter_value(
        read_property(doc, DEFAULT_PROPERTY, core.default_delimiter(config))
    )


def sheet_delimiter(doc, sheet, known, default):
    if known is None:
        return core.delimiter_value(default)
    return core.delimiter_value(
        read_property(doc, SHEET_PROPERTY + known["name"], known["delimiter"])
    )


def sync_properties(doc, config):
    try:
        properties = doc.DocumentProperties.UserDefinedProperties
    except AttributeError:
        return
    modified = doc.isModified()
    values = {DEFAULT_PROPERTY: core.default_delimiter(config)}
    values.update(
        {SHEET_PROPERTY + i["name"]: i["delimiter"] for i in config["sheets"]}
    )
    try:
        for descriptor in properties.getPropertySetInfo().getProperties():
            if (
                descriptor.Name.startswith(SHEET_PROPERTY)
                and descriptor.Name not in values
            ):
                properties.removeProperty(descriptor.Name)
        for key, value in values.items():
            value = "TAB" if value == "\t" else value
            if properties.getPropertySetInfo().hasPropertyByName(key):
                if properties.getPropertyValue(key) != value:
                    properties.setPropertyValue(key, value)
            else:
                properties.addProperty(key, 128, value)
    finally:
        doc.setModified(modified)


def get_session(doc):
    for session in SESSIONS:
        if session.doc == doc:
            return session
    return None


def hidden(doc):
    return bool(properties(doc.getArgs()).get("Hidden", False))


@dataclass
class PendingSave:
    snapshot: core.Snapshot
    mapping: dict
    widths: dict
    relocation: object
    reload: bool
    event: object


class Session(unohelper.Base, XModifyListener, XDocumentEventListener, XCallback):
    def __init__(self, ctx, doc, path=None, config=None, mapping=None, baseline=None, widths=None):
        self.ctx, self.doc = ctx, doc
        self.path, self.config = path, config
        self.mapping = mapping or {}
        self.busy = False
        self.queued = False
        self.disposed = False
        self.pending = None
        self.save_event = None
        self.relocation = None
        self.reload_required = False
        self.relocate_to = None
        self.widths = widths or {}
        self.baseline = baseline
        self.async_service = ui.service(ctx, "com.sun.star.awt.AsyncCallback")
        doc.addModifyListener(self)
        try:
            doc.addDocumentEventListener(self)
        except Exception:
            doc.removeModifyListener(self)
            raise
        SESSIONS.append(self)

    def active(self):
        if self.disposed or self.path is None or self.config is None:
            return False
        try:
            return self.doc.URL.lower().endswith(".mcsv") and core.same_path(
                local_path(self.doc.URL), self.path
            )
        except Exception:
            return False

    def parent(self):
        if self.doc is None:
            return None
        controller = self.doc.getCurrentController()
        return controller.Frame.ContainerWindow if controller else None

    def modified(self, event):
        if self.relocate_to and not self.busy and not self.queued and self.active():
            self.queued = True
            self.async_service.addCallback(self, None)

    def notify(self, data):
        self.queued = False
        if (
            self.disposed
            or self.busy
            or self.pending is not None
            or not self.active()
            or not (self.relocate_to or self.reload_required)
        ):
            return
        self.busy = True
        try:
            if self.doc.isModified():
                LOG.info("Post-save actions deferred until the next save")
                return
            if self.relocate_to:
                self.relocate_bundle()
            if self.reload_required:
                self.reload_saved_document()
        except Exception as exc:
            LOG.exception("Post-save relocation or reload failed")
            if hidden(self.doc):
                return
            ui.message(
                self.ctx,
                "Данные сохранены, но завершить перенос или переоткрытие не удалось.\n"
                "Оформление на экране может отличаться от сохранённого CSV.\n"
                + str(exc),
                self.parent(),
            )
        finally:
            self.busy = False

    def reload_saved_document(self):
        if self.doc.isModified():
            LOG.info("Reload deferred: newer unsaved edits exist")
            return
        core.check_unchanged(self.path, self.baseline, self.config)
        controller = self.doc.getCurrentController()
        if controller is None:
            raise core.FormatError("Нет окна документа для переоткрытия.")
        frame = controller.Frame
        dispatcher = ui.service(self.ctx, "com.sun.star.frame.DispatchHelper")
        self.reload_required = False
        try:
            result = dispatcher.executeDispatch(frame, ".uno:Reload", "", 0, ())
            if result is False:
                raise core.FormatError("LibreOffice отклонил переоткрытие документа.")
        except Exception:
            if not self.disposed:
                self.reload_required = True
            raise
        LOG.info("Saved MCSV reload dispatched")

    def relocate_bundle(self):
        target = Path(self.relocate_to)
        source = Path(self.path)
        if target.exists():
            raise core.FormatError("Папка назначения уже содержит конфигурацию: " + str(target))
        if self.doc.isModified():
            return
        source_config = copy.deepcopy(self.config)
        source_baseline = self.baseline
        if source_config["version"] != 2:
            raise core.FormatError("Сохраните старый набор под новым именем.")
        core.check_unchanged(source, source_baseline, source_config)

        def prop(name, value):
            p = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
            p.Name, p.Value = name, value
            return p

        # The nested filter must copy the confirmed CSV bytes, never read live cells.
        self.relocation = (target, (source, source_config, source_baseline))
        try:
            self.doc.storeAsURL(
                uno.systemPathToFileUrl(str(target)),
                (prop("FilterName", FILTER), prop("Overwrite", False),
                 prop("FilterData", (prop("BundleRelocation", True),))),
            )
        finally:
            self.relocation = None
        if (not target.is_file() or not core.same_path(local_path(self.doc.URL), target)
                or not core.same_path(self.path, target) or self.doc.isModified()):
            raise core.FormatError("Не удалось подтвердить перенос. Исходный файл сохранён.")
        self.relocate_to = None
        core.complete_relocation(source, source_config, source_baseline, target, self.baseline)

    def _committed(self, operation):
        snapshot = operation.snapshot
        snapshot.finish()
        if not self.doc.URL or not core.same_path(local_path(self.doc.URL), snapshot.path):
            return  # storeToURL exports a copy, leaving the source session untouched.
        self.path, self.config = str(snapshot.path), snapshot.data
        self.mapping, self.widths = operation.mapping, operation.widths
        self.baseline = snapshot.saved_baseline
        try:
            sync_properties(self.doc, self.config)
        except Exception:
            LOG.exception("Could not update CSV settings")
        if operation.reload or self.relocation:
            self.relocate_to = operation.relocation
        self.reload_required = self.reload_required or operation.reload
        if (self.relocate_to or self.reload_required) and not self.busy and not self.queued:
            self.queued = True
            self.async_service.addCallback(self, None)

    def confirm_previous_export(self):
        """Resolve a missing copy event only if the on-disk commit is verifiable."""
        operation = self.pending
        if operation is None or self.busy:
            return
        snapshot = operation.snapshot
        if (operation.event in (None, "OnSaveTo") and operation.reload
                and (not self.doc.URL or not core.same_path(local_path(self.doc.URL), snapshot.path))
                and core.peek_manifest(snapshot.path) == snapshot.data):
            try:
                snapshot.finish()
            finally:
                self.pending = None

    def documentEventOccured(self, event):
        if self.disposed:
            return
        # Calc uses OnCopyTo for storeToURL. Other callers may emit OnSaveTo.
        name = event.EventName.replace("OnCopyTo", "OnSaveTo", 1)
        if name in ("OnLoadFinished", "OnViewCreated"):
            self.modified(event)
            return
        if name in ("OnSave", "OnSaveAs", "OnSaveTo"):
            self.confirm_previous_export()
            if self.pending is None:
                self.save_event = name
            return
        if name not in ("OnSaveDone", "OnSaveAsDone", "OnSaveToDone",
                        "OnSaveFailed", "OnSaveAsFailed", "OnSaveToFailed"):
            return
        operation = self.pending
        if operation is None:
            self.save_event = None
            return
        if operation.event and name not in (operation.event + "Done", operation.event + "Failed"):
            return
        self.save_event = None
        try:
            if name.endswith("Done"):
                self._committed(operation)
            else:
                operation.snapshot.abort()
        except Exception as exc:
            LOG.exception("Could not finalize MCSV operation")
            if not hidden(self.doc):
                ui.message(self.ctx, "Не удалось подтвердить сохранение. Проверьте набор.\n"
                           + str(exc), self.parent())
        finally:
            self.pending = None

    def disposing(self, event):
        self.disposed = True
        if self.pending:
            try:
                # abort also recognizes a manifest already committed by LibreOffice.
                self.pending.snapshot.abort()
            except Exception:
                LOG.exception("Deferred save recovery failed")
            finally:
                self.pending = None
        if self in SESSIONS:
            SESSIONS.remove(self)
        self.doc = None
        self.mapping.clear()
        self.widths.clear()
