"""Registered UNO import/export filter for the .mcsv document type."""
import copy
from pathlib import Path
import sys
LIBRARY = str(Path(__file__).resolve().parent / 'pythonpath')
if LIBRARY not in sys.path:
    sys.path.insert(0, LIBRARY)
import uno
import unohelper
from com.sun.star.document import XFilter, XImporter, XExporter, XExtendedFilterDetection
from com.sun.star.lang import XServiceInfo
from mcsv import cells, core, ui, runtime

TYPE = 'org.csvworkspace.mcsv'
IMPLEMENTATION = 'org.csvworkspace.MCSVFilter'
SERVICES = ('com.sun.star.document.ImportFilter', 'com.sun.star.document.ExportFilter',
            'com.sun.star.document.ExtendedTypeDetection')


class MCSVFilter(unohelper.Base, XFilter, XImporter, XExporter, XExtendedFilterDetection, XServiceInfo):
    def __init__(self, ctx):
        self.ctx = ctx
        self.doc = None
        self.mode = None
        self.cancelled = False
        runtime.LOG.info('MCSV filter instance created')

    def getImplementationName(self):
        return IMPLEMENTATION

    def supportsService(self, name):
        return name in SERVICES

    def getSupportedServiceNames(self):
        return SERVICES

    def setTargetDocument(self, doc):
        self.cancelled = False
        self.doc, self.mode = doc, 'import'
        runtime.LOG.info('MCSV target document attached for import')

    def setSourceDocument(self, doc):
        self.cancelled = False
        self.doc, self.mode = doc, 'export'
        runtime.LOG.info('MCSV source document attached for export')

    def cancel(self):
        self.cancelled = True

    def detect(self, descriptor):
        values = runtime.properties(descriptor)
        url = values.get('URL', '')
        return (TYPE if str(url).lower().endswith('.mcsv') else '', descriptor)

    def filter(self, descriptor):
        args = {}
        runtime.LOG.info('MCSV filter entered: mode=%s', self.mode)
        try:
            args = runtime.properties(descriptor)

            if self.cancelled:
                return False

            path = runtime.local_path(args.get('URL', ''))
            if self.mode == 'import':
                return self.load(path, args)
            if self.mode == 'export':
                return self.save(path, args)

            raise core.FormatError('Не задан документ для фильтра MCSV.')
        except cells.Cancelled:
            return False
        except Exception as exc:
            runtime.LOG.exception('MCSV filter failed')
            try:
                if not args.get('Hidden', False) and self.doc is not None and not runtime.hidden(self.doc):
                    ui.message(self.ctx, str(exc))
            except Exception:
                runtime.LOG.exception('Could not display MCSV error dialog')
            return False

    def load(self, path, args):
        config, baseline = core.read_state(path, read_only=args.get('ReadOnly', False))
        was_empty = False
        if config is None:
            was_empty = True
            if args.get('ReadOnly', False):
                raise core.FormatError('Нельзя создать конфигурацию в пустом файле, открытом только для чтения.')
            config = core.initialize_empty(path)

            baseline = core.fingerprint(path, config)
        for item in config['sheets']:
            if baseline.get('csv:' + item['file']) is None:
                raise core.FormatError('Отсутствует CSV листа «' + item['name'] + '». Перенесите папку набора целиком.')

        self.doc.lockControllers()
        try:
            old_names = list(self.doc.Sheets.getElementNames())
            temporary = '_mcsv_' + core.new_id()[:12]
            self.doc.Sheets.insertNewByName(temporary, 0)
            for name in old_names:
                self.doc.Sheets.removeByName(name)
            mapping, widths = {}, {}
            for index, item in enumerate(config['sheets']):
                if self.cancelled:
                    return False
                self.doc.Sheets.insertNewByName(item['name'], index)
                sheet = self.doc.Sheets.getByName(item['name'])
                sheet.CodeName = 'mcsv_' + core.new_id()
                key = runtime.code_name(sheet)
                widths[key] = cells.fill_sheet(
                    sheet, core.iter_sheet(core.csv_path(path, config, item), item),
                    lambda: self.cancelled,
                )
                mapping[key] = copy.deepcopy(item)
                sheet.IsVisible = item.get('visible', True)
            self.doc.Sheets.removeByName(temporary)
        finally:
            self.doc.unlockControllers()
        core.check_unchanged(path, baseline, config)
        runtime.sync_properties(self.doc, config)
        session = runtime.Session(self.ctx, self.doc, path, config, mapping, baseline, widths)
        if was_empty and core.bundle_path(path) != Path(path):
            session.relocate_to = str(core.bundle_path(path))
        return True

    def _settings(self, session, args):
        settings = session.config if session and session.config else core.new_config()
        delimiter = runtime.document_default(self.doc, settings)
        options = runtime.properties(args.get('FilterData', ()))
        if 'DefaultDelimiter' in options:
            delimiter = core.delimiter_value(options['DefaultDelimiter'])
        if (not session or not session.path) and not args.get('Hidden') and not runtime.hidden(self.doc):
            controller = self.doc.getCurrentController()
            parent = controller.Frame.ContainerWindow if controller else None
            return ui.workspace_settings(self.ctx, delimiter, parent)
        return delimiter

    def _collect(self, session, is_copy, delimiter):
        config = core.new_config()
        config['default_delimiter'] = delimiter
        mapping, widths, rows = {}, {}, []
        for sheet in runtime.visible_sheets(self.doc, is_copy):
            if self.cancelled:
                raise cells.Cancelled()
            key = runtime.code_name(sheet)
            if key in mapping:
                sheet.CodeName = 'mcsv_' + core.new_id()
                key = runtime.code_name(sheet)
            known = session.mapping.get(key) if session else None
            item = core.new_sheet(sheet.Name, runtime.sheet_delimiter(self.doc, sheet, known, delimiter))
            if known:
                item['encoding'] = known['encoding']
            config['sheets'].append(item)
            mapping[key] = item
            shape = session.widths.get(key, ()) if session else ()
            widths[key] = shape
            rows.append(cells.sheet_rows(sheet, is_copy, shape, lambda: self.cancelled))
        if not rows:
            raise core.FormatError('В документе нет видимых листов для экспорта.')
        return config, mapping, widths, rows

    def _prepare(self, path, session, args):
        if session and session.relocation:
            target, source = session.relocation
            if Path(path) != target or self.doc.isModified():
                raise core.ConflictError('Документ изменился перед переносом.')
            snapshot = core.stage_snapshot(path, source[1], None, source=source)
            return runtime.PendingSave(snapshot, session.mapping, session.widths,
                                       None, False, session.save_event)
        is_copy = not session or not core.same_path(session.path, path)
        delimiter = self._settings(session, args)
        if delimiter is None:
            raise cells.Cancelled()
        relocation = None
        if is_copy and core.bundle_path(path) != Path(path):
            relocation = core.bundle_path(path)
            if relocation.exists():
                raise core.FormatError('В папке набора уже есть файл: ' + str(relocation))
        config, mapping, widths, rows = self._collect(session, is_copy, delimiter)
        expected = session.baseline if not is_copy else None
        snapshot = core.stage_snapshot(path, config, rows, expected=expected)
        mapping = dict(zip(mapping, snapshot.data['sheets']))
        return runtime.PendingSave(snapshot, mapping, widths, relocation, is_copy,
                                   session.save_event if session else None)

    def save(self, path, args):
        session = runtime.get_session(self.doc)
        if session and session.pending:
            session.confirm_previous_export()
        if session and (session.pending or (session.busy and not session.relocation)):
            raise core.ConflictError('Предыдущее сохранение ещё не завершено.')
        previous_busy = session.busy if session else False
        if session:
            session.busy = True
        operation = None
        try:
            operation = self._prepare(path, session, args)
            snapshot = operation.snapshot
            raw = core.encode(snapshot.data)
            if self.cancelled:
                raise cells.Cancelled()
            if session is None:
                session = runtime.Session(self.ctx, self.doc)
            snapshot.install()
            stream = args.get('OutputStream')
            if stream:
                stream.writeBytes(uno.ByteSequence(raw))
                stream.flush()
            else:
                core.atomic_write(path, raw)
            session.pending = operation
            return True
        except Exception:
            if operation:
                operation.snapshot.abort()
            raise
        finally:
            if session:
                session.busy = previous_busy


g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(MCSVFilter, IMPLEMENTATION, SERVICES)
