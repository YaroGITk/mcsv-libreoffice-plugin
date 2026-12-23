"""Проверка старых наборов MCSV v1 и путей к их листам."""

import re
from pathlib import Path, PurePosixPath

from .errors import FormatError
from .validation import sheet_list, validate_item

VERSION = 1
ID_RE = re.compile(r"^[a-f0-9]{32}$")


def _legacy_path(rel, uid):
    if not isinstance(rel, str) or "\\" in rel or "\x00" in rel:
        raise FormatError("Некорректный путь CSV.")
    parts = PurePosixPath(rel).parts
    if len(parts) < 3 or parts[:2] != (".mcsv", uid) or ".." in parts or not rel.endswith(".csv"):
        raise FormatError("CSV должен находиться внутри .mcsv/" + uid)
    return parts


def validate(data):
    sheets = sheet_list(data, VERSION)
    if not isinstance(data.get("id"), str) or not ID_RE.fullmatch(data["id"]):
        raise FormatError("Некорректный идентификатор конфигурации.")
    ids, names, paths = set(), set(), set()
    for item in sheets:
        name = validate_item(item).casefold()
        sid = item.get("id")
        if not isinstance(sid, str) or not ID_RE.fullmatch(sid) or sid in ids:
            raise FormatError("Некорректный или повторяющийся идентификатор листа.")
        parts = _legacy_path(item.get("file"), data["id"])
        if name in names or parts in paths:
            raise FormatError("Повторяющееся имя листа или CSV.")
        ids.add(sid)
        names.add(name)
        paths.add(parts)
    return data


def csv_path(manifest, data, item):
    parent = Path(manifest).absolute().parent.resolve()
    expected = parent / ".mcsv" / data["id"]
    if (parent / ".mcsv").is_symlink() or expected.is_symlink():
        raise FormatError("Каталог данных не должен быть символической ссылкой.")
    target = parent
    for part in PurePosixPath(item["file"]).parts:
        target = target / part
        if target.is_symlink():
            raise FormatError("Недопустимая ссылка в пути старого CSV.")
    target = target.resolve()
    try:
        target.relative_to(expected)
    except ValueError as exc:
        raise FormatError("CSV находится за пределами каталога конфигурации.") from exc
    return target
