"""Ошибки MCSV и сообщения, которые можно показать пользователю."""

import csv
import errno


class FormatError(ValueError):
    """Набор нельзя прочитать или записать в выбранном формате."""


class ConflictError(FormatError):
    """Продолжение записи может затронуть чужие изменения."""


class Cancelled(Exception):
    """Пользователь отменил операцию."""


def error_message(exc: Exception) -> str:
    if isinstance(exc, FormatError):
        return str(exc)
    if isinstance(exc, PermissionError):
        return "Нет доступа к файлу или папке. Проверьте права и другие открытые окна."
    if isinstance(exc, FileNotFoundError):
        return "Файл или папка не найдены. Проверьте путь к набору."
    if isinstance(exc, FileExistsError):
        return "Файл или папка уже существует. Выберите другое имя."
    if isinstance(exc, (IsADirectoryError, NotADirectoryError)):
        return "Проверьте путь к файлу и папке набора."
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOSPC:
            return "На диске недостаточно свободного места."
        if exc.errno == errno.EROFS:
            return "Диск доступен только для чтения."
        if exc.errno == errno.ENAMETOOLONG:
            return "Слишком длинный путь. Сократите имя файла или папки."
        return "Ошибка при работе с файлами набора. Проверьте доступ к диску."
    if isinstance(exc, UnicodeEncodeError):
        return f"В кодировке {exc.encoding} нельзя сохранить некоторые символы."
    if isinstance(exc, UnicodeError):
        return "Не удалось прочитать текст. Проверьте кодировку файла."
    if isinstance(exc, csv.Error):
        return "Проверьте кавычки, разделитель и длину полей CSV."
    return "Не удалось выполнить операцию MCSV. Проверьте набор и журнал диагностики."
