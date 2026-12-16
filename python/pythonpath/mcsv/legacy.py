"""Shared format primitives and the read-only v1 adapter."""
import codecs
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path, PurePosixPath

FORMAT = "mcsv"
VERSION = 1
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
ID_RE = re.compile(r"^[a-f0-9]{32}$")


class FormatError(ValueError):
    pass


def new_id():
    return uuid.uuid4().hex


def validate_name(name):
    if not isinstance(name, str) or not name.strip() or len(name) > 255:
        raise FormatError("Имя листа должно содержать от 1 до 255 символов.")
    if any(c in name for c in ":\\/?*[]") or name.startswith("'") or name.endswith("'"):
        raise FormatError(
            "Недопустимые символы в имени листа: : \\ / ? * [ ] или апостроф по краям."
        )
    if any(ord(c) < 32 for c in name):
        raise FormatError("Имя листа содержит управляющий символ.")
    return name


def validate_delimiter(value):
    if not isinstance(value, str) or len(value) != 1 or value in '\r\n\x00"':
        raise FormatError(
            "Разделитель — один символ, кроме кавычки, переноса строки и NUL."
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


def _legacy_path(rel, uid):
    if not isinstance(rel, str) or "\\" in rel or "\x00" in rel:
        raise FormatError("Некорректный путь CSV.")
    parts = PurePosixPath(rel).parts
    if (len(parts) < 3 or parts[:2] != (".mcsv", uid)
            or ".." in parts or not rel.endswith(".csv")):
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
    except ValueError:
        raise FormatError("CSV находится за пределами каталога конфигурации.")
    return target


def atomic_write(path, raw, *, before_replace=None):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=".mcsv-write-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            if isinstance(raw, bytes):
                f.write(raw)
            else:
                shutil.copyfileobj(raw, f)
            f.flush()
            os.fsync(f.fileno())
        if before_replace:
            before_replace(path)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def hide_data_directory(path):
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetFileAttributesW.argtypes = (wintypes.LPCWSTR,)
    kernel.GetFileAttributesW.restype = wintypes.DWORD
    kernel.SetFileAttributesW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
    kernel.SetFileAttributesW.restype = wintypes.BOOL
    attrs = kernel.GetFileAttributesW(str(path))
    if attrs == 0xFFFFFFFF or not kernel.SetFileAttributesW(
        str(path), (attrs & ~0x80) | 0x2
    ):
        raise ctypes.WinError(ctypes.get_last_error())
