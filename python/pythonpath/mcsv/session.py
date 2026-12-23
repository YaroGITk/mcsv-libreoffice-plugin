"""Состояние одного документа Calc и обработка событий сохранения."""

import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import uno
import unohelper
from com.sun.star.awt import XCallback
from com.sun.star.document import XDocumentEventListener
from com.sun.star.util import XModifyListener

from . import core, runtime, ui
from .errors import error_message

SESSIONS = []
SAVE_EVENTS = ("OnSave", "OnSaveAs", "OnSaveTo")
SAVE_RESULTS = {name + suffix for name in SAVE_EVENTS for suffix in ("Done", "Failed")}


def get_session(doc):
    for session in SESSIONS:
        if session.doc == doc:
            return session
    return None


@dataclass
class PendingSave:
    plan: core.PreparedSave
    mapping: dict
    layouts: dict
    relocation: Optional[Path]
    reload: bool
    event: Optional[str]

    def matches(self, name: str) -> bool:
        return self.event is None or name in (self.event + "Done", self.event + "Failed")


class Session(unohelper.Base, XModifyListener, XDocumentEventListener, XCallback):
    def __init__(self, ctx, doc, path=None, config=None, mapping=None, baseline=None, layouts=None):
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
        self.layouts = layouts or {}
        self.baseline = baseline
        self.async_service = ui.service(ctx, "com.sun.star.awt.AsyncCallback")
        doc.addModifyListener(self)
        try:
            doc.addDocumentEventListener(self)
        except Exception:
            doc.removeModifyListener(self)
            raise
        SESSIONS.append(self)

    def active(self) -> bool:
        if self.disposed or self.path is None or self.config is None:
            return False
        try:
            return self.doc.URL.lower().endswith(".mcsv") and core.same_path(
                runtime.local_path(self.doc.URL), self.path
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
                runtime.LOG.info("Перенос или переоткрытие отложены до следующего сохранения")
                return
            if self.relocate_to:
                self.relocate_bundle()
            if self.reload_required:
                self.reload_saved_document()
        except Exception as exc:
            runtime.LOG.exception("Ошибка переноса или переоткрытия набора")
            if runtime.hidden(self.doc):
                return
            ui.message(
                self.ctx,
                "Данные сохранены, но завершить перенос или переоткрытие не удалось.\n"
                "Оформление на экране может отличаться от сохранённого CSV.\n" + error_message(exc),
                self.parent(),
            )
        finally:
            self.busy = False

    def reload_saved_document(self) -> None:
        if self.doc.isModified():
            runtime.LOG.info("Переоткрытие отложено из-за новых правок")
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
        runtime.LOG.info("Запрошено переоткрытие набора MCSV")

    def relocate_bundle(self) -> None:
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

        # Переносим уже записанные CSV, пока в окне могут появиться новые правки.
        self.relocation = (target, (source, source_config, source_baseline))
        try:
            self.doc.storeAsURL(
                uno.systemPathToFileUrl(str(target)),
                (
                    prop("FilterName", runtime.FILTER),
                    prop("Overwrite", False),
                ),
            )
        finally:
            self.relocation = None
        if (
            not target.is_file()
            or not core.same_path(runtime.local_path(self.doc.URL), target)
            or not core.same_path(self.path, target)
            or self.doc.isModified()
        ):
            raise core.FormatError("Не удалось подтвердить перенос. Исходный файл сохранён.")
        self.relocate_to = None
        core.complete_relocation(source, source_config, source_baseline, target, self.baseline)

    def _committed(self, operation: PendingSave) -> None:
        plan = operation.plan
        plan.finish()
        if not self.doc.URL or not core.same_path(runtime.local_path(self.doc.URL), plan.path):
            return  # storeToURL не меняет исходный документ.
        self.path, self.config = str(plan.path), plan.data
        self.mapping, self.layouts = operation.mapping, operation.layouts
        self.baseline = plan.saved_baseline
        try:
            runtime.sync_properties(self.doc, self.config)
        except Exception:
            runtime.LOG.exception("Не удалось обновить настройки CSV")
        if operation.reload or self.relocation:
            self.relocate_to = operation.relocation
        self.reload_required = self.reload_required or operation.reload
        if (self.relocate_to or self.reload_required) and not self.busy and not self.queued:
            self.queued = True
            self.async_service.addCallback(self, None)

    def documentEventOccured(self, event):
        if self.disposed:
            return
        # Calc сообщает об экспорте через OnCopyTo или OnSaveTo.
        name = event.EventName.replace("OnCopyTo", "OnSaveTo", 1)
        if name in ("OnLoadFinished", "OnViewCreated"):
            self.modified(event)
            return
        if name in SAVE_EVENTS:
            if self.pending is None:
                self.save_event = name
            return
        if name not in SAVE_RESULTS:
            return
        operation = self.pending
        if operation is None:
            self.save_event = None
            return
        if not operation.matches(name):
            return
        self.save_event = None
        self._complete_save(operation, name.endswith("Done"))

    def discard_save(self, plan) -> None:
        try:
            # При частичной записи учитываем только собственные замены. Внешние правки
            # по-прежнему должны остановить следующую попытку сохранения.
            if (
                self.baseline
                and self.baseline == plan.baseline
                and core.same_path(self.path, plan.path)
            ):
                for name in plan.written:
                    key = "csv:" + name
                    if key in self.baseline:
                        self.baseline[key] = plan.saved_baseline[key]
        finally:
            plan.close()

    def _complete_save(self, operation: PendingSave, success: bool) -> None:
        try:
            if success:
                self._committed(operation)
            else:
                self.discard_save(operation.plan)
        except Exception as exc:
            runtime.LOG.exception("Не удалось завершить сохранение MCSV")
            if success:
                try:
                    if self.doc.URL and core.same_path(
                        runtime.local_path(self.doc.URL), operation.plan.path
                    ):
                        self.doc.setModified(True)
                except Exception:
                    runtime.LOG.exception("Не удалось пометить документ как изменённый")
            if not runtime.hidden(self.doc):
                ui.message(
                    self.ctx,
                    "Сохранение не подтверждено. Проверьте .mcsv и CSV перед коммитом.\n"
                    + error_message(exc),
                    self.parent(),
                )
        finally:
            self.pending = None

    def disposing(self, event):
        self.disposed = True
        if self.pending:
            try:
                self.pending.plan.close()
            except Exception:
                runtime.LOG.exception("Не удалось закрыть потоки CSV")
            finally:
                self.pending = None
        if self in SESSIONS:
            SESSIONS.remove(self)
        self.doc = None
        self.mapping.clear()
        self.layouts.clear()
