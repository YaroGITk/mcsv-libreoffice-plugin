"""Общие правила форматов MCSV v1 и v2."""

import codecs
from .errors import FormatError

FORMAT = "mcsv"
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_FIELD_CHARS = 8 * 1024 * 1024

def validate_name(name):
    if not isinstance(name, str) or not name.strip() or len(name) > 255:
        raise FormatError("Имя листа должно содержать от 1 до 255 символов.")
    if any(c in name for c in ":\\/?*[]") or name.startswith("'") or name.endswith("'"):
        raise FormatError(
            "Уберите из имени листа символы : \\ / ? * [ ] или апостроф по краям."
        )
    if any(ord(c) < 32 for c in name):
        raise FormatError("Имя листа содержит управляющий символ.")
    return name


def validate_delimiter(value):
    if not isinstance(value, str) or len(value) != 1 or value in '\r\n\x00"':
        raise FormatError(
            "Выберите один символ, кроме двойной кавычки, переноса строки и NUL."
        )
    return value


def validate_encoding(encoding):
    try:
        codecs.lookup(encoding)
        "".encode(encoding)
        b"".decode(encoding)
    except (TypeError, LookupError, UnicodeError) as exc:
        raise FormatError("Нужна текстовая кодировка CSV.") from exc


def sheet_list(data, version):
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise FormatError("Это не конфигурация MCSV.")
    if type(data.get("version")) is not int or data["version"] != version:
        raise FormatError("Неподдерживаемая версия MCSV.")
    sheets = data.get("sheets")
    if not isinstance(sheets, list) or not sheets:
        raise FormatError("Конфигурация должна содержать хотя бы один лист.")
    return sheets


def validate_item(item):
    if not isinstance(item, dict):
        raise FormatError("Некорректное описание листа.")
    validate_delimiter(item.get("delimiter"))
    validate_encoding(item.get("encoding"))
    return validate_name(item.get("name"))
