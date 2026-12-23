"""Подготовка CSV, запись конфигурации и удаление устаревших файлов."""

import codecs
import csv
import hashlib
import os
import shutil
import tempfile
from contextlib import ExitStack
from pathlib import Path

from . import validation
from .errors import ConflictError, FormatError
from .format import decode, encode, filename_key, normalize, validate
from .guard import check_data_aliases, check_fingerprints, check_unchanged, lock_for, verify_file
from .storage import (
    atomic_write,
    check_legacy_state,
    cleanup_legacy,
    csv_path,
    data_root,
    directory_digests,
    fingerprint_from_bytes,
    hide_data_directory,
    iter_sheet,
    manifest_bytes,
    same_path,
    staged_write,
    stream_digest,
)


def remove_obsolete(root: Path, previous, keep: set, baseline: dict) -> None:
    if not previous or previous["version"] != 2:
        return
    names = {filename_key(name): name for name in keep}
    for item in previous["sheets"]:
        name = item["file"]
        if name in keep:
            continue
        file = root / name
        # При смене регистра оба имени могут указывать на один файл.
        replacement = names.get(filename_key(name))
        if replacement and same_path(file, root / replacement):
            continue
        verify_file(file, baseline["csv:" + name])
        file.unlink()


def _write_csv(stream, item, rows, original=None):
    # В Python 3.9 TextIOWrapper несовместим со SpooledTemporaryFile.
    text = codecs.getwriter(item["encoding"])(stream)
    writer = csv.writer(text, delimiter=item["delimiter"], lineterminator="\r\n")
    # Сравнение по полям сохраняет исходные кавычки и переносы неизменённых CSV.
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
    """Все CSV должны быть записаны до успешного возврата из фильтра."""

    def __init__(self, path, previous, baseline, data, lease):
        self.path, self.previous, self.baseline = path, previous, baseline
        self.data, self.lease = data, lease
        self.root = data_root(path, data)
        self.files = {}
        self.raw = None
        self.saved_baseline = {}
        self.written = set()
        self.published = False
        self.confirmed = False
        self.created_root = False

    def add_sheet(self, item: dict, rows, source, prior=None) -> None:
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
            if (
                prior
                and prior["delimiter"] == item["delimiter"]
                and prior["encoding"] == item["encoding"]
            ):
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

    def check(self) -> None:
        if self.lease is None:
            raise ConflictError("Сохранение уже завершено.")
        check_legacy_state(self.root)
        check_unchanged(self.path, self.baseline, self.previous)

    def _check_csv(self, path):
        data_root(self.path, self.data)
        verify_file(path, self.baseline.get("csv:" + path.name))

    def _verify_csv(self):
        root = data_root(self.path, self.data)
        entries = self.data["sheets"]
        expected = self.saved_baseline.copy()
        if self.previous and self.previous["version"] == 2:
            # До подтверждения на месте должны быть и прежние CSV удалённых листов.
            entries = entries + self.previous["sheets"]
            expected = self.baseline | expected
        del expected["manifest"]
        check_fingerprints(expected, directory_digests(root, entries))

    def write_manifest(self, write_stream=None) -> None:
        """Calc публикует свой временный поток только после успеха фильтра."""
        self.check()
        if self.published:
            raise ConflictError("Данные уже записаны.")
        if not self.root.exists():
            self.root.mkdir()
            self.created_root = True
        with ExitStack() as staging:
            writes = {
                name: staging.enter_context(
                    staged_write(
                        self.root / name,
                        stream,
                        before_replace=self._check_csv,
                        directory=self.root.parent,
                    )
                )
                for name, stream in self.files.items()
            }
            manifest = None
            if (
                write_stream is None
                and self.saved_baseline["manifest"] != self.baseline["manifest"]
            ):
                manifest = staging.enter_context(
                    staged_write(
                        self.path,
                        self.raw,
                        before_replace=lambda path: verify_file(path, self.baseline["manifest"]),
                    )
                )
            if write_stream is not None:
                write_stream(self.raw)
            self.check()
            check_data_aliases(self.path, self.root)
            # Сначала новые имена. Если их создать нельзя, прежние CSV останутся целы.
            for name in sorted(writes, key=lambda n: "csv:" + n in self.baseline):
                writes[name]()
                self.written.add(name)
            self._verify_csv()
            if manifest:
                manifest()
            self.published = True

    def _discard_unreferenced(self):
        """Удаляем только новые файлы незавершённого экспорта, пока старый JSON не менялся."""
        try:
            verify_file(self.path, self.baseline["manifest"])
            data_root(self.path, self.data)
            check_data_aliases(self.path, self.root)
            for name in self.written:
                key = "csv:" + name
                if key not in self.baseline:
                    path = self.root / name
                    verify_file(path, self.saved_baseline[key])
                    path.unlink()
            if self.created_root:
                self.root.rmdir()
        except (OSError, FormatError):
            # При внешнем изменении файлы больше нельзя считать принадлежащими этой записи.
            return

    def close(self) -> None:
        if self.lease is not None:
            try:
                for stream in self.files.values():
                    stream.close()
                self.files.clear()
                if not self.confirmed and (self.written or self.created_root):
                    self._discard_unreferenced()
            finally:
                self.lease.release()
                self.lease = None

    def _finalize_bundle(self) -> None:
        keep = {item["file"] for item in self.data["sheets"]}
        remove_obsolete(self.root, self.previous, keep, self.baseline)
        if self.previous is None and self.path.parent.name == self.path.stem:
            marker = self.root.parent / ".bundle"
            if not marker.exists():
                atomic_write(marker, b"MCSV bundle\n")
        cleanup_legacy(self.path, self.previous, self.baseline)

    def finish(self) -> None:
        if self.lease is None:
            return
        try:
            if not self.published:
                raise ConflictError("Запись CSV не была завершена.")
            check_legacy_state(self.root)
            verify_file(self.path, self.saved_baseline["manifest"])
            self._verify_csv()
            check_data_aliases(self.path, self.root)
            self.confirmed = True
            self._finalize_bundle()
        finally:
            self.close()


def _checked_rows(rows):
    for row in rows:
        if any(isinstance(value, str) and len(value) > validation.MAX_FIELD_CHARS for value in row):
            raise FormatError("Поле CSV слишком длинное. Сохранение отменено.")
        yield row


def _save_target(path, root, expected):
    raw = manifest_bytes(path) if path.exists() else None
    previous = decode(raw) if raw is not None else None
    if data_root(path, previous or {}) != root:
        raise ConflictError("Каталог данных изменён во время начала сохранения.")
    baseline = fingerprint_from_bytes(path, previous, raw)
    for key, digest in baseline.items():
        if key.startswith("extra:"):
            raise ConflictError("Посторонний файл в папке набора: " + key[6:])
        if key.startswith("csv:") and digest is None:
            raise ConflictError("В папке набора отсутствует CSV: " + key[4:])
    if expected is not None:
        check_fingerprints(expected, baseline)
    check_data_aliases(path, root)
    hide_data_directory(root.parent)
    if root.exists() and (not root.is_dir() or not os.access(root, os.W_OK)):
        raise ConflictError("Нет доступа к каталогу CSV для записи.")
    return raw, previous, baseline


def prepare_save(
    path, config: dict, rows_by_sheet, expected=None, *, source=None, sheet_origins=None
) -> PreparedSave:
    path = Path(path).absolute()
    if path.is_symlink():
        raise ConflictError("Выберите сам файл набора вместо ссылки.")
    root = data_root(path)
    check_legacy_state(root)
    lease = lock_for(root)
    plan = None
    try:
        raw, previous, baseline = _save_target(path, root, expected)
        # При экспорте не переносим метаданные чужой книги из файла назначения.
        origin = previous if expected is not None or config == previous else None
        data = normalize(config, source[1] if source else origin, sheet_origins=sheet_origins)
        data["data_directory"] = root.name
        validate(data)
        if not source and len(data["sheets"]) != len(rows_by_sheet):
            raise FormatError("Количество листов не совпадает.")
        plan = PreparedSave(path, previous, baseline, data, lease)
        existing = {s["file"]: s for s in (origin or {}).get("sheets", [])}
        for index, item in enumerate(data["sheets"]):
            rows = None if source else rows_by_sheet[index]
            plan.add_sheet(item, rows, source, existing.get(item["file"]))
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
