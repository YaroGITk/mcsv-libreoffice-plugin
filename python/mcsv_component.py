"""Фильтр импорта и экспорта MCSV для LibreOffice Calc."""

import copy
import sys
from pathlib import Path

import uno
import unohelper
from com.sun.star.document import XExporter, XExtendedFilterDetection, XFilter, XImporter
from com.sun.star.lang import XServiceInfo

# Загрузчик UNO запускает компонент из распакованного OXT.
if (library := str(Path(__file__).resolve().parent / "pythonpath")) not in sys.path:
    sys.path.insert(0, library)

from mcsv import cells, core, runtime, ui
from mcsv import session as sessions
from mcsv.errors import error_message

TYPE = "org.csvworkspace.mcsv"
IMPLEMENTATION = "org.csvworkspace.MCSVFilter"
SERVICES = (
    "com.sun.star.document.ImportFilter",
    "com.sun.star.document.ExportFilter",
    "com.sun.star.document.ExtendedTypeDetection",
)


class MCSVFilter(
    unohelper.Base, XFilter, XImporter, XExporter, XExtendedFilterDetection, XServiceInfo
):
    def __init__(self, ctx):
        self.ctx = ctx
        self.doc = None
        self.mode = None
        self.cancelled = False

    def getImplementationName(self):
        return IMPLEMENTATION

    def supportsService(self, name):
        return name in SERVICES

    def getSupportedServiceNames(self):
        return SERVICES

    def setTargetDocument(self, doc):
        self.cancelled = False
        self.doc, self.mode = doc, "import"

    def setSourceDocument(self, doc):
        self.cancelled = False
        self.doc, self.mode = doc, "export"

    def cancel(self):
        self.cancelled = True

    def detect(self, descriptor):
        values = runtime.properties(descriptor)
        url = values.get("URL", "")
        return (TYPE if str(url).lower().endswith(".mcsv") else "", descriptor)

    def filter(self, descriptor):
        args = {}
        try:
            args = runtime.properties(descriptor)

            if self.cancelled:
                return False

            path = runtime.local_path(args.get("URL", ""))
            if self.mode == "import":
                runtime.LOG.info("Открытие набора MCSV")
                return self.load(path, args)
            if self.mode == "export":
                runtime.LOG.info("Сохранение набора MCSV")
                return self.save(path, args)

            raise core.FormatError("Не задан документ для фильтра MCSV.")
        except cells.Cancelled:
            return False
        except Exception as exc:
            runtime.LOG.exception("Ошибка фильтра MCSV")
            try:
                if (
                    not args.get("Hidden", False)
                    and self.doc is not None
                    and not runtime.hidden(self.doc)
                ):
                    ui.message(self.ctx, error_message(exc))
            except Exception:
                runtime.LOG.exception("Не удалось показать сообщение об ошибке MCSV")
            return False

    def load(self, path: str, args: dict) -> bool:
        config, baseline = core.read_state(path)
        was_empty = config is None
        if was_empty:
            config = core.new_config()
            config["sheets"] = [core.new_sheet()]
        else:
            for item in config["sheets"]:
                if baseline.get("csv:" + item["file"]) is None:
                    raise core.FormatError(
                        "Отсутствует CSV листа «"
                        + item["name"]
                        + "». Перенесите папку набора целиком."
                    )

        self.doc.lockControllers()
        try:
            old_names = list(self.doc.Sheets.getElementNames())
            temporary = "_mcsv_" + core.new_id()[:12]
            self.doc.Sheets.insertNewByName(temporary, 0)
            for name in old_names:
                self.doc.Sheets.removeByName(name)
            mapping, layouts = {}, {}
            for index, item in enumerate(config["sheets"]):
                if self.cancelled:
                    return False
                self.doc.Sheets.insertNewByName(item["name"], index)
                sheet = self.doc.Sheets.getByName(item["name"])
                sheet.CodeName = "mcsv_" + core.new_id()
                key = runtime.code_name(sheet)
                layouts[key] = cells.fill_sheet(
                    sheet,
                    () if was_empty else core.iter_sheet(core.csv_path(path, config, item), item),
                    lambda: self.cancelled,
                )
                mapping[key] = copy.deepcopy(item)
                sheet.IsVisible = item.get("visible", True)
            self.doc.Sheets.removeByName(temporary)
        finally:
            self.doc.unlockControllers()
        core.check_unchanged(path, baseline, None if was_empty else config)
        runtime.sync_properties(self.doc, config)
        sessions.Session(self.ctx, self.doc, path, config, mapping, baseline, layouts)
        return True

    def _settings(self, session, args: dict):
        settings = session.config if session and session.config else core.new_config()
        delimiter = runtime.document_default(self.doc, settings)
        options = runtime.properties(args.get("FilterData", ()))
        if "DefaultDelimiter" in options:
            delimiter = core.delimiter_value(options["DefaultDelimiter"])
        if (
            (not session or not session.path)
            and not args.get("Hidden")
            and not runtime.hidden(self.doc)
        ):
            controller = self.doc.getCurrentController()
            parent = controller.Frame.ContainerWindow if controller else None
            return ui.workspace_settings(self.ctx, delimiter, parent)
        return delimiter

    def _collect(self, session, is_copy, delimiter):
        config = core.new_config()
        config["default_delimiter"] = delimiter
        mapping, layouts, rows = {}, {}, []
        sheets = self.doc.Sheets
        for index in range(sheets.Count):
            if self.cancelled:
                raise cells.Cancelled()
            sheet = sheets.getByIndex(index)
            key = runtime.code_name(sheet)
            if key in mapping:
                sheet.CodeName = "mcsv_" + core.new_id()
                key = runtime.code_name(sheet)
            known = session.mapping.get(key) if session else None
            item = core.new_sheet(sheet.Name, runtime.sheet_delimiter(self.doc, known, delimiter))
            if not sheet.IsVisible:
                item["visible"] = False
            if known:
                item["encoding"] = known["encoding"]
            config["sheets"].append(item)
            mapping[key] = item
            current = session.layouts.get(key) if session else None
            layouts[key] = cells.SheetLayout()
            values = cells.sheet_rows(sheet, is_copy, current, lambda: self.cancelled)
            rows.append(layouts[key].track(values))
        if not any(item.get("visible", True) for item in config["sheets"]):
            raise core.FormatError("В документе нет видимых листов для экспорта.")
        return config, mapping, layouts, rows

    def _prepare(self, path: str, session, args: dict) -> sessions.PendingSave:
        if session and session.relocation:
            target, source = session.relocation
            if Path(path) != target or self.doc.isModified():
                raise core.ConflictError("Документ изменился перед переносом.")
            plan = core.prepare_save(path, source[1], None, source=source)
            return sessions.PendingSave(
                plan, session.mapping, session.layouts, None, False, session.save_event
            )
        is_copy = not session or not core.same_path(session.path, path)
        delimiter = self._settings(session, args)
        if delimiter is None:
            raise cells.Cancelled()
        target = core.bundle_path(path) if is_copy else Path(path)
        relocation = target if target != Path(path) else None
        if relocation and relocation.exists():
            raise core.FormatError("В папке набора уже есть файл: " + str(relocation))
        config, mapping, layouts, rows = self._collect(session, is_copy, delimiter)
        expected = session.baseline if not is_copy else None
        origins = None
        if not is_copy and session.config["version"] == 2:
            origins = [session.mapping.get(key) for key in mapping]
        plan = core.prepare_save(path, config, rows, expected=expected, sheet_origins=origins)
        mapping = dict(zip(mapping, plan.data["sheets"]))
        return sessions.PendingSave(
            plan, mapping, layouts, relocation, is_copy, session.save_event if session else None
        )

    def save(self, path: str, args: dict) -> bool:
        session = sessions.get_session(self.doc)
        if session and (session.pending or (session.busy and not session.relocation)):
            raise core.ConflictError("Предыдущее сохранение ещё не завершено.")
        previous_busy = session.busy if session else False
        if session:
            session.busy = True
        operation = None
        try:
            operation = self._prepare(path, session, args)
            plan = operation.plan
            if self.cancelled:
                raise cells.Cancelled()
            if session is None:
                session = sessions.Session(self.ctx, self.doc)
            stream = args.get("OutputStream")

            def write_stream(raw):
                stream.writeBytes(uno.ByteSequence(raw))
                stream.flush()

            plan.write_manifest(write_stream if stream else None)
            session.pending = operation
            return True
        except Exception:
            if operation:
                if session:
                    session.discard_save(operation.plan)
                else:
                    operation.plan.close()
            raise
        finally:
            if session:
                session.busy = previous_busy


g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(MCSVFilter, IMPLEMENTATION, SERVICES)
