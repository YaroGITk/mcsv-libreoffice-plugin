import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build


class BuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in build.FILES:
            dest = self.root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(build.ROOT / name, dest)

    def test_reproducible_allowlist(self):
        (self.root / "python" / "scratch.py").write_bytes(b"do not ship")
        version, out = build.build(self.root)
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        before = out.read_bytes()
        with zipfile.ZipFile(out) as archive:
            self.assertEqual(archive.namelist(), list(build.FILES))
            for name in build.FILES:
                self.assertEqual(archive.read(name), (self.root / name).read_bytes())
        (self.root / build.COMPONENT).touch()
        self.assertEqual(build.build(self.root)[1].read_bytes(), before)

    def test_successful_build_replaces_stale_versioned_copy(self):
        version, out = build.build(self.root)
        versioned = out.with_name(f"{out.stem}-{version}.oxt")
        versioned.write_bytes(b"old build")
        build.build(self.root)
        self.assertEqual(versioned.read_bytes(), out.read_bytes())
        self.assertEqual(set(out.parent.iterdir()), {out, versioned})

    def test_missing_module_preserves_previous_build(self):
        version, out = build.build(self.root)
        before = out.read_bytes()
        (self.root / build.COMPONENT).unlink()
        with self.assertRaises(FileNotFoundError):
            build.build(self.root)
        self.assertEqual(out.read_bytes(), before)
        self.assertEqual(out.with_name(f"{out.stem}-{version}.oxt").read_bytes(), before)

    def test_packaged_core_runs_without_uno_or_source_checkout(self):
        _, out = build.build(self.root)
        check = """
import sys
sys.path.insert(0, sys.argv[1] + "/python/pythonpath")
from mcsv import core
data = core.new_config()
data["sheets"] = [core.new_sheet("Проверка")]
assert core.decode(core.encode(data)) == data
assert "uno" not in sys.modules
"""
        subprocess.run(
            [sys.executable, "-I", "-c", check, str(out)], cwd=self.root, check=True, timeout=30
        )

    def test_build_reports_success_in_redirected_windows_console(self):
        script = self.root / "build.py"
        shutil.copyfile(build.ROOT / "build.py", script)
        result = subprocess.run(
            [sys.executable, "-B", str(script)],
            env=dict(os.environ, PYTHONIOENCODING="cp1252"),
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Собрано расширение", result.stdout.decode("utf-8"))
        self.assertTrue((self.root / "dist/csvworkspace-mcsv.oxt").is_file())

    def test_build_errors_are_in_russian(self):
        with patch.object(build, "build", side_effect=PermissionError("Access denied")):
            with self.assertRaisesRegex(SystemExit, "Проверьте доступ"):
                build.main()

    def test_missing_xml_fields_rejected_in_russian(self):
        for name, old, new, expected in (
            ("Types.xcu", b'oor:name="PreferredFilter"', b'oor:name="Wrong"', "тип файла"),
            ("description.xml", b'<version value="', b'<version value="../', "верси"),
            ("description.xml", b"<version ", b"<wrong ", "версия"),
        ):
            target = self.root / name
            original = target.read_bytes()
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, expected):
                target.write_bytes(original.replace(old, new))
                build.build(self.root)
            target.write_bytes(original)

    def test_registration_mismatch(self):
        f = self.root / "Types.xcu"
        f.write_bytes(f.read_bytes().replace(b"MCSV Workspace", b"wrong"))
        with self.assertRaises(ValueError):
            build.build(self.root)
