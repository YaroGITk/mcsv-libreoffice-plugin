import csv
import errno
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python/pythonpath"))
from mcsv import format as manifest
from mcsv.errors import ConflictError, FormatError, error_message


class FormatTests(unittest.TestCase):
    def test_utf8_bom_and_custom_fields(self):
        data = dict(manifest.new_config(), comment="Не менять")
        data["sheets"] = [dict(manifest.new_sheet("А"), file="custom.csv", extra=17)]
        raw = manifest.encode(data)
        self.assertEqual(manifest.decode(b"\xef\xbb\xbf" + raw), data)
        updated = manifest.normalize(data, data)
        self.assertEqual(updated["comment"], data["comment"])
        self.assertEqual(updated["sheets"], data["sheets"])

    def test_duplicate_csv_names_after_normalization(self):
        data = manifest.new_config()
        data["sheets"] = [
            dict(manifest.new_sheet("Первый"), file="Й.csv"),
            dict(manifest.new_sheet("Второй"), file="и\u0306.csv"),
        ]
        with self.assertRaisesRegex(FormatError, "Повторяющееся"):
            manifest.validate(data)

    def test_json_errors_use_russian_and_include_position(self):
        with self.assertRaisesRegex(FormatError, "строку 2, столбец 1"):
            manifest.decode(b"{\n]")
        with self.assertRaisesRegex(FormatError, "UTF-8"):
            manifest.decode(b"\xff")

    def test_file_errors_never_show_raw_exception_text(self):
        for exc, hint in (
            (OSError(errno.ENOSPC, "disk full"), "места"),
            (OSError(errno.EROFS, "read-only"), "чтения"),
            (OSError(errno.ENAMETOOLONG, "name too long"), "длинный путь"),
            (OSError(errno.EIO, "I/O error"), "диску"),
            (PermissionError("permission denied"), "доступ"),
            (FileExistsError("already exists"), "другое имя"),
            (NotADirectoryError("not a directory"), "папке"),
            (UnicodeEncodeError("ascii", "я", 0, 1, "invalid"), "кодировке"),
            (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"), "кодировку"),
            (FileNotFoundError("not found"), "не найдены"),
            (csv.Error("malformed CSV"), "кавычки"),
            (RuntimeError("secret contents"), "журнал"),
        ):
            with self.subTest(exc=exc):
                message = error_message(exc)
                self.assertIn(hint, message)
                self.assertNotIn(str(exc), message)
        self.assertEqual(error_message(ConflictError("Конфликт")), "Конфликт")
