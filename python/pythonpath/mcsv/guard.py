"""Coordinate writers at the workspace, independent of user and temporary directory."""
import os
from pathlib import Path

from .legacy import FormatError


class ConflictError(FormatError):
    pass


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
                # Windows removes the shared lock file on last close, including crashes.
                import msvcrt

                self.file = os.open(path, flags | os.O_TEMPORARY, 0o600)
                msvcrt.locking(self.file, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                self.file = os.open(path, flags, 0o600)
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # A previous owner may have unlinked the name before our flock.
                if not os.path.samestat(os.fstat(self.file), path.stat()):
                    raise OSError("Lock changed")
        except OSError as exc:
            if self.file is not None:
                os.close(self.file)
                self.file = None
            raise ConflictError(
                "Не удалось заблокировать набор. Проверьте права и другие окна Calc."
            ) from exc

    def release(self):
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
