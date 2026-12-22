"""Свойства документов Calc, параметры фильтра и диагностика."""

import copy
from logging.handlers import RotatingFileHandler
import logging
import os
import tempfile
from pathlib import Path

import uno

from . import cells, core

FILTER = "MCSV Workspace"


class _LimitedLog(RotatingFileHandler):
    """Ограничивает размер журнала и исключает данные из текста исключений."""
    def doRollover(self):
        self.stream.seek(0)
        self.stream.truncate(0)

    def format(self, record):
        safe = copy.copy(record)
        safe.levelname = {
            logging.INFO: "СВЕДЕНИЯ",
            logging.WARNING: "ПРЕДУПРЕЖДЕНИЕ",
            logging.ERROR: "ОШИБКА",
        }.get(safe.levelno, safe.levelname)
        if safe.exc_info:
            safe.msg = safe.getMessage() + f" ({safe.exc_info[0].__name__})"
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



def properties(values) -> dict:
    return {p.Name: p.Value for p in values}


def local_path(url: str) -> str:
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


def hidden(doc) -> bool:
    return bool(properties(doc.getArgs()).get("Hidden", False))
