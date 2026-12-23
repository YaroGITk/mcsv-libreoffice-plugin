"""Блокировка и проверка конфликтов при сохранении набора."""

import os
from pathlib import Path

from .errors import ConflictError, FormatError, error_message
from .storage import data_root, file_digest, fingerprint, peek_manifest, same_path


class SaveLock:
    def __init__(self, path):
        self.path = path = Path(path)
        self.file = None
        if path.parent.parent.is_symlink() or path.parent.is_symlink() or path.is_symlink():
            raise FormatError("Недопустимая ссылка в пути блокировки.")
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            if os.name == "nt":
                # Windows удалит файл при закрытии последнего дескриптора.
                import msvcrt

                self.file = os.open(path, flags | os.O_TEMPORARY, 0o600)
                msvcrt.locking(self.file, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                self.file = os.open(path, flags, 0o600)
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Предыдущий владелец мог удалить файл до захвата блокировки.
                if not os.path.samestat(os.fstat(self.file), path.stat()):
                    raise OSError("Блокировка изменилась")
        except OSError as exc:
            if self.file is not None:
                os.close(self.file)
                self.file = None
            raise ConflictError(
                "Не удалось заблокировать набор. Проверьте права и другие окна Calc."
            ) from exc

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.release()

    def release(self) -> None:
        if self.file is None:
            return
        try:
            if os.name != "nt":
                try:
                    if os.path.samestat(os.fstat(self.file), self.path.stat()):
                        self.path.unlink()
                except OSError:
                    pass
        finally:
            os.close(self.file)
            self.file = None
        try:
            self.path.parent.rmdir()
        except OSError:
            pass


def lock_for(root: Path) -> SaveLock:
    return SaveLock(root.parent / ".locks" / (root.name + ".lock"))


def verify_file(path, digest) -> None:
    if path.is_symlink() or (file_digest(path) if path.exists() else None) != digest:
        raise ConflictError("Файл изменился во время сохранения: " + path.name)


def check_unchanged(path, expected, data=None):
    try:
        actual = fingerprint(path, data)
    except (OSError, FormatError) as exc:
        raise ConflictError("Не удалось проверить файлы набора. " + error_message(exc)) from exc
    check_fingerprints(expected, actual)
    return actual


def check_fingerprints(expected, actual):
    changed = [key for key in set(expected) | set(actual) if expected.get(key) != actual.get(key)]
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


def check_data_aliases(path, root):
    for other in Path(path).parent.iterdir():
        if other == Path(path) or not other.is_file() or other.suffix.lower() != ".mcsv":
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
