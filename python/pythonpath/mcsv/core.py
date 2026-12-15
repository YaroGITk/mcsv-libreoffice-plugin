import copy
import csv
import hashlib
import json
import os
import re
import threading
import shutil
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from . import legacy
from .guard import ConflictError, SaveLock
from .legacy import (
    FormatError,
    atomic_write,
    hide_data_directory,
    new_id,
    validate_delimiter,
    validate_name,
)

MAX_MANIFEST_BYTES = legacy.MAX_MANIFEST_BYTES
VERSION = 2
MAX_FIELD_CHARS = 8 * 1024 * 1024
_CSV_LIMIT_LOCK = threading.Lock()


def filename_key(value):
    return unicodedata.normalize("NFC", value).casefold()


def new_config():
    return {"format": "mcsv", "version": VERSION, "sheets": []}


def new_sheet(name="Лист1", delimiter=";"):
    return {
        "name": validate_name(name),
        "file": filename(name),
        "delimiter": validate_delimiter(delimiter),
        "encoding": "utf-8",
    }


def filename(name):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .") or "Лист"
    if value.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL"} | {
        "COM" + str(i) for i in range(1, 10)
    } | {"LPT" + str(i) for i in range(1, 10)}:
        value = "_" + value
    if len(value.encode("utf-8")) > 210:
        suffix = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        value = value.encode("utf-8")[:190].decode("utf-8", "ignore") + "-" + suffix
    return value + ".csv"


def normalize(config):
    result = new_config()
    result["default_delimiter"] = default_delimiter(config)
    if "data_directory" in config:
        result["data_directory"] = config["data_directory"]
    used = set()
    for old in config["sheets"]:
        entry = new_sheet(old["name"], old["delimiter"])
        entry["encoding"] = old["encoding"]
        if "visible" in old:
            entry["visible"] = old["visible"]
        base = filename(old["name"])
        candidate, index = base, 2
        while filename_key(candidate) in used:
            candidate = base[:-4] + "-" + str(index) + ".csv"
            index += 1
        entry["file"] = candidate
        used.add(filename_key(candidate))
        result["sheets"].append(entry)
    return result


def validate(data):
    if isinstance(data, dict) and data.get("version") == 1:
        return legacy.validate(data)
    if (
        not isinstance(data, dict)
        or data.get("format") != "mcsv"
        or type(data.get("version")) is not int
        or data["version"] != 2
    ):
        raise FormatError("Неподдерживаемый формат MCSV.")
    if "data_directory" in data:
        validate_directory(data["data_directory"])
    if "default_delimiter" in data:
        validate_delimiter(data["default_delimiter"])
    if not isinstance(data.get("sheets"), list) or not data["sheets"]:
        raise FormatError("Нужен хотя бы один лист.")
    names, files = set(), set()

    for item in data["sheets"]:
        if not isinstance(item, dict):
            raise FormatError("Некорректное описание листа.")
        name = validate_name(item.get("name"))
        if type(item.get("visible", True)) is not bool:
            raise FormatError("Признак видимости листа должен быть логическим значением.")
        validate_delimiter(item.get("delimiter"))
        try:
            legacy.validate_encoding(item["encoding"])
        except (KeyError, TypeError, LookupError):
            raise FormatError("Неизвестная кодировка.")
        file = item.get("file")
        if (
            not isinstance(file, str)
            or file != Path(file).name
            or any(c in file for c in "/\\:\x00")
            or not file.endswith(".csv")
            or file in (".csv", "..csv")
        ):
            raise FormatError("В конфигурации допустимы только имена CSV, без путей.")
        if filename_key(name) in names or filename_key(file) in files:
            raise FormatError("Повторяющееся имя листа или CSV.")
        names.add(filename_key(name))
        files.add(filename_key(file))
    if not any(item.get("visible", True) for item in data["sheets"]):
        raise FormatError("Хотя бы один лист должен быть видимым.")
    return data


def decode(raw):
    if len(raw) > MAX_MANIFEST_BYTES:
        raise FormatError("Слишком большой JSON.")
    try:
        text = raw.decode("utf-8-sig")
        return validate(json.loads(text)) if text.strip() else None
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise FormatError("Повреждён JSON: " + str(exc)) from exc


def encode(data):
    validate(data)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(raw) > MAX_MANIFEST_BYTES:
        raise FormatError("Слишком большой JSON.")
    return raw


def delimiter_value(value):
    return validate_delimiter("\t" if value in ("TAB", "\\t") else value)


def default_delimiter(config):
    value = config.get("default_delimiter")
    if value is None:
        entries = config.get("sheets", [])
        value = entries[0]["delimiter"] if entries else ";"
    return validate_delimiter(value)


def validate_directory(value):
    if (
        not isinstance(value, str)
        or value != Path(value).name
        or any(c in value for c in "/\\:\x00")
        or value in (".", "..")
        or not value.lower().endswith(".mcsv")
    ):
        raise FormatError("Некорректное имя каталога данных.")
    return value


def peek_manifest(path):
    if not Path(path).exists():
        return None
    with open(path, "rb") as f:
        return decode(f.read(MAX_MANIFEST_BYTES + 1))


def data_root(path, data=None):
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


def file_digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def same_path(left, right):
    if left is None or right is None:
        return False
    try:
        return Path(left).samefile(right)
    except FileNotFoundError:
        return Path(left).resolve() == Path(right).resolve()


def manifest_bytes(path):
    with open(path, "rb") as stream:
        return stream.read(MAX_MANIFEST_BYTES + 1)


def directory_digests(root, entries):
    known = {entry["file"] for entry in entries}
    result = {}
    if root.is_dir():
        for file in root.iterdir():
            if file.is_symlink() or not file.is_file():
                raise ConflictError("В каталоге данных есть вложенная папка или ссылка: " + file.name)
            if file.name not in known:
                result["extra:" + file.name] = True
    for name in known:
        file = root / name
        if file.is_symlink():
            raise FormatError("CSV не должен быть символической ссылкой.")
        result["csv:" + name] = file_digest(file) if file.is_file() else None
    return result


def _fingerprint(path, data, raw):
    result = {"manifest": hashlib.sha256(raw).hexdigest() if raw is not None else None}
    entries = (data or {}).get("sheets", [])
    if data and data["version"] == 1:
        for item in entries:
            file = csv_path(path, data, item)
            result["csv:" + item["file"]] = file_digest(file) if file.is_file() else None
        entries = []
    result.update(directory_digests(data_root(path, data), entries))
    return result


def fingerprint(path, data=None):
    raw = manifest_bytes(path) if Path(path).exists() else None
    if data is None:
        data = decode(raw) if raw is not None else None
    else:
        validate(data)
    return _fingerprint(path, data, raw)


def read_state(path, read_only=False):
    recover(path, read_only=read_only)
    raw = manifest_bytes(path)
    config = decode(raw)
    return config, _fingerprint(path, config, raw)


def check_unchanged(path, expected, data=None):
    try:
        actual = fingerprint(path, data)
    except (OSError, FormatError) as exc:
        raise ConflictError("Не удалось проверить файлы набора: " + str(exc)) from exc
    changed = [
        key
        for key in set(expected) | set(actual)
        if expected.get(key) != actual.get(key)
    ]
    if changed:
        labels = [
            "конфигурация .mcsv" if key == "manifest" else key.split(":", 1)[1]
            for key in sorted(changed)
        ]
        raise ConflictError(
            "Файлы изменены вне этого окна: "
            + ", ".join(labels[:8])
            + ". Сохранение отменено. Сохраните свои правки под новым именем через «Сохранить как…», затем переоткройте исходный набор."
        )
    return actual


def iter_sheet(path, item):
    try:
        with open(path, "r", encoding=item["encoding"], newline="") as stream:
            reader = csv.reader(stream, delimiter=item["delimiter"], quotechar='"', strict=True)
            while True:
                # csv.field_size_limit is process-wide. Never leave it changed across a yield.
                with _CSV_LIMIT_LOCK:
                    old = csv.field_size_limit(MAX_FIELD_CHARS)
                    try:
                        row = next(reader, None)
                    finally:
                        csv.field_size_limit(old)
                if row is None:
                    return
                yield row
    except (OSError, UnicodeError, LookupError, csv.Error) as exc:
        raise FormatError("Не удалось прочитать лист «{}»: {}".format(item["name"], exc)) from exc


def csv_path(path, data, item):
    if data["version"] == 1:
        return legacy.csv_path(path, data, item)
    root = data_root(path, data)
    target = root / item["file"]
    if target.is_symlink():
        raise FormatError("CSV не должен быть символической ссылкой.")
    return target


def read_manifest(path, read_only=False):
    recover(path, read_only=read_only)
    return decode(manifest_bytes(path))


def read_workspace(path, data=None):
    if data is None:
        data = read_manifest(path)
    else:
        recover(path)
        validate(data)
    if data is None:
        return None, []
    return data, [list(iter_sheet(csv_path(path, data, item), item)) for item in data["sheets"]]


def _verify_directory(folder, data, baseline=None):
    if not folder.is_dir() or folder.is_symlink():
        raise ConflictError("Отсутствует каталог с данными. Сохранение остановлено.")
    entries = data["sheets"] if data and data["version"] == 2 else []
    actual = directory_digests(folder, entries)
    if any(k.startswith("extra:") or not v for k, v in actual.items()):
        raise ConflictError("Неполный или изменённый набор CSV. Файлы оставлены на месте.")
    if baseline is not None and any(baseline.get(k) != v for k, v in actual.items()):
        raise ConflictError("Контрольная сумма CSV изменилась. Файлы оставлены на месте.")


def _discard(folder, data):
    """Remove only the files owned by this transaction, never an arbitrary tree."""
    if not folder.exists():
        return
    entries = data["sheets"] if data and data["version"] == 2 else []
    known = {i["file"] for i in entries}
    files = list(folder.iterdir())
    if folder.is_symlink() or any(
        p.name not in known or p.is_symlink() or not p.is_file() for p in files
    ):
        raise ConflictError("Не удалось безопасно очистить временную папку.")
    for file in files:
        file.unlink()
    folder.rmdir()


def _journal(root):
    return root.parent / (".txn-" + root.name + ".json")


def lock_for(root):
    return SaveLock(root.parent / ".locks" / (root.name + ".lock"))


class Snapshot:
    """The journal precedes staging. A committed manifest alone never authorizes deletion."""
    def __init__(self, path, data, previous, stage, old, lease=None, baseline=None):
        self.path = Path(path)
        self.data = data
        self.previous = previous
        self.stage = Path(stage)
        self.old = Path(old)
        self.root = data_root(path, data)
        self.journal = _journal(self.root)
        self.lease = lease
        self.baseline = baseline
        self.saved_baseline = None
        self.noop = False
        self.preparing = True
        self.had_root = self.root.exists()
        self.closed = False

    def release(self):
        if self.lease:
            self.lease.release()
        self.lease = None

    def record(self):
        info = {
            "data": self.data, "previous": self.previous,
            "stage": self.stage.name, "old": self.old.name,
            "preparing": self.preparing, "had_root": self.had_root,
            "baseline": self.baseline, "saved": self.saved_baseline,
        }
        atomic_write(self.journal, json.dumps(info, ensure_ascii=False).encode("utf-8"))

    def install(self):
        check_unchanged(self.path, self.baseline, self.previous)
        if self.noop:
            return
        self.preparing = False
        self.record()
        if self.root.exists():
            os.replace(self.root, self.old)
        os.replace(self.stage, self.root)

    def abort(self):
        if self.closed:
            return
        try:
            if not self.preparing:
                current = peek_manifest(self.path)
                if current == self.data:
                    self.finish()
                    return
                if current != self.previous:
                    raise ConflictError("После сбоя конфигурация изменилась. Файлы сохранены.")
                self.rollback()
            _discard(self.stage, self.data)
            self.journal.unlink(missing_ok=True)
            self.closed = True
        finally:
            self.release()

    def rollback(self):
        # The rename back to stage makes both halves of rollback restartable.
        if self.old.exists():
            _verify_directory(self.old, self.previous, self.baseline)
            if self.root.exists():
                if self.stage.exists():
                    raise ConflictError("Неоднозначное состояние каталогов после сбоя.")
                _verify_directory(self.root, self.data, self.saved_baseline)
                os.replace(self.root, self.stage)
            os.replace(self.old, self.root)
        elif self.had_root:
            # Also covers an interrupted abort after old was already restored.
            _verify_directory(self.root, self.previous, self.baseline)
        elif self.root.exists():
            if self.stage.exists() or self.saved_baseline is None:
                raise ConflictError("Не удалось определить версию данных. Файлы сохранены.")
            _verify_directory(self.root, self.data, self.saved_baseline)
            os.replace(self.root, self.stage)

    def finish(self):
        if self.closed:
            return
        try:
            if peek_manifest(self.path) != self.data:
                raise ConflictError("Сохранение конфигурации не подтверждено. Файлы сохранены.")
            _verify_directory(self.root, self.data, self.saved_baseline)
            if self.path.parent.name == self.path.stem:
                marker = self.root.parent / ".bundle"
                if not marker.exists():
                    atomic_write(marker, b"MCSV bundle\n")
            if self.old.exists():
                # A crash during cleanup can leave a subset of the original files.
                for file in self.old.iterdir():
                    if self.baseline and (
                        file.is_symlink() or not file.is_file()
                        or self.baseline.get("csv:" + file.name) != file_digest(file)
                    ):
                        raise ConflictError("Старые CSV изменились во время записи.")
                _discard(self.old, self.previous)
            _discard(self.stage, self.data)
            self.journal.unlink(missing_ok=True)
            self.closed = True
            cleanup_legacy(self.path, self.previous, self.baseline)
        finally:
            self.release()


def cleanup_legacy(path, previous, baseline):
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
        # Unrelated files or ambiguous ownership: leave them in place.
        return


def recover(path, lease=None, read_only=False):
    root = data_root(path)
    journal = _journal(root)
    if journal.is_symlink():
        raise FormatError("Недопустимый журнал сохранения.")
    if not journal.exists():
        return
    if read_only:
        raise ConflictError("Требуется восстановление набора. Откройте его с правом записи.")
    if lease is None:
        lock = lock_for(root)
        try:
            return recover(path, lease=lock)
        finally:
            lock.release()
    try:
        info = json.loads(journal.read_text(encoding="utf-8"))
        data = validate(info["data"])
        previous = info["previous"]
        if previous is not None:
            validate(previous)
        if data["version"] != 2 or data_root(path, data) != root or (
            previous and data_root(path, previous) != root
        ):
            raise FormatError("Журнал ссылается на другой каталог данных.")
        for key, suffix in (("stage", "-new-"), ("old", "-old-")):
            value = info[key]
            prefix = "." + root.name + suffix
            if not re.fullmatch(re.escape(prefix) + "[a-f0-9]{32}", value):
                raise FormatError("Повреждён журнал сохранения.")
            if (root.parent / value).is_symlink():
                raise FormatError("Недопустимая ссылка в журнале.")
        s = Snapshot(path, data, previous, root.parent / info["stage"],
                     root.parent / info["old"], baseline=info.get("baseline"))
        s.saved_baseline = info.get("saved")
        s.preparing = info.get("preparing", False)
        s.had_root = info.get("had_root", bool(previous and previous["version"] == 2))
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise FormatError("Повреждён журнал сохранения.") from exc
    if not s.preparing and peek_manifest(path) == s.data:
        s.finish()
    else:
        s.abort()


def _checked_rows(rows):
    for row in rows:
        if any(isinstance(value, str) and len(value) > MAX_FIELD_CHARS for value in row):
            raise FormatError("Поле CSV слишком длинное. Сохранение отменено.")
        yield row


def _stage_files(snapshot, rows_by_sheet, source):
    snapshot.record()
    snapshot.stage.mkdir()
    digests = {}
    for index, item in enumerate(snapshot.data["sheets"]):
        target = snapshot.stage / item["file"]
        if source is not None:
            source_path, config, expected = source
            original = csv_path(source_path, config, config["sheets"][index])
            with original.open("rb") as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
        else:
            with target.open("x", encoding=item["encoding"], newline="") as stream:
                writer = csv.writer(stream, delimiter=item["delimiter"], lineterminator="\r\n")
                writer.writerows(_checked_rows(rows_by_sheet[index]))
                stream.flush()
                os.fsync(stream.fileno())
        key = "csv:" + item["file"]
        digests[key] = file_digest(target)
        if source is not None and expected.get(key) != digests[key]:
            raise ConflictError("Данные изменились при переносе.")
    return digests


def _prepare(snapshot, rows_by_sheet, source):
    data = snapshot.data
    previous = snapshot.previous
    digests = _stage_files(snapshot, rows_by_sheet, source)
    comparable = dict(previous or {})
    comparable.pop("saved_at", None)
    if comparable == data and all(snapshot.baseline.get(k) == v for k, v in digests.items()):
        snapshot.data = copy.deepcopy(previous)
        snapshot.noop = True
        _discard(snapshot.stage, data)
        snapshot.journal.unlink()
    else:
        data["saved_at"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    snapshot.saved_baseline = dict(digests, manifest=hashlib.sha256(encode(snapshot.data)).hexdigest())
    check_unchanged(snapshot.path, snapshot.baseline, previous)


def stage_snapshot(path, config, rows_by_sheet, expected=None, *, source=None):
    path = Path(path).absolute()
    if path.is_symlink():
        raise ConflictError("Выберите сам файл набора вместо ссылки.")
    root = data_root(path)
    lease = lock_for(root)
    snapshot = None
    try:
        recover(path, lease=lease)
        raw = manifest_bytes(path) if path.exists() else None
        previous = decode(raw) if raw is not None else None
        if data_root(path, previous) != root:
            raise ConflictError("Каталог данных изменён во время начала сохранения.")
        if expected is not None:
            baseline = dict(expected)
            check_unchanged(path, baseline, previous)
            if baseline.get("manifest") != (hashlib.sha256(raw).hexdigest() if raw is not None else None):
                raise ConflictError("Конфигурация изменилась во время сохранения.")
        else:
            baseline = _fingerprint(path, previous, raw)
        if any(key.startswith("extra:") for key in baseline):
            raise ConflictError("В каталоге CSV есть посторонние файлы. Выберите новое имя набора.")
        data = normalize(config)
        data["data_directory"] = root.name
        validate(data)
        if source is None and len(data["sheets"]) != len(rows_by_sheet):
            raise FormatError("Количество листов не совпадает.")
        check_data_aliases(path, root)
        hide_data_directory(root.parent)
        stage = root.parent / ("." + root.name + "-new-" + new_id())
        old = root.parent / ("." + root.name + "-old-" + new_id())
        snapshot = Snapshot(path, data, previous, stage, old, lease, baseline)
        _prepare(snapshot, rows_by_sheet, source)
        return snapshot
    except BaseException:
        if snapshot:
            snapshot.abort()
        else:
            lease.release()
        raise


def save_workspace(path, config, rows, expected=None):
    snapshot = stage_snapshot(path, config, rows, expected)
    try:
        snapshot.install()
        atomic_write(path, encode(snapshot.data))
    except BaseException:
        snapshot.abort()
        raise
    snapshot.finish()
    return snapshot.data


def initialize_empty(path):
    recover(path)
    raw = manifest_bytes(path)
    if decode(raw) is not None:
        raise FormatError("Конфигурация уже существует.")
    expected = fingerprint(path)
    expected["manifest"] = hashlib.sha256(raw).hexdigest()
    data = new_config()
    data["sheets"] = [new_sheet()]
    return save_workspace(path, data, [[]], expected=expected)


def bundle_path(path):
    path = Path(path).absolute()
    if path.parent.name == path.stem or (path.parent / ".mcsv" / ".bundle").is_file():
        return path
    return path.parent / path.stem / path.name


def check_data_aliases(path, root):
    for other in Path(path).parent.iterdir():
        if (
            other == Path(path)
            or not other.is_file()
            or other.suffix.lower() != ".mcsv"
        ):
            continue
        try:
            candidate = peek_manifest(other)
        except (OSError, FormatError) as exc:
            raise ConflictError("Проверьте соседнюю конфигурацию: " + other.name) from exc
        if (
            candidate
            and candidate.get("version") == 2
            and same_path(data_root(other, candidate), root)
        ):
            raise ConflictError(
                "Другой файл ссылается на эти же CSV: "
                + other.name
                + ". Сохраните независимую копию под новым именем в другой папке."
            )


def remove_empty_service_dirs(parent):
    hidden = Path(parent) / ".mcsv"
    if hidden.is_symlink():
        return
    for path in (hidden / ".locks", hidden):
        if path.is_symlink():
            continue
        try:
            path.rmdir()
        except OSError:
            pass


def complete_relocation(source, config, baseline, target, target_baseline):
    """Only retire the first export after both manifests and all CSV bytes match."""
    source_root = data_root(source, config)
    source_lock = lock_for(source_root)
    try:
        target_config = read_manifest(target)
        if not target_config or config["version"] != 2 or target_config["version"] != 2:
            raise ConflictError("Не подтверждён формат перенесённого набора.")
        target_root = data_root(target, target_config)
        if same_path(source_root, target_root):
            raise ConflictError("Каталоги исходного набора и копии совпадают.")
        target_lock = lock_for(target_root)
        try:
            check_data_aliases(source, source_root)
            check_unchanged(target, target_baseline, target_config)
            check_unchanged(source, baseline, config)
            if (config["sheets"] != target_config["sheets"]
                    or default_delimiter(config) != default_delimiter(target_config)
                    or any(target_baseline.get(k) != v for k, v in baseline.items() if k != "manifest")):
                raise ConflictError("Данные копии отличаются. Исходный набор сохранён.")
            Path(source).unlink()
            _discard(source_root, config)
        finally:
            target_lock.release()
    finally:
        source_lock.release()
    remove_empty_service_dirs(Path(source).parent)
