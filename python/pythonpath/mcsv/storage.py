"""Чтение набора, контрольные суммы и замена отдельных файлов."""

from __future__ import annotations

import csv
import hashlib
import os
import shutil
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from . import legacy, validation
from .errors import ConflictError, FormatError, error_message
from .format import decode, validate, validate_directory

_CSV_LIMIT_LOCK = threading.Lock()


@contextmanager
def staged_write(path, raw, *, before_replace=None, directory=None):
    """Готовит файл и возвращает функцию для его замены после проверки остальных файлов."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(
        prefix=".mcsv-write-", suffix=".tmp", dir=str(directory or path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as f:
            if isinstance(raw, bytes):
                f.write(raw)
            else:
                shutil.copyfileobj(raw, f)
            f.flush()
            os.fsync(f.fileno())

        def publish():
            nonlocal tmp
            if before_replace:
                before_replace(path)
            os.replace(tmp, path)
            tmp = None

        yield publish
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)


def atomic_write(path, raw, *, before_replace=None):
    with staged_write(path, raw, before_replace=before_replace) as publish:
        publish()


def hide_data_directory(path: Path) -> None:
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
    if attrs == 0xFFFFFFFF or not kernel.SetFileAttributesW(str(path), (attrs & ~0x80) | 0x2):
        raise ctypes.WinError(ctypes.get_last_error())


def peek_manifest(path):
    if not Path(path).exists():
        return None
    return decode(manifest_bytes(path))


def data_root(path, data=None) -> Path:
    path = Path(path).absolute()
    if data is None:
        try:
            data = peek_manifest(path)
        except FormatError:
            data = None
    directory = (data or {}).get("data_directory", path.name)
    validate_directory(directory)
    hidden = path.parent / ".mcsv"
    root = hidden / directory
    if hidden.is_symlink() or root.is_symlink():
        raise FormatError("Каталог данных не должен быть символической ссылкой.")
    return root


def stream_digest(stream: BinaryIO) -> str:
    h = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        h.update(chunk)
    return h.hexdigest()


def file_digest(path: Path) -> str:
    with open(path, "rb") as stream:
        return stream_digest(stream)


def same_path(left, right) -> bool:
    if left is None or right is None:
        return False
    try:
        return Path(left).samefile(right)
    except FileNotFoundError:
        return Path(left).resolve() == Path(right).resolve()


def manifest_bytes(path) -> bytes:
    with open(path, "rb") as stream:
        return stream.read(validation.MAX_MANIFEST_BYTES + 1)


def directory_digests(root, entries):
    known = {entry["file"] for entry in entries}
    result = {}
    if root.is_dir():
        for file in root.iterdir():
            if file.is_symlink() or not file.is_file():
                raise ConflictError(
                    "В каталоге данных есть вложенная папка или ссылка: " + file.name
                )
            if file.name == ".DS_Store":
                continue
            if file.name not in known:
                result["extra:" + file.name] = True
    for name in known:
        file = root / name
        if file.is_symlink():
            raise FormatError("CSV не должен быть символической ссылкой.")
        result["csv:" + name] = file_digest(file) if file.is_file() else None
    return result


def fingerprint_from_bytes(path, data, raw):
    result = {"manifest": hashlib.sha256(raw).hexdigest() if raw is not None else None}
    entries = (data or {}).get("sheets", [])
    if data and data["version"] == 1:
        for item in entries:
            file = csv_path(path, data, item)
            result["csv:" + item["file"]] = file_digest(file) if file.is_file() else None
        entries = []
    result.update(directory_digests(data_root(path, data or {}), entries))
    return result


def fingerprint(path, data=None):
    raw = manifest_bytes(path) if Path(path).exists() else None
    if data is None:
        data = decode(raw) if raw is not None else None
    else:
        validate(data)
    return fingerprint_from_bytes(path, data, raw)


def read_state(path):
    raw = manifest_bytes(path)
    config = decode(raw)
    check_legacy_state(data_root(path, config or {}))
    return config, fingerprint_from_bytes(path, config, raw)


def iter_sheet(path: Path, item: dict) -> Iterator[list[str]]:
    try:
        with open(path, encoding=item["encoding"], newline="") as stream:
            reader = csv.reader(stream, delimiter=item["delimiter"], quotechar='"', strict=True)
            while True:
                # Лимит общий для процесса. Возвращаем его до передачи строки в Calc.
                with _CSV_LIMIT_LOCK:
                    old = csv.field_size_limit(validation.MAX_FIELD_CHARS)
                    try:
                        row = next(reader, None)
                    finally:
                        csv.field_size_limit(old)
                if row is None:
                    return
                yield row
    except (OSError, UnicodeError, LookupError, csv.Error) as exc:
        raise FormatError(
            f"Не удалось прочитать лист «{item['name']}». {error_message(exc)}"
        ) from exc


def csv_path(path, data: dict, item: dict) -> Path:
    if data["version"] == 1:
        return legacy.csv_path(path, data, item)
    root = data_root(path, data)
    target = root / item["file"]
    if target.is_symlink():
        raise FormatError("CSV не должен быть символической ссылкой.")
    return target


def read_manifest(path):
    data = decode(manifest_bytes(path))
    check_legacy_state(data_root(path, data or {}))
    return data


def read_workspace(path, data=None):
    if data is None:
        data = read_manifest(path)
    else:
        validate(data)
        check_legacy_state(data_root(path, data or {}))
    if data is None:
        return None, []
    return data, [list(iter_sheet(csv_path(path, data, item), item)) for item in data["sheets"]]


def check_legacy_state(root: Path) -> None:
    if os.path.lexists(root.parent / (".txn-" + root.name + ".json")):
        raise ConflictError(
            "Найдено незавершённое сохранение старой версии. Файлы не изменены. "
            "Проверьте комплект .mcsv и CSV или откройте целую копию из Git."
        )


def cleanup_legacy(path, previous, baseline) -> None:
    if not previous or previous["version"] != 1 or not baseline:
        return
    try:
        for neighbor in Path(path).parent.iterdir():
            if neighbor.suffix.lower() == ".mcsv" and neighbor.is_file():
                other = peek_manifest(neighbor)
                if other and other.get("id") == previous["id"]:
                    return
        old_root = Path(path).parent.resolve() / ".mcsv" / previous["id"]
        for item in previous["sheets"]:
            file = csv_path(path, previous, item)
            if file.is_file() and file_digest(file) == baseline.get("csv:" + item["file"]):
                file.unlink()
                parent = file.parent
                while parent != old_root:
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
        old_root.rmdir()
    except (OSError, FormatError):
        # Без подтверждения принадлежности старые файлы оставляем на месте.
        return
