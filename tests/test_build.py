import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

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

    def test_missing_module_preserves_previous_build(self):
        _, out = build.build(self.root)
        before = out.read_bytes()
        (self.root / build.COMPONENT).unlink()
        with self.assertRaises(FileNotFoundError):
            build.build(self.root)
        self.assertEqual(out.read_bytes(), before)

    def test_registration_mismatch(self):
        f = self.root / "Types.xcu"
        f.write_bytes(f.read_bytes().replace(b"MCSV Workspace", b"wrong"))
        with self.assertRaises(ValueError):
            build.build(self.root)
