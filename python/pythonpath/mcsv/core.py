import codecs
import csv
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import unicodedata
from pathlib import Path

from . import legacy
from .guard import ConflictError, SaveLock
from .legacy import (
    FormatError,
    atomic_write,
    hide_data_directory,
    validate_delimiter,
    validate_name,
)

new_id = legacy.new_id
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


def normalize(config, previous=None):
    existing = previous if previous and previous["version"] == 2 else {}
    known = {filename_key(item["name"]): item for item in existing.get("sheets", [])}
    reserved = {filename_key(item["file"]) for item in known.values()}
    result = dict(existing, **new_config())
    result["default_delimiter"] = default_delimiter(config)
    if "data_directory" in config:
        result["data_directory"] = config["data_directory"]
    used = set()
    for old in config["sheets"]:
        prior = known.get(filename_key(old["name"]))
        entry = dict(prior or {})
        entry.update(new_sheet(old["name"], old["delimiter"]))
        if entry.get("visible") is False:
            entry.pop("visible")
        entry["encoding"] = old["encoding"]
        if "visible" in old:
            entry["visible"] = old["visible"]
        base = prior["file"] if prior else filename(old["name"])
        candidate, index = base, 2
        while filename_key(candidate) in used or (not prior and filename_key(candidate) in reserved):
            candidate = base[:-4] + "-" + str(index) + ".csv"
            index += 1
        entry["file"] = candidate
        used.add(filename_key(candidate))
        result["sheets"].append(entry)
    return result


def _csv_name(file):
    if (not isinstance(file, str) or file != Path(file).name
            or any(c in file for c in "/\\:\x00")
            or not file.endswith(".csv") or file in (".csv", "..csv")):
        raise FormatError("В конфигурации допустимы только имена CSV, без путей.")
    return filename_key(file)


def validate(data):
    if isinstance(data, dict) and data.get("version") == 1:
        return legacy.validate(data)
    sheets = legacy.sheet_list(data, VERSION)
    if "data_directory" in data:
        validate_directory(data["data_directory"])
    if "default_delimiter" in data:
        validate_delimiter(data["default_delimiter"])
    names, files = set(), set()
    for item in sheets:
        name = filename_key(legacy.validate_item(item))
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


def stream_digest(stream):
    h = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        h.update(chunk)
    return h.hexdigest()


def file_digest(path):
    with open(path, "rb") as stream:
        return stream_digest(stream)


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
    result.update(directory_digests(data_root(path, data or {}), entries))
    return result


def fingerprint(path, data=None):
    raw = manifest_bytes(path) if Path(path).exists() else None
    if data is None:
        data = decode(raw) if raw is not None else None
    else:
        validate(data)
    return _fingerprint(path, data, raw)


def read_state(path):
    raw = manifest_bytes(path)
    config = decode(raw)
    _check_legacy_state(data_root(path, config or {}))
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


def read_manifest(path):
    data = decode(manifest_bytes(path))
    _check_legacy_state(data_root(path, data or {}))
    return data


def read_workspace(path, data=None):
    if data is None:
        data = read_manifest(path)
    else:
        validate(data)
        _check_legacy_state(data_root(path, data or {}))
    if data is None:
        return None, []
    return data, [list(iter_sheet(csv_path(path, data, item), item)) for item in data["sheets"]]


def _check_legacy_state(root):
    # Never parse, replay or remove files left by an interrupted older version.
    if os.path.lexists(root.parent / (".txn-" + root.name + ".json")):
        raise ConflictError(
            "Найдено незавершённое сохранение старой версии. Файлы не изменены. "
            "Проверьте комплект .mcsv и CSV или откройте целую копию из Git."
        )


def lock_for(root):
    return SaveLock(root.parent / ".locks" / (root.name + ".lock"))


def _verify_file(path, digest):
    if path.is_symlink() or (file_digest(path) if path.exists() else None) != digest:
        raise ConflictError("Файл изменился во время сохранения: " + path.name)


def _remove_obsolete(root, previous, keep, baseline):
    names = {filename_key(k): k for k in keep}
    if previous and previous["version"] == 2:
        for item in previous["sheets"]:
            name = item["file"]
            if name not in keep:
                file = root / name
                # Case-only renames may still refer to the same file.
                replacement = names.get(filename_key(name))
                if replacement and same_path(file, root / replacement):
                    continue
                _verify_file(file, baseline["csv:" + name])
                file.unlink()


def _write_csv(stream, item, rows, original=None):
    # Older versions of Python bundled with Calc cannot wrap a spool in TextIOWrapper.
    text = codecs.getwriter(item["encoding"])(stream)
    writer = csv.writer(text, delimiter=item["delimiter"], lineterminator="\r\n")
    # Comparing records preserves the original quoting and line endings for Git.
    same = original is not None
    try:
        for row in _checked_rows(rows):
            if same and next(original, None) != row:
                same = False
            writer.writerow(row)
        return same and next(original, None) is None
    finally:
        if original is not None:
            original.close()


class PreparedSave:
    """New CSV bytes live only in temporary streams until Calc confirms the JSON."""

    def __init__(self, path, previous, baseline, data, lease):
        self.path, self.previous, self.baseline = path, previous, baseline
        self.data, self.lease = data, lease
        self.root = data_root(path, data)
        self.files = {}
        self.raw = None
        self.saved_baseline = {}

    def add_sheet(self, item, rows, source, prior=None):
        stream = tempfile.SpooledTemporaryFile(max_size=256 * 1024, mode="w+b")
        name = item["file"]
        self.files[name] = stream
        key = "csv:" + name
        if source:
            path, config, expected = source
            with csv_path(path, config, item).open("rb") as src:
                shutil.copyfileobj(src, stream)
        else:
            original = None
            if (prior and prior["delimiter"] == item["delimiter"]
                    and prior["encoding"] == item["encoding"]):
                original = iter_sheet(csv_path(self.path, self.previous, prior), prior)
            if _write_csv(stream, item, rows, original):
                self.saved_baseline[key] = self.baseline[key]
                self.files.pop(name).close()
                return
        stream.seek(0)
        digest = stream_digest(stream)
        if source and expected.get(key) != digest:
            raise ConflictError("Данные изменились при переносе.")
        self.saved_baseline[key] = digest
        if self.baseline.get(key) == digest:
            self.files.pop(name).close()
        else:
            stream.seek(0)

    def check(self):
        if self.lease is None:
            raise ConflictError("Сохранение уже завершено.")
        _check_legacy_state(self.root)
        check_unchanged(self.path, self.baseline, self.previous)

    def write_manifest(self):
        self.check()
        if self.saved_baseline["manifest"] != self.baseline["manifest"]:
            atomic_write(self.path, self.raw, before_replace=lambda path:
                         _verify_file(path, self.baseline["manifest"]))

    def close(self):
        if self.lease is not None:
            try:
                for stream in self.files.values():
                    stream.close()
                self.files.clear()
            finally:
                self.lease.release()
                self.lease = None

    def _check_csv(self, path):
        _verify_file(path, self.baseline.get("csv:" + path.name))

    def finish(self):
        if self.lease is None:
            return
        try:
            _check_legacy_state(self.root)
            _verify_file(self.path, self.saved_baseline["manifest"])
            data_root(self.path, self.data)  # Recheck links after Calc has saved the manifest.
            # The manifest is already saved, but the original CSV must still match.
            current = _fingerprint(self.path, self.previous, None)
            if current != dict(self.baseline, manifest=None):
                raise ConflictError("CSV изменились. Проверьте набор перед повторной записью.")
            check_data_aliases(self.path, self.root)
            self.root.mkdir(exist_ok=True)
            for name, stream in self.files.items():
                atomic_write(self.root / name, stream, before_replace=self._check_csv)
            for item in self.data["sheets"]:
                name = item["file"]
                _verify_file(self.root / name, self.saved_baseline["csv:" + name])
            _verify_file(self.path, self.saved_baseline["manifest"])
            keep = {item["file"] for item in self.data["sheets"]}
            _remove_obsolete(self.root, self.previous, keep, self.baseline)
            if self.previous is None and self.path.parent.name == self.path.stem:
                marker = self.root.parent / ".bundle"
                if not marker.exists():
                    atomic_write(marker, b"MCSV bundle\n")
            cleanup_legacy(self.path, self.previous, self.baseline)
        finally:
            self.close()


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


def _checked_rows(rows):
    for row in rows:
        if any(isinstance(value, str) and len(value) > MAX_FIELD_CHARS for value in row):
            raise FormatError("Поле CSV слишком длинное. Сохранение отменено.")
        yield row


def _save_target(path, root, expected):
    raw = manifest_bytes(path) if path.exists() else None
    previous = decode(raw) if raw is not None else None
    if data_root(path, previous or {}) != root:
        raise ConflictError("Каталог данных изменён во время начала сохранения.")
    baseline = _fingerprint(path, previous, raw)
    if expected is not None and baseline != expected:
        raise ConflictError("Набор изменён извне. Сохраните изменения под новым именем.")
    if any(k.startswith("extra:") or (k.startswith("csv:") and v is None)
           for k, v in baseline.items()):
        raise ConflictError("Проверьте отсутствующие или посторонние CSV в папке набора.")
    check_data_aliases(path, root)
    hide_data_directory(root.parent)
    if root.exists() and (not root.is_dir() or not os.access(root, os.W_OK)):
        raise ConflictError("Нет доступа к каталогу CSV для записи.")
    return raw, previous, baseline


def prepare_save(path, config, rows_by_sheet, expected=None, *, source=None):
    path = Path(path).absolute()
    if path.is_symlink():
        raise ConflictError("Выберите сам файл набора вместо ссылки.")
    root = data_root(path)
    _check_legacy_state(root)
    lease = lock_for(root)
    plan = None
    try:
        raw, previous, baseline = _save_target(path, root, expected)
        # A new export must never inherit the previous destination's metadata.
        origin = previous if expected is not None or config == previous else None
        data = normalize(config, source[1] if source else origin)
        data["data_directory"] = root.name
        validate(data)
        if not source and len(data["sheets"]) != len(rows_by_sheet):
            raise FormatError("Количество листов не совпадает.")
        plan = PreparedSave(path, previous, baseline, data, lease)
        existing = {s["file"]: s for s in (origin or {}).get("sheets", [])}
        for index, item in enumerate(data["sheets"]):
            rows = None if source else rows_by_sheet[index]
            plan.add_sheet(item, rows, source, existing.get(item["file"]))
        # Keep the exact existing JSON for a data-only edit, including its formatting.
        plan.raw = raw if data == previous else encode(data)
        plan.saved_baseline["manifest"] = hashlib.sha256(plan.raw).hexdigest()
        return plan
    except BaseException:
        if plan is not None:
            plan.close()
        else:
            lease.release()
        raise


def save_workspace(path, config, rows, expected=None):
    plan = prepare_save(path, config, rows, expected)
    try:
        plan.write_manifest()
        plan.finish()
        return plan.data
    finally:
        plan.close()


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
            _check_legacy_state(source_root)
            _remove_obsolete(source_root, config, set(), baseline)
            source_root.rmdir()
            _verify_file(Path(source), baseline["manifest"])
            Path(source).unlink()
        finally:
            target_lock.release()
    finally:
        source_lock.release()
    remove_empty_service_dirs(Path(source).parent)
