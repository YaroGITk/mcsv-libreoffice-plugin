"""Имена листов, настройки и преобразование конфигурации MCSV в JSON."""

import hashlib
import json
import re
import unicodedata
from pathlib import Path

from . import legacy, validation
from .errors import FormatError
from .validation import validate_delimiter, validate_name

VERSION = 2


def filename_key(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()


def new_config() -> dict:
    return {"format": validation.FORMAT, "version": VERSION, "sheets": []}


def new_sheet(name="Лист1", delimiter=";"):
    return {
        "name": validate_name(name),
        "file": filename(name),
        "delimiter": validate_delimiter(delimiter),
        "encoding": "utf-8",
    }


def filename(name: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .") or "Лист"
    if value.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL"} | {
        "COM" + str(i) for i in range(1, 10)
    } | {"LPT" + str(i) for i in range(1, 10)}:
        value = "_" + value
    if len(value.encode("utf-8")) > 210:
        suffix = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        value = value.encode("utf-8")[:190].decode("utf-8", "ignore") + "-" + suffix
    return value + ".csv"


def normalize(config: dict, previous=None, *, sheet_origins=None) -> dict:
    existing = previous if previous and previous["version"] == 2 else {}
    known = {filename_key(item["name"]): item for item in existing.get("sheets", [])}
    reserved = {filename_key(item["file"]) for item in known.values()}
    result = dict(existing, **new_config())
    result["default_delimiter"] = default_delimiter(config)
    if "data_directory" in config:
        result["data_directory"] = config["data_directory"]
    used = set()
    if sheet_origins is not None and len(sheet_origins) != len(config["sheets"]):
        raise FormatError("Изменился список листов перед записью.")
    for index, old in enumerate(config["sheets"]):
        prior = known.get(filename_key(old["name"]))
        # Имя определяет путь CSV, а свойства следуют за самим листом Calc.
        metadata = prior if sheet_origins is None else sheet_origins[index]
        entry = dict(metadata or {})
        entry.update(new_sheet(old["name"], old["delimiter"]))
        if entry.get("visible") is False:
            entry.pop("visible")
        entry["encoding"] = old["encoding"]
        if "visible" in old:
            entry["visible"] = old["visible"]
        base = prior["file"] if prior else entry["file"]
        candidate, suffix = base, 2
        while filename_key(candidate) in used or (
            not prior and filename_key(candidate) in reserved
        ):
            candidate = base[:-4] + "-" + str(suffix) + ".csv"
            suffix += 1
        entry["file"] = candidate
        used.add(filename_key(candidate))
        result["sheets"].append(entry)
    return result


def _local_name(value):
    return (
        isinstance(value, str)
        and value == Path(value).name
        and not any(c in value for c in "/\\:\x00")
    )


def _csv_name(file):
    if not _local_name(file) or not file.endswith(".csv") or file in (".csv", "..csv"):
        raise FormatError("В конфигурации допустимы только имена CSV, без путей.")
    return filename_key(file)


def validate(data) -> dict:
    if isinstance(data, dict) and data.get("version") == 1:
        return legacy.validate(data)
    sheets = validation.sheet_list(data, VERSION)
    if "data_directory" in data:
        validate_directory(data["data_directory"])
    if "default_delimiter" in data:
        validate_delimiter(data["default_delimiter"])
    names, files = set(), set()
    for item in sheets:
        name = filename_key(validation.validate_item(item))
        if type(item.get("visible", True)) is not bool:
            raise FormatError("Признак видимости листа должен быть логическим значением.")
        file = _csv_name(item.get("file"))
        if name in names or file in files:
            raise FormatError("Повторяющееся имя листа или CSV.")
        names.add(name)
        files.add(file)
    if not any(item.get("visible", True) for item in sheets):
        raise FormatError("Хотя бы один лист должен быть видимым.")
    return data


def decode(raw):
    if len(raw) > validation.MAX_MANIFEST_BYTES:
        raise FormatError("Слишком большой JSON.")
    try:
        text = raw.decode("utf-8-sig")
        return validate(json.loads(text)) if text.strip() else None
    except UnicodeError as exc:
        raise FormatError("Повреждён JSON. Для файла .mcsv нужна кодировка UTF-8.") from exc
    except json.JSONDecodeError as exc:
        raise FormatError(
            f"Повреждён JSON. Проверьте строку {exc.lineno}, столбец {exc.colno}."
        ) from exc


def encode(data: dict) -> bytes:
    validate(data)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(raw) > validation.MAX_MANIFEST_BYTES:
        raise FormatError("Слишком большой JSON.")
    return raw


def delimiter_value(value) -> str:
    return validate_delimiter("\t" if value in ("TAB", "\\t") else value)


def default_delimiter(config: dict) -> str:
    value = config.get("default_delimiter")
    if value is None:
        entries = config.get("sheets", [])
        value = entries[0]["delimiter"] if entries else ";"
    return validate_delimiter(value)


def validate_directory(value):
    if not _local_name(value) or not value.lower().endswith(".mcsv"):
        raise FormatError("Некорректное имя каталога данных.")
    return value
